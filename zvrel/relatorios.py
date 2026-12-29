"""Os 17 relatórios, em pandas. Cada função recebe o Contexto e devolve um Relatorio.

Colunas de base vêm calculadas em Python; colunas derivadas (percentuais, tempos, status de SLA,
regra de 24 h, dias sem atendimento...) vão como fórmula viva no Excel.
Período: @inicio inclusivo, @fim exclusivo, horário de Brasília (igual às queries COMM).
"""
from __future__ import annotations

import json
import logging
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import cached_property

import numpy as np
import pandas as pd

from zvrel import consolidacao as cons
from zvrel import enriquecimento, glossario
from zvrel.planilha import ColunaFormula as F
from zvrel.planilha import Parametro, Relatorio

log = logging.getLogger(__name__)
MAX_VARIAVEIS_FLUXO = 30
DIAS_SEM_ATENDIMENTO = '=IF({Última Data de Atendimento}="","",TODAY()-INT({Última Data de Atendimento}))'


@dataclass
class Contexto:
    repo: object
    inicio: date
    fim: date
    janela_horas: int = 72
    intervalo_min: int = 5
    agora: datetime = field(default_factory=datetime.now)
    fonte_atendimento: str = "auto"     # auto | chat | tickets | conversas
    fonte_usada: str = ""
    chat_configurado: bool = False

    # ---- dimensões
    @cached_property
    def grupos(self) -> pd.DataFrame:
        return self.repo.tabela("zv.Grupo")

    @cached_property
    def agentes(self) -> pd.DataFrame:
        return self.repo.tabela("zv.Agente")

    @cached_property
    def nomes_agentes(self) -> pd.Series:
        ag = cons.garantir(self.agentes, ["AgenteId", "Nome", "Sobrenome"]).drop_duplicates("AgenteId")
        nomes = (cons.ou(ag["Nome"], "") + " " + cons.ou(ag["Sobrenome"], "")).astype(str).str.strip()
        return pd.Series(nomes.replace("", None).to_numpy(), index=ag["AgenteId"])

    @cached_property
    def codigos_erro(self) -> pd.DataFrame:
        return self.repo.tabela("zv.CodigoErro")

    # ---- fatos consolidados
    @cached_property
    def status_mensagens(self) -> pd.DataFrame:
        return cons.garantir(self.repo.status_mensagens(self.inicio, self.fim), cons.COLS_STATUS)

    @cached_property
    def disparos_todos(self) -> pd.DataFrame:
        return cons.disparos(self.status_mensagens, self.repo.mensagens_saida(self.inicio, self.fim),
                             self.repo.tabela("zv.Template"), self.codigos_erro)

    @cached_property
    def disparos(self) -> pd.DataFrame:
        return self._no_periodo(self.disparos_todos, "DataDisparo").sort_values("DataDisparo")

    @property
    def fim_estendido(self) -> date:
        """Além do fim, para o R07 achar retornos dentro da janela de horas."""
        return self.fim + timedelta(days=math.ceil(self.janela_horas / 24))

    @cached_property
    def tickets_todos(self) -> pd.DataFrame:
        return self.repo.tickets(self.inicio, self.fim_estendido)

    @cached_property
    def chat_todos(self) -> pd.DataFrame:
        return self.repo.chat_atendimentos(self.inicio, self.fim_estendido)

    @cached_property
    def contatos(self) -> pd.DataFrame:
        colunas = ["ContatoId", "Nome", "Telefone", "Email", "CustomData"]
        tickets = cons.garantir(self.repo.contatos_dos_tickets(self.inicio, self.fim_estendido), colunas)
        chat = cons.garantir(self.chat_todos, ["ClienteId", "ClienteNome", "Telefone", "Email"])
        chat = chat[chat["ClienteId"].notna()].rename(columns={"ClienteId": "ContatoId", "ClienteNome": "Nome"})
        chat = chat.assign(CustomData=None)[colunas]
        partes = [p for p in (tickets, chat) if not p.empty]
        return pd.concat(partes, ignore_index=True) if partes else tickets

    @cached_property
    def atendimentos_todos(self) -> pd.DataFrame:
        """Zenvia Chat (se houver token e dados), senão tickets (como a FMU registra), senão conversas."""
        if self.fonte_atendimento == "chat" or (self.fonte_atendimento == "auto" and len(self.chat_todos) > 0):
            self.fonte_usada = "Zenvia Chat"
            return cons.atendimentos_do_chat(self.chat_todos, self.repo.tabela("zv.MotivoEncerramento"),
                                             self.tickets_todos)
        usar_tickets = self.fonte_atendimento == "tickets" or (
            self.fonte_atendimento == "auto" and len(self.tickets_todos) > 0)
        if usar_tickets:
            self.fonte_usada = "Tickets"
            return cons.atendimentos_de_tickets(
                self.tickets_todos, self.contatos, self.repo.primeira_atribuicao(self.inicio, self.fim_estendido),
                self.nomes_agentes, self.repo.tabela("zv.MotivoEncerramento"))
        self.fonte_usada = "Conversas"
        fim_estendido = self.fim_estendido
        status = self.repo.status_conversas(self.inicio, fim_estendido)
        return cons.atendimentos(status, self.grupos, self.agentes, self.repo.tabela("zv.MotivoEncerramento"),
                                 self.repo.tabela("zv.NumeroOrigem"))

    @cached_property
    def atendimentos(self) -> pd.DataFrame:
        """Atendimentos do período, enriquecidos (DDD/UF, feriado, recontato, campanha de origem)."""
        base = self.atendimentos_todos
        if base.empty:
            return enriquecimento.enriquecer(base, None, self.janela_horas)
        enriquecidos = enriquecimento.enriquecer(base, self.disparos_todos, self.janela_horas)
        return self._no_periodo(enriquecidos, "DataCriacao").sort_values("DataCriacao")

    @cached_property
    def ultima_atividade(self) -> pd.DataFrame:
        return cons.garantir(self.repo.ultima_atividade(), ["GrupoId", "AgenteId", "Ultima"])

    def _no_periodo(self, df: pd.DataFrame, coluna: str) -> pd.DataFrame:
        datas = pd.to_datetime(df[coluna], errors="coerce")
        ini, fim = pd.Timestamp(self.inicio), pd.Timestamp(self.fim)
        return df[(datas >= ini) & (datas < fim)].copy()

    def parametros(self) -> list[Parametro]:
        return [
            Parametro("Inicio", "Início do período", self.inicio, "data", "Inclusivo, horário de Brasília"),
            Parametro("Fim", "Fim do período", self.fim, "data", "Exclusivo (igual às queries COMM)"),
            Parametro("JanelaHoras", "Janela de retorno do disparo (h)", self.janela_horas, "int",
                      "R07: horas após o disparo em que um atendimento conta como retorno. Pode alterar."),
            Parametro("IntervaloMin", "Intervalo das fotos de status (min)", self.intervalo_min, "int",
                      "R03: cada foto de status do agente vale este tanto de minutos. Pode alterar."),
            Parametro("ExpedienteInicio", "Início do expediente (hora)", 8, "int",
                      "R01: hora cheia em que a central abre (seg a sáb). Pode alterar."),
            Parametro("ExpedienteFim", "Fim do expediente seg-sex (hora)", 21, "int",
                      "R01: hora cheia em que a central fecha de segunda a sexta. Pode alterar."),
            Parametro("SabadoFim", "Fim do expediente sábado (hora)", 14, "int",
                      "R01: hora em que fecha no sábado; 0 = não abre. Domingo e feriado = fora. Pode alterar."),
            Parametro("Ocupacao", "Ocupação alvo do agente", 0.85, "pct",
                      "R18: parte do tempo logado em atendimento. Pode alterar."),
            Parametro("Simultaneidade", "Atendimentos simultâneos por agente", 1, "int",
                      "R18: conversas que um agente conduz ao mesmo tempo (chat/WhatsApp costuma ser 2 a 3). "
                      "Pode alterar."),
            Parametro("GeradoEm", "Gerado em", self.agora, "dt", "Fonte: API Zenvia v2 via webhooks e coletas zvrel"),
            Parametro("FonteAtendimento", "Fonte dos atendimentos", self.fonte_usada or "-", None,
                      "Zenvia Chat, Tickets (como a FMU registra o atendimento na Zenvia) ou Conversas. Ver aba R00."),
        ]


def _contar(serie: pd.Series) -> int:
    return int(serie.sum())


def _marcar(df: pd.DataFrame) -> pd.DataFrame:
    """Colunas 0/1 para somar por grupo sem lambda (agregação vetorizada)."""
    return df.assign(
        _whats=df["Canal"].isin(["whatsapp", "chat"]).astype(int) if "Canal" in df else 0,
        _ace=df["GrupoTabulacao"].eq("ACEITE").astype(int) if "GrupoTabulacao" in df else 0,
        _rec=df["GrupoTabulacao"].eq("RECUSA").astype(int) if "GrupoTabulacao" in df else 0,
        _tab=df["GrupoTabulacao"].notna().astype(int) if "GrupoTabulacao" in df else 0,
        _aberto=df["SituacaoAtual"].eq("EM ABERTO").astype(int) if "SituacaoAtual" in df else 0,
        _falhou=df["StatusFinal"].eq("FAILED").astype(int) if "StatusFinal" in df else 0,
        _regua=df["JornadaId"].notna().astype(int) if "JornadaId" in df else 0,
    )


