"""Coleta contínua do Zenvia Chat para o painel em tempo real.

A cada ciclo (padrão: 60 s):
  1. histórico de hoje (/history/expanded) -> zv.ChatAtendimento + zv.ChatPainel (métricas derivadas);
  2. chats em andamento (/ongoing) -> fotografia em memória (fila agora, em atendimento agora) e upsert no banco;
  3. chats que saíram do /ongoing desde o ciclo anterior -> recoleta do dia em que foram criados (pega o
     encerramento de quem abriu ontem e fechou hoje);
  4. a cada 15 min, recoleta de ontem (encerramentos tardios).
Na primeira execução, preenche os últimos PAINEL_DIAS_HISTORICO dias que ainda não estão no banco.

Os tempos e campos seguem a leitura tolerante de chat.py. As mensagens do histórico expandido (quantidade,
quem falou, tempo médio de resposta) e o motivo do encerramento são lidos de forma tolerante: a documentação da
Zenvia não traz exemplo. Se um campo não vier, a métrica aparece como "–" no painel, sem quebrar nada.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from . import chat
from .api_chat import ZenviaChatAPI, ZenviaChatErro, dias
from .db import Banco
from .processamento import BRASILIA

log = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS zv.ChatPainel (
    Protocolo TEXT PRIMARY KEY, QtdMsgs INTEGER, QtdMsgsCliente INTEGER, QtdMsgsAgente INTEGER, TmrSeg INTEGER,
    Inatividade INTEGER, MotivoFim TEXT,
    AtualizadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')));
CREATE INDEX IF NOT EXISTS zv.IX_ChatAtendimento_Fim ON ChatAtendimento (FimLocal);
"""

CHAVES_MSGS = ("messages", "history", "interactions", "conversation", "mensagens")
CHAVES_AUTOR = ("from", "sender", "author", "origin", "direction", "type", "sender_type", "author_type", "source",
                "owner", "who")
CHAVES_HORA = ("created_at", "date", "timestamp", "time", "sent_at", "datetime", "createdAt")
CHAVES_MOTIVO = ("end_reason", "closing_reason", "close_reason", "finish_reason", "ended_by", "closed_by",
                 "finished_by", "end_type", "close_type", "reason", "motivo", "finalization_type")
PALAVRAS_INATIVIDADE = ("inativ", "inactiv", "idle", "timeout", "time_out", "expir", "abandon", "no_response",
                        "sem resposta")


# ------------------------------------------------------------------ métricas derivadas de um item
def _texto(valor: Any) -> str:
    if isinstance(valor, dict):
        return " ".join(_texto(v) for k, v in valor.items() if k in ("type", "name", "role", "kind", "id_type"))
    return str(valor or "")


def autor(msg: dict) -> str | None:
    """'A' agente, 'C' cliente, 'S' bot/sistema, None se não der para saber."""
    t = " ".join(_texto(msg.get(k)) for k in CHAVES_AUTOR).lower()
    if not t.strip():
        return None
    if any(p in t for p in ("bot", "system", "sistema", "automatic", "automat")):
        return "S"
    if any(p in t for p in ("agent", "agente", "operator", "operador", "attendant", "atendente", "outbound",
                            "sent", "enviad")):
        return "A"
    if any(p in t for p in ("customer", "client", "cliente", "contact", "contato", "inbound", "received",
                            "recebid", "visitor")):
        return "C"
    return None


def mensagens(item: dict) -> list[dict] | None:
    for chave in CHAVES_MSGS:
        valor = item.get(chave)
        if isinstance(valor, dict):
            valor = valor.get("messages") or valor.get("items")
        if isinstance(valor, list) and (not valor or isinstance(valor[0], dict)):
            return valor
    return None


def motivo_fim(item: dict) -> str | None:
    for chave in CHAVES_MOTIVO:
        valor = item.get(chave)
        if valor not in (None, "", [], {}):
            return _texto(valor) if isinstance(valor, dict) else str(valor)
    return None


def _quando(valor: Any) -> datetime | None:
    """Atalho rápido para o formato ISO (o mais comum); o resto passa pela leitura tolerante de chat.py."""
    if isinstance(valor, str):
        try:
            dt = datetime.fromisoformat(valor.replace("Z", "+00:00"))
            return dt.replace(tzinfo=None) if dt.tzinfo is None else dt.astimezone(BRASILIA).replace(tzinfo=None)
        except ValueError:
            pass
    return chat.quando(valor)


