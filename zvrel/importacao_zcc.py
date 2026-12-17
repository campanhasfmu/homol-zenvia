"""Importa o relatório de envio exportado do Zenvia Customer Cloud (status de cada disparo por destinatário).

A API v2 não devolve o status de cada HSM por consulta (só por webhook). O mesmo dado sai na tela da Zenvia:
Analytics > Disparo de mensagens > Desempenho dos disparos > escolher o disparo > Exportar; o arquivo fica em
Disparo de mensagens > Relatórios por 30 dias. Colunas: date, recipient, channel, status, reason_description,
recipient_answer.

Cada linha vira eventos em zv.MensagemStatus (o mesmo lugar dos webhooks), com EventoId estável: importar o
mesmo arquivo de novo não duplica nada. Assim R06, R07, R09, R11 e R12 funcionam sem webhook.
"""
from __future__ import annotations

import csv
import hashlib
import io
import logging
import shutil
import unicodedata
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from .db import Banco
from .processamento import BRASILIA

log = logging.getLogger(__name__)

# Nome normalizado (minúsculo, sem acento, sem espaços) -> coluna padrão
SINONIMOS = {
    "date": "date", "data": "date", "datahora": "date", "dataenvio": "date", "datadeenvio": "date",
    "recipient": "recipient", "destinatario": "recipient", "telefone": "recipient", "contato": "recipient",
    "channel": "channel", "canal": "channel",
    "status": "status", "situacao": "status",
    "reasondescription": "reason", "reason": "reason", "motivo": "reason", "descricaodomotivo": "reason",
    "descricao": "reason",
    "recipientanswer": "answer", "resposta": "answer", "respostadodestinatario": "answer",
}

# Status da exportação (inglês e português) -> códigos usados pelos webhooks
STATUS = {
    "sent": "SENT", "enviado": "SENT", "enviada": "SENT",
    "received": "DELIVERED", "recebido": "DELIVERED", "recebida": "DELIVERED", "delivered": "DELIVERED",
    "entregue": "DELIVERED",
    "read": "READ", "lido": "READ", "lida": "READ", "visualizado": "READ",
    "clicked": "CLICKED", "clicado": "CLICKED",
    "errorindispatch": "REJECTED", "erronodisparo": "REJECTED", "erronoenvio": "REJECTED", "erro": "REJECTED",
    "failed": "REJECTED", "falha": "REJECTED",
    "notreceived": "NOT_DELIVERED", "naorecebido": "NOT_DELIVERED", "naorecebida": "NOT_DELIVERED",
    "naoentregue": "NOT_DELIVERED",
    "unsubscribed": "UNSUBSCRIBED", "descadastrado": "UNSUBSCRIBED", "optout": "UNSUBSCRIBED",
}
# Status final implica os anteriores (lido também foi enviado e entregue)
ANTERIORES = {"READ": ["SENT", "DELIVERED"], "CLICKED": ["SENT", "DELIVERED", "READ"], "DELIVERED": ["SENT"],
              "NOT_DELIVERED": ["SENT"], "UNSUBSCRIBED": ["SENT", "DELIVERED"]}


class ArquivoInvalido(ValueError):
    pass


def _chave(texto: object) -> str:
    t = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().lower()
    return "".join(c for c in t if c.isalnum())


def _ler_texto(caminho: Path) -> str:
    dados = caminho.read_bytes()
    for codificacao in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return dados.decode(codificacao)
        except UnicodeDecodeError:
            continue
    raise ArquivoInvalido(f"{caminho.name}: codificação não reconhecida")


def ler(caminho: Path) -> pd.DataFrame:
    """Lê o CSV (separador , ; ou tab) e devolve as colunas padrão: date, recipient, channel, status, reason, answer."""
    texto = _ler_texto(caminho)
    try:
        separador = csv.Sniffer().sniff(texto[:5000], delimiters=",;\t").delimiter
    except csv.Error:
        separador = ";" if texto[:2000].count(";") > texto[:2000].count(",") else ","
    df = pd.read_csv(io.StringIO(texto), sep=separador, dtype=str, keep_default_na=False)
    df = df.rename(columns={c: SINONIMOS.get(_chave(c), c) for c in df.columns})
    faltando = [c for c in ("date", "recipient", "status") if c not in df.columns]
    if faltando:
        raise ArquivoInvalido(
            f"{caminho.name}: não parece o relatório de envio da Zenvia (faltam as colunas {', '.join(faltando)}). "
            "Exporte em Analytics > Disparo de mensagens > Desempenho dos disparos > Exportar.")
    for coluna in ("channel", "reason", "answer"):
        if coluna not in df.columns:
            df[coluna] = ""
    return df[["date", "recipient", "channel", "status", "reason", "answer"]]