# =========================================================================== atendimento
CRIADO = "{DataHora Criação}"


def r01_historico(ctx: Contexto) -> Relatorio:
    a = ctx.atendimentos
    df = pd.DataFrame({
        "DataHora Criação": a["DataCriacao"], "Feriado": a["Feriado"], "DataHora Entrada Fila": a["FilaLocal"],
        "DataHora Atendimento": a["DistribuidaLocal"], "DataHora Encerramento": a["EncerradaLocal"],
        "Tempo em Fila (s)": a["TempoFilaSeg"], "TMA (s)": a["TMASeg"], "Duração Total (s)": a["DuracaoTotalSeg"],
        "Situação": a["SituacaoAtual"], "Fila Id": a["GrupoId"], "Fila": a["Fila"], "Conversa Id": a["ConversaId"],
        "Ciclo": a["Ciclo"], "Contato Id": a["ContatoId"], "Telefone Real": a["TelefoneContato"],
        "Telefone Tratado": a["TelefoneTratado"], "Telefone Status": a["TelefoneStatus"],
        "Número FMU": a["NumeroFMU"], "Canal": a["Canal"], "Agente Id": a["AgenteId"], "Agente": a["Agente"],
        "Atendido por Agente": a["AtendidoPorAgente"], "Transferências": a["QtdTransferencias"],
        "Tabulação Chave": a["MotivoChave"], "Tabulação": a["Tabulacao"], "Grupo da Tabulação": a["GrupoTabulacao"],
        "Encerrado Por": a["EncerradoPorTipo"], "Fonte": a["Fonte"], "Ticket Id": a["TicketId"],
        "Sentido": a["Sentido"], "DDD": a["DDD"], "UF": a["UF"], "Praça": a["Praca"],
        "Nº do Contato do Candidato": a["NumeroContato"], "Horas desde Contato Anterior": a["HorasDesdeAnterior"],
        "Voltou em até 24h": a["VoltouEm24h"], "Voltou em até 7 dias": a["VoltouEm7d"],
        "Veio de Disparo": a["VeioDeDisparo"], "Campanha de Origem": a["CampanhaOrigem"],
        "Horas após Disparo": a["HorasAposDisparo"],
    }).reset_index(drop=True)
    if ctx.fonte_usada in ("Tickets", "Zenvia Chat"):
        df = df.join(_dados_do_contato(ctx, a["ContatoId"].reset_index(drop=True)))
    else:
        df = df.join(_variaveis_fluxo(ctx, a["ConversaId"].reset_index(drop=True)))
    return Relatorio(
        "R01", "R01 Historico Atendimento",
        "Um ciclo de atendimento por linha, com fila, agente, tempos, tabulação e variáveis do fluxo do bot.",
        df,
        formulas=[
            F("Data", f'=IF({CRIADO}="","",INT({CRIADO}))', "data", apos="DataHora Criação"),
            F("Dia da Semana", f'=IF({CRIADO}="","",CHOOSE(WEEKDAY({CRIADO},2),"1-Seg","2-Ter","3-Qua","4-Qui",'
              '"5-Sex","6-Sáb","7-Dom"))', apos="Data"),
            F("Hora", f'=IF({CRIADO}="","",HOUR({CRIADO}))', "int", apos="Dia da Semana"),
            F("Intervalo (30 min)", f'=IF({CRIADO}="","",TIME(HOUR({CRIADO}),IF(MINUTE({CRIADO})<30,0,30),0))',
              "hhmm", apos="Hora"),
            F("Turno", f'=IF({CRIADO}="","",IF(HOUR({CRIADO})<6,"Madrugada",IF(HOUR({CRIADO})<12,"Manhã",'
              f'IF(HOUR({CRIADO})<18,"Tarde","Noite"))))', apos="Intervalo (30 min)"),
            F("Expediente", f'=IF({CRIADO}="","",IF(OR({{Feriado}}<>"",WEEKDAY({CRIADO},2)=7),"FORA",'
              f'IF(WEEKDAY({CRIADO},2)=6,IF(AND(HOUR({CRIADO})>={{@ExpedienteInicio}},HOUR({CRIADO})<'
              f'{{@SabadoFim}}),"DENTRO","FORA"),IF(AND(HOUR({CRIADO})>={{@ExpedienteInicio}},HOUR({CRIADO})<'
              f'{{@ExpedienteFim}}),"DENTRO","FORA"))))', apos="Feriado"),
            F("Faixa de Espera", '=IF({Tempo em Fila (s)}="","",IF({Tempo em Fila (s)}<=60,"1) até 1 min",'
              'IF({Tempo em Fila (s)}<=300,"2) 1 a 5 min",IF({Tempo em Fila (s)}<=900,"3) 5 a 15 min",'
              'IF({Tempo em Fila (s)}<=3600,"4) 15 a 60 min","5) mais de 1 h")))))', apos="Tempo em Fila (s)"),
            F("Faixa de TMA", '=IF({TMA (s)}="","",IF({TMA (s)}<=300,"1) até 5 min",IF({TMA (s)}<=900,'
              '"2) 5 a 15 min",IF({TMA (s)}<=1800,"3) 15 a 30 min",IF({TMA (s)}<=3600,"4) 30 a 60 min",'
              '"5) mais de 1 h")))))', apos="TMA (s)"),
            F("Tempo em Fila (hh:mm:ss)", '=IF({Tempo em Fila (s)}="","",{Tempo em Fila (s)}/86400)', "dur",
              apos="Tempo em Fila (s)"),
            F("TMA (hh:mm:ss)", '=IF({TMA (s)}="","",{TMA (s)}/86400)', "dur", apos="TMA (s)"),
            F("Duração (hh:mm:ss)", '=IF({Duração Total (s)}="","",{Duração Total (s)}/86400)', "dur",
              apos="Duração Total (s)"),
        ],
        totais={"Tempo em Fila (s)": "media", "Tempo em Fila (hh:mm:ss)": "formula", "TMA (s)": "media",
                "TMA (hh:mm:ss)": "formula", "Atendido por Agente": "soma", "Transferências": "soma",
                "Voltou em até 24h": "=SIM", "Veio de Disparo": "=SIM"},
        formatos={"Tempo em Fila (s)": "int", "TMA (s)": "int", "Duração Total (s)": "int", "Ciclo": "int",
                  "Atendido por Agente": "int", "Transferências": "int", "DDD": "txt",
                  "Nº do Contato do Candidato": "int", "Horas desde Contato Anterior": "dec",
                  "Horas após Disparo": "dec"},
    )


def _variaveis_fluxo(ctx: Contexto, conversas: pd.Series) -> pd.DataFrame:
    """Expande o JSON de variáveis do fluxo (payload do bot) em colunas 'Fluxo: <variável>'."""
    vazio = pd.DataFrame({"Fluxo Id": [None] * len(conversas)}, index=conversas.index)
    fl = cons.garantir(ctx.repo.fluxos(ctx.inicio, ctx.fim), ["FlowId", "SessionId", "UltimoEventoUtc", "Variaveis"])
    if fl.empty or conversas.empty:
        return vazio
    fl = fl.sort_values("UltimoEventoUtc").drop_duplicates("SessionId", keep="last").set_index("SessionId")
    variaveis = [_json(v) for v in conversas.map(fl["Variaveis"])]
    frequencia = Counter(k for v in variaveis for k in v)
    chaves = [k for k, _ in frequencia.most_common(MAX_VARIAVEIS_FLUXO)]
    saida = pd.DataFrame({"Fluxo Id": conversas.map(fl["FlowId"]).to_numpy()}, index=conversas.index)
    for k in chaves:
        saida[f"Fluxo {k}"[:80]] = [_simples(v.get(k)) for v in variaveis]
    return saida


def _dados_do_contato(ctx: Contexto, contatos: pd.Series) -> pd.DataFrame:
    """Nome, e-mail e campos personalizados do cadastro do candidato na Zenvia, em colunas 'Contato <campo>'."""
    ct = ctx.contatos.drop_duplicates("ContatoId")
    def mapa(coluna: str) -> dict:
        return dict(zip(ct["ContatoId"], ct[coluna], strict=True))
    saida = pd.DataFrame({"Candidato": contatos.map(mapa("Nome")).to_numpy(),
                          "E-mail": contatos.map(mapa("Email")).to_numpy()}, index=contatos.index)
    extras = [_json(v) for v in contatos.map(mapa("CustomData"))]
    for k, _ in Counter(k for v in extras for k in v).most_common(MAX_VARIAVEIS_FLUXO):
        saida[f"Contato {k}"[:80]] = [_simples(v.get(k)) for v in extras]
    return saida


