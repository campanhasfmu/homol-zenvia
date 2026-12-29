"""Leitura do banco local para DataFrames. Só SELECT por período/chave: toda regra fica em Python."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pandas as pd

from zvrel.db import AGORA_SQL, Banco

# Folga ao buscar por data: um disparo/atendimento que começa no período pode ter eventos
# um pouco antes ou depois; o recorte exato é feito em Python.
FOLGA = timedelta(days=1)


def _df(resultado: tuple[list[str], list[tuple]]) -> pd.DataFrame:
    colunas, linhas = resultado
    return pd.DataFrame.from_records(linhas, columns=colunas)


def _dt(d: date) -> datetime:
    return datetime(d.year, d.month, d.day)


class Repositorio:
    def __init__(self, banco: Banco):
        self.banco = banco

    # ------------------------------------------------------------ eventos brutos
    def eventos_pendentes(self, limite: int) -> list[tuple]:
        _, linhas = self.banco.consultar(
            "SELECT EventoId, TipoEvento, EventoTimestamp, Payload FROM zv.EventoBruto "
            "WHERE ProcessadoEmUtc IS NULL ORDER BY RecebidoEmUtc LIMIT ?", limite)
        return linhas

    def marcar_processados(self, ids: list[str]) -> None:
        self.banco.executar(
            f"UPDATE zv.EventoBruto SET ProcessadoEmUtc = {AGORA_SQL} "
            "WHERE EventoId IN (SELECT value FROM json_each(?))", json.dumps(ids))

    def reiniciar_processamento(self) -> int:
        return self.banco.executar("UPDATE zv.EventoBruto SET ProcessadoEmUtc = NULL")

    # ------------------------------------------------------------ fatos por período (horário local)
    def status_mensagens(self, inicio: date, fim: date) -> pd.DataFrame:
        """Todos os eventos das mensagens que tiveram algum status no período (com folga)."""
        return _df(self.banco.consultar(
            "SELECT * FROM zv.MensagemStatus WHERE MessageId IN ("
            "  SELECT MessageId FROM zv.MensagemStatus WHERE StatusLocal >= ? AND StatusLocal < ?)",
            _dt(inicio) - FOLGA, _dt(fim) + FOLGA))

    def mensagens_saida(self, inicio: date, fim: date) -> pd.DataFrame:
        return _df(self.banco.consultar(
            "SELECT MessageId, MensagemUtc, MensagemLocal, TemplateId, TipoConteudo FROM zv.Mensagem "
            "WHERE Direcao = 'OUT' AND MensagemLocal >= ? AND MensagemLocal < ?",
            _dt(inicio) - FOLGA, _dt(fim) + FOLGA))

    def status_conversas(self, inicio: date, fim: date) -> pd.DataFrame:
        """Todos os eventos das conversas que tiveram movimento no período (ciclos completos)."""
        return _df(self.banco.consultar(
            "SELECT * FROM zv.ConversaStatus WHERE ConversaId IN ("
            "  SELECT ConversaId FROM zv.ConversaStatus WHERE StatusLocal >= ? AND StatusLocal < ?)",
            _dt(inicio) - FOLGA, _dt(fim) + FOLGA))

    def ultima_atividade(self) -> pd.DataFrame:
        """Último evento por fila e por agente, de todo o histórico (para 'dias sem atendimento')."""
        return _df(self.banco.consultar(
            "SELECT COALESCE(NovoGrupoId, GrupoId) AS GrupoId, COALESCE(NovoUsuarioId, UsuarioId) AS AgenteId, "
            "MAX(StatusLocal) AS Ultima FROM zv.ConversaStatus "
            "GROUP BY COALESCE(NovoGrupoId, GrupoId), COALESCE(NovoUsuarioId, UsuarioId)"))

    def fluxos(self, inicio: date, fim: date) -> pd.DataFrame:
        return _df(self.banco.consultar(
            "SELECT FlowId, SessionId, UltimoEventoUtc, Variaveis FROM zv.RelatorioFluxo "
            "WHERE UltimoEventoUtc >= ? AND UltimoEventoUtc < ?",
            _dt(inicio) - FOLGA, _dt(fim) + 2 * FOLGA))

    def relatorio_mensagem(self, inicio: date, fim: date) -> pd.DataFrame:
        return _df(self.banco.consultar(
            "SELECT DataRef, Canal, Tipo, TotalEntrada, TotalSaida, Total FROM zv.RelatorioMensagem "
            "WHERE DataRef >= ? AND DataRef < ?", inicio, fim))

    def status_agentes(self, inicio: date, fim: date) -> pd.DataFrame:
        return _df(self.banco.consultar(
            "SELECT ColetadoUtc, GrupoId, AgenteId, Disponivel, Status FROM zv.AgenteStatusSnapshot "
            "WHERE ColetadoUtc >= ? AND ColetadoUtc < ?",
            _dt(inicio) + timedelta(hours=3), _dt(fim) + timedelta(hours=3)))

    def tickets(self, inicio: date, fim: date) -> pd.DataFrame:
        return _df(self.banco.consultar(
            "SELECT t.*, "
            " (SELECT COUNT(*) FROM zv.TicketStatusMudanca s WHERE s.TicketId = t.TicketId) AS QtdMudancasStatus, "
            " (SELECT COUNT(*) FROM zv.TicketDonoMudanca d WHERE d.TicketId = t.TicketId) AS QtdTrocasDono "
            "FROM zv.Ticket t WHERE t.CriadoEm >= ? AND t.CriadoEm < ?", _dt(inicio), _dt(fim)))

    def contatos_dos_tickets(self, inicio: date, fim: date) -> pd.DataFrame:
        return _df(self.banco.consultar(
            "SELECT c.ContatoId, c.Nome, c.Telefone, c.Email, c.CustomData FROM zv.Contato c "
            "WHERE c.ContatoId IN (SELECT j.value FROM zv.Ticket t, json_each(t.ClienteIds) j "
            "                      WHERE t.CriadoEm >= ? AND t.CriadoEm < ?)", _dt(inicio), _dt(fim)))

    def primeira_atribuicao(self, inicio: date, fim: date) -> pd.DataFrame:
        """Primeira vez que cada ticket ganhou dono: a 'hora do atendimento' quando não há 1ª resposta."""
        return _df(self.banco.consultar(
            "SELECT d.TicketId, MIN(d.AtualizadoEm) AS PrimeiraAtribuicao FROM zv.TicketDonoMudanca d "
            "JOIN zv.Ticket t ON t.TicketId = d.TicketId WHERE t.CriadoEm >= ? AND t.CriadoEm < ? "
            "AND d.DonoId <> '' GROUP BY d.TicketId", _dt(inicio), _dt(fim)))

    def donos_de_tickets(self) -> pd.DataFrame:
        """Cada agente (código) com a quantidade de tickets e exemplos, para a equipe identificar o nome."""
        return _df(self.banco.consultar(
            "SELECT t.DonoId AS AgenteId, COALESCE(MAX(a.Nome), MAX(t.NomeChat)) AS NomeCadastrado, "
            "       COUNT(*) AS Tickets, "
            "       group_concat(t.TicketId, ', ') AS Exemplos "
            "FROM (SELECT x.DonoId, x.TicketId, "
            "  (SELECT MAX(c.AgenteNome) FROM zv.ChatAtendimento c WHERE c.TicketId = x.TicketId) AS NomeChat "
            "      FROM zv.Ticket x WHERE x.DonoId IS NOT NULL ORDER BY x.CriadoEm DESC) t "
            "LEFT JOIN zv.Agente a ON a.AgenteId = t.DonoId "
            "GROUP BY t.DonoId ORDER BY COUNT(*) DESC"))       # NomeChat: o Zenvia Chat sabe o nome

    def tabulacoes_de_tickets(self) -> pd.DataFrame:
        """Serviços dos tickets e tags do Zenvia Chat: tudo que vira Aceite, Recusa etc."""
        tickets = _df(self.banco.consultar(
            "SELECT Servico AS Tabulacao, COUNT(*) AS Qtde FROM zv.Ticket WHERE Servico IS NOT NULL AND Servico <> '' "
            "GROUP BY Servico"))
        tags = _df(self.banco.consultar("SELECT Tags FROM zv.ChatAtendimento WHERE Tags IS NOT NULL AND Tags <> ''"))
        if not tags.empty:
            separadas = tags["Tags"].str.split(" | ", regex=False).explode().str.strip()
            tags = separadas[separadas.ne("")].value_counts().rename_axis("Tabulacao").reset_index(name="Qtde")
            tickets = pd.concat([tickets, tags]).groupby("Tabulacao", as_index=False)["Qtde"].sum()
        if tickets.empty:
            return pd.DataFrame(columns=["Tabulacao", "Qtde"])
        return tickets.sort_values(["Qtde", "Tabulacao"], ascending=[False, True]).reset_index(drop=True)

    def chat_atendimentos(self, inicio: date, fim: date) -> pd.DataFrame:
        return _df(self.banco.consultar(
            "SELECT * FROM zv.ChatAtendimento WHERE CriadoEm >= ? AND CriadoEm < ?", _dt(inicio), _dt(fim)))

    def contagens(self, inicio: date, fim: date) -> dict[str, int]:
        """Quanto de cada fonte existe no período (aba Diagnóstico)."""
        ini, fim_ = _dt(inicio), _dt(fim)
        consultas = {
            "tickets": ("SELECT COUNT(*) FROM zv.Ticket WHERE CriadoEm >= ? AND CriadoEm < ?", ini, fim_),
            "chat": ("SELECT COUNT(*) FROM zv.ChatAtendimento WHERE CriadoEm >= ? AND CriadoEm < ?", ini, fim_),
            "chat_total": ("SELECT COUNT(*) FROM zv.ChatAtendimento",),
            "contatos_total": ("SELECT COUNT(DISTINCT j.value) FROM zv.Ticket t, json_each(t.ClienteIds) j "
                               "WHERE t.CriadoEm >= ? AND t.CriadoEm < ?", ini, fim_),
            "contatos_com_telefone": (
                "SELECT COUNT(*) FROM zv.Contato WHERE Telefone IS NOT NULL AND ContatoId IN ("
                "SELECT j.value FROM zv.Ticket t, json_each(t.ClienteIds) j WHERE t.CriadoEm >= ? AND t.CriadoEm < ?)",
                ini, fim_),
            "conversas_api": ("SELECT COUNT(DISTINCT ConversaId) FROM zv.ConversaStatus WHERE EventoId LIKE 'api:%' "
                              "AND StatusLocal >= ? AND StatusLocal < ?", ini, fim_),
            "conversas_webhook": ("SELECT COUNT(DISTINCT ConversaId) FROM zv.ConversaStatus "
                                  "WHERE EventoId NOT LIKE 'api:%' AND StatusLocal >= ? AND StatusLocal < ?",
                                  ini, fim_),
            "status_hsm": ("SELECT COUNT(*) FROM zv.MensagemStatus WHERE StatusLocal >= ? AND StatusLocal < ?",
                           ini, fim_),
            "eventos_webhook_total": ("SELECT COUNT(*) FROM zv.EventoBruto",),
            "volume_oficial": ("SELECT COALESCE(SUM(TotalSaida), 0) FROM zv.RelatorioMensagem "
                               "WHERE DataRef >= ? AND DataRef < ?", inicio, fim),
            "fluxos": ("SELECT COUNT(*) FROM zv.RelatorioFluxo WHERE UltimoEventoUtc >= ? AND UltimoEventoUtc < ?",
                       ini, fim_ + FOLGA),
            "fotos_agentes": ("SELECT COUNT(*) FROM zv.AgenteStatusSnapshot WHERE ColetadoUtc >= ? AND ColetadoUtc < ?",
                              ini, fim_ + FOLGA),
            "filas": ("SELECT COUNT(*) FROM zv.Grupo",),
            "tabulados_sem_encerrar": ("SELECT COUNT(*) FROM zv.Ticket WHERE CriadoEm >= ? AND CriadoEm < ? AND "
                                       "Servico IS NOT NULL AND Servico <> '' AND StatusTipo NOT IN "
                                       "('RESOLVED', 'CLOSED', 'CANCELED')", ini, fim_),
            "agentes_cadastrados": ("SELECT COUNT(*) FROM zv.Agente WHERE Nome IS NOT NULL AND Nome <> ''",),
        }
        resultado = {}
        for chave, (sql, *params) in consultas.items():
            resultado[chave] = int(self.banco.consultar(sql, *params)[1][0][0] or 0)
        return resultado

    # ------------------------------------------------------------ dimensões
    def tabela(self, nome: str) -> pd.DataFrame:
        permitidas = {"zv.Grupo", "zv.Agente", "zv.MotivoEncerramento", "zv.Template",
                      "zv.CodigoErro", "zv.NumeroOrigem"}
        if nome not in permitidas:
            raise ValueError(f"tabela não permitida: {nome}")
        return _df(self.banco.consultar(f"SELECT * FROM {nome}"))
