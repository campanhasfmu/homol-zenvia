"""Conexão segura com a Zenvia numa rede que inspeciona HTTPS (proxy/antivírus com certificado próprio).

A verificação de certificado nunca é desligada. O programa só escolhe EM QUEM confiar, nesta ordem:

1. Certificados do Windows pelo pacote truststore (os mesmos do Chrome/Edge do computador).
2. Certificados do Windows lidos direto pelo Python, junto da lista padrão (certifi).

Em ambos entram também, se existirem:
- o certificado que a equipe importou pela tela (Configurações > Certificado da rede), salvo em
  dados/certificado_rede.pem;
- o arquivo indicado em ZENVIA_CA_BUNDLE no .env.

Se a primeira forma recusar o certificado, a segunda é tentada antes de mostrar erro.
"""
from __future__ import annotations

import contextlib
import logging
import os
import ssl
import sys
import tempfile
from pathlib import Path

from .config import RAIZ

log = logging.getLogger(__name__)
ARQUIVO_DA_REDE = RAIZ / "dados" / "certificado_rede.pem"
URL_TESTE = "https://api.zenvia.com/v2/channels"
_USO_SERVIDOR = "1.3.6.1.5.5.7.3.1"


class CertificadoInvalido(ValueError):
    pass


# ------------------------------------------------------------------ leitura de arquivos de certificado
def ler_certificados(conteudo: bytes) -> list[str]:
    """Aceita .pem/.crt em Base64 (um ou vários) e .cer/.der binário. Devolve PEMs validados."""
    texto = conteudo.decode("ascii", errors="ignore")
    if "-----BEGIN CERTIFICATE-----" in texto:
        pems = []
        for bloco in texto.split("-----BEGIN CERTIFICATE-----")[1:]:
            corpo = bloco.split("-----END CERTIFICATE-----")[0]
            pems.append(f"-----BEGIN CERTIFICATE-----{corpo}-----END CERTIFICATE-----\n")
    else:
        try:
            pems = [ssl.DER_cert_to_PEM_cert(conteudo)]
        except Exception as erro:  # noqa: BLE001
            raise CertificadoInvalido("O arquivo não é um certificado (.cer, .crt ou .pem).") from erro
    for pem in pems:
        try:
            ssl.create_default_context(cadata=pem)
        except ssl.SSLError as erro:
            raise CertificadoInvalido("O arquivo não é um certificado válido (.cer, .crt ou .pem).") from erro
    return pems


def descrever(pem: str) -> str:
    """'Nome do certificado (emitido por X, válido até Y)' para a equipe conferir o que importou."""
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
        f.write(pem)
    try:
        info = ssl._ssl._test_decode_cert(f.name)  # type: ignore[attr-defined]  # leitura, sem validar
    except Exception:  # noqa: BLE001
        return "certificado"
    finally:
        os.unlink(f.name)

    def nome(campo: str) -> str:
        partes = dict(p[0] for p in info.get(campo, ()) if p)
        return partes.get("commonName") or partes.get("organizationName") or "?"

    return f"{nome('subject')} (emitido por {nome('issuer')}, válido até {info.get('notAfter', '?')})"


def importar(origem: Path, destino: Path | None = None) -> list[str]:
    """Copia o certificado exportado do navegador para dados/ (em PEM). Devolve a descrição de cada um."""
    pems = ler_certificados(Path(origem).read_bytes())
    destino = destino or ARQUIVO_DA_REDE
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_text("".join(pems), encoding="ascii")
    return [descrever(p) for p in pems]


def extras() -> list[str]:
    """PEMs adicionais: o importado pela tela e o do .env (ZENVIA_CA_BUNDLE)."""
    pems: list[str] = []
    for caminho in (ARQUIVO_DA_REDE, os.environ.get("ZENVIA_CA_BUNDLE")):
        if not caminho:
            continue
        try:
            pems += ler_certificados(Path(caminho).read_bytes())
        except FileNotFoundError:
            if str(caminho) != str(ARQUIVO_DA_REDE):
                log.warning("ZENVIA_CA_BUNDLE aponta para um arquivo que não existe: %s", caminho)
        except CertificadoInvalido as erro:
            log.warning("%s: %s", caminho, erro)
    return pems


def certificados_do_windows() -> list[str]:
    if not sys.platform.startswith("win"):
        return []
    pems = []
    for loja in ("ROOT", "CA"):
        try:
            itens = ssl.enum_certificates(loja)  # type: ignore[attr-defined]
        except OSError:
            continue
        for der, codificacao, uso in itens:
            if codificacao == "x509_asn" and (uso is True or _USO_SERVIDOR in uso):
                pems.append(ssl.DER_cert_to_PEM_cert(der))
    return pems


# ------------------------------------------------------------------ contextos SSL candidatos
def _carregar(ctx: ssl.SSLContext, pems: list[str]) -> None:
    for pem in pems:
        with contextlib.suppress(ssl.SSLError):         # certificado já carregado ou expirado
            ctx.load_verify_locations(cadata=pem)


def contextos() -> list[tuple[str, ssl.SSLContext]]:
    adicionais = extras()
    candidatos: list[tuple[str, ssl.SSLContext]] = []
    try:
        import truststore

        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        _carregar(ctx, adicionais)
        candidatos.append(("certificados do Windows (truststore)", ctx))
    except ImportError:
        log.warning("pacote truststore ausente: rode o instalar.bat de novo")
    ctx = ssl.create_default_context()           # no Windows já lê as lojas ROOT e CA
    try:
        import certifi

        ctx.load_verify_locations(certifi.where())
    except ImportError:
        pass
    _carregar(ctx, certificados_do_windows() + adicionais)
    candidatos.append(("certificados do Windows lidos pelo Python + lista padrão", ctx))
    return candidatos


def eh_erro_de_certificado(erro: BaseException) -> bool:
    atual: BaseException | None = erro
    while atual is not None:
        if isinstance(atual, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(atual):
            return True
        atual = atual.__cause__ or atual.__context__
    return False


def testar(url: str = URL_TESTE) -> list[tuple[str, str | None]]:
    """Tenta conectar com cada forma. Qualquer resposta HTTP (até 401) prova que a conexão segura funcionou."""
    import requests

    from .api import AdaptadorTLS

    resultado = []
    for nome, ctx in contextos():
        with requests.Session() as sessao:
            sessao.mount("https://", AdaptadorTLS(ctx))
            try:
                sessao.get(url, timeout=20)
                resultado.append((nome, None))
            except requests.RequestException as erro:
                motivo = "certificado recusado" if eh_erro_de_certificado(erro) else type(erro).__name__
                resultado.append((nome, motivo))
    return resultado