def _json(texto) -> dict:
    if not isinstance(texto, str):
        return {}
    try:
        valor = json.loads(texto)
    except ValueError:
        return {}
    return valor if isinstance(valor, dict) else {}


def _simples(valor):
    return json.dumps(valor, ensure_ascii=False) if isinstance(valor, (dict, list)) else valor


def r02_resumo_fila(ctx: Contexto) -> Relatorio:
    a = _marcar(ctx.atendimentos.assign(GrupoId=lambda x: cons.ou(x["GrupoId"], "SEM FILA")))
    g = a.groupby("GrupoId", dropna=False)
    df = pd.DataFrame({
        "Fila": g["Fila"].first(),
        "Volume Total": g.size(),
        "Contatos Únicos": g["TelefoneTratado"].nunique(),
        "Atendido por Agente": g["AtendidoPorAgente"].sum(),
        "Em Aberto": g["_aberto"].sum(),
        "WhatsApp/Chat": g["_whats"].sum(),
        "Outros Canais": g.size() - g["_whats"].sum(),
        "Tabulados": g["_tab"].sum(),
        "Aceites": g["_ace"].sum(),
        "Recusas": g["_rec"].sum(),
        "TMA Médio (s)": g["TMASeg"].agg(lambda s: _media_positiva(s)),
        "Tempo Médio em Fila (s)": g["TempoFilaSeg"].agg(lambda s: _media_positiva(s)),
    })
    ultima = ctx.ultima_atividade.groupby("GrupoId")["Ultima"].max()
    df["Última Data de Atendimento"] = pd.to_datetime(df.index.map(ultima))
    df["Fila"] = cons.ou(df["Fila"], "SEM FILA (BOT/AUTOATENDIMENTO)").where(df.index != "SEM FILA",
                                                                          "SEM FILA (BOT/AUTOATENDIMENTO)")
    df = df.rename_axis("Fila Id").reset_index().sort_values("Volume Total", ascending=False)
    return Relatorio(
        "R02", "R02 Resumo por Fila",
        "Volume, atendimento, conversão e tempos por fila (antigo Performance_por_Skill).",
        df,
        formulas=[
            F("Não Atendido por Agente", "={Volume Total}-{Atendido por Agente}", "int", apos="Atendido por Agente"),
            F("% Atendido por Agente", '=IFERROR({Atendido por Agente}/{Volume Total},"")', "pct",
              apos="Não Atendido por Agente"),
            F("% Conversão (Aceite/Atendido)", '=IFERROR({Aceites}/{Atendido por Agente},"")', "pct", apos="Recusas"),
            F("% Conversão (Aceite/Tabulado)", '=IFERROR({Aceites}/{Tabulados},"")', "pct",
              apos="% Conversão (Aceite/Atendido)"),
            F("TMA Médio (hh:mm:ss)", '=IF({TMA Médio (s)}="","",{TMA Médio (s)}/86400)', "dur", apos="TMA Médio (s)"),
            F("Dias sem Atendimento", DIAS_SEM_ATENDIMENTO, "int"),
        ],
        totais={c: "soma" for c in ("Volume Total", "Atendido por Agente", "Em Aberto", "WhatsApp/Chat",
                                    "Outros Canais", "Tabulados", "Aceites", "Recusas")}
        | {"Não Atendido por Agente": "formula", "% Atendido por Agente": "formula",
           "% Conversão (Aceite/Atendido)": "formula", "% Conversão (Aceite/Tabulado)": "formula"},
        formatos={"TMA Médio (s)": "int", "Tempo Médio em Fila (s)": "int"},
    )


def _media_positiva(s: pd.Series):
    v = pd.to_numeric(s, errors="coerce")
    v = v[v >= 0]
    return round(float(v.mean())) if len(v) else None


def r03_tempos_agente(ctx: Contexto) -> Relatorio:
    s = cons.garantir(ctx.repo.status_agentes(ctx.inicio, ctx.fim),
                      ["ColetadoUtc", "GrupoId", "AgenteId", "Disponivel", "Status"])
    base = ["Agente Id", "Agente", "Dia", "Primeiro Login (aprox.)", "Último Logout (aprox.)",
            "Fotos Logado", "Fotos Disponível", "Fotos em Pausa"]
    if s.empty:
        df = pd.DataFrame(columns=base)
    else:
        s["Local"] = pd.to_datetime(s["ColetadoUtc"]) - pd.Timedelta(hours=3)
        rank = {"AVAILABLE": 1, "PRE_PAUSE": 2, "PAUSE": 3}
        s["Rank"] = s["Status"].map(rank).fillna(4)
        s = s.groupby(["AgenteId", "Local"], as_index=False)["Rank"].min()   # agente em várias filas = 1 foto
        s = s[(s["Local"] >= pd.Timestamp(ctx.inicio)) & (s["Local"] < pd.Timestamp(ctx.fim))]
        s["Dia"] = s["Local"].dt.normalize()
        logado = s[s["Rank"] < 4]
        g = s.groupby(["AgenteId", "Dia"])
        df = pd.DataFrame({
            "Primeiro Login (aprox.)": logado.groupby(["AgenteId", "Dia"])["Local"].min(),
            "Último Logout (aprox.)": logado.groupby(["AgenteId", "Dia"])["Local"].max(),
            "Fotos Logado": g["Rank"].agg(lambda r: _contar(r < 4)),
            "Fotos Disponível": g["Rank"].agg(lambda r: _contar(r == 1)),
            "Fotos em Pausa": g["Rank"].agg(lambda r: _contar(r.isin([2, 3]))),
        }).reset_index().rename(columns={"AgenteId": "Agente Id"})
        df.insert(1, "Agente", df["Agente Id"].map(ctx.nomes_agentes))
        df = df[base].sort_values(["Dia", "Agente"])
    tempo = "{Fotos Logado}*{@IntervaloMin}/1440"
    return Relatorio(
        "R03", "R03 Tempos Agente", "Tempo logado, disponível e em pausa por agente e dia, a partir das fotos de "
        "status (aproximação: precisão = intervalo da coleta, aba Parametros).",
        df,
        formulas=[
            F("Tempo Logado", f"={tempo}", "dur"),
            F("Tempo Disponível", "={Fotos Disponível}*{@IntervaloMin}/1440", "dur"),
            F("Tempo em Pausa", "={Fotos em Pausa}*{@IntervaloMin}/1440", "dur"),
            F("% Pausa", '=IFERROR({Fotos em Pausa}/{Fotos Logado},"")', "pct"),
            F("Janela Login-Logout", '=IF({Primeiro Login (aprox.)}="","",{Último Logout (aprox.)}'
                                     '-{Primeiro Login (aprox.)}+{@IntervaloMin}/1440)', "dur"),
            F("Tempo Fora na Janela", '=IF({Janela Login-Logout}="","",MAX(0,{Janela Login-Logout}-{Tempo Logado}))',
              "dur"),
        ],
        totais={"Fotos Logado": "soma", "Fotos Disponível": "soma", "Fotos em Pausa": "soma",
                "Tempo Logado": "formula", "Tempo Disponível": "formula", "Tempo em Pausa": "formula",
                "% Pausa": "formula"},
        formatos={"Dia": "data", "Primeiro Login (aprox.)": "dt", "Último Logout (aprox.)": "dt",
                  "Fotos Logado": "int", "Fotos Disponível": "int", "Fotos em Pausa": "int"},
    )


