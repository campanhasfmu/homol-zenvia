"""Assinaturas de webhook (subscriptions) que alimentam os relatórios."""
from __future__ import annotations

import json
import logging

from zvrel.api import Json, ZenviaAPI

log = logging.getLogger(__name__)

ASSINATURAS_PADRAO: tuple[Json, ...] = (
    # Status de disparos via API/Flow (SENT, DELIVERED, READ, REJECTED, NOT_DELIVERED...)
    {"eventType": "MESSAGE_STATUS", "criteria": {"channel": "whatsapp"}},
    # Status de disparos de jornadas (réguas), com jornada, nó e execução
    {"eventType": "JOURNEY_CHANNEL_MESSAGE_STATUS", "criteria": {"channel": "whatsapp"}},
    # Conteúdo: templateId do HSM na saída, respostas do candidato na entrada
    {"eventType": "MESSAGE", "criteria": {"channel": "whatsapp", "direction": "ALL"}},
    # Ciclo do atendimento: criada, fila, distribuída, transferida, encerrada com tabulação
    {"eventType": "CONVERSATION_STATUS"},
    # Mensagens dentro do atendimento, com fila e agente
    {"eventType": "CONVERSATION_MESSAGE", "criteria": {"channel": "whatsapp", "direction": "IN"}},
    {"eventType": "CONVERSATION_MESSAGE", "criteria": {"channel": "whatsapp", "direction": "OUT"}},
)


def _chave(item: Json) -> tuple[str, str, str]:
    return (item.get("eventType", ""), json.dumps(item.get("criteria") or {}, sort_keys=True),
            (item.get("webhook") or {}).get("url", ""))


def listar(api: ZenviaAPI) -> list[Json]:
    return api.listar_webhooks()


def criar_padrao(api: ZenviaAPI, url: str, segredo: str) -> list[str]:
    if not url.lower().startswith("https://"):
        raise ValueError("a URL do webhook precisa ser HTTPS")
    existentes = {_chave(i) for i in api.listar_webhooks()}
    headers = {"X-Webhook-Segredo": segredo} if segredo else {}
    criadas = []
    for modelo in ASSINATURAS_PADRAO:
        corpo = {**modelo, "webhook": {"url": url, "headers": headers}, "version": "v2"}
        if _chave(corpo) in existentes:
            log.info("já existe: %s %s", modelo["eventType"], modelo.get("criteria", ""))
            continue
        criada = api.criar_webhook(corpo)
        criadas.append(criada.get("id", ""))
        log.info("criada: %s %s %s", criada.get("id"), modelo["eventType"], modelo.get("criteria", ""))
    return criadas


def alertas(api: ZenviaAPI) -> list[Json]:
    """Assinaturas fora de ACTIVE: DEGRADED/INACTIVE significam eventos atrasados ou perdidos."""
    return [w for w in api.listar_webhooks() if w.get("status") not in (None, "ACTIVE")]
