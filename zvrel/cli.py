"""Linha de comando única.

  zvrel coletar dimensoes
  zvrel coletar tickets   --inicio 2026-11-01 --fim 2026-12-04 [--detalhes]
  zvrel coletar fluxos    --inicio 2026-11-01 --fim 2026-12-04 [--flow-id X]
  zvrel coletar mensagens --inicio 2026-11-01 --fim 2026-12-04
  zvrel coletar conversas [--dias 7]
  zvrel coletar agentes-status
  zvrel coletar diario                (dimensões + ontem/hoje de mensagens, fluxos e tickets + processar)
  zvrel processar [--reprocessar]     (spool em disco -> banco -> interpreta eventos em Python)
  zvrel relatorio --inicio 2026-12-01 --fim 2026-12-05 [--relatorios R02,R09] [--saida pasta]
  zvrel relatorio --ontem
                                      (Excel com fórmulas vivas; --fim exclusivo, igual às queries COMM)
  zvrel receptor                      (servidor de webhooks)
  zvrel painel                        (painel de tráfego em tempo real: coleta o Zenvia Chat e serve a página)
  zvrel webhooks listar | criar-padrao --url https://... | remover --id X | verificar

Sem instalar o pacote: python -m zvrel <comando>. Em "coletar", --inicio/--fim são inclusivas.
Código de saída 0 = ok, 1 = erro, 2 = verificar encontrou webhook fora de ACTIVE.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from zvrel import coleta, planilha, relatorios, servico, webhooks
from zvrel.api import ZenviaAPI
from zvrel.config import Config, ConfigErro, carregar
from zvrel.db import Banco

log = logging.getLogger("zvrel")


def configurar_log(cfg: Config, nome: str, verboso: bool) -> None:
    cfg.pasta_logs.mkdir(parents=True, exist_ok=True)
    formato = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    arquivo = TimedRotatingFileHandler(cfg.pasta_logs / f"{nome}.log", when="midnight",
                                       backupCount=30, encoding="utf-8")
    console = logging.StreamHandler()
    raiz = logging.getLogger()
    raiz.handlers.clear()
    for h in (arquivo, console):
        h.setFormatter(formato)
        raiz.addHandler(h)
    raiz.setLevel(logging.DEBUG if verboso else logging.INFO)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _data(valor: str) -> str:
    try:
        return date.fromisoformat(valor).isoformat()
    except ValueError as erro:
        raise argparse.ArgumentTypeError(f"data inválida {valor!r}; use AAAA-MM-DD") from erro


def _periodo(p: argparse.ArgumentParser) -> None:
    p.add_argument("--inicio", required=True, type=_data)
    p.add_argument("--fim", required=True, type=_data)


def montar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zvrel", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--verboso", action="store_true")
    sub = parser.add_subparsers(dest="comando", required=True)

    col = sub.add_parser("coletar").add_subparsers(dest="alvo", required=True)
    col.add_parser("dimensoes")
    _periodo(col.add_parser("mensagens"))
    p = col.add_parser("fluxos")
    _periodo(p)
    p.add_argument("--flow-id")
    p = col.add_parser("tickets")
    _periodo(p)
    p.add_argument("--detalhes", action="store_true", help="histórico de status e de dono de cada ticket")
    col.add_parser("conversas").add_argument("--dias", type=int, default=7)
    col.add_parser("agentes-status")
    col.add_parser("diario")

    sub.add_parser("processar").add_argument(
        "--reprocessar", action="store_true", help="reinterpreta todo o histórico bruto (após mudar uma regra)")
    rel = sub.add_parser("relatorio")
    rel.add_argument("--inicio", type=_data)
    rel.add_argument("--fim", type=_data, help="exclusivo")
    rel.add_argument("--ontem", action="store_true", help="atalho para o dia anterior (uso no agendador)")
    rel.add_argument("--relatorios",
                     help=f"códigos separados por vírgula; padrão: todos ({', '.join(relatorios.TODOS)})")
    rel.add_argument("--saida", type=Path, default=Path("relatorios"), help="pasta do Excel (padrão: relatorios/)")
    rel.add_argument("--janela-horas", type=int, default=72, help="R07: janela de retorno após o disparo")
    rel.add_argument("--intervalo-agentes", type=int, default=5, help="R03: minutos entre fotos de status")
    rel.add_argument("--atualizar", action="store_true",
                     help="antes de gerar, puxa da Zenvia tickets, fluxos e volume oficial do período")
    rel.add_argument("--limite-linhas", type=int, default=planilha.LIMITE_PADRAO,
                     help="relatório com mais linhas que isso vai para CSV ao lado do Excel")
    sub.add_parser("receptor")
    sub.add_parser("painel", help="painel de tráfego e performance em tempo real (Zenvia Chat)")
    sub.add_parser("janela", help="abre a tela com o botão Gerar Excel")
    zc = sub.add_parser("chat", help="Zenvia Chat (API de Dados): coletar atendimentos ou conferir os campos")
    zc.add_argument("acao", choices=["coletar", "campos"])
    zc.add_argument("--inicio", type=date.fromisoformat, help="AAAA-MM-DD (padrão: ontem)")
    zc.add_argument("--fim", type=date.fromisoformat, help="AAAA-MM-DD (padrão: igual ao início)")
    imp = sub.add_parser("importar-disparos", help="importa o relatório de envio exportado da Zenvia (.csv/.zip)")
    imp.add_argument("arquivos", nargs="*", help="arquivos; sem nada, importa o que estiver em dados\\disparos_zenvia")
    cert = sub.add_parser("certificado", help="testa a conexão segura com a Zenvia ou importa o certificado da rede")
    cert.add_argument("--importar", metavar="ARQUIVO", help="certificado exportado do navegador (.crt/.cer/.pem)")

    wh = sub.add_parser("webhooks").add_subparsers(dest="acao", required=True)
    wh.add_parser("listar")
    wh.add_parser("criar-padrao").add_argument("--url", required=True)
    wh.add_parser("remover").add_argument("--id", required=True)
    wh.add_parser("verificar")
    return parser


def processar(cfg: Config, banco: Banco, reprocessar: bool = False) -> None:
    servico.processar_eventos(cfg, banco, reprocessar)


def relatorio(args: argparse.Namespace, cfg: Config) -> Path:
    if args.ontem:
        fim = date.today()
        inicio = fim - timedelta(days=1)
    elif args.inicio and args.fim:
        inicio, fim = date.fromisoformat(args.inicio), date.fromisoformat(args.fim)
    else:
        raise ValueError("informe --inicio e --fim, ou --ontem")
    codigos = [c.strip() for c in args.relatorios.split(",")] if args.relatorios else None
    pedido = servico.Pedido(inicio, fim, codigos, args.atualizar, args.saida, args.janela_horas,
                            args.intervalo_agentes, args.limite_linhas)
    caminho = servico.gerar_excel(cfg, pedido)
    print(caminho)
    return caminho


def _coletar(args: argparse.Namespace, cfg: Config) -> int:
    cfg.exigir("token")
    banco = Banco(cfg.banco_local)
    with ZenviaAPI(cfg.token) as api:
        return _executar_coleta(args, cfg, api, banco)


def _executar_coleta(args: argparse.Namespace, cfg: Config, api: ZenviaAPI, banco: Banco) -> int:
    match args.alvo:
        case "dimensoes":
            coleta.dimensoes(api, banco)
        case "mensagens":
            coleta.mensagens(api, banco, args.inicio, args.fim)
        case "fluxos":
            coleta.fluxos(api, banco, args.inicio, args.fim, args.flow_id)
        case "tickets":
            coleta.tickets(api, banco, args.inicio, args.fim, detalhes=args.detalhes)
        case "conversas":
            coleta.conversas(api, banco, args.dias)
        case "agentes-status":
            coleta.status_agentes(api, banco)
        case "diario":
            hoje = date.today()
            ontem = (hoje - timedelta(days=1)).isoformat()
            coleta.dimensoes(api, banco)
            coleta.mensagens(api, banco, ontem, hoje.isoformat())
            coleta.fluxos(api, banco, ontem, hoje.isoformat())
            coleta.tickets(api, banco, ontem, hoje.isoformat(), detalhes=True)
            coleta.contatos_dos_tickets(api, banco, ontem, hoje.isoformat())
            coleta.conversas(api, banco, 2)
            processar(cfg, banco)
            log.info("backup do banco: %s", banco.backup(cfg.banco_local.parent / "backup"))
    return 0


def _webhooks(args: argparse.Namespace, cfg: Config) -> int:
    api = ZenviaAPI(cfg.exigir("token").token)
    match args.acao:
        case "listar":
            for w in webhooks.listar(api):
                print(f"{w.get('id')}  {w.get('status', ''):9}  {w.get('eventType', ''):32}  "
                      f"{w.get('criteria') or ''}  {(w.get('webhook') or {}).get('url')}")
        case "criar-padrao":
            webhooks.criar_padrao(api, args.url, cfg.webhook_segredo)
        case "remover":
            api.remover_webhook(args.id)
            log.info("removida: %s", args.id)
        case "verificar":
            problemas = webhooks.alertas(api)
            for w in problemas:
                log.error("webhook %s %s está %s", w.get("id"), w.get("eventType"), w.get("status"))
            return 2 if problemas else 0
    return 0


def _chat(args: argparse.Namespace, cfg: Config) -> int:
    from zvrel import chat
    from zvrel.api_chat import ZenviaChatAPI

    cfg.exigir("chat_token")
    inicio = args.inicio or date.today() - timedelta(days=1)
    fim = args.fim or inicio
    with ZenviaChatAPI(cfg.chat_token) as api:
        if args.acao == "campos":
            for campo, qtde in chat.campos_encontrados(api, inicio, fim).items():
                print(f"{qtde:>7}  {campo}")
            return 0
        print(f"{chat.coletar(api, Banco(cfg.banco_local), inicio, fim)} atendimento(s) do Zenvia Chat gravados")
    return 0


def _importar_disparos(args: argparse.Namespace, cfg: Config) -> int:
    import shutil

    from zvrel import importacao_zcc

    banco = Banco(cfg.banco_local)
    destino = importacao_zcc.pasta(cfg.banco_local)
    for arquivo in args.arquivos:
        shutil.copy2(arquivo, destino / Path(arquivo).name)
    total, erros = importacao_zcc.importar_pasta(banco, cfg.banco_local)
    print(f"{total} destinatário(s) importado(s)")
    for erro in erros:
        print(f"não importado: {erro}")
    return 1 if erros else 0


def _certificado(args: argparse.Namespace) -> int:
    from zvrel import certificados

    if args.importar:
        for nome in certificados.importar(Path(args.importar)):
            print(f"importado: {nome}")
    resultado = certificados.testar()
    for nome, motivo in resultado:
        print(f"{'OK   ' if motivo is None else 'FALHA'} {nome}{'' if motivo is None else f' ({motivo})'}")
    return 0 if any(m is None for _, m in resultado) else 1


def main(argv: list[str] | None = None) -> int:
    args = montar_parser().parse_args(argv)
    cfg = carregar()
    nome_log = args.comando if args.comando != "coletar" else f"coletar-{args.alvo}"
    configurar_log(cfg, nome_log, args.verboso)
    try:
        match args.comando:
            case "coletar":
                return _coletar(args, cfg)
            case "processar":
                processar(cfg, Banco(cfg.banco_local), args.reprocessar)
            case "relatorio":
                relatorio(args, cfg)
            case "janela":
                from zvrel.janela import main as abrir_janela
                abrir_janela()
            case "receptor":
                from zvrel.receptor import executar
                executar(cfg)
            case "painel":
                from zvrel.painel import executar as painel
                painel(cfg)
            case "webhooks":
                return _webhooks(args, cfg)
            case "chat":
                return _chat(args, cfg)
            case "importar-disparos":
                return _importar_disparos(args, cfg)
            case "certificado":
                return _certificado(args)
        return 0
    except (ConfigErro, ValueError) as erro:
        log.error("%s", erro)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception:
        log.exception("falha em %s", nome_log)
        return 1


if __name__ == "__main__":
    sys.exit(main())