def r05_performance_agente_fila(ctx: Contexto) -> Relatorio:
    d = ctx.atendimentos[ctx.atendimentos["AtendidoPorAgente"] == 1].copy()
    d["GrupoId"] = cons.ou(d["GrupoId"], "SEM FILA")
    d["Ace"] = d["GrupoTabulacao"].eq("ACEITE").astype(int)
    d["Rec"] = d["GrupoTabulacao"].eq("RECUSA").astype(int)
    g = d.groupby(["AgenteId", "GrupoId"])
    df = pd.DataFrame({
        "Agente": g["Agente"].first(), "Fila": g["Fila"].first(),
        "Volume Agente na Fila": g.size(), "Contatos Únicos": g["TelefoneTratado"].nunique(),
        "Aceites": g["Ace"].sum(), "Recusas": g["Rec"].sum(),
        "TMA Médio (s)": g["TMASeg"].agg(_media_positiva),
        "TMA com Outlier (>4h)": g["TMASeg"].agg(lambda s: "SIM" if (pd.to_numeric(s) > 14400).any() else "NÃO"),
    }).reset_index().rename(columns={"AgenteId": "Agente Id", "GrupoId": "Fila Id"})
    df["Volume Total da Fila"] = df["Fila Id"].map(d.groupby("GrupoId").size())
    df["Volume Total do Agente"] = df["Agente Id"].map(d.groupby("AgenteId").size())
    df["Aceites Totais da Fila"] = df["Fila Id"].map(d.groupby("GrupoId")["Ace"].sum())
    df["Aceites Totais Gerais"] = int(d["Ace"].sum())
    ordem = ["Agente Id", "Agente", "Fila Id", "Fila", "Volume Agente na Fila", "Volume Total da Fila",
             "Volume Total do Agente", "Contatos Únicos", "Aceites", "Recusas", "Aceites Totais da Fila",
             "Aceites Totais Gerais", "TMA Médio (s)", "TMA com Outlier (>4h)"]
    df = df[ordem].sort_values(["Agente", "Volume Agente na Fila"], ascending=[True, False])
    conv_ag = "{% Conversão do Agente na Fila}"
    conv_dem = "{% Conversão dos Demais Agentes}"
    return Relatorio(
        "R05", "R05 Performance Agente Fila", "Conversão do agente em cada fila comparada aos demais agentes da mesma "
        "fila (antigo Performance_do_Agente_Detalhado_Comparativa e Outliers). Filtre Status = Abaixo da Média.",
        df,
        formulas=[
            F("% do Volume da Fila", '=IFERROR({Volume Agente na Fila}/{Volume Total da Fila},"")', "pct",
              apos="Volume Total da Fila"),
            F("% Representativo Agente Fila", '=IFERROR({Volume Agente na Fila}/{Volume Total do Agente},"")', "pct",
              apos="Volume Total do Agente"),
            F("% Conversão do Agente na Fila", '=IFERROR({Aceites}/{Volume Agente na Fila},"")', "pct", apos="Recusas"),
            F("% Conversão dos Demais Agentes", '=IFERROR(({Aceites Totais da Fila}-{Aceites})/({Volume Total da Fila}'
              '-{Volume Agente na Fila}),"")', "pct", apos="% Conversão do Agente na Fila"),
            F("Gap de Conversão (pp)", f'=IF(OR({conv_ag}="",{conv_dem}=""),"",({conv_ag}-{conv_dem})*100)', "pp",
              apos="% Conversão dos Demais Agentes"),
            F("Status vs. Demais Agentes", f'=IF({{Volume Total da Fila}}-{{Volume Agente na Fila}}<=0,'
              f'"Sem Comparativo",IF({conv_ag}<{conv_dem},"Abaixo da Média",IF({conv_ag}>{conv_dem},'
              f'"Acima da Média","Na Média")))', apos="Gap de Conversão (pp)"),
            F("Confiabilidade da Amostra", '=IF({Volume Agente na Fila}<5,"Amostra Pequena (<5)","OK")',
              apos="Status vs. Demais Agentes"),
            F("% da Fila no Resultado Geral", '=IFERROR({Aceites Totais da Fila}/{Aceites Totais Gerais},"")', "pct",
              apos="Aceites Totais Gerais"),
            F("TMA Médio (hh:mm:ss)", '=IF({TMA Médio (s)}="","",{TMA Médio (s)}/86400)', "dur", apos="TMA Médio (s)"),
        ],
        totais={"Volume Agente na Fila": "soma", "Aceites": "soma", "Recusas": "soma",
                "% Conversão do Agente na Fila": "formula"},
        formatos={"TMA Médio (s)": "int"},
    )


def r14_performance_agente(ctx: Contexto) -> Relatorio:
    d = _marcar(ctx.atendimentos[ctx.atendimentos["AtendidoPorAgente"] == 1])
    g = d.groupby("AgenteId")
    df = pd.DataFrame({
        "Agente": g["Agente"].first(), "Atendido pelo Agente": g.size(),
        "Contatos Únicos": g["TelefoneTratado"].nunique(),
        "WhatsApp/Chat": g["_whats"].sum(), "Outros Canais": g.size() - g["_whats"].sum(),
        "Tabulados": g["_tab"].sum(), "Aceites": g["_ace"].sum(), "Recusas": g["_rec"].sum(),
        "Transferências": g["QtdTransferencias"].sum(), "TMA Médio (s)": g["TMASeg"].agg(_media_positiva),
    })
    ultima = ctx.ultima_atividade.groupby("AgenteId")["Ultima"].max()
    df["Última Data de Atendimento"] = pd.to_datetime(df.index.map(ultima))
    df = df.rename_axis("Agente Id").reset_index().sort_values("Atendido pelo Agente", ascending=False)
    return Relatorio(
        "R14", "R14 Performance Agente", "Volume, conversão, TMA e inatividade por agente (antigo Performance_Agente).",
        df,
        formulas=[
            F("% Conversão (Aceite/Atendido)", '=IFERROR({Aceites}/{Atendido pelo Agente},"")', "pct", apos="Recusas"),
            F("% Conversão (Aceite/Tabulado)", '=IFERROR({Aceites}/{Tabulados},"")', "pct",
              apos="% Conversão (Aceite/Atendido)"),
            F("TMA Médio (hh:mm:ss)", '=IF({TMA Médio (s)}="","",{TMA Médio (s)}/86400)', "dur", apos="TMA Médio (s)"),
            F("Dias sem Atendimento", DIAS_SEM_ATENDIMENTO, "int"),
        ],
        totais={c: "soma" for c in ("Atendido pelo Agente", "WhatsApp/Chat", "Outros Canais", "Tabulados", "Aceites",
                                    "Recusas", "Transferências")}
        | {"% Conversão (Aceite/Atendido)": "formula", "% Conversão (Aceite/Tabulado)": "formula"},
        formatos={"TMA Médio (s)": "int"},
    )


def r10_rastreabilidade_bot(ctx: Contexto) -> Relatorio:
    a = _marcar(ctx.atendimentos[ctx.atendimentos["TelefoneTratado"].notna()].sort_values("DataCriacao"))
    g = a.groupby("TelefoneTratado")
    recente = g.tail(1).set_index("TelefoneTratado")
    df = pd.DataFrame({
        "Qtde Total de Passagens": g.size(), "Qtde de Atendimentos Humanos": g["AtendidoPorAgente"].sum(),
        "Qtd WhatsApp/Chat": g["_whats"].sum(), "Qtd Outros Canais": g.size() - g["_whats"].sum(),
        "Última Passagem": g["DataCriacao"].max(),
    })
    df["Telefone de Entrada"] = recente["TelefoneContato"]
    df["Atendimento Humano Mais Recente"] = recente["AtendidoPorAgente"].map({1: "SIM", 0: "NÃO"})
    df["Situação Mais Recente"] = recente["SituacaoAtual"]
    df["Fila Mais Recente"] = recente["Fila"]
    df["Tabulação Mais Recente"] = recente["Tabulacao"]
    df = df.rename_axis("Telefone Tratado").reset_index().sort_values("Qtde Total de Passagens", ascending=False)
    return Relatorio(
        "R10", "R10 Rastreabilidade Bot", "Passagens por telefone, separando bot e atendimento humano "
        "(antigo Rastreabilidade_Gestão_Bot).",
        df,
        formulas=[
            F("Qtde Somente Bot", "={Qtde Total de Passagens}-{Qtde de Atendimentos Humanos}", "int",
              apos="Qtde de Atendimentos Humanos"),
            F("% Atendimento Humano", '=IFERROR({Qtde de Atendimentos Humanos}/{Qtde Total de Passagens},"")', "pct",
              apos="Qtde Somente Bot"),
        ],
        totais={"Qtde Total de Passagens": "soma", "Qtde de Atendimentos Humanos": "soma",
                "Qtde Somente Bot": "formula", "% Atendimento Humano": "formula",
                "Qtd WhatsApp/Chat": "soma", "Qtd Outros Canais": "soma"},
        formatos={"Telefone Tratado": "txt", "Telefone de Entrada": "txt"},
    )


def r13_jornada_telefone(ctx: Contexto) -> Relatorio:
    a = ctx.atendimentos[ctx.atendimentos["TelefoneTratado"].notna()].sort_values("DataCriacao")
    g = a.groupby("TelefoneTratado")
    humanos = a[a["AtendidoPorAgente"] == 1].groupby("TelefoneTratado")
    df = pd.DataFrame({
        "Qtde Total de Passagens": g.size(), "Qtde de Atendimentos Humanos": g["AtendidoPorAgente"].sum(),
        "Primeira Passagem": g["DataCriacao"].min(), "Última Passagem": g["DataCriacao"].max(),
    })
    df["1º Atendimento Humano"] = humanos["DataCriacao"].min()
    df["Último Atendimento Humano"] = humanos["DataCriacao"].max()
    df["Tabulação 1º Atend. Humano"] = humanos["Tabulacao"].first()
    df["Tabulação Últ. Atend. Humano"] = humanos["Tabulacao"].last()
    df = df.rename_axis("Telefone Tratado").reset_index().sort_values("Qtde Total de Passagens", ascending=False)
    return Relatorio(
        "R13", "R13 Jornada por Telefone", "Primeira e última passagem e primeiro/último atendimento humano por "
        "telefone (antigos Jornada de Atendimento, Jornada dos Leads e Localização Mês).",
        df,
        formulas=[F("Dias entre 1ª e Última Passagem", "={Última Passagem}-{Primeira Passagem}", "dec",
                    apos="Última Passagem")],
        totais={"Qtde Total de Passagens": "soma", "Qtde de Atendimentos Humanos": "soma"},
        formatos={"Telefone Tratado": "txt"},
    )


