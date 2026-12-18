"""Interpreta os eventos brutos (zv.EventoBruto) e grava nas tabelas tipadas.

Substitui a antiga procedure zv.usp_ProcessarEventos. O JSON bruto continua guardado, então
uma mudança de regra se aplica ao histórico com `zvrel processar --reprocessar`.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from zvrel.db import Linha

log = logging.getLogger(__name__)
BRASILIA = timezone(timedelta(hours=-3))  # sem horário de verão desde 2019
Json = dict[str, Any]


def datas(iso: str | None) -> tuple[datetime | None, datetime | None]:
    """ISO 8601 da Zenvia -> (UTC, Brasília), ambos sem fuso para gravar em DATETIME2."""
    if not iso:
        return None, None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None, None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(tzinfo=None), dt.astimezone(BRASILIA).replace(tzinfo=None)


def _sub(obj: Any, *caminho: str) -> Any:
    for chave in caminho:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(chave)
    return obj


def _texto(valor: Any, limite: int) -> str | None:
    return None if valor is None else str(valor)[:limite]


def mensagem_status(evento_id: str, tipo: str, ev: Json) -> Linha:
    msg, st = ev.get("message") or {}, ev.get("messageStatus") or {}
    causa = (st.get("causes") or [{}])[0] or {}
    utc, local = datas(st.get("timestamp"))
    return {
        "EventoId": evento_id, "TipoEvento": tipo,
        "MessageId": msg.get("id") or ev.get("messageId"), "ExternalId": msg.get("externalId"),
        "Canal": ev.get("channel"), "Remetente": msg.get("from"), "Destinatario": msg.get("to"),
        "Direcao": msg.get("direction") or st.get("direction"),
        "ContentIndex": msg.get("contentIndex", ev.get("contentIndex")),
        "StatusCodigo": st.get("code"), "StatusDescricao": _texto(st.get("description"), 1000),
        "StatusUtc": utc, "StatusLocal": local,
        "ErroCodigo": _texto(causa.get("channelErrorCode"), 50), "ErroMotivo": _texto(causa.get("reason"), 1000),
        "ErroDetalhe": _texto(causa.get("details"), 2000),
        "BotaoTexto": _texto(_sub(st, "context", "button", "text"), 500),
        "BotaoPayload": _texto(_sub(st, "context", "button", "payload"), 500),
        "JornadaId": _sub(ev, "journey", "id"), "JornadaVersaoTag": _sub(ev, "journey", "versionTag"),
        "JornadaExecucaoId": _sub(ev, "journey", "executionId"),
        "JornadaExternalId": _sub(ev, "journey", "externalId"),
        "JornadaNoId": _sub(ev, "journey", "node", "id"),
        "JornadaNoTitulo": _texto(_sub(ev, "journey", "node", "title"), 300),
        "ContatoId": _sub(ev, "contact", "id"),
    }


def mensagem(evento_id: str, ev: Json, ts_evento: str | None) -> Linha:
    msg = ev.get("message") or {}
    conteudos = msg.get("contents") or []
    primeiro = conteudos[0] if conteudos and isinstance(conteudos[0], dict) else {}
    utc, local = datas(msg.get("timestamp") or ts_evento)
    return {
        "EventoId": evento_id, "MessageId": msg.get("id"), "ExternalId": msg.get("externalId"),
        "Canal": msg.get("channel") or ev.get("channel"), "Direcao": msg.get("direction") or ev.get("direction"),
        "Remetente": msg.get("from"), "Destinatario": msg.get("to"), "MensagemUtc": utc, "MensagemLocal": local,
        "TipoConteudo": primeiro.get("type"), "TemplateId": primeiro.get("templateId"), "Texto": primeiro.get("text"),
        "ConteudoJson": json.dumps(conteudos, ensure_ascii=False) if conteudos else None,
    }


def conversa_status(evento_id: str, ev: Json) -> Linha | None:
    c = ev.get("conversation") or {}
    if not c.get("id"):
        return None
    utc, local = datas(c.get("statusTimestamp"))
    criada_utc, criada_local = datas(c.get("createdAt"))
    return {
        "EventoId": evento_id, "ConversaId": c["id"], "Status": c.get("status"),
        "StatusUtc": utc, "StatusLocal": local, "Canal": c.get("channel"),
        "Remetente": c.get("from"), "Destinatario": c.get("to"), "ContatoId": c.get("contactId"),
        "GrupoId": c.get("groupId"), "UsuarioId": c.get("userId"),
        "CriadaUtc": criada_utc, "CriadaLocal": criada_local,
        "MotivoChave": _sub(c, "closeReason", "key"), "MotivoNome": _texto(_sub(c, "closeReason", "name"), 300),
        "EncerradoPorTipo": _sub(c, "closedBy", "type"), "EncerradoPorId": _sub(c, "closedBy", "id"),
        "TipoTransferencia": c.get("transferType"),
        "TransferidoPorTipo": _sub(c, "transferredBy", "type"), "TransferidoPorId": _sub(c, "transferredBy", "id"),
        "NovoUsuarioId": c.get("newUserId"), "NovoGrupoId": c.get("newGroupId"),
        "UsuarioAnteriorId": c.get("previousUserId"), "GrupoAnteriorId": c.get("previousGroupId"),
        "SnoozeAteUtc": datas(c.get("snoozedUntil"))[0],
    }


def conversa_mensagem(evento_id: str, ev: Json) -> Linha:
    c, msg = ev.get("conversation") or {}, ev.get("message") or {}
    utc, local = datas(msg.get("timestamp"))
    canal = msg.get("channel") if isinstance(msg.get("channel"), dict) else {}
    return {
        "EventoId": evento_id, "ConversaId": c.get("id"), "MessageId": msg.get("id"),
        "ContatoId": c.get("contactId"), "GrupoId": c.get("groupId"), "UsuarioId": c.get("userId"),
        "Direcao": msg.get("direction"), "CanalTipo": canal.get("type"), "Provedor": canal.get("provider"),
        "Remetente": msg.get("from"), "Destinatario": msg.get("to"), "MensagemUtc": utc, "MensagemLocal": local,
        "ConteudoJson": json.dumps(msg.get("contents") or [], ensure_ascii=False),
    }


Parser = Callable[[str, str, Json, str | None], Linha | None]
PARSERS: dict[str, tuple[str, Parser]] = {
    "MESSAGE_STATUS": ("zv.MensagemStatus", lambda i, t, ev, ts: mensagem_status(i, t, ev)),
    "JOURNEY_CHANNEL_MESSAGE_STATUS": ("zv.MensagemStatus", lambda i, t, ev, ts: mensagem_status(i, t, ev)),
    "MESSAGE": ("zv.Mensagem", lambda i, t, ev, ts: mensagem(i, ev, ts)),
    "CONVERSATION_STATUS": ("zv.ConversaStatus", lambda i, t, ev, ts: conversa_status(i, ev)),
    "CONVERSATION_MESSAGE": ("zv.ConversaMensagem", lambda i, t, ev, ts: conversa_mensagem(i, ev)),
}


def interpretar(lote: list[tuple[str, str, str | None, str]]) -> tuple[dict[str, list[Linha]], int]:
    """(EventoId, TipoEvento, EventoTimestamp, Payload) -> linhas por tabela, qtde de eventos com erro."""
    por_tabela: dict[str, list[Linha]] = defaultdict(list)
    erros = 0
    for evento_id, tipo, ts, payload in lote:
        destino = PARSERS.get(tipo)
        if destino is None:
            continue
        tabela, parser = destino
        try:
            linha = parser(evento_id, tipo, json.loads(payload), ts)
        except (ValueError, TypeError, AttributeError, IndexError):
            erros += 1
            log.exception("evento %s (%s) não interpretado; segue guardado em zv.EventoBruto", evento_id, tipo)
            continue
        if linha:
            por_tabela[tabela].append(linha)
    return por_tabela, erros


def processar_pendentes(repo: Any, tamanho_lote: int = 5000) -> int:
    """Lê eventos pendentes em lotes, grava nas tabelas tipadas e marca como processados."""
    total = 0
    while lote := repo.eventos_pendentes(tamanho_lote):
        por_tabela, erros = interpretar(lote)
        for tabela, linhas in por_tabela.items():
            repo.banco.upsert(tabela, ["EventoId"], linhas)
        repo.marcar_processados([e[0] for e in lote])
        total += len(lote)
        if erros:
            log.warning("%d eventos do lote não foram interpretados", erros)
        if len(lote) < tamanho_lote:
            break
    return total
