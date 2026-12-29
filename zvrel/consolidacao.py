"""Consolidação em pandas (substitui as views zv.vw_Disparo e zv.vw_Atendimento).

- disparos():     1 linha por mensagem enviada, com o primeiro horário de cada status,
                  status final, código de erro e motivo da falha.
- atendimentos(): 1 linha por ciclo de conversa. Uma conversa retomada depois de encerrada
                  abre um novo ciclo; cada CLOSED fecha o ciclo corrente.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from zvrel import telefone

COLS_STATUS = ["EventoId", "TipoEvento", "MessageId", "ExternalId", "Canal", "Remetente", "Destinatario",
               "Direcao", "StatusCodigo", "StatusDescricao", "StatusUtc", "StatusLocal", "ErroCodigo",
               "ErroMotivo", "ErroDetalhe", "BotaoTexto", "JornadaId", "JornadaVersaoTag", "JornadaExecucaoId",
               "JornadaExternalId", "JornadaNoTitulo", "ContatoId"]
COLS_CONVERSA = ["EventoId", "ConversaId", "Status", "StatusUtc", "StatusLocal", "Canal", "Remetente",
                 "Destinatario", "ContatoId", "GrupoId", "UsuarioId", "CriadaLocal", "MotivoChave", "MotivoNome",
                 "EncerradoPorTipo", "EncerradoPorId", "NovoUsuarioId", "NovoGrupoId"]
FALHAS = ("REJECTED", "NOT_DELIVERED")
DISTRIBUIDA = ("CONVERSATION_DISTRIBUTED_TO_USER", "CONVERSATION_CLAIMED")


def ou(serie: pd.Series, *alternativas) -> pd.Series:
    """Primeiro valor não nulo (COALESCE). Trabalha como texto para não depender do tipo que o pandas
    deu a uma coluna toda vazia (float), o que o pandas 3 deixou de aceitar no fillna."""
    resultado = serie.astype(object)
    for alt in alternativas:
        resultado = resultado.where(resultado.notna(), alt.astype(object) if isinstance(alt, pd.Series) else alt)
    return resultado


def garantir(df: pd.DataFrame | None, colunas: list[str]) -> pd.DataFrame:
    df = pd.DataFrame(columns=colunas) if df is None else df.copy()
    for c in colunas:
        if c not in df.columns:
            df[c] = None
    return df


def _datas(df: pd.DataFrame, colunas: list[str]) -> pd.DataFrame:
    for c in colunas:
        if c in df.columns:
            df[c] = pd.to_datetime(df[c], errors="coerce")
    return df


def _telefones(serie: pd.Series) -> pd.DataFrame:
    tratados = [telefone.tratar(None if pd.isna(v) else str(v)) for v in serie]
    return pd.DataFrame(tratados, columns=["TelefoneTratado", "TelefoneStatus"], index=serie.index)


def _nulo(valor: object) -> bool:
    return valor is None or (isinstance(valor, float) and np.isnan(valor)) or valor is pd.NaT


# --------------------------------------------------------------------------- falhas
class ClassificadorFalha:
    """Motivo e ação sugerida da falha, pelo código Meta (zv.CodigoErro) ou pelo texto do erro.

    Montado uma vez por execução, com cache: a mesma combinação de erro se repete milhares de vezes.
    """

    def __init__(self, codigos: pd.DataFrame | None):
        c = garantir(codigos, ["Codigo", "Motivo", "Acao"]).dropna(subset=["Codigo"])
        self._por_codigo = {str(k): (m, None if _nulo(a) else a)
                            for k, m, a in zip(c["Codigo"], c["Motivo"], c["Acao"], strict=True)}
        self._cache: dict[tuple, tuple[str, str | None]] = {}

    def __call__(self, codigo: object, motivo: object, detalhe: object) -> tuple[str, str | None]:
        chave = (None if _nulo(codigo) else str(codigo), None if _nulo(motivo) else str(motivo),
                 None if _nulo(detalhe) else str(detalhe))
        if chave not in self._cache:
            self._cache[chave] = self._classificar(*chave)
        return self._cache[chave]

    def _classificar(self, codigo: str | None, motivo: str | None, detalhe: str | None) -> tuple[str, str | None]:
        if codigo in self._por_codigo:
            return self._por_codigo[codigo]
        texto = f"{motivo or ''} {detalhe or ''}"
        for cod, resultado in self._por_codigo.items():
            if cod in texto:
                return resultado
        minusculo = texto.lower()
        if "deny list" in minusculo:
            return "BLOQUEADO PELO USUÁRIO", None
        if "opt" in minusculo and "out" in minusculo:
            return "USUÁRIO PAROU MARKETING", None
        if "template" in minusculo:
            return "PROBLEMA NO TEMPLATE", None
        return "OUTRO MOTIVO", None


def classificar_falha(codigo: object, motivo: object, detalhe: object, codigos: pd.DataFrame) -> tuple[str, str | None]:
    return ClassificadorFalha(codigos)(codigo, motivo, detalhe)


# --------------------------------------------------------------------------- disparos
def disparos(status: pd.DataFrame, mensagens: pd.DataFrame | None, templates: pd.DataFrame | None,
             codigos: pd.DataFrame | None) -> pd.DataFrame:
    st = _datas(garantir(status, COLS_STATUS), ["StatusUtc", "StatusLocal"])
    st = st[st["MessageId"].notna() & st["Direcao"].fillna("OUT").eq("OUT")].sort_values(["StatusUtc", "EventoId"])
    classificar = ClassificadorFalha(codigos)
    if st.empty:
        return pd.DataFrame(columns=COLS_DISPARO)

    por_msg = st.groupby("MessageId", sort=False)
    d = por_msg.agg(
        Canal=("Canal", "first"), NumeroFMU=("Remetente", "first"), Destinatario=("Destinatario", "first"),
        ExternalId=("ExternalId", "first"), JornadaId=("JornadaId", "first"),
        JornadaExecucaoId=("JornadaExecucaoId", "first"), JornadaExternalId=("JornadaExternalId", "first"),
        JornadaNoTitulo=("JornadaNoTitulo", "first"), ContatoId=("ContatoId", "first"),
        PrimeiroEvento=("StatusLocal", "min"), QtdEventos=("EventoId", "size"),
    )
    for codigo, coluna in (("SENT", "SentLocal"), ("DELIVERED", "DeliveredLocal"),
                           ("READ", "ReadLocal"), ("CLICKED", "ClickedLocal")):
        d[coluna] = st[st["StatusCodigo"] == codigo].groupby("MessageId")["StatusLocal"].min()
    falhas = st[st["StatusCodigo"].isin(FALHAS)]
    d["FalhaLocal"] = falhas.groupby("MessageId")["StatusLocal"].max()
    ultima_falha = falhas.groupby("MessageId")[["StatusCodigo", "ErroCodigo", "ErroMotivo", "ErroDetalhe"]].last()
    d = d.join(ultima_falha.rename(columns={"StatusCodigo": "FalhaStatusCodigo"}))

    msg = _datas(garantir(mensagens, ["MessageId", "MensagemUtc", "MensagemLocal", "TemplateId"]),
                 ["MensagemUtc", "MensagemLocal"])
    msg = msg.sort_values("MensagemUtc").drop_duplicates("MessageId").set_index("MessageId")
    d = d.join(msg[["MensagemLocal", "TemplateId"]])
    tpl = garantir(templates, ["TemplateId", "Nome"]).drop_duplicates("TemplateId").set_index("TemplateId")["Nome"]
    d["TemplateNome"] = d["TemplateId"].map(tpl)

    d["DataDisparo"] = d["MensagemLocal"].fillna(d["SentLocal"]).fillna(d["PrimeiroEvento"])
    d["TipoDisparo"] = np.where(d["JornadaId"].notna(), "RÉGUA AUTOMÁTICA (JORNADA)", "DISPARO API / MANUAL")
    d["StatusFinal"] = np.select(
        [d["ReadLocal"].notna(), d["DeliveredLocal"].notna(), d["FalhaLocal"].notna(), d["SentLocal"].notna()],
        ["READ", "DELIVERED", "FAILED", "SENT"], default="PENDENTE")
    motivos = [classificar(c, m, t) if f else (None, None)
               for c, m, t, f in zip(d["ErroCodigo"], d["ErroMotivo"], d["ErroDetalhe"], d["FalhaLocal"].notna(),
                                     strict=True)]
    d["MotivoFalha"] = [m for m, _ in motivos]
    d["AcaoSugerida"] = [a for _, a in motivos]
    d = d.join(_telefones(d["Destinatario"]))
    return d.reset_index()[COLS_DISPARO]


COLS_DISPARO = ["MessageId", "DataDisparo", "Canal", "NumeroFMU", "Destinatario", "TelefoneTratado",
                "TelefoneStatus", "TipoDisparo", "TemplateId", "TemplateNome", "ExternalId", "JornadaId",
                "JornadaExecucaoId", "JornadaExternalId", "JornadaNoTitulo", "ContatoId", "SentLocal",
                "DeliveredLocal", "ReadLocal", "ClickedLocal", "FalhaLocal", "StatusFinal", "FalhaStatusCodigo",
                "ErroCodigo", "ErroMotivo", "ErroDetalhe", "MotivoFalha", "AcaoSugerida", "QtdEventos"]


# --------------------------------------------------------------------------- atendimentos
COLS_ATENDIMENTO = ["AtendimentoId", "ConversaId", "Ciclo", "DataCriacao", "FilaLocal", "DistribuidaLocal",
                    "IniciadaLocal", "EncerradaLocal", "SituacaoAtual", "TempoFilaSeg", "TMASeg", "DuracaoTotalSeg",
                    "Canal", "ContatoId", "NumeroFMU", "TelefoneContato", "TelefoneTratado", "TelefoneStatus",
                    "GrupoId", "Fila", "AgenteId", "Agente", "PrimeiroAgenteId", "AtendidoPorAgente",
                    "QtdTransferencias", "MotivoChave", "Tabulacao", "GrupoTabulacao", "EncerradoPorTipo", "Fonte",
                    "TicketId", "Sentido"]


def _segundos(fim: pd.Series, inicio: pd.Series) -> pd.Series:
    return (fim - inicio).dt.total_seconds().round().astype("Int64")


def atendimentos(status: pd.DataFrame, grupos: pd.DataFrame | None, agentes: pd.DataFrame | None,
                 motivos: pd.DataFrame | None, numeros_fmu: pd.DataFrame | None) -> pd.DataFrame:
    ev = _datas(garantir(status, COLS_CONVERSA), ["StatusUtc", "StatusLocal", "CriadaLocal"])
    ev = ev[ev["ConversaId"].notna()]
    # Eventos 'api:' vêm da foto de conversas (sem webhook); se a conversa tem webhook, ele prevalece
    da_api = ev["EventoId"].astype(str).str.startswith("api:")
    ev = ev[~(da_api & ev["ConversaId"].isin(set(ev.loc[~da_api, "ConversaId"])))]
    if ev.empty:
        return pd.DataFrame(columns=COLS_ATENDIMENTO)
    ev = ev.assign(DaApi=ev["EventoId"].astype(str).str.startswith("api:"))
    ev = ev.sort_values(["ConversaId", "StatusUtc", "EventoId"]).reset_index(drop=True)

    fechou = ev["Status"].eq("CONVERSATION_CLOSED").astype(int)
    ev["Ciclo"] = fechou.groupby(ev["ConversaId"]).cumsum() - fechou + 1
    encerrou_usuario = ev["EncerradoPorId"].where(ev["EncerradoPorTipo"].eq("USER"))
    ev["Agente"] = ou(ev["NovoUsuarioId"], ev["UsuarioId"], encerrou_usuario)
    ev["Grupo"] = ou(ev["NovoGrupoId"], ev["GrupoId"])

    def primeiro_quando(condicao: pd.Series, nome: str) -> pd.Series:
        return ev[condicao].groupby(["ConversaId", "Ciclo"])["StatusLocal"].agg(nome)

    a = ev.groupby(["ConversaId", "Ciclo"]).agg(
        Canal=("Canal", "first"), ContatoId=("ContatoId", "first"), Remetente=("Remetente", "first"),
        Destinatario=("Destinatario", "first"), CriadaLocal=("CriadaLocal", "min"),
        InicioCiclo=("StatusLocal", "min"), GrupoId=("Grupo", "last"), PrimeiroAgenteId=("Agente", "first"),
        AgenteId=("Agente", "last"), MotivoChave=("MotivoChave", "last"), MotivoNome=("MotivoNome", "last"),
        EncerradoPorTipo=("EncerradoPorTipo", "last"),
        QtdTransferencias=("Status", lambda s: int(s.eq("CONVERSATION_TRANSFERRED").sum())),
        DaApi=("DaApi", "all"),
    )
    a["FilaLocal"] = primeiro_quando(ev["Status"].eq("CONVERSATION_QUEUED"), "min")
    a["DistribuidaLocal"] = primeiro_quando(ev["Status"].isin(DISTRIBUIDA), "min")
    a["IniciadaLocal"] = primeiro_quando(ev["Status"].eq("CONVERSATION_STARTED"), "min")
    a["EncerradaLocal"] = primeiro_quando(ev["Status"].eq("CONVERSATION_CLOSED"), "max")
    a = a.reset_index()

    primeiro_ciclo = a["Ciclo"].eq(1) & a["CriadaLocal"].notna() & (a["CriadaLocal"] < a["InicioCiclo"])
    a["DataCriacao"] = a["CriadaLocal"].where(primeiro_ciclo, a["InicioCiclo"])
    a["AtendimentoId"] = a["ConversaId"].astype(str) + "#" + a["Ciclo"].astype(str)
    a["SituacaoAtual"] = np.where(a["EncerradaLocal"].isna(), "EM ABERTO", "ENCERRADO")
    a["TempoFilaSeg"] = _segundos(a["DistribuidaLocal"], a["FilaLocal"])
    a["TMASeg"] = _segundos(a["EncerradaLocal"], a["DistribuidaLocal"])
    a["DuracaoTotalSeg"] = _segundos(a["EncerradaLocal"], a["InicioCiclo"])
    a["AtendidoPorAgente"] = a["AgenteId"].notna().astype(int)
    a["Fonte"] = np.where(a["DaApi"], "API (foto da conversa)", "Webhook")
    a["TicketId"] = None
    a["Sentido"] = None             # a conversa não informa quem iniciou

    fmu = set(garantir(numeros_fmu, ["Numero"])["Numero"].dropna().astype(str))
    rem_fmu = a["Remetente"].astype(str).isin(fmu)
    dest_fmu = a["Destinatario"].astype(str).isin(fmu)
    a["TelefoneContato"] = np.where(rem_fmu, a["Destinatario"], np.where(dest_fmu, a["Remetente"], a["Destinatario"]))
    a["NumeroFMU"] = np.where(rem_fmu, a["Remetente"], a["Destinatario"])
    a = a.join(_telefones(a["TelefoneContato"]))

    g = garantir(grupos, ["GrupoId", "Nome", "NomeExibicao"]).drop_duplicates("GrupoId").set_index("GrupoId")
    a["Fila"] = a["GrupoId"].map(ou(g["NomeExibicao"], g["Nome"]))
    ag = garantir(agentes, ["AgenteId", "Nome", "Sobrenome"]).drop_duplicates("AgenteId").set_index("AgenteId")
    nomes = (ou(ag["Nome"], "") + " " + ou(ag["Sobrenome"], "")).astype(str).str.strip().replace("", None)
    a["Agente"] = a["AgenteId"].map(nomes)

    m = garantir(motivos, ["GrupoId", "Chave", "Nome", "GrupoTabulacao"])
    exato = m.drop_duplicates(["GrupoId", "Chave"]).set_index(["GrupoId", "Chave"])
    por_chave = m.drop_duplicates("Chave").set_index("Chave")
    chave_exata = pd.MultiIndex.from_arrays([a["GrupoId"], a["MotivoChave"]])
    nome_m = pd.Series(exato["Nome"].reindex(chave_exata).to_numpy(), index=a.index)
    grupo_m = pd.Series(exato["GrupoTabulacao"].reindex(chave_exata).to_numpy(), index=a.index)
    nome_m = ou(nome_m, a["MotivoChave"].map(por_chave["Nome"]))
    grupo_m = ou(grupo_m, a["MotivoChave"].map(por_chave["GrupoTabulacao"]))
    a["Tabulacao"] = ou(a["MotivoNome"], nome_m)
    a.loc[a["Tabulacao"].isna() & a["EncerradaLocal"].notna(), "Tabulacao"] = "SEM TABULAÇÃO"
    a["GrupoTabulacao"] = grupo_m
    return a[COLS_ATENDIMENTO]


# --------------------------------------------------------------------------- atendimentos a partir de tickets
def _sem_acento(texto: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c)).lower()


def classificar_tabulacao(servico: object, ajustes: dict[str, str] | None = None) -> str | None:
    """Grupo da tabulação a partir do 'Serviço' do ticket (onde a FMU registra a tabulação na Zenvia).

    'ajustes' (zv.MotivoEncerramento com GrupoId = 'TICKET') vence a regra, para a equipe corrigir sem código.
    """
    if _nulo(servico) or not str(servico).strip():
        return None
    texto = str(servico).strip()
    if ajustes and texto in ajustes and ajustes[texto]:
        grupo = str(ajustes[texto]).strip().upper()
        return None if grupo in ("SEM GRUPO", "-") else grupo
    t = _sem_acento(texto)
    for grupo, termos in REGRAS_TABULACAO:
        if any(termo in t for termo in termos):
            return grupo
    return None


# Sugestão automática pelos grupos da COMM (ACEITE, AGENDAMENTO, IMPRODUTIVA NEGOCIO, RECUSA), na ordem.
# A equipe confere e corrige em dados/tabulacoes.csv (Configurações > Tabulações).
REGRAS_TABULACAO: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ACEITE", ("matricul", "aceite", "venda", "inscri")),
    ("ABANDONO", ("abandono",)),
    ("ALUNO", ("aluno",)),
    ("AGENDAMENTO", ("agendamento", "solicitou retorno", "retornar", "ligar depois")),
    ("IMPRODUTIVA NEGOCIO", ("improdutiv", "outro consultor", "teste", "duplicad", "engano", "numero errado",
                             "servicos ao publico", "informac")),
    ("RECUSA", ("recusa", "nao informou o motivo", "distancia", "nao ofertado", "achou caro", "caro",
                "nao concordou", "outra ies", "outras ies", "nao deseja", "sem interesse", "desist",
                "indisponibilidade de horario", "nao concluiu", "aguardando conclusao", "descontent")),
)


def _id_texto(valor: object) -> str | None:
    if _nulo(valor):
        return None
    return str(int(valor)) if isinstance(valor, float) else str(valor)


def _primeiro_cliente(valor: object) -> str | None:
    if _nulo(valor):
        return None
    try:
        clientes = json.loads(valor) if isinstance(valor, str) else valor
    except ValueError:
        return None
    return str(clientes[0]) if isinstance(clientes, list) and clientes else None


def atendimentos_de_tickets(tickets: pd.DataFrame | None, contatos: pd.DataFrame | None,
                            primeira_atribuicao: pd.DataFrame | None, nomes_agentes: pd.Series | None,
                            motivos: pd.DataFrame | None) -> pd.DataFrame:
    """1 ticket = 1 atendimento, no mesmo formato de atendimentos(), para os relatórios não mudarem.

    Hora do atendimento = 1ª resposta registrada ou, se não houver, a 1ª vez que o ticket ganhou dono.
    """
    t = garantir(tickets, ["TicketId", "CriadoEm", "Origem", "Equipe", "EquipeId", "DonoId", "Servico", "StatusTipo",
                           "PrimeiraRespostaReal", "ResolvidoEm", "FechadoEm", "ClienteIds", "QtdTrocasDono"])
    t = t[t["TicketId"].notna()].copy()
    if t.empty:
        return pd.DataFrame(columns=COLS_ATENDIMENTO)
    t = _datas(t, ["CriadoEm", "PrimeiraRespostaReal", "ResolvidoEm", "FechadoEm"])
    t["TicketId"] = t["TicketId"].astype(str)

    # Cruzamentos por dicionário: com a lista vazia (histórico ainda não coletado) o pandas não sabe o tipo
    atrib = garantir(primeira_atribuicao, ["TicketId", "PrimeiraAtribuicao"])
    primeira_atrib = dict(zip(atrib["TicketId"].astype(str), atrib["PrimeiraAtribuicao"], strict=True))
    ct = garantir(contatos, ["ContatoId", "Nome", "Telefone"]).drop_duplicates("ContatoId")
    telefone_do_contato = dict(zip(ct["ContatoId"], ct["Telefone"], strict=True))
    nome_do_agente = {} if nomes_agentes is None else nomes_agentes.dropna().to_dict()
    ajustes_df = garantir(motivos, ["GrupoId", "Chave", "GrupoTabulacao"])
    ajustes_df = ajustes_df[ajustes_df["GrupoId"].eq("TICKET") & ajustes_df["GrupoTabulacao"].notna()]
    ajustes = dict(zip(ajustes_df["Chave"], ajustes_df["GrupoTabulacao"], strict=True))

    a = pd.DataFrame(index=t.index)
    a["AtendimentoId"] = "ticket#" + t["TicketId"]
    a["ConversaId"] = t["TicketId"]
    a["Ciclo"] = 1
    a["DataCriacao"] = t["CriadoEm"]
    a["FilaLocal"] = pd.NaT
    a["DistribuidaLocal"] = t["PrimeiraRespostaReal"].fillna(
        pd.to_datetime(t["TicketId"].map(primeira_atrib), errors="coerce"))
    a["IniciadaLocal"] = t["PrimeiraRespostaReal"]
    a["EncerradaLocal"] = t["ResolvidoEm"].fillna(t["FechadoEm"])
    concluido = t["StatusTipo"].isin(["RESOLVED", "CLOSED", "CANCELED"]) | a["EncerradaLocal"].notna()
    tabulado = t["Servico"].notna() & t["Servico"].astype(str).str.strip().ne("")
    # Na FMU a equipe costuma tabular sem encerrar o ticket: isso não é "em aberto"
    a["SituacaoAtual"] = np.select([concluido, tabulado], ["ENCERRADO", "TABULADO SEM ENCERRAR"], "EM ABERTO")
    a["TempoFilaSeg"] = _segundos(a["DistribuidaLocal"], a["DataCriacao"])     # espera até ganhar dono
    # Sem hora de atribuição, o atendimento conta da abertura do ticket (no chat, é quando o candidato chega)
    a["TMASeg"] = _segundos(a["EncerradaLocal"], a["DistribuidaLocal"].fillna(a["DataCriacao"]))
    a["DuracaoTotalSeg"] = _segundos(a["EncerradaLocal"], a["DataCriacao"])
    a["Canal"] = t["Origem"].map({"CHAT": "chat", "AGENT_IN_SYSTEM": "aberto pelo agente"}).fillna(
        ou(t["Origem"], "").astype(str).str.lower())
    a["ContatoId"] = t["ClienteIds"].map(_primeiro_cliente)
    a["NumeroFMU"] = None
    a["TelefoneContato"] = a["ContatoId"].map(telefone_do_contato)
    a = a.join(_telefones(a["TelefoneContato"]))
    a["GrupoId"] = ou(t["EquipeId"]).map(_id_texto)
    a["Fila"] = t["Equipe"]
    a["AgenteId"] = t["DonoId"]
    a["Agente"] = t["DonoId"].map(nome_do_agente)
    a["PrimeiroAgenteId"] = t["DonoId"]
    a["AtendidoPorAgente"] = t["DonoId"].notna().astype(int)
    trocas = pd.to_numeric(t["QtdTrocasDono"], errors="coerce").fillna(0)
    a["QtdTransferencias"] = (trocas - 1).clip(lower=0).astype(int)   # a 1ª troca é a atribuição inicial
    a["MotivoChave"] = t["Servico"]
    a["Tabulacao"] = ou(t["Servico"], None)
    a.loc[a["Tabulacao"].isna() & a["SituacaoAtual"].eq("ENCERRADO"), "Tabulacao"] = "SEM TABULAÇÃO"
    a["GrupoTabulacao"] = [classificar_tabulacao(s, ajustes) for s in t["Servico"]]
    a["EncerradoPorTipo"] = None
    a["Fonte"] = "Ticket"
    a["TicketId"] = t["TicketId"]
    # Ticket aberto pelo próprio agente = contato ATIVO (ligação/mensagem iniciada pela FMU)
    a["Sentido"] = np.where(t["Origem"].eq("AGENT_IN_SYSTEM"), "ATIVO", "RECEPTIVO")
    return a.reset_index(drop=True)[COLS_ATENDIMENTO]


# ------------------------------------------------------------------ Zenvia Chat (API de Dados)
SITUACAO_CHAT = {"ENDED": "ENCERRADO", "CANCELED": "DESCARTADO", "DISCARDED": "DESCARTADO",
                 "UNAVAILABLE": "NÃO ATENDIDO", "MISSED": "NÃO ATENDIDO", "NOT_ANSWER": "NÃO ATENDIDO",
                 "EXPIRED": "NÃO ATENDIDO"}


def atendimentos_do_chat(chat: pd.DataFrame | None, motivos: pd.DataFrame | None,
                         tickets: pd.DataFrame | None = None) -> pd.DataFrame:
    """1 protocolo do Zenvia Chat = 1 atendimento, no mesmo formato de atendimentos().

    Na FMU as tags do Chat vêm vazias: a tabulação fica no Serviço do ticket ligado ao protocolo (ticket_id).
    """
    c = garantir(chat, ["Protocolo", "CriadoEm", "Estado", "TicketId", "Ativo", "Canal", "AgenteId", "AgenteNome",
                        "DepartamentoId", "DepartamentoNome", "ClienteId", "Telefone", "PrimeiraRespostaSeg",
                        "TempoFilaSeg", "TempoConversaSeg", "InicioLocal", "FimLocal", "Transferencias", "Tags"])
    c = c[c["Protocolo"].notna()].copy()
    if c.empty:
        return pd.DataFrame(columns=COLS_ATENDIMENTO)
    c = _datas(c, ["CriadoEm", "InicioLocal", "FimLocal"])
    t = garantir(tickets, ["TicketId", "Servico"])
    servico_do_ticket = dict(zip(t["TicketId"].astype(str), t["Servico"], strict=True))
    do_ticket = c["TicketId"].map(lambda x: servico_do_ticket.get(str(x)) if pd.notna(x) else None)
    vazio = c["Tags"].isna() | c["Tags"].astype(str).str.strip().eq("")
    c["Tags"] = c["Tags"].where(~vazio, do_ticket)
    for col in ("PrimeiraRespostaSeg", "TempoFilaSeg", "TempoConversaSeg", "Transferencias"):
        c[col] = pd.to_numeric(c[col], errors="coerce")
    ajustes_df = garantir(motivos, ["GrupoId", "Chave", "GrupoTabulacao"])
    ajustes_df = ajustes_df[ajustes_df["GrupoId"].eq("TICKET") & ajustes_df["GrupoTabulacao"].notna()]
    ajustes = dict(zip(ajustes_df["Chave"], ajustes_df["GrupoTabulacao"], strict=True))

    def grupo(tags: object) -> str | None:
        for tag in str(tags).split(" | ") if isinstance(tags, str) else []:
            achado = classificar_tabulacao(tag, ajustes)
            if achado:
                return achado
        return None

    estado = c["Estado"].astype(str).str.upper()
    a = pd.DataFrame(index=c.index)
    a["AtendimentoId"] = "chat#" + c["Protocolo"].astype(str)
    a["ConversaId"] = c["Protocolo"].astype(str)
    a["Ciclo"] = 1
    a["DataCriacao"] = c["CriadoEm"]
    a["FilaLocal"] = c["CriadoEm"]
    espera = pd.to_timedelta(c["TempoFilaSeg"], unit="s")
    resposta = pd.to_timedelta(c["PrimeiraRespostaSeg"], unit="s")
    a["DistribuidaLocal"] = c["CriadoEm"] + espera
    a["IniciadaLocal"] = c["CriadoEm"] + resposta
    a["EncerradaLocal"] = c["FimLocal"]
    a["SituacaoAtual"] = estado.map(SITUACAO_CHAT).fillna(
        pd.Series(np.where(c["FimLocal"].notna(), "ENCERRADO", "EM ABERTO"), index=c.index))
    a["TempoFilaSeg"] = c["TempoFilaSeg"].round().astype("Int64")
    a["TMASeg"] = c["TempoConversaSeg"].round().astype("Int64")
    a["DuracaoTotalSeg"] = _segundos(a["EncerradaLocal"], a["DataCriacao"])
    a["Canal"] = ou(c["Canal"], "").astype(str).str.lower().replace({"text": "web chat", "": None})
    a["ContatoId"] = c["ClienteId"]
    a["NumeroFMU"] = None
    a["TelefoneContato"] = c["Telefone"]
    a = a.join(_telefones(a["TelefoneContato"]))
    a["GrupoId"] = c["DepartamentoId"]
    a["Fila"] = c["DepartamentoNome"]
    a["AgenteId"] = c["AgenteId"]
    a["Agente"] = c["AgenteNome"]
    a["PrimeiroAgenteId"] = c["AgenteId"]
    a["AtendidoPorAgente"] = (c["AgenteId"].notna() & ~a["SituacaoAtual"].isin(["NÃO ATENDIDO", "DESCARTADO"])
                              ).astype(int)
    a["QtdTransferencias"] = c["Transferencias"].fillna(0).astype(int)
    a["MotivoChave"] = c["Tags"]
    a["Tabulacao"] = c["Tags"]
    a.loc[a["Tabulacao"].isna() & a["SituacaoAtual"].eq("ENCERRADO"), "Tabulacao"] = "SEM TABULAÇÃO"
    a["GrupoTabulacao"] = [grupo(t) for t in c["Tags"]]
    # Um ticket pode ter vários protocolos (o candidato volta dias depois). A tabulação é do ticket: conta uma
    # vez só, no protocolo mais recente; nos demais a tabulação aparece como texto, sem grupo.
    a["TicketId"] = c["TicketId"].where(c["TicketId"].notna(), None)
    com_ticket = a["TicketId"].notna() & c["Tags"].eq(do_ticket)
    ordem = a.assign(_criado=a["DataCriacao"]).loc[com_ticket].sort_values("_criado")
    repetidos = ordem.index[ordem.duplicated("TicketId", keep="last")]
    a.loc[repetidos, "GrupoTabulacao"] = None
    a["EncerradoPorTipo"] = None
    a["Fonte"] = "Zenvia Chat"
    a["Sentido"] = np.where(pd.to_numeric(c["Ativo"], errors="coerce").eq(1), "ATIVO", "RECEPTIVO")
    return a.reset_index(drop=True)[COLS_ATENDIMENTO]