def derivado(item: dict) -> dict:
    """Linha de zv.ChatPainel para um item da API."""
    msgs = mensagens(item)
    qtd = cli = ag = tmr = None
    if msgs is not None:
        qtd = len(msgs)
        autores = [autor(m) for m in msgs]
        cli = sum(a == "C" for a in autores)
        ag = sum(a == "A" for a in autores)
        if cli == 0 and ag == 0:                 # não deu para saber quem falou
            cli = ag = None
        respostas, pendente = [], None
        for m, a in zip(msgs, autores, strict=True):
            momento = next((_quando(m.get(k)) for k in CHAVES_HORA if m.get(k)), None)
            if momento is None:
                continue
            if a == "C" and pendente is None:
                pendente = momento
            elif a == "A" and pendente is not None:
                respostas.append((momento - pendente).total_seconds())
                pendente = None
        respostas = [r for r in respostas if r >= 0]
        tmr = int(round(sum(respostas) / len(respostas))) if respostas else None
    motivo = motivo_fim(item)
    estado = str(item.get("current_state") or item.get("state") or "").upper()
    inativo = estado == "EXPIRED" or item.get("expired") is True or (
        motivo is not None and any(p in motivo.lower() for p in PALAVRAS_INATIVIDADE))
    return {"Protocolo": str(item.get("id")), "QtdMsgs": qtd, "QtdMsgsCliente": cli, "QtdMsgsAgente": ag,
            "TmrSeg": tmr, "Inatividade": int(bool(inativo)), "MotivoFim": (motivo or None) and motivo[:200]}


def preparar_banco(banco: Banco) -> None:
    with banco.conexao() as cn:
        cn.executescript(DDL)


def gravar(banco: Banco, itens: list[dict], *, ativo: bool | None = None) -> int:
    itens = [i for i in itens if isinstance(i, dict) and i.get("id") is not None]
    if not itens:
        return 0
    linhas = []
    for i in itens:
        linha = chat.linha(i)
        if ativo is not None:
            linha["Ativo"] = int(ativo)
        linhas.append(linha)
    banco.upsert("zv.ChatAtendimento", ["Protocolo"], linhas, carimbo="AtualizadoUtc")
    banco.upsert("zv.ChatPainel", ["Protocolo"], [derivado(i) for i in itens], carimbo="AtualizadoUtc")
    return len(itens)


def derivar_existentes(banco: Banco) -> int:
    """Protocolos que já estavam no banco (gravados pelo Gerar Excel) ganham as métricas do painel."""
    import json

    _, linhas = banco.consultar(
        "SELECT c.Bruto FROM zv.ChatAtendimento c LEFT JOIN zv.ChatPainel p ON p.Protocolo = c.Protocolo "
        "WHERE p.Protocolo IS NULL AND c.Bruto IS NOT NULL")
    itens = []
    for (bruto,) in linhas:
        try:
            itens.append(json.loads(bruto))
        except (TypeError, ValueError):
            continue
    if itens:
        banco.upsert("zv.ChatPainel", ["Protocolo"], [derivado(i) for i in itens if i.get("id") is not None],
                     carimbo="AtualizadoUtc")
    return len(itens)


