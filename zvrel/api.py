"""Cliente da API Zenvia v2.

- Retentativa automática com backoff e respeito ao Retry-After (429/5xx), só em GET/DELETE:
  POST não é repetido para não criar recurso em dobro.
- Uma requests.Session por thread, para uso seguro com ThreadPoolExecutor.
- Paginação que para pela página vazia/incompleta ou pelo header x-total.
"""
from __future__ import annotations

import logging
import ssl
import threading
from collections.abc import Iterator
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import certificados

BASE_URL = "https://api.zenvia.com/v2"
log = logging.getLogger(__name__)


class AdaptadorTLS(HTTPAdapter):
    """HTTPAdapter que usa um SSLContext escolhido pelo programa (ver zvrel.certificados).

    O contexto vai direto para o pool de conexões, sem depender da ordem de importação do requests nem de
    variáveis do Windows como REQUESTS_CA_BUNDLE, que antes podiam trocar a lista de certificados sem aviso.
    """

    def __init__(self, contexto: ssl.SSLContext, **kwargs: Any):
        self.contexto = contexto
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        kwargs["ssl_context"] = self.contexto
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, proxy: str, **kwargs: Any) -> Any:
        kwargs["ssl_context"] = self.contexto
        return super().proxy_manager_for(proxy, **kwargs)

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        kwargs["verify"] = True          # sempre verifica; a lista de confiança é a do contexto acima
        return super().send(request, **kwargs)


class ErroCertificado(RuntimeError):
    """Nenhuma das formas de confiar no certificado da rede funcionou (mensagem amigável na tela)."""


def _retentativas(tentativas: int) -> Retry:
    return Retry(
        total=tentativas,
        connect=3,
        read=2,
        other=0,          # erro de certificado/SSL não se resolve tentando de novo: falha na hora
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "DELETE"}),
        respect_retry_after_header=True,
        raise_on_status=False,
    )


Json = dict[str, Any]


class ZenviaErro(RuntimeError):
    def __init__(self, status: int, corpo: str, url: str):
        super().__init__(f"HTTP {status} em {url}: {corpo[:300]}")
        self.status = status
        self.corpo = corpo