DIAS_SEMANA = ["1-Seg", "2-Ter", "3-Qua", "4-Qui", "5-Sex", "6-Sáb", "7-Dom"]


def r18_curva_trafego(ctx: Contexto) -> Relatorio:
    """Chegadas por fila, dia da semana e intervalo de 30 min: base para dimensionar a escala."""
    a = ctx.atendimentos.copy()
    colunas = ["Fila", "Dia da Semana", "Intervalo", "Dias no Período", "Volume", "Atendido por Agente",
               "TMA Médio (s)", "Tempo Médio em Fila (s)"]
    criado = pd.to_datetime(a["DataCriacao"], errors="coerce")
    a = a[criado.notna()].assign(_t=criado[criado.notna()])
    if a.empty:
        df = pd.DataFrame(columns=colunas)
    else:
        a["Fila"] = cons.ou(a["Fila"], "SEM FILA (BOT/AUTOATENDIMENTO)")
        a["Dia da Semana"] = a["_t"].dt.day_of_week.map(dict(enumerate(DIAS_SEMANA)))
        a["Intervalo"] = a["_t"].dt.floor("30min").dt.strftime("%H:%M")
        g = a.groupby(["Fila", "Dia da Semana", "Intervalo"])
        df = pd.DataFrame({
            "Volume": g.size(), "Atendido por Agente": g["AtendidoPorAgente"].sum(),
            "TMA Médio (s)": g["TMASeg"].agg(_media_positiva),
            "Tempo Médio em Fila (s)": g["TempoFilaSeg"].agg(_media_positiva),
        }).reset_index()
        dias = pd.date_range(ctx.inicio, ctx.fim - timedelta(days=1), freq="D")
        por_dia = pd.Series(dias.day_of_week).map(dict(enumerate(DIAS_SEMANA))).value_counts()
        df["Dias no Período"] = df["Dia da Semana"].map(por_dia).fillna(1).astype(int)
        df = df[colunas].sort_values(["Fila", "Dia da Semana", "Intervalo"])
    erlang = "{Carga (Erlang)}"
    return Relatorio(
        "R18", "R18 Curva de Trafego", "Chegadas de atendimento por fila, dia da semana e intervalo de 30 minutos, "
        "com volume médio, carga em Erlang e agentes necessários pela ocupação e simultaneidade da aba Parametros.",
        df,
        formulas=[
            F("Volume Médio por Dia", '=IFERROR({Volume}/{Dias no Período},"")', "dec", apos="Volume"),
            F("% do Volume da Fila", '=IFERROR({Volume}/SUMIFS({R18:Volume},{R18:Fila},{Fila}),"")', "pct",
              apos="Volume Médio por Dia"),
            F("Carga (Erlang)", '=IF(OR({Volume Médio por Dia}="",{TMA Médio (s)}=""),"",'
              '{Volume Médio por Dia}*{TMA Médio (s)}/1800)', "dec", apos="Tempo Médio em Fila (s)"),
            F("Agentes Necessários (aprox.)", f'=IF({erlang}="","",ROUNDUP({erlang}/({{@Ocupacao}}*'
              '{@Simultaneidade}),0))', "int", apos="Carga (Erlang)"),
        ],
        totais={"Volume": "soma", "Atendido por Agente": "soma", "Volume Médio por Dia": "soma"},
        formatos={"Dias no Período": "int", "Volume": "int", "Atendido por Agente": "int", "TMA Médio (s)": "int",
                  "Tempo Médio em Fila (s)": "int"},
    )


# =========================================================================== disparos
def r06_disparos_analitico(ctx: Contexto) -> Relatorio:
    classificar = cons.ClassificadorFalha(ctx.codigos_erro)
    d = ctx.disparos[["MessageId", "DataDisparo", "TipoDisparo", "NumeroFMU", "Destinatario", "TelefoneTratado",
                      "TemplateNome", "TemplateId", "JornadaNoTitulo", "JornadaExternalId", "ExternalId",
                      "StatusFinal"]]
    s = ctx.status_mensagens[["MessageId", "StatusCodigo", "StatusLocal", "StatusDescricao", "ErroCodigo",
                              "ErroMotivo", "ErroDetalhe", "BotaoTexto"]]
    e = d.merge(s, on="MessageId", how="inner")
    e["StatusLocal"] = pd.to_datetime(e["StatusLocal"])
    e = e.sort_values(["DataDisparo", "MessageId", "StatusLocal"])
    falha = e["StatusCodigo"].isin(cons.FALHAS)
    e["MotivoFalha"] = [classificar(c, m, t)[0] if f else None
                        for c, m, t, f in zip(e["ErroCodigo"], e["ErroMotivo"], e["ErroDetalhe"], falha, strict=True)]
    df = pd.DataFrame({
        "Message Id": e["MessageId"], "Data Disparo": pd.to_datetime(e["DataDisparo"]),
        "Tipo Disparo": e["TipoDisparo"], "Número FMU": e["NumeroFMU"], "Telefone Destino": e["Destinatario"],
        "Telefone Tratado": e["TelefoneTratado"], "Template": cons.ou(e["TemplateNome"], e["TemplateId"]),
        "Jornada Nó": e["JornadaNoTitulo"], "Jornada External Id": e["JornadaExternalId"],
        "External Id": e["ExternalId"], "Evento": e["StatusCodigo"], "Data Evento": e["StatusLocal"],
        "Descrição Evento": e["StatusDescricao"], "Erro Código": e["ErroCodigo"],
        "Erro Detalhe": cons.ou(e["ErroDetalhe"], e["ErroMotivo"]), "Motivo Falha": e["MotivoFalha"],
        "Botão Clicado": e["BotaoTexto"], "Status Final": e["StatusFinal"],
    })
    return Relatorio(
        "R06", "R06 Disparos Analitico", "Um evento de status por linha (SENT, DELIVERED, READ, falhas) de cada "
        "disparo do período (antigos Query_de_Disparos_HSM e Rastreabilidade por telefone: filtre o telefone).",
        df,
        formulas=[F("Minutos após Disparo", '=IF(OR({Data Evento}="",{Data Disparo}=""),"",'
                    '({Data Evento}-{Data Disparo})*1440)', "dec", apos="Data Evento")],
        totais={"Message Id": "contagem"},
        formatos={"Telefone Destino": "txt", "Telefone Tratado": "txt", "Número FMU": "txt"},
    )


def r07_retorno_disparo(ctx: Contexto) -> Relatorio:
    d = ctx.disparos[ctx.disparos["TelefoneTratado"].notna() & ctx.disparos["DataDisparo"].notna()].copy()
    a = ctx.atendimentos_todos[ctx.atendimentos_todos["TelefoneTratado"].notna()
                               & ctx.atendimentos_todos["DataCriacao"].notna()]
    # Mesmo tipo dos dois lados: disparos e atendimentos vêm de fontes diferentes (webhook x tickets)
    d = d.assign(DataDisparo=pd.to_datetime(d["DataDisparo"]).astype("datetime64[ns]"),
                 TelefoneTratado=d["TelefoneTratado"].astype(object))
    a = a.assign(DataCriacao=pd.to_datetime(a["DataCriacao"]).astype("datetime64[ns]"),
                 TelefoneTratado=a["TelefoneTratado"].astype(object)).sort_values("DataCriacao")
    juntos = pd.merge_asof(
        d.sort_values("DataDisparo"), a[["TelefoneTratado", "DataCriacao", "ConversaId", "Fila", "Agente",
                                         "AtendidoPorAgente", "Tabulacao", "GrupoTabulacao"]],
        left_on="DataDisparo", right_on="DataCriacao", by="TelefoneTratado", direction="forward",
        tolerance=pd.Timedelta(hours=ctx.janela_horas))
    df = pd.DataFrame({
        "Message Id": juntos["MessageId"], "Data Disparo": juntos["DataDisparo"], "Tipo Disparo": juntos["TipoDisparo"],
        "Template": cons.ou(juntos["TemplateNome"], juntos["TemplateId"]), "Jornada Nó": juntos["JornadaNoTitulo"],
        "Telefone Tratado": juntos["TelefoneTratado"], "Status Final Disparo": juntos["StatusFinal"],
        "Data Retorno": juntos["DataCriacao"], "Conversa Id": juntos["ConversaId"], "Fila": juntos["Fila"],
        "Agente": juntos["Agente"],
        "Atendido por Agente": juntos["AtendidoPorAgente"].map({1: "SIM", 0: "NÃO"}),
        "Tabulação": juntos["Tabulacao"], "Grupo da Tabulação": juntos["GrupoTabulacao"],
    })
    return Relatorio(
        "R07", "R07 Retorno do Disparo", "Para cada disparo, o primeiro atendimento do mesmo telefone dentro da "
        "janela de horas (aba Parametros), com fila e tabulação (antigo Disparos_Payload).",
        df,
        formulas=[
            F("Teve Retorno?", '=IF({Data Retorno}="","NÃO",IF(({Data Retorno}-{Data Disparo})*24<={@JanelaHoras},'
              '"SIM","NÃO"))', apos="Status Final Disparo"),
            F("Minutos até Retorno", '=IF({Data Retorno}="","",({Data Retorno}-{Data Disparo})*1440)', "dec",
              apos="Data Retorno"),
        ],
        totais={"Message Id": "contagem", "Teve Retorno?": "=SIM"},
        formatos={"Telefone Tratado": "txt"},
    )


