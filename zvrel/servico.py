"""Gerar o Excel de ponta a ponta. Usado pela janela (botão) e pela linha de comando."""
from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from zvrel import chat, coleta, importacao_zcc, planilha, processamento, relatorios
from zvrel.api import ZenviaAPI
from zvrel.api_chat import ZenviaChatAPI
from zvrel.config import Config
from zvrel.db import Banco
from zvrel.repositorio import Repositorio
from zvrel.spool import Spool

log = logging.getLogger(__name__)
Aviso = Callable[[str], None]


@dataclass
class Pedido:
    inicio: date
    fim: date                         # exclusivo
    codigos: Sequence[str] | None = None
    atualizar_zenvia: bool = False    # puxa tickets, fluxos e volume oficial do período antes de gerar
    pasta: Path = Path("relatorios")
    janela_horas: int = 72
    intervalo_agentes: int = 5
    limite_linhas: int = planilha.LIMITE_PADRAO

    def validar(self) -> None:
        if self.fim <= self.inicio:
            raise ValueError("A data final precisa ser igual ou depois da inicial.")
        if (self.fim - self.inicio).days > 366:
            raise ValueError("Período máximo de 1 ano por arquivo.")


def processar_eventos(cfg: Config, banco: Banco, reprocessar: bool = False) -> int:
    gravados = Spool(cfg.pasta_spool).drenar(banco.inserir_eventos)
    if gravados:
        log.info("spool -> banco: %d eventos", gravados)
    repo = Repositorio(banco)
    if reprocessar:
        log.info("histórico marcado para reprocessar: %d eventos", repo.reiniciar_processamento())
    total = processamento.processar_pendentes(repo)
    log.info("eventos processados: %d", total)
    return total


def gerar_excel(cfg: Config, pedido: Pedido, avisar: Aviso = log.info) -> Path:
    pedido.validar()
    banco = Banco(cfg.banco_local)

    avisar("Processando eventos recebidos da Zenvia...")
    processar_eventos(cfg, banco)

    if pedido.atualizar_zenvia:
        cfg.exigir("token")
        with ZenviaAPI(cfg.token) as api:
            ultimo_dia = (pedido.fim - timedelta(days=1)).isoformat()
            inicio = pedido.inicio.isoformat()
            avisar("Atualizando filas, agentes e tabulações...")
            coleta.dimensoes(api, banco)
            avisar("Atualizando tickets do período...")
            coleta.tickets(api, banco, inicio, ultimo_dia, detalhes=True)
            avisar("Buscando telefone e dados dos candidatos dos tickets...")
            coleta.contatos_dos_tickets(api, banco, inicio, ultimo_dia)
            avisar("Atualizando fluxos do bot e volume oficial...")
            coleta.fluxos(api, banco, inicio, ultimo_dia)
            coleta.mensagens(api, banco, inicio, ultimo_dia)
            avisar("Atualizando conversas (filas, agentes e horários)...")
            coleta.conversas(api, banco, (date.today() - pedido.inicio).days + 1)
        if cfg.chat_token:
            avisar("Buscando atendimentos do Zenvia Chat (agente, fila, tempos e tags)...")
            with ZenviaChatAPI(cfg.chat_token) as api_chat:
                n = chat.coletar(api_chat, banco, pedido.inicio, pedido.fim - timedelta(days=1))
            avisar(f"Zenvia Chat: {n} atendimento(s).")

    destinatarios, erros = importacao_zcc.importar_pasta(banco, cfg.banco_local)
    if destinatarios:
        avisar(f"Relatório de disparos da Zenvia importado: {destinatarios} destinatário(s).")
    for erro in erros:
        avisar(f"Arquivo de disparos não importado: {erro}")
    sincronizar_nomes_agentes(banco, arquivo_nomes_agentes(cfg))
    sincronizar_tabulacoes(banco, arquivo_tabulacoes(cfg))
    ctx = relatorios.Contexto(Repositorio(banco), pedido.inicio, pedido.fim,
                              pedido.janela_horas, pedido.intervalo_agentes,
                              chat_configurado=bool(cfg.chat_token))
    avisar("Calculando relatórios...")
    gerados = relatorios.gerar(ctx, list(pedido.codigos) if pedido.codigos else None)
    nome = (f"Relatorios_Zenvia_{pedido.inicio:%Y%m%d}_a_{pedido.fim - timedelta(days=1):%Y%m%d}"
            f"_{ctx.agora:%H%M%S}.xlsx")
    avisar("Gravando o Excel...")
    caminho = planilha.salvar(gerados, ctx.parametros(), Path(pedido.pasta) / nome, pedido.limite_linhas)
    avisar(f"Pronto: {caminho.name}")
    return caminho.resolve()


COLUNAS_NOMES = ["AgenteId", "Nome", "Tickets", "Exemplos de tickets"]


def arquivo_nomes_agentes(cfg: Config) -> Path:
    return cfg.banco_local.parent / "nomes_agentes.csv"


