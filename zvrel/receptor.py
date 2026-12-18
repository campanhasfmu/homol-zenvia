"""Receptor dos webhooks Zenvia.

Fluxo: valida IP de origem e segredo -> grava no spool em disco -> responde 200.
O Descarregador leva os eventos ao SQL Server em segundo plano. Isso atende às regras
da Zenvia (resposta em até 1 s; reenvio por só ~15 min) sem depender do banco estar no ar.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
from typing import Any

from flask import Flask, request

from zvrel.config import Config
from zvrel.db import Banco
from zvrel.spool import Descarregador, Registro, Spool

log = logging.getLogger(__name__)


def tipo_do_evento(evento: dict[str, Any]) -> str:
    if evento.get("type"):
        return str(evento["type"])
    if "conversation" in evento:
        return "CONVERSATION_MESSAGE" if "message" in evento else "CONVERSATION_STATUS"
    if "messageStatus" in evento:
        return "MESSAGE_STATUS"
    return "DESCONHECIDO"


def para_registro(evento: dict[str, Any]) -> Registro:
    payload = json.dumps(evento, ensure_ascii=False, separators=(",", ":"))
    return {
        "EventoId": str(evento.get("id") or hashlib.sha256(payload.encode()).hexdigest()),
        "TipoEvento": tipo_do_evento(evento),
        "SubscriptionId": evento.get("subscriptionId"),
        "EventoTimestamp": evento.get("timestamp"),
        "Payload": payload,
    }


def criar_app(cfg: Config, spool: Spool) -> Flask:
    app = Flask(__name__)
    redes = [ipaddress.ip_network(r) for r in cfg.ips_permitidos]
    segredo = cfg.webhook_segredo.encode()

    def ip_permitido(ip: str) -> bool:
        if not redes:
            return True
        try:
            endereco = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(endereco in rede for rede in redes)

    @app.post(cfg.webhook_caminho)
    def receber():
        # Atrás de IIS/Nginx, o waitress já troca REMOTE_ADDR pelo IP do X-Forwarded-For
        # (só quando a chamada vem do PROXY_CONFIAVEL); ver executar().
        ip = request.remote_addr or ""
        if not ip_permitido(ip):
            log.warning("IP recusado: %s", ip)
            return "", 403
        if segredo and not hmac.compare_digest(request.headers.get("X-Webhook-Segredo", "").encode(), segredo):
            log.warning("segredo inválido vindo de %s", ip)
            return "", 401
        try:
            dados = json.loads(request.get_data())
        except ValueError:
            return "", 400
        for evento in dados if isinstance(dados, list) else [dados]:
            if isinstance(evento, dict):
                spool.gravar(para_registro(evento))
        return "", 200

    @app.get("/saude")
    def saude():
        return {"status": "ok", "lotes_em_disco": spool.pendentes()}

    return app


def executar(cfg: Config) -> None:
    from waitress import serve

    if not cfg.webhook_segredo:
        log.warning("WEBHOOK_SEGREDO vazio: qualquer chamada das faixas permitidas será aceita")
    spool = Spool(cfg.pasta_spool)
    banco = Banco(cfg.banco_local)
    descarregador = Descarregador(spool, banco.inserir_eventos)
    descarregador.start()
    log.info("receptor em 0.0.0.0:%s%s | IPs: %s", cfg.webhook_porta, cfg.webhook_caminho,
             ", ".join(cfg.ips_permitidos) or "todos")
    opcoes_proxy = ({"trusted_proxy": cfg.proxy_confiavel, "trusted_proxy_count": 1,
                     "trusted_proxy_headers": {"x-forwarded-for"}} if cfg.proxy_confiavel else {})
    try:
        serve(criar_app(cfg, spool), host="0.0.0.0", port=cfg.webhook_porta, threads=16, **opcoes_proxy)
    finally:
        descarregador.parar()
