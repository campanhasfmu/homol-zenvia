"""Atendimentos do Zenvia Chat: conversão da API de Dados para a tabela zv.ChatAtendimento e coleta do período.

A documentação da Zenvia não traz exemplo do histórico expandido nem a unidade dos tempos. Por isso a leitura é
tolerante: tempos podem vir em segundos, milissegundos ou como data/hora; datas com ou sem fuso. O JSON original
de cada atendimento fica guardado (coluna Bruto) para reprocessar se a Zenvia mudar o formato.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from typing import Any

import pandas as pd

from .api_chat import ZenviaChatAPI, ZenviaChatErro, dias
from .db import Banco
from .processamento import BRASILIA

log = logging.getLogger(__name__)
SETE_DIAS = 7 * 24 * 3600


def _sub(d: Any, *chaves: str) -> Any:
    for chave in chaves:
        if not isinstance(d, dict):
            return None
        d = d.get(chave)
    return d


def quando(valor: Any) -> datetime | None:
    """Data/hora em horário de Brasília, sem fuso.

    Conferido com a conta da FMU (09/12/2026): o Zenvia Chat devolve as datas em UTC sem indicar o fuso, mesmo
    com timezone=-0300 (esse parâmetro só vale para o filtro from/to). Texto sem fuso é tratado como UTC.
    """
    if valor in (None, "") or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)) or (isinstance(valor, str) and valor.strip().isdigit()):
        n = float(valor)
        if n >= 1e12:
            n /= 1000                                   # época em milissegundos
        if n < 1e9:
            return None                                 # número pequeno é duração, não data
        return datetime.fromtimestamp(n, tz=timezone.utc).astimezone(BRASILIA).replace(tzinfo=None)
    dt = pd.to_datetime(str(valor), errors="coerce")
    if pd.isna(dt):
        return None
    dt = dt.to_pydatetime()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BRASILIA).replace(tzinfo=None)


def segundos(valor: Any, base: datetime | None = None) -> int | None:
    """Duração em segundos. Aceita segundos, milissegundos (valores acima de 7 dias) ou data/hora (- base)."""
    if valor in (None, "") or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)) or (isinstance(valor, str) and valor.strip().replace(".", "", 1).isdigit()):
        n = float(valor)
        if n >= 1e9:                                    # é uma data em número
            momento = quando(valor)
            return None if momento is None or base is None else max(int((momento - base).total_seconds()), 0)
        if n > SETE_DIAS:
            n /= 1000
        return int(round(n))
    if isinstance(valor, str) and ":" in valor and len(valor) <= 8 and "-" not in valor:   # "00:05:30"
        partes = [int(p) for p in valor.split(":") if p.isdigit()]
        total = 0
        for p in partes:
            total = total * 60 + p
        return total
    momento = quando(valor)
    if momento is None or base is None:
        return None
    return max(int((momento - base).total_seconds()), 0)


def _nomes(lista: Any) -> list[str]:
    if isinstance(lista, str):
        return [lista] if lista.strip() else []
    saida = []
    for item in lista or []:
        if isinstance(item, dict):
            item = item.get("name") or item.get("title") or item.get("description") or item.get("text")
        if item not in (None, ""):
            saida.append(str(item).strip())
    return saida


def linha(item: dict) -> dict:
    criado = quando(item.get("created_at") or item.get("startTime"))
    campos = _sub(item, "customer", "fields") or {}
    inicio = quando(item.get("startTime")) or criado
    estado = str(item.get("current_state") or item.get("state") or "").upper()
    # Sem endTime, a hora em que entrou no estado ENDED é a hora do encerramento
    fim = quando(item.get("endTime")) or (quando(item.get("current_state_time")) if estado == "ENDED" else None)
    for flag, nome in (("missed", "MISSED"), ("expired", "EXPIRED"), ("discarded", "DISCARDED"),
                       ("canceled", "CANCELED")):
        if item.get(flag) is True and estado in ("", "ENDED"):
            estado = nome
    primeira = segundos(item.get("first_answer_time") or item.get("response_time"), criado)
    conversa = segundos(item.get("talking_time"))
    if conversa is None and fim and inicio:
        conversa = max(int((fim - inicio).total_seconds()) - (primeira or 0), 0)
    tags = _nomes(item.get("tags"))
    notas = _nomes(item.get("notes"))
    return {
        "Protocolo": str(item.get("id")),
        "CriadoEm": criado,
        "Estado": estado or None,
        "TicketId": None if item.get("ticket_id") in (None, "") else str(item.get("ticket_id")),
        "Ativo": None if item.get("active") is None else int(bool(item.get("active"))),
        "Canal": item.get("media") or item.get("source"),
        "AgenteId": None if _sub(item, "agent", "id") is None else str(_sub(item, "agent", "id")),
        "AgenteNome": _sub(item, "agent", "name"),
        "AgenteEmail": _sub(item, "agent", "email"),
        "DepartamentoId": None if _sub(item, "department", "id") is None else str(_sub(item, "department", "id")),
        "DepartamentoNome": _sub(item, "department", "name") or item.get("group_name"),
        "ClienteId": None if _sub(item, "customer", "id") is None else str(_sub(item, "customer", "id")),
        "ClienteNome": campos.get("main_identifier") if not str(campos.get("main_identifier") or "").replace(
            "+", "").isdigit() else None,
        "Telefone": campos.get("channel_phone") or (campos.get("main_identifier") if str(
            campos.get("main_identifier") or "").replace("+", "").isdigit() else None),
        "Email": campos.get("channel_email"),
        "PrimeiraRespostaSeg": primeira,
        "TempoFilaSeg": segundos(item.get("queued_time")),
        "TempoConversaSeg": conversa,
        "InicioLocal": inicio,
        "FimLocal": fim,
        "Transferencias": None if item.get("transferring") is None else int(bool(item.get("transferring"))),
        "Tags": " | ".join(tags) or None,
        "Notas": " | ".join(notas)[:2000] or None,
        "Bruto": json.dumps(item, ensure_ascii=False, default=str),
    }


def coletar(api: ZenviaChatAPI, banco: Banco, inicio: date, fim: date) -> int:
    """Histórico do período em fatias de 7 dias. Usa o histórico expandido; se não existir, o padrão."""
    expandido = True
    total = 0
    for de, ate in dias(inicio, fim):
        try:
            itens = list(api.historico(de, ate, expandido=expandido))
        except ZenviaChatErro as erro:
            if not expandido or erro.status not in (404, 405):
                raise
            log.warning("histórico expandido indisponível; usando o padrão")
            expandido = False
            itens = list(api.historico(de, ate, expandido=False))
        linhas = [linha(i) for i in itens if isinstance(i, dict) and i.get("id") is not None]
        banco.upsert("zv.ChatAtendimento", ["Protocolo"], linhas, carimbo="AtualizadoUtc")
        total += len(linhas)
    return total


def campos_encontrados(api: ZenviaChatAPI, inicio: date, fim: date) -> dict[str, int]:
    """Para conferir o formato: quais campos vieram e em quantos atendimentos (sem mostrar valores)."""
    contagem: dict[str, int] = {}
    for item in api.historico(inicio, fim):
        pilha = [("", item)]
        while pilha:
            prefixo, d = pilha.pop()
            for k, v in d.items():
                nome = f"{prefixo}{k}"
                contagem[nome] = contagem.get(nome, 0) + 1
                if isinstance(v, dict):
                    pilha.append((nome + ".", v))
    return dict(sorted(contagem.items()))