class ZenviaAPI:
    def __init__(self, token: str, *, timeout: float = 60, tentativas: int = 6,
                 base_url: str = BASE_URL, adapter: HTTPAdapter | None = None,
                 contextos: list[tuple[str, ssl.SSLContext]] | None = None):
        if not token:
            raise ValueError("token da Zenvia vazio")
        self._token = token
        self._timeout = timeout
        self._tentativas = tentativas
        self._base = base_url.rstrip("/")
        self._adapter_fixo = adapter                      # usado pelos testes
        self._contextos = contextos if contextos is not None else ([] if adapter else certificados.contextos())
        self._indice = 0
        self._adapter = adapter or self._novo_adapter()
        self._local = threading.local()
        self._sessoes: list[requests.Session] = []
        self._trava = threading.Lock()

    def _novo_adapter(self) -> HTTPAdapter:
        nome, ctx = self._contextos[self._indice]
        log.debug("conexão segura usando: %s", nome)
        return AdaptadorTLS(ctx, pool_maxsize=16, max_retries=_retentativas(self._tentativas))

    def _proxima_forma_de_confianca(self, adapter_que_falhou: HTTPAdapter) -> bool:
        """Depois de um certificado recusado, passa para a próxima forma (uma vez por cliente, entre threads)."""
        with self._trava:
            if self._adapter is not adapter_que_falhou:
                return True                               # outra thread já trocou
            if self._adapter_fixo or self._indice + 1 >= len(self._contextos):
                return False
            self._indice += 1
            log.warning("certificado recusado com '%s'; tentando com '%s'",
                        self._contextos[self._indice - 1][0], self._contextos[self._indice][0])
            self._adapter = self._novo_adapter()
            for sessao in self._sessoes:
                sessao.mount("https://", self._adapter)
                sessao.mount("http://", self._adapter)
            return True

    def __enter__(self) -> ZenviaAPI:
        return self

    def __exit__(self, *_: object) -> None:
        self.fechar()

    def fechar(self) -> None:
        with self._trava:
            for sessao in self._sessoes:
                sessao.close()
            self._sessoes.clear()
        self._local = threading.local()

    @property
    def _sessao(self) -> requests.Session:
        sessao = getattr(self._local, "sessao", None)
        if sessao is None:
            sessao = requests.Session()
            sessao.headers.update({"X-API-TOKEN": self._token, "Accept": "application/json"})
            sessao.mount("https://", self._adapter)
            sessao.mount("http://", self._adapter)
            self._local.sessao = sessao
            with self._trava:
                self._sessoes.append(sessao)
        return sessao

    def _requisitar(self, metodo: str, caminho: str, **kwargs: Any) -> requests.Response:
        url = f"{self._base}{caminho}"
        while True:
            sessao = self._sessao
            adapter = sessao.get_adapter(url)
            try:
                resp = sessao.request(metodo, url, timeout=self._timeout, **kwargs)
                break
            except requests.exceptions.SSLError as erro:
                if not certificados.eh_erro_de_certificado(erro):
                    raise
                if self._proxima_forma_de_confianca(adapter):
                    continue
                raise ErroCertificado(f"CERTIFICATE_VERIFY_FAILED em {url}: {erro}") from erro
        if resp.status_code >= 400:
            raise ZenviaErro(resp.status_code, resp.text, url)
        return resp

    def get(self, caminho: str, params: Json | None = None) -> Any:
        resp = self._requisitar("GET", caminho, params=params)
        return resp.json() if resp.content else None

    def paginar(self, caminho: str, params: Json | None = None, *, tamanho: int = 100,
                limite_paginas: int = 1000) -> Iterator[Json]:
        lidos = 0
        for pagina in range(1, limite_paginas + 1):
            resp = self._requisitar("GET", caminho, params={**(params or {}), "page": pagina, "size": tamanho})
            itens = resp.json() if resp.content else []
            if not itens:
                return
            yield from itens
            lidos += len(itens)
            total = resp.headers.get("x-total")
            if len(itens) < tamanho or (total and total.isdigit() and lidos >= int(total)):
                return
        log.warning("%s: limite de %d páginas atingido; refine o filtro", caminho, limite_paginas)

    # Relatórios
    def relatorio_mensagens(self, inicio: str, fim: str) -> list[Json]:
        return self.get("/reports/message/entries", {"startDate": inicio, "endDate": fim}) or []

    def relatorio_fluxos(self, inicio: str, fim: str, flow_id: str | None = None) -> list[Json]:
        params = {"startDate": inicio, "endDate": fim} | ({"flowId": flow_id} if flow_id else {})
        return self.get("/reports/flow/entries", params) or []

    # Atendimento
    def grupos(self) -> list[Json]:
        return self.get("/groups") or []

    def agentes_do_grupo(self, grupo_id: str) -> list[Json]:
        return self.get(f"/groups/{grupo_id}/agents") or []

    def motivos_encerramento(self, grupo_id: str) -> list[Json]:
        return self.get(f"/groups/{grupo_id}/closing-reasons") or []

    def conversas(self) -> Iterator[Json]:
        return self.paginar("/conversations", {"sort": "createdAt,desc"}, tamanho=100)

    def templates(self) -> Iterator[Json]:
        return self.paginar("/templates", tamanho=500)

    # Contatos
    def contato(self, contato_id: str) -> Json | None:
        """Contato pelo id (o mesmo que vem em ticket.clients). None se não existir."""
        try:
            return self.get(f"/contacts/{contato_id}")
        except ZenviaErro as erro:
            if erro.status == 404:
                return None
            raise

    # Tickets
    def tickets(self, *, criado_em: str | None = None, atualizado_em: str | None = None) -> Iterator[Json]:
        params = {k: v for k, v in (("createdAt", criado_em), ("updatedAt", atualizado_em)) if v}
        return self.paginar("/tickets", params, tamanho=100)

    def ticket_mudancas_status(self, ticket_id: str) -> list[Json]:
        return list(self.paginar(f"/tickets/{ticket_id}/status-changes", tamanho=100))

    def ticket_mudancas_dono(self, ticket_id: str) -> list[Json]:
        return list(self.paginar(f"/tickets/{ticket_id}/owner-changes", tamanho=100))

    # Webhooks
    def listar_webhooks(self) -> list[Json]:
        return self.get("/subscriptions") or []

    def criar_webhook(self, corpo: Json) -> Json:
        return self._requisitar("POST", "/subscriptions", json=corpo).json()

    def remover_webhook(self, subscription_id: str) -> None:
        self._requisitar("DELETE", f"/subscriptions/{subscription_id}")