def r09_falhas_hsm(ctx: Contexto) -> Relatorio:
    d = ctx.disparos[ctx.disparos["StatusFinal"] == "FAILED"].sort_values("FalhaLocal", ascending=False)
    df = pd.DataFrame({
        "MESSAGE_ID": d["MessageId"], "TELEFONE_DESTINO": d["Destinatario"], "TELEFONE_TRATADO": d["TelefoneTratado"],
        "TELEFONE_DISPARO": d["NumeroFMU"],
        "CAMPANHA": cons.ou(d["JornadaNoTitulo"], d["TemplateNome"], d["TemplateId"]),
        "MAILING": cons.ou(d["JornadaExternalId"], d["ExternalId"]),
        "DATA_ENVIO": pd.to_datetime(d["DataDisparo"]), "DATA_FALHA": pd.to_datetime(d["FalhaLocal"]),
        "TIPO_DISPARO": d["TipoDisparo"], "STATUS_ZENVIA": d["FalhaStatusCodigo"], "CODIGO_ERRO": d["ErroCodigo"],
        "MOTIVO_FALHA": d["MotivoFalha"], "ACAO_SUGERIDA": d["AcaoSugerida"],
        "DETALHE_COMPLETO": [" | ".join(str(x) for x in (m, t) if isinstance(x, str) and x)
                             for m, t in zip(d["ErroMotivo"], d["ErroDetalhe"], strict=True)],
    })
    return Relatorio(
        "R09", "R09 Falhas HSM", "Disparos que falharam, com código Meta, motivo e ação sugerida "
        "(antigo Query_de_Detalhamento_de_Disparos_Falied).",
        df,
        formulas=[F("MINUTOS_ATE_FALHA", '=IF({DATA_FALHA}="","",({DATA_FALHA}-{DATA_ENVIO})*1440)', "dec",
                    apos="DATA_FALHA")],
        totais={"MESSAGE_ID": "contagem"},
        formatos={"TELEFONE_DESTINO": "txt", "TELEFONE_TRATADO": "txt", "TELEFONE_DISPARO": "txt"},
    )


def _por_telefone(d: pd.DataFrame) -> pd.core.groupby.DataFrameGroupBy:
    return _marcar(d).assign(Tel=cons.ou(d["TelefoneTratado"], d["Destinatario"])).groupby("Tel")


def r11_disparos_por_telefone(ctx: Contexto) -> Relatorio:
    g = _por_telefone(ctx.disparos)
    df = pd.DataFrame({
        "Disparos": g.size(), "Sent": g["SentLocal"].count(), "Delivered": g["DeliveredLocal"].count(),
        "Read": g["ReadLocal"].count(), "Clicked": g["ClickedLocal"].count(), "Failed": g["_falhou"].sum(),
    }).rename_axis("Nro de telefone do Candidato").reset_index().sort_values(["Failed", "Disparos"], ascending=False)
    return Relatorio(
        "R11", "R11 Disparos por Telefone", "Funil de entrega por telefone; Disparos equivale ao CommSent da COMM "
        "(antigo Resumo_disparo_de_HSM_Contato).",
        df,
        formulas=[
            F("% Entrega", '=IFERROR({Delivered}/{Disparos},"")', "pct"),
            F("% Leitura (sobre entregues)", '=IFERROR({Read}/{Delivered},"")', "pct"),
            F("% Falha", '=IFERROR({Failed}/{Disparos},"")', "pct"),
        ],
        totais={c: "soma" for c in ("Disparos", "Sent", "Delivered", "Read", "Clicked", "Failed")}
        | {"% Entrega": "formula", "% Leitura (sobre entregues)": "formula", "% Falha": "formula"},
        formatos={"Nro de telefone do Candidato": "txt"},
    )


def r12_double_check_24h(ctx: Contexto) -> Relatorio:
    d = ctx.disparos.sort_values("DataDisparo")
    g = _por_telefone(d)
    recente = d.assign(Tel=cons.ou(d["TelefoneTratado"], d["Destinatario"])).groupby("Tel").tail(1).set_index("Tel")
    df = pd.DataFrame({
        "Disparos": g.size(), "Sent": g["SentLocal"].count(), "Delivered": g["DeliveredLocal"].count(),
        "Read": g["ReadLocal"].count(), "Failed": g["_falhou"].sum(),
        "Data Disparo Mais Recente": pd.to_datetime(g["DataDisparo"].max()),
    })
    df["Número FMU Mais Recente"] = recente["NumeroFMU"]
    df["Template Mais Recente"] = cons.ou(recente["TemplateNome"], recente["TemplateId"])
    df["Jornada Mais Recente"] = recente["JornadaNoTitulo"]
    regua = g["_regua"].sum()
    df["Régua Automática"] = np.where(regua > 0, "SIM", "NÃO")
    df["Disparo Manual"] = np.where(regua < g.size(), "SIM", "NÃO")
    df = df.rename_axis("Telefone").reset_index().sort_values("Disparos", ascending=False)
    return Relatorio(
        "R12", "R12 Double Check 24h", "Disparos por telefone e se já pode receber novo disparo; a regra de 24 h usa "
        "a hora em que a planilha é aberta (antigo Query_de_Reastreabilidade_dos_Contatos_II).",
        df,
        formulas=[
            F("Horas desde o Último Disparo", "=(NOW()-{Data Disparo Mais Recente})*24", "dec",
              apos="Data Disparo Mais Recente"),
            F("Status Disparo 24h", '=IF({Horas desde o Último Disparo}<24,"NÃO PODE DISPARAR - dentro das 24h",'
              '"PODE DISPARAR")', apos="Horas desde o Último Disparo"),
        ],
        totais={"Disparos": "soma", "Sent": "soma", "Delivered": "soma", "Read": "soma", "Failed": "soma"},
        formatos={"Telefone": "txt", "Número FMU Mais Recente": "txt"},
    )


def r15_conferencia_volume(ctx: Contexto) -> Relatorio:
    of = cons.garantir(ctx.repo.relatorio_mensagem(ctx.inicio, ctx.fim),
                       ["DataRef", "Canal", "TotalEntrada", "TotalSaida"])
    of = of.assign(Data=pd.to_datetime(of["DataRef"]), Canal=of["Canal"].astype(str).str.lower())
    of = ctx._no_periodo(of, "Data").groupby(["Data", "Canal"])[["TotalSaida", "TotalEntrada"]].sum()
    d = ctx.disparos.assign(Data=pd.to_datetime(ctx.disparos["DataDisparo"]).dt.normalize(),
                            Canal=ctx.disparos["Canal"].astype(str).str.lower())
    wh = d.groupby(["Data", "Canal"]).size().rename("Disparos Registrados")
    df = of.join(wh, how="outer").reset_index().rename(columns={
        "TotalSaida": "Saída Oficial Zenvia", "TotalEntrada": "Entrada Oficial Zenvia"}).sort_values(["Data", "Canal"])
    df = df[["Data", "Canal", "Saída Oficial Zenvia", "Entrada Oficial Zenvia", "Disparos Registrados"]]
    return Relatorio(
        "R15", "R15 Conferencia Volume", "Total oficial de mensagens da Zenvia comparado aos disparos registrados "
        "(relatório de envio importado ou webhook). Diferença alta = faltou importar relatório ou webhook fora do ar.",
        df,
        formulas=[
            F("Diferença", "=N({Saída Oficial Zenvia})-N({Disparos Registrados})", "int"),
            F("% Cobertura", '=IFERROR(N({Disparos Registrados})/{Saída Oficial Zenvia},"")', "pct"),
        ],
        totais={"Saída Oficial Zenvia": "soma", "Entrada Oficial Zenvia": "soma", "Disparos Registrados": "soma",
                "Diferença": "formula", "% Cobertura": "formula"},
        formatos={"Data": "data", "Saída Oficial Zenvia": "int", "Entrada Oficial Zenvia": "int",
                  "Disparos Registrados": "int"},
    )


