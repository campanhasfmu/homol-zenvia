"""Configuração lida do .env (ou de variáveis de ambiente), validada uma única vez."""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv


def _pasta_do_projeto() -> Path:
    """Onde ficam .env, logs/, spool/ e o script do DBA: a pasta do projeto, não a do Python."""
    if os.environ.get("ZVREL_PASTA"):
        return Path(os.environ["ZVREL_PASTA"])
    projeto = Path(__file__).resolve().parent.parent
    return projeto if (projeto / "pyproject.toml").exists() else Path.cwd()


RAIZ = _pasta_do_projeto()

# Faixas de saída dos webhooks Zenvia (documentação: "Zenvia outbound IP addresses")
IPS_ZENVIA = ("45.233.20.0/24", "45.233.22.0/24", "45.233.23.0/24", "3.233.231.228/32")


class ConfigErro(RuntimeError):
    pass


VARIAVEIS = {"token": "ZENVIA_API_TOKEN", "webhook_segredo": "WEBHOOK_SEGREDO", "chat_token": "ZENVIA_CHAT_TOKEN"}


@dataclass(frozen=True)
class Config:
    token: str
    banco_local: Path
    webhook_segredo: str
    webhook_porta: int
    webhook_caminho: str
    ips_permitidos: tuple[str, ...]
    proxy_confiavel: str
    pasta_spool: Path
    pasta_logs: Path
    chat_token: str = ""

    def exigir(self, *campos: str) -> Config:
        faltando = [c for c in campos if not getattr(self, c)]
        if faltando:
            raise ConfigErro(f"Configure no .env: {', '.join(VARIAVEIS.get(n, n.upper()) for n in faltando)}")
        return self


def _lista(valor: str | None, padrao: tuple[str, ...]) -> tuple[str, ...]:
    if valor is None:
        return padrao
    return tuple(p.strip() for p in valor.split(",") if p.strip())


@lru_cache(maxsize=1)
def carregar(arquivo_env: str | None = None) -> Config:
    load_dotenv(arquivo_env or RAIZ / ".env")
    ambiente = os.environ
    return Config(
        token=ambiente.get("ZENVIA_API_TOKEN", ""),
        banco_local=Path(ambiente.get("BANCO_LOCAL", RAIZ / "dados" / "zenvia.db")),
        webhook_segredo=ambiente.get("WEBHOOK_SEGREDO", ""),
        webhook_porta=int(ambiente.get("WEBHOOK_PORTA", "8080")),
        webhook_caminho=ambiente.get("WEBHOOK_CAMINHO", "/zenvia/webhook"),
        ips_permitidos=_lista(ambiente.get("WEBHOOK_IPS_PERMITIDOS"), IPS_ZENVIA),
        proxy_confiavel=ambiente.get("PROXY_CONFIAVEL", ""),
        pasta_spool=Path(ambiente.get("PASTA_SPOOL", RAIZ / "spool")),
        pasta_logs=Path(ambiente.get("PASTA_LOGS", RAIZ / "logs")),
        chat_token=ambiente.get("ZENVIA_CHAT_TOKEN", "").strip(),
    )


# ---------------------------------------------------------------- edição do .env pela tela de Configurações
ARQUIVO_ENV = RAIZ / ".env"
def ler_env(arquivo: Path = ARQUIVO_ENV) -> dict[str, str]:
    if not arquivo.exists():
        return {}
    valores = {}
    for linha in arquivo.read_text(encoding="utf-8").splitlines():
        if "=" in linha and not linha.lstrip().startswith("#"):
            chave, valor = linha.split("=", 1)
            valores[chave.strip()] = valor.strip()
    return valores


def salvar_env(novos: dict[str, str], arquivo: Path = ARQUIVO_ENV) -> None:
    """Atualiza só as chaves informadas; mantém comentários e demais linhas do .env."""
    linhas = arquivo.read_text(encoding="utf-8").splitlines() if arquivo.exists() else []
    pendentes = dict(novos)
    for i, linha in enumerate(linhas):
        chave = linha.split("=", 1)[0].strip()
        if "=" in linha and not linha.lstrip().startswith("#") and chave in pendentes:
            linhas[i] = f"{chave}={pendentes.pop(chave)}"
    linhas += [f"{k}={v}" for k, v in pendentes.items()]
    arquivo.write_text("\n".join(linhas) + "\n", encoding="utf-8")
    for chave, valor in novos.items():
        os.environ[chave] = valor