def _datas(valores: pd.Series) -> tuple[pd.Series, pd.Series]:
    """(UTC, Brasília) sem fuso. Data sem fuso no arquivo é tratada como horário de Brasília (o da tela)."""
    utc, local = [], []
    for v in valores:
        texto = str(v).strip()
        dt = pd.to_datetime(texto, errors="coerce", dayfirst="/" in texto)
        if pd.isna(dt):
            utc.append(None)
            local.append(None)
            continue
        dt = dt.to_pydatetime()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BRASILIA)
        utc.append(dt.astimezone(timezone.utc).replace(tzinfo=None))
        local.append(dt.astimezone(BRASILIA).replace(tzinfo=None))
    return pd.Series(utc, index=valores.index), pd.Series(local, index=valores.index)


def eventos(df: pd.DataFrame, disparo: str) -> tuple[list[dict], list[str]]:
    """Converte as linhas em eventos de status. Devolve (eventos, status não reconhecidos)."""
    utc, local = _datas(df["date"])
    linhas: list[dict] = []
    desconhecidos: set[str] = set()
    for i, r in df.iterrows():
        final = STATUS.get(_chave(r["status"]))
        destinatario = "".join(c for c in str(r["recipient"]) if c.isdigit()) or str(r["recipient"]).strip()
        if not destinatario or local[i] is None:
            continue
        if final is None:
            desconhecidos.add(str(r["status"]))
            final = "SENT"
        message_id = "zcc:" + hashlib.sha1(f"{disparo}|{destinatario}|{r['date']}".encode()).hexdigest()[:20]
        canal = (str(r["channel"]).strip().lower() or "whatsapp")
        motivo = str(r["reason"]).strip() or None
        for codigo in [*ANTERIORES.get(final, []), final]:
            falha = codigo in ("REJECTED", "NOT_DELIVERED")
            linhas.append({
                "EventoId": f"{message_id}:{codigo}", "TipoEvento": "ZCC_EXPORTACAO", "MessageId": message_id,
                "ExternalId": disparo, "Canal": canal, "Remetente": None, "Destinatario": destinatario,
                "Direcao": "OUT", "StatusCodigo": codigo,
                "StatusDescricao": str(r["status"]).strip() if codigo == final else
                f"Implícito pelo status final ({str(r['status']).strip()})",
                "StatusUtc": utc[i], "StatusLocal": local[i],
                "ErroMotivo": motivo if falha else None, "ErroDetalhe": None,
                "BotaoTexto": (str(r["answer"]).strip() or None) if codigo == final else None,
                "JornadaNoTitulo": disparo,
            })
    return linhas, sorted(desconhecidos)


def importar_arquivo(banco: Banco, caminho: Path) -> int:
    """Grava os disparos do arquivo. Devolve quantos destinatários entraram."""
    df = ler(caminho)
    disparo = caminho.stem
    linhas, desconhecidos = eventos(df, disparo)
    if desconhecidos:
        log.warning("%s: status não reconhecidos, contados como enviados: %s", caminho.name, desconhecidos)
    banco.upsert("zv.MensagemStatus", ["EventoId"], linhas)
    return len({linha["MessageId"] for linha in linhas})


def pasta(banco_local: Path) -> Path:
    p = banco_local.parent / "disparos_zenvia"
    (p / "importados").mkdir(parents=True, exist_ok=True)
    return p


def importar_pasta(banco: Banco, banco_local: Path) -> tuple[int, list[str]]:
    """Importa todo CSV deixado em dados/disparos_zenvia e move para importados/. Devolve (destinatários, erros)."""
    origem = pasta(banco_local)
    total, erros = 0, []
    for compactado in sorted(origem.glob("*.zip")):      # a Zenvia pode entregar o CSV dentro de um .zip
        try:
            with zipfile.ZipFile(compactado) as z:
                for membro in z.namelist():
                    if membro.lower().endswith(".csv"):
                        (origem / f"{compactado.stem}_{Path(membro).name}").write_bytes(z.read(membro))
            shutil.move(str(compactado), origem / "importados" / compactado.name)
        except (zipfile.BadZipFile, OSError) as erro:
            erros.append(f"{compactado.name}: {erro}")
    for arquivo in sorted(origem.glob("*.csv")):
        try:
            total += importar_arquivo(banco, arquivo)
        except (ArquivoInvalido, OSError, pd.errors.ParserError) as erro:
            erros.append(str(erro))
            log.warning("não importado: %s", erro)
            continue
        destino = origem / "importados" / arquivo.name
        if destino.exists():
            destino = destino.with_name(f"{arquivo.stem}_{datetime.now():%Y%m%d%H%M%S}{arquivo.suffix}")
        try:
            shutil.move(str(arquivo), destino)
        except OSError:                                  # aberto no Excel: fica e reimporta sem duplicar
            log.warning("%s importado, mas não foi movido (arquivo aberto?)", arquivo.name)
    return total, erros