# =========================================================================== tickets
def r16_tickets(ctx: Contexto) -> Relatorio:
    t = cons.garantir(ctx.tickets_todos, [
        "TicketId", "CriadoEm", "Origem", "Assunto", "Equipe", "DonoId", "Categoria", "Servico", "Urgencia", "Status",
        "StatusTipo", "Justificativa", "SlaPolitica", "PrazoPrimeiraResposta", "PrimeiraRespostaReal", "PrazoSolucao",
        "ResolvidoEm", "FechadoEm", "ReabertoEm", "QtdMudancasStatus", "QtdTrocasDono"])
    for c in ("CriadoEm", "PrazoPrimeiraResposta", "PrimeiraRespostaReal", "PrazoSolucao", "ResolvidoEm",
              "FechadoEm", "ReabertoEm"):
        t[c] = pd.to_datetime(t[c], errors="coerce")
    t = ctx._no_periodo(t, "CriadoEm").sort_values("CriadoEm")
    ajustes = _ajustes_tabulacao(ctx)
    concluido = t["StatusTipo"].isin(["RESOLVED", "CLOSED", "CANCELED"]) | t["ResolvidoEm"].notna() | \
        t["FechadoEm"].notna()
    tabulado = t["Servico"].notna() & t["Servico"].astype(str).str.strip().ne("")
    ch = _chat_por_ticket(ctx)
    resposta_chat = t["TicketId"].astype(str).map(ch["PrimeiraResposta"]) if not ch.empty else pd.Series(
        pd.NaT, index=t.index)
    primeira = t["PrimeiraRespostaReal"].fillna(pd.to_datetime(resposta_chat, errors="coerce"))
    df = pd.DataFrame({
        "Ticket Id": t["TicketId"], "Criado Em": t["CriadoEm"], "Origem": t["Origem"], "Assunto": t["Assunto"],
        "Equipe": cons.ou(t["Equipe"], "SEM EQUIPE"),
        "Dono": cons.ou(t["DonoId"].map(ctx.nomes_agentes), t["DonoId"], "SEM DONO"),
        "Categoria": t["Categoria"], "Serviço": t["Servico"],
        "Grupo da Tabulação": [cons.classificar_tabulacao(v, ajustes) for v in t["Servico"]],
        "Situação": np.select([concluido, tabulado], ["ENCERRADO", "TABULADO SEM ENCERRAR"], "EM ABERTO"),
        "Urgência": t["Urgencia"], "Status": t["Status"],
        "Status Tipo": t["StatusTipo"], "Justificativa": t["Justificativa"], "Política SLA": t["SlaPolitica"],
        "Prazo 1ª Resposta": t["PrazoPrimeiraResposta"], "Primeira Resposta Em": primeira,
        "Origem 1ª Resposta": np.where(t["PrimeiraRespostaReal"].notna(), "Ticket",
                                       np.where(primeira.notna(), "Zenvia Chat", "")),
        "Prazo Solução": t["PrazoSolucao"], "Concluído Em": t["ResolvidoEm"].fillna(t["FechadoEm"]),
        "Reaberto Em": t["ReabertoEm"], "Mudanças de Status": t["QtdMudancasStatus"],
        "Trocas de Dono": t["QtdTrocasDono"],
    })
    chave = t["TicketId"].astype(str)
    df["Protocolos no Chat"] = chave.map(ch["Protocolos"]).fillna(0).astype(int) if not ch.empty else 0
    df["Departamento (Chat)"] = chave.map(ch["Departamento"]) if not ch.empty else None
    df["Agente (Chat)"] = chave.map(ch["Agente"]) if not ch.empty else None
    return Relatorio(
        "R16", "R16 Tickets", "Base de TABULAÇÃO: um ticket por linha, com Serviço (tabulação), grupo, situação, SLA "
        "e o contexto do Zenvia Chat (departamento, agente, protocolos). Os status de SLA são fórmulas: tickets em "
        "aberto mudam de situação conforme o horário em que a planilha é aberta.",
        df,
        formulas=[
            F("1ª Resposta (min)", '=IF({Primeira Resposta Em}="","",({Primeira Resposta Em}-{Criado Em})*1440)', "dec",
              apos="Primeira Resposta Em"),
            F("SLA 1ª Resposta", '=IF({Prazo 1ª Resposta}="","SEM SLA",IF({Primeira Resposta Em}="",IF(NOW()>'
              '{Prazo 1ª Resposta},"VENCIDO SEM RESPOSTA","AGUARDANDO"),IF({Primeira Resposta Em}<='
              '{Prazo 1ª Resposta},"NO PRAZO","FORA DO PRAZO")))', apos="1ª Resposta (min)"),
            F("Horas até Concluir", '=IF({Concluído Em}="","",({Concluído Em}-{Criado Em})*24)', "dec",
              apos="Concluído Em"),
            F("SLA Solução", '=IF({Prazo Solução}="","SEM SLA",IF({Concluído Em}="",IF(NOW()>{Prazo Solução},'
              '"VENCIDO EM ABERTO","EM ABERTO NO PRAZO"),IF({Concluído Em}<={Prazo Solução},"NO PRAZO",'
              '"FORA DO PRAZO")))', apos="Horas até Concluir"),
            F("Reaberto", '=IF({Reaberto Em}="","NÃO","SIM")', apos="Reaberto Em"),
        ],
        totais={"Ticket Id": "contagem", "Mudanças de Status": "soma", "Trocas de Dono": "soma"},
        formatos={"Mudanças de Status": "int", "Trocas de Dono": "int"},
    )


def _ajustes_tabulacao(ctx: Contexto) -> dict:
    m = cons.garantir(ctx.repo.tabela("zv.MotivoEncerramento"), ["GrupoId", "Chave", "GrupoTabulacao"])
    m = m[m["GrupoId"].eq("TICKET") & m["GrupoTabulacao"].notna()]
    return dict(zip(m["Chave"], m["GrupoTabulacao"], strict=True))


def _chat_por_ticket(ctx: Contexto) -> pd.DataFrame:
    """Por ticket: quantos protocolos do Zenvia Chat, departamento e agente do mais recente e 1ª resposta."""
    c = cons.garantir(ctx.chat_todos, ["TicketId", "CriadoEm", "DepartamentoNome", "AgenteNome",
                                       "PrimeiraRespostaSeg"])
    c = c[c["TicketId"].notna()].copy()
    if c.empty:
        return pd.DataFrame()
    c["TicketId"] = c["TicketId"].astype(str)
    c["CriadoEm"] = pd.to_datetime(c["CriadoEm"], errors="coerce")
    c["Resposta"] = c["CriadoEm"] + pd.to_timedelta(pd.to_numeric(c["PrimeiraRespostaSeg"], errors="coerce"), unit="s")
    c = c.sort_values("CriadoEm")
    g = c.groupby("TicketId")
    return pd.DataFrame({"Protocolos": g.size(), "Departamento": g["DepartamentoNome"].last(),
                         "Agente": g["AgenteNome"].last(), "PrimeiraResposta": g["Resposta"].min()})


GRUPOS_R17 = [("Aceites", "ACEITE"), ("Recusas", "RECUSA"), ("Agendamentos", "AGENDAMENTO"),
              ("Improdutivas", "IMPRODUTIVA NEGOCIO"), ("Abandonos", "ABANDONO"), ("Alunos", "ALUNO")]