# ------------------------------------------------------------------ coletor contínuo
class Coletor(threading.Thread):
    def __init__(self, token: str, banco: Banco, *, intervalo: int = 60, dias_historico: int = 35,
                 api_fabrica=None):
        super().__init__(daemon=True, name="coletor-zenvia-chat")
        self.token, self.banco, self.intervalo, self.dias_historico = token, banco, intervalo, dias_historico
        self._fabrica = api_fabrica or (lambda: ZenviaChatAPI(token))
        self._parar = threading.Event()
        self._trava = threading.Lock()
        self._expandido = True
        self._ids_andamento: set[str] = set()
        self._ultima_ontem = 0.0
        # estado lido pelo servidor
        self.andamento: list[dict] = []
        self.ultima_coleta: datetime | None = None
        self.ultimo_erro: str | None = None
        self.carga_inicial = "pendente"
        self.versao = 0                         # muda a cada ciclo: invalida o cache do painel

    # ---------------------------------------------------------------- API
    def _historico(self, api: ZenviaChatAPI, de: date, ate: date) -> list[dict]:
        try:
            return list(api.historico(de, ate, expandido=self._expandido))
        except ZenviaChatErro as erro:
            if not self._expandido or erro.status not in (404, 405):
                raise
            log.warning("histórico expandido indisponível; usando o padrão (sem contagem de mensagens)")
            self._expandido = False
            return list(api.historico(de, ate, expandido=False))

    def coletar_periodo(self, api: ZenviaChatAPI, inicio: date, fim: date) -> int:
        total = 0
        for de, ate in dias(inicio, fim, passo=3):
            total += gravar(self.banco, self._historico(api, de, ate))
        return total

    def _carga_inicial(self, api: ZenviaChatAPI) -> None:
        hoje = date.today()
        _, linhas = self.banco.consultar(
            "SELECT DISTINCT substr(CriadoEm, 1, 10) FROM zv.ChatAtendimento WHERE CriadoEm >= ?",
            (hoje - timedelta(days=self.dias_historico)).isoformat())
        tem = {r[0] for r in linhas}
        faltam = [hoje - timedelta(days=n) for n in range(self.dias_historico, 0, -1)
                  if (hoje - timedelta(days=n)).isoformat() not in tem]
        if faltam:
            self.carga_inicial = f"carregando {len(faltam)} dia(s) de histórico"
            log.info("carga inicial: %d dia(s) sem dados, de %s a %s", len(faltam), faltam[0], faltam[-1])
            n = self.coletar_periodo(api, faltam[0], faltam[-1])
            log.info("carga inicial: %d atendimento(s)", n)
        self.carga_inicial = "ok"

    def ciclo(self) -> None:
        with self._trava, self._fabrica() as api:
            if self.carga_inicial != "ok":
                derivar_existentes(self.banco)
                self._carga_inicial(api)
            hoje = date.today()
            n = gravar(self.banco, self._historico(api, hoje, hoje))
            if time.monotonic() - self._ultima_ontem > 900:
                n += gravar(self.banco, self._historico(api, hoje - timedelta(days=1), hoje - timedelta(days=1)))
                self._ultima_ontem = time.monotonic()
            andamento = [i for i in api.em_andamento() if isinstance(i, dict) and i.get("id") is not None]
            gravar(self.banco, andamento, ativo=True)
            ids = {str(i["id"]) for i in andamento}
            sairam = self._ids_andamento - ids
            if sairam:
                self._recoletar(api, sairam, hoje)
            self._ids_andamento = ids
            self.andamento = [chat.linha(i) for i in andamento]
            self.ultima_coleta = datetime.now()
            self.ultimo_erro = None
            self.versao += 1
            log.info("ciclo ok: %d do histórico de hoje, %d em andamento, %d encerrado(s) desde o ciclo anterior",
                     n, len(ids), len(sairam))

    def _recoletar(self, api: ZenviaChatAPI, protocolos: set[str], hoje: date) -> None:
        marcas = ",".join("?" for _ in protocolos)
        _, linhas = self.banco.consultar(
            f"SELECT DISTINCT substr(CriadoEm, 1, 10) FROM zv.ChatAtendimento WHERE Protocolo IN ({marcas})",
            *protocolos)
        datas = sorted({date.fromisoformat(r[0]) for r in linhas if r[0]} - {hoje, hoje - timedelta(days=1)})
        for d in datas[-10:]:
            gravar(self.banco, self._historico(api, d, d))
        # quem saiu do /ongoing e não voltou no histórico: deixa de contar como aberto
        self.banco.executar(
            f"UPDATE zv.ChatAtendimento SET Ativo = 0 WHERE Ativo = 1 AND FimLocal IS NULL AND Protocolo IN ({marcas})",
            *protocolos)

    def run(self) -> None:
        while not self._parar.is_set():
            try:
                self.ciclo()
            except Exception as erro:            # o painel segue com o que já está no banco
                self.ultimo_erro = str(erro).replace(self.token, "***")[:300]
                log.exception("falha na coleta do Zenvia Chat")
            self._parar.wait(self.intervalo)

    def parar(self) -> None:
        self._parar.set()


def andamento_df(coletor: Coletor | None) -> pd.DataFrame:
    return pd.DataFrame(coletor.andamento if coletor else [])
