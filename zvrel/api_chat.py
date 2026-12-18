"""API de Dados do Zenvia Chat (https://zchat.zenvia.io/api/ms/external/).

Produto diferente da API v2: token próprio, gerado em zchat-admin.zenvia.com > Configurações > Integrações > API,
enviado como parâmetro ?token= (por isso a URL nunca vai para o log). Traz o histórico de atendimentos já com
nome do agente, departamento (fila), telefone do cliente, tempos e tags.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import requests

from . import certificados
from .api import AdaptadorTLS, ErroCertificado, _retentativas

log = logging.getLogger(__name__)
BASE_CHAT = "https://zchat.zenvia.io/api/ms/external"
FUSO = "-0300"
LIMITE = 1000                      # a API aceita até 10.000; 1.000 por página é mais leve e seguro
Json = dict[str, Any]


class ZenviaChatErro(RuntimeError):
    def __init__(self, status: int, mensagem: str, caminho: str):
        self.status = status
        super().__init__(f"Zenvia Chat {caminho}: HTTP {status}: {mensagem[:300]}")


class ZenviaChatAPI:
    def __init__(self, token: str, *, base_url: str = BASE_CHAT, timeout: float = 120,
                 contextos: list | None = None, sessao: requests.Session | None = None):
        if not token:
            raise ValueError("token do Zenvia Chat vazio")
        self._token = token
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._sessao = sessao or requests.Session()
        if sessao is None:
            contextos = contextos if contextos is not None else certificados.contextos()
            self._sessao.mount("https://", AdaptadorTLS(contextos[0][1], max_retries=_retentativas(4)))
            self._contextos = contextos
        else:
            self._contextos = []

    def __enter__(self) -> ZenviaChatAPI:
        return self

    def __exit__(self, *_: object) -> None:
        self._sessao.close()

    def get(self, caminho: str, **params: Any) -> Any:
        params = {k: v for k, v in params.items() if v is not None}
        params["token"] = self._token
        url = f"{self._base}{caminho}"
        for indice in range(max(len(self._contextos), 1)):
            try:
                resp = self._sessao.get(url, params=params, timeout=self._timeout)
                break
            except requests.exceptions.SSLError as erro:
                if certificados.eh_erro_de_certificado(erro) and indice + 1 < len(self._contextos):
                    self._sessao.mount("https://", AdaptadorTLS(self._contextos[indice + 1][1],
                                                                max_retries=_retentativas(4)))
                    continue
                raise ErroCertificado(f"CERTIFICATE_VERIFY_FAILED em {self._base}{caminho}") from None
            except requests.RequestException as erro:
                # A mensagem do requests traz a URL completa, com ?token=: nunca deixar chegar ao log ou à tela
                raise type(erro)(str(erro).replace(self._token, "***")) from None
        if resp.status_code >= 400:
            raise ZenviaChatErro(resp.status_code, resp.text.replace(self._token, "***"), caminho)
        corpo = resp.json()
        if isinstance(corpo, dict) and corpo.get("success") is False:
            raise ZenviaChatErro(int(corpo.get("status") or 400), str(corpo.get("error")), caminho)
        return corpo.get("data", corpo) if isinstance(corpo, dict) else corpo

    # ------------------------------------------------------------------ consultas
    def historico(self, inicio: date, fim: date, *, expandido: bool = True) -> Iterator[Json]:
        """Atendimentos criados entre inicio e fim (inclusive), em horário de Brasília, página a página."""
        caminho = "/history/expanded" if expandido else "/history"
        pagina = 1
        while True:
            dados = self.get(caminho, **{"from": f"{inicio:%Y-%m-%d} 00:00:00", "to": f"{fim:%Y-%m-%d} 23:59:59",
                                         "timezone": FUSO, "limit": LIMITE, "page": pagina})
            itens = dados if isinstance(dados, list) else []
            yield from itens
            if len(itens) < LIMITE:
                return
            pagina += 1

    def em_andamento(self) -> list[Json]:
        dados = self.get("/ongoing", limit=LIMITE)
        return dados if isinstance(dados, list) else []

    def relatorio(self, inicio: date, fim: date, agrupar_por: str = "period") -> list[Json]:
        dados = self.get("/reports", data_type=agrupar_por, timezone=FUSO,
                         **{"from": f"{inicio:%Y-%m-%d} 00:00:00", "to": f"{fim:%Y-%m-%d} 23:59:59"})
        return dados if isinstance(dados, list) else []


def dias(inicio: date, fim: date, passo: int = 7) -> Iterator[tuple[date, date]]:
    """Fatias de até 'passo' dias, para cada consulta não ficar pesada."""
    atual = inicio
    while atual <= fim:
        ate = min(atual + timedelta(days=passo - 1), fim)
        yield atual, ate
        atual = ate + timedelta(days=1)