def r17_tickets_resumo(ctx: Contexto, r16: Relatorio) -> Relatorio:
    """Linhas = equipe x dono; todas as métricas são COUNTIFS/AVERAGEIFS sobre a aba R16."""
    pares = r16.dados[["Equipe", "Dono"]].drop_duplicates().sort_values(["Equipe", "Dono"])
    chave = "{R16:Equipe},{Equipe},{R16:Dono},{Dono}"

    def contar(coluna: str, valor: str) -> str:
        return f'COUNTIFS({chave},{{R16:{coluna}}},"{valor}")'

    no_prazo_1a = contar("SLA 1ª Resposta", "NO PRAZO")
    medidos_1a = "+".join(contar("SLA 1ª Resposta", v) for v in ("NO PRAZO", "FORA DO PRAZO", "VENCIDO SEM RESPOSTA"))
    no_prazo_sol = contar("SLA Solução", "NO PRAZO")
    medidos_sol = "+".join(contar("SLA Solução", v) for v in ("NO PRAZO", "FORA DO PRAZO", "VENCIDO EM ABERTO"))
    return Relatorio(
        "R17", "R17 Tickets Resumo", "Base de TABULAÇÃO: tickets por equipe e dono com SLA, Aceites, Recusas e demais "
        "grupos, tudo por fórmula sobre a aba R16 (filtrar ou corrigir a R16 atualiza este resumo).",
        pares.reset_index(drop=True),
        formulas=[
            F("Abertos no Período", f"=COUNTIFS({chave})", "int"),
            F("Concluídos", f"={contar('Status Tipo', 'RESOLVED')}+{contar('Status Tipo', 'CLOSED')}", "int"),
            F("Cancelados", f"={contar('Status Tipo', 'CANCELED')}", "int"),
            F("Em Aberto", "={Abertos no Período}-{Concluídos}-{Cancelados}", "int"),
            F("Reabertos", f"={contar('Reaberto', 'SIM')}", "int"),
            F("1ª Resposta Média (min)", f'=IFERROR(AVERAGEIFS({{R16:1ª Resposta (min)}},{chave}),"")', "dec"),
            F("Horas Médias até Concluir", f'=IFERROR(AVERAGEIFS({{R16:Horas até Concluir}},{chave}),"")', "dec"),
            F("% 1ª Resposta no Prazo", f'=IFERROR({no_prazo_1a}/({medidos_1a}),"")', "pct"),
            F("% Solução no Prazo", f'=IFERROR({no_prazo_sol}/({medidos_sol}),"")', "pct"),
            F("Vencidos em Aberto", f"={contar('SLA Solução', 'VENCIDO EM ABERTO')}", "int"),
            # Tabulação (o ticket é a fonte oficial da tabulação na FMU)
            F("Tabulados", f"={contar('Grupo da Tabulação', '?*')}", "int"),
            F("Tabulados sem Encerrar", f"={contar('Situação', 'TABULADO SEM ENCERRAR')}", "int"),
            *[F(nome, f"={contar('Grupo da Tabulação', grupo)}", "int") for nome, grupo in GRUPOS_R17],
            F("% Conversão (Aceite/Tabulado)", '=IFERROR({Aceites}/{Tabulados},"")', "pct"),
            F("% Conversão Produtiva", '=IFERROR({Aceites}/({Aceites}+{Recusas}+{Agendamentos}),"")', "pct"),
            F("% Improdutivo", '=IFERROR(({Improdutivas}+{Abandonos}+{Alunos})/{Tabulados},"")', "pct"),
            F("% Tabulado sem Encerrar", '=IFERROR({Tabulados sem Encerrar}/{Tabulados},"")', "pct"),
        ],
        totais={c: "soma" for c in ("Abertos no Período", "Concluídos", "Cancelados", "Em Aberto", "Reabertos",
                                    "Vencidos em Aberto", "Tabulados", "Tabulados sem Encerrar",
                                    *[n for n, _ in GRUPOS_R17])}
        | {c: "formula" for c in ("% Conversão (Aceite/Tabulado)", "% Conversão Produtiva", "% Improdutivo",
                                 "% Tabulado sem Encerrar")},
    )


# =========================================================================== diagnóstico
def r00_diagnostico(ctx: Contexto) -> Relatorio:
    """O que veio de cada fonte no período e, quando vem vazio, por quê e o que fazer."""
    n = ctx.repo.contagens(ctx.inicio, ctx.fim)
    a = ctx.atendimentos                      # decide a fonte (tickets ou conversas)
    donos = set(a["AgenteId"].dropna().astype(str))
    sem_nome = sorted(d for d in donos if pd.isna(ctx.nomes_agentes.get(d)))
    tab = a[a["GrupoTabulacao"].isna() & a["Tabulacao"].notna() & ~a["Tabulacao"].eq("SEM TABULAÇÃO")]
    sem_grupo = tab["Tabulacao"].value_counts()
    linhas = [
        ("Atendimentos usados nos relatórios", len(a), f"Fonte: {ctx.fonte_usada}",
         "R01, R02, R05, R10, R13, R14 usam esta fonte." if len(a) else
         "Marque 'Buscar dados novos na Zenvia' e gere de novo."),
        ("Atendimentos do Zenvia Chat (API de Dados)", n.get("chat", 0),
         "OK" if n.get("chat") else ("Sem token" if not ctx.chat_configurado else "Vazio"),
         "" if n.get("chat") else
         ("Só se a FMU atende pelo Zenvia Chat (zchat-admin.zenvia.com): gere o token em Configurações > "
          "Integrações > API e informe em Configurações do programa." if not ctx.chat_configurado else
          "Token informado, mas nada no período. Confira se o atendimento é feito no Zenvia Chat.")),
        ("Tickets (API /tickets)", n["tickets"], "OK" if n["tickets"] else "Vazio",
         "" if n["tickets"] else "Marque 'Buscar dados novos na Zenvia' e gere de novo."),
        ("Contatos dos tickets com telefone", n["contatos_com_telefone"],
         f"{n['contatos_com_telefone']} de {n['contatos_total']} candidatos",
         "" if n["contatos_com_telefone"] >= n["contatos_total"] else
         "Telefone vem do cadastro do contato na Zenvia; sem ele, o atendimento não entra nos relatórios "
         "por telefone (R07, R10, R13)."),
        ("Agentes com nome", len(donos) - len(sem_nome), f"{len(donos) - len(sem_nome)} de {len(donos)} agentes",
         "" if not sem_nome else "A API de tickets traz só o código do agente. Preencha os nomes uma vez em "
         "Configurações > Nomes dos agentes (arquivo dados\\nomes_agentes.csv)."),
        ("Tabulações sem grupo (aceite/recusa...)", int(sem_grupo.sum()),
         ", ".join(f"{k} ({v})" for k, v in sem_grupo.head(8).items()) or "OK",
         "Os grupos vêm de uma sugestão automática pelos grupos da COMM. Confira e corrija em Configurações > "
         "Tabulações (arquivo dados\\tabulacoes.csv)." if ctx.fonte_usada == "Tickets" else
         "" if sem_grupo.empty else "Não entram em Aceites/Recusas."),
        ("Tickets tabulados sem encerrar", n.get("tabulados_sem_encerrar", 0), "Informativo",
         "" if not n.get("tabulados_sem_encerrar") else "A equipe registra a tabulação mas não resolve o ticket. "
         "Aparecem como 'TABULADO SEM ENCERRAR'; o TMA conta até o encerramento e fica vazio para eles."),
        ("Status dos disparos HSM (relatório de envio ou webhook)", n["status_hsm"],
         "OK" if n["status_hsm"] else "Vazio",
         "" if n["status_hsm"] else "A API não devolve o status de cada HSM por consulta. Sem ele, R06, R07, R09, "
         "R11 e R12 ficam vazios. Sem TI: na Zenvia, Analytics > Disparo de mensagens > Desempenho dos disparos > "
         "Exportar; baixe em Disparo de mensagens > Relatórios e use Configurações > Disparos (relatório da "
         "Zenvia). Automático: ligar os webhooks (README)."),
        ("Volume oficial de mensagens enviadas", n["volume_oficial"], "OK" if n["volume_oficial"] else "Vazio",
         "R15. Compare com os disparos via webhook."),
        ("Conversas (API /conversations)", n["conversas_api"], "Informativo",
         "" if n["conversas_api"] else "A conta não devolveu conversas por esta API; o atendimento vem dos tickets."),
        ("Sessões de fluxo do bot", n["fluxos"], "Informativo", ""),
        ("Fotos de status dos agentes", n["fotos_agentes"], "OK" if n["fotos_agentes"] else "Vazio",
         "" if n["fotos_agentes"] else "R03 (login/pausa) precisa da coleta a cada 5 min ligada no agendador "
         "(agendamento_windows.bat). Não dá para recuperar o passado."),
    ]
    df = pd.DataFrame(linhas, columns=["Fonte de dados", "No período", "Situação", "O que fazer"])
    return Relatorio("R00", "R00 Diagnostico", "O que veio de cada fonte no período e o que fazer quando vem vazio.",
                     df, formatos={"No período": "int"})


# =========================================================================== registro
CATALOGO: dict[str, Callable[[Contexto], Relatorio]] = {
    "R01": r01_historico, "R02": r02_resumo_fila, "R03": r03_tempos_agente, "R05": r05_performance_agente_fila,
    "R06": r06_disparos_analitico, "R07": r07_retorno_disparo, "R09": r09_falhas_hsm,
    "R10": r10_rastreabilidade_bot, "R11": r11_disparos_por_telefone, "R12": r12_double_check_24h,
    "R13": r13_jornada_telefone, "R14": r14_performance_agente, "R15": r15_conferencia_volume, "R16": r16_tickets,
    "R18": r18_curva_trafego,
}
TODOS = sorted([*CATALOGO, "R17"])


def gerar(ctx: Contexto, codigos: list[str] | None = None) -> list[Relatorio]:
    pedidos = [c.upper() for c in (codigos or TODOS)]
    desconhecidos = set(pedidos) - set(TODOS)
    if desconhecidos:
        raise ValueError(f"relatórios inexistentes: {sorted(desconhecidos)}; disponíveis: {', '.join(TODOS)}")
    if "R17" in pedidos and "R16" not in pedidos:
        pedidos.append("R16")  # R17 é calculado por fórmula sobre a aba da R16
    saida: dict[str, Relatorio] = {}
    for codigo in sorted(set(pedidos)):
        if codigo == "R17":
            continue
        log.info("gerando %s", codigo)
        saida[codigo] = CATALOGO[codigo](ctx)
    if "R17" in pedidos:
        saida["R17"] = r17_tickets_resumo(ctx, saida["R16"])
    relatorios = [saida[c] for c in sorted(saida)]
    diagnostico = r00_diagnostico(ctx)          # sempre: explica o que veio e o que ficou vazio
    return [diagnostico, glossario.gerar([diagnostico, *relatorios]), *relatorios]

