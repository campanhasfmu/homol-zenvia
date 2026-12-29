"""Tratamento de telefone: mesma regra das queries COMM (DDD padrão 11), com uma correção.

Duas correções em relação à COMM:
- o "55" inicial só é tratado como DDI quando o número tem 12+ dígitos. Na COMM, um celular de
  DDD 55 (RS) sem DDI, como 55991234567, perdia o DDD e virava São Paulo;
- o 0800 é reconhecido antes de tirar o zero inicial. Na COMM o zero saía primeiro, então o
  status SERVICO_0800 nunca acontecia e o 0800 virava "55800...".
"""
from __future__ import annotations

from functools import lru_cache

DDD_PADRAO = "11"
_REMOVER = str.maketrans("", "", "()-+ .=;:")


@lru_cache(maxsize=200_000)
def tratar(bruto: str | None, ddd_padrao: str = DDD_PADRAO) -> tuple[str | None, str]:
    """Retorna (telefone tratado com 55 na frente ou None, status do tratamento)."""
    if bruto is None or str(bruto).strip() == "":
        return None, "INVALIDO_NULO"
    digitos = str(bruto).replace("telefone", "").translate(_REMOVER)
    if digitos.startswith("00"):
        digitos = digitos[2:]
    if digitos.startswith("0055"):
        digitos = digitos[4:]
    if digitos.startswith("55") and len(digitos) >= 12:
        digitos = digitos[2:]
    if digitos.startswith("0800") and len(digitos) in (10, 11):
        return "55" + digitos, "SERVICO_0800"
    if digitos.startswith("0"):
        digitos = digitos[1:]

    assumiu_ddd = len(digitos) in (8, 9)
    local = ddd_padrao + digitos if assumiu_ddd else digitos

    if assumiu_ddd:
        return "55" + local, "ASSUMIU_DDD_DEFAULT"
    if len(local) in (10, 11):
        return "55" + local, "OK_LOCAL"
    return None, f"INVALIDO_LEN_{len(local)}"