def sincronizar_nomes_agentes(banco: Banco, arquivo: Path) -> tuple[int, int]:
    """Nomes dos agentes, que a API de tickets não informa (vem só o código).

    Lê dados/nomes_agentes.csv (AgenteId;Nome;...) e grava os nomes preenchidos no banco. Depois reescreve o
    arquivo com todos os agentes que já apareceram em tickets, com a quantidade e números de ticket de exemplo:
    basta abrir um desses tickets na Zenvia para ver quem é. Devolve (com nome, sem nome).
    """
    import pandas as pd

    atual = (pd.read_csv(arquivo, sep=";", dtype=str, encoding="utf-8-sig").fillna("")
             if arquivo.exists() else pd.DataFrame(columns=COLUNAS_NOMES))
    for coluna in COLUNAS_NOMES:
        if coluna not in atual.columns:
            atual[coluna] = ""
    atual["AgenteId"] = atual["AgenteId"].str.strip()
    atual["Nome"] = atual["Nome"].str.strip()
    preenchidos = atual[(atual["AgenteId"] != "") & (atual["Nome"] != "")]
    pares = zip(preenchidos["AgenteId"], preenchidos["Nome"], strict=True)
    banco.upsert("zv.Agente", ["AgenteId"], [{"AgenteId": a, "Nome": n} for a, n in pares], carimbo="AtualizadoUtc")

    donos = Repositorio(banco).donos_de_tickets()
    if donos.empty and not arquivo.exists():
        return 0, 0
    nomes = dict(zip(preenchidos["AgenteId"], preenchidos["Nome"], strict=True))
    saida = pd.DataFrame({
        "AgenteId": donos["AgenteId"],
        "Nome": [nomes.get(a) or (c if isinstance(c, str) else "") for a, c in
                 zip(donos["AgenteId"], donos["NomeCadastrado"], strict=True)],
        "Tickets": donos["Tickets"],
        "Exemplos de tickets": [", ".join(str(e).split(", ")[:3]) for e in donos["Exemplos"]],
    })
    extras = atual[~atual["AgenteId"].isin(saida["AgenteId"]) & (atual["AgenteId"] != "")][COLUNAS_NOMES]
    saida = pd.concat([saida, extras], ignore_index=True)
    # Nomes que vieram do Zenvia Chat (pelo ticket_id) também valem já neste Excel
    com_nome = saida[saida["Nome"].fillna("").astype(str).str.strip() != ""]
    banco.upsert("zv.Agente", ["AgenteId"], [{"AgenteId": a, "Nome": n} for a, n in
                                             zip(com_nome["AgenteId"], com_nome["Nome"], strict=True)],
                 carimbo="AtualizadoUtc")
    try:
        arquivo.parent.mkdir(parents=True, exist_ok=True)
        saida.to_csv(arquivo, sep=";", index=False, encoding="utf-8-sig")
    except PermissionError:
        log.warning("%s está aberto no Excel; os nomes salvos já valem, a lista será atualizada na próxima vez",
                    arquivo.name)
    sem_nome = int((saida["Nome"].fillna("") == "").sum())
    if sem_nome:
        log.info("agentes sem nome: %d (preencha %s)", sem_nome, arquivo)
    return len(saida) - sem_nome, sem_nome


def arquivo_tabulacoes(cfg: Config) -> Path:
    return cfg.banco_local.parent / "tabulacoes.csv"


def sincronizar_tabulacoes(banco: Banco, arquivo: Path) -> tuple[int, int]:
    """Grupo (ACEITE, RECUSA, AGENDAMENTO, IMPRODUTIVA NEGOCIO...) de cada tabulação dos tickets.

    Lê dados/tabulacoes.csv (Tabulação;Grupo;...) e grava a escolha da equipe no banco; depois reescreve o
    arquivo com todas as tabulações já usadas, com a quantidade e a sugestão automática. 'SEM GRUPO' tira a
    tabulação de Aceites/Recusas. Devolve (com grupo, sem grupo).
    """
    import pandas as pd

    from zvrel.consolidacao import classificar_tabulacao

    colunas = ["Tabulação", "Grupo", "Qtde de tickets", "Sugestão automática"]
    atual = (pd.read_csv(arquivo, sep=";", dtype=str, encoding="utf-8-sig").fillna("")
             if arquivo.exists() else pd.DataFrame(columns=colunas))
    for coluna in colunas:
        if coluna not in atual.columns:
            atual[coluna] = ""
    atual["Tabulação"] = atual["Tabulação"].str.strip()
    atual["Grupo"] = atual["Grupo"].str.strip().str.upper()
    escolhidos = atual[(atual["Tabulação"] != "") & (atual["Grupo"] != "")]
    pares = zip(escolhidos["Tabulação"], escolhidos["Grupo"], strict=True)
    linhas = [{"GrupoId": "TICKET", "Chave": t, "Nome": t, "Tipo": "TICKET", "GrupoTabulacao": g} for t, g in pares]
    banco.upsert("zv.MotivoEncerramento", ["GrupoId", "Chave"], linhas, carimbo="AtualizadoUtc")

    usadas = Repositorio(banco).tabulacoes_de_tickets()
    if usadas.empty and not arquivo.exists():
        return 0, 0
    escolha = dict(zip(escolhidos["Tabulação"], escolhidos["Grupo"], strict=True))
    sugestao = [classificar_tabulacao(t) or "" for t in usadas["Tabulacao"]]
    saida = pd.DataFrame({
        "Tabulação": usadas["Tabulacao"],
        "Grupo": [escolha.get(t) or s for t, s in zip(usadas["Tabulacao"], sugestao, strict=True)],
        "Qtde de tickets": usadas["Qtde"],
        "Sugestão automática": sugestao,
    })
    extras = atual[~atual["Tabulação"].isin(saida["Tabulação"]) & (atual["Tabulação"] != "")][colunas]
    saida = pd.concat([saida, extras], ignore_index=True)
    try:
        arquivo.parent.mkdir(parents=True, exist_ok=True)
        saida.to_csv(arquivo, sep=";", index=False, encoding="utf-8-sig")
    except PermissionError:
        log.warning("%s está aberto no Excel; a classificação salva já vale", arquivo.name)
    sem_grupo = int((saida["Grupo"].fillna("") == "").sum())
    return len(saida) - sem_grupo, sem_grupo
