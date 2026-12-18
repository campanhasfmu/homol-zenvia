"""Coletas via API: transformam o JSON da Zenvia em linhas das tabelas zv.* e gravam em lote."""
from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any

from zvrel import processamento
from zvrel.api import Json, ZenviaAPI
from zvrel.db import Banco, Linha

log = logging.getLogger(__name__)
BRASILIA = timezone(timedelta(hours=-3))  # sem horário de verão desde 2019


def para_utc(valor: str | None) -> datetime | None:
    return _converter(valor, timezone.utc)


def para_local(valor: str | None) -> datetime | None:
    return _converter(valor, BRASILIA)


def _converter(valor: str | None, fuso: timezone) -> datetime | None:
    if not valor:
        return None
    dt = datetime.fromisoformat(valor.replace("Z", "+00:00"))
    return dt.astimezone(fuso).replace(tzinfo=None) if dt.tzinfo else dt


def dias(inicio: str, fim: str) -> Iterator[str]:
    """Dias de inicio a fim, inclusivos."""
    atual, ultimo = date.fromisoformat(inicio), date.fromisoformat(fim)
    if atual > ultimo:
        raise ValueError("--inicio maior que --fim")
    while atual <= ultimo:
        yield atual.isoformat()
        atual += timedelta(days=1)


def _nome(obj: Json | None) -> Any:
    return (obj or {}).get("name")


def _id(obj: Json | None) -> Any:
    return (obj or {}).get("id")


def _texto_template(t: Json) -> str | None:
    if t.get("text"):
        return t["text"]
    corpo = (t.get("components") or {}).get("body") if isinstance(t.get("components"), dict) else None
    return corpo.get("text") if isinstance(corpo, dict) else None


# ---------------------------------------------------------------- dimensões
def dimensoes(api: ZenviaAPI, banco: Banco) -> dict[str, int]:
    grupos = api.grupos()
    agentes: dict[str, Linha] = {}
    vinculos: list[Linha] = []
    motivos: list[Linha] = []

    def por_grupo(g: Json) -> tuple[Json, list[Json], list[Json]]:
        return g, api.agentes_do_grupo(g["id"]), api.motivos_encerramento(g["id"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        for g, lista_agentes, lista_motivos in pool.map(por_grupo, grupos):
            for a in lista_agentes:
                agentes[a["id"]] = {"AgenteId": a["id"], "Nome": a.get("firstName"), "Sobrenome": a.get("lastName")}
                vinculos.append({"GrupoId": g["id"], "AgenteId": a["id"]})
            for m in lista_motivos:
                motivos.append({
                    "GrupoId": g["id"], "Chave": m["key"], "Nome": m.get("name"), "Tipo": m.get("type"),
                    "GrupoTabulacao": "ACEITE" if str(m.get("type") or "").upper() == "PURCHASE" else None,
                })

    templates = [{
        "TemplateId": t["id"], "Nome": t.get("name"), "Canal": t.get("channel"), "Categoria": t.get("category"),
        "Status": t.get("status"), "SenderId": t.get("senderId"), "Texto": _texto_template(t),
    } for t in api.templates()]

    resultado = {
        "filas": banco.upsert("zv.Grupo", ["GrupoId"], [
            {"GrupoId": g["id"], "Nome": g.get("name"), "NomeExibicao": g.get("displayName"),
             "Ativo": g.get("enabled")} for g in grupos], carimbo="AtualizadoUtc"),
        "agentes": banco.upsert("zv.Agente", ["AgenteId"], agentes.values(), carimbo="AtualizadoUtc"),
        "vinculos": banco.upsert("zv.AgenteGrupo", ["GrupoId", "AgenteId"], vinculos, carimbo="AtualizadoUtc"),
        # GrupoTabulacao é classificação manual da equipe: só entra no INSERT
        "tabulacoes": banco.upsert("zv.MotivoEncerramento", ["GrupoId", "Chave"], motivos,
                                   preservar=["GrupoTabulacao"], carimbo="AtualizadoUtc"),
        "templates": banco.upsert("zv.Template", ["TemplateId"], templates, carimbo="AtualizadoUtc"),
    }
    log.info("dimensões: %s", resultado)
    return resultado


# ---------------------------------------------------------------- relatórios agregados
def mensagens(api: ZenviaAPI, banco: Banco, inicio: str, fim: str) -> int:
    linhas = [{
        "DataRef": dia, "Canal": e.get("channel") or "", "Tipo": e.get("type") or "",
        "TotalEntrada": e.get("directionInTotal"), "TotalSaida": e.get("directionOutTotal"), "Total": e.get("total"),
    } for dia in dias(inicio, fim) for e in api.relatorio_mensagens(dia, dia)]
    qtd = banco.upsert("zv.RelatorioMensagem", ["DataRef", "Canal", "Tipo"], linhas, carimbo="ColetadoUtc")
    log.info("relatório de mensagens: %d linhas", qtd)
    return qtd


def fluxos(api: ZenviaAPI, banco: Banco, inicio: str, fim: str, flow_id: str | None = None) -> int:
    linhas = [{
        "Chave": f"{e.get('flowId')}|{e.get('sessionId')}|{e.get('dispatchId')}",
        "FlowId": e.get("flowId"), "DispatchId": e.get("dispatchId"), "SessionId": e.get("sessionId"),
        "PrimeiroEventoUtc": para_utc(e.get("firstEventTimestamp")),
        "UltimoEventoUtc": para_utc(e.get("lastEventTimestamp")),
        "Variaveis": json.dumps(e.get("variables") or {}, ensure_ascii=False),
    } for dia in dias(inicio, fim) for e in api.relatorio_fluxos(dia, dia, flow_id)]
    qtd = banco.upsert("zv.RelatorioFluxo", ["Chave"], linhas, carimbo="ColetadoUtc")
    log.info("relatório de fluxos: %d sessões", qtd)
    return qtd


# ---------------------------------------------------------------- conversas e agentes
def conversas(api: ZenviaAPI, banco: Banco, dias_atras: int) -> int:
    """Foto das conversas + ciclo básico de atendimento sem precisar de webhook.

    Para cada conversa grava dois eventos sintéticos em zv.ConversaStatus (EventoId 'api:...'): a criação e a
    situação atual (fila, agente, horário). Os relatórios de atendimento funcionam só com isso; quando a
    conversa também tiver eventos de webhook, eles prevalecem (ver consolidacao.atendimentos).
    """
    corte = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=dias_atras)
    linhas: list[Linha] = []
    eventos: list[Linha] = []
    for c in api.conversas():  # ordenado por createdAt desc: para no corte
        criada = para_utc(c.get("createdAt"))
        if criada and criada < corte:
            break
        eventos.extend(eventos_de_conversa(c))
        linhas.append({
            "ConversaId": c["id"], "Status": c.get("status"), "StatusUtc": para_utc(c.get("statusTimestamp")),
            "Canal": c.get("channel"), "Remetente": c.get("from"), "Destinatario": c.get("to"),
            "ContatoId": c.get("contactId"), "GrupoId": c.get("groupId"), "UsuarioId": c.get("userId"),
            "CriadaUtc": criada,
        })
    qtd = banco.upsert("zv.ConversaSnapshot", ["ConversaId"], linhas, carimbo="ColetadoUtc")
    banco.upsert("zv.ConversaStatus", ["EventoId"], eventos)
    log.info("conversas: %d", qtd)
    return qtd


def eventos_de_conversa(c: Json) -> list[Linha]:
    criada_utc, criada_local = processamento.datas(c.get("createdAt"))
    status_utc, status_local = processamento.datas(c.get("statusTimestamp"))
    base = {
        "ConversaId": c["id"], "Canal": c.get("channel"), "Remetente": c.get("from"), "Destinatario": c.get("to"),
        "ContatoId": c.get("contactId"), "GrupoId": c.get("groupId"), "CriadaUtc": criada_utc,
        "CriadaLocal": criada_local, "UsuarioId": None,
    }
    status = str(c.get("status") or "")
    nome = status if status.startswith("CONVERSATION_") else f"CONVERSATION_{status}"
    eventos = [{**base, "EventoId": f"api:{c['id']}:criada", "Status": "CONVERSATION_CREATED",
                "StatusUtc": criada_utc, "StatusLocal": criada_local}]
    if status and nome != "CONVERSATION_CREATED":
        eventos.append({**base, "EventoId": f"api:{c['id']}:atual", "Status": nome, "UsuarioId": c.get("userId"),
                        "StatusUtc": status_utc or criada_utc, "StatusLocal": status_local or criada_local})
    return eventos


def status_agentes(api: ZenviaAPI, banco: Banco) -> int:
    agora = datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)
    grupos = api.grupos()
    with ThreadPoolExecutor(max_workers=4) as pool:
        por_grupo = list(pool.map(lambda g: (g["id"], api.agentes_do_grupo(g["id"])), grupos))
    linhas = [{"ColetadoUtc": agora, "GrupoId": gid, "AgenteId": a["id"],
               "Disponivel": a.get("available"), "Status": a.get("status")}
              for gid, agentes in por_grupo for a in agentes]
    qtd = banco.upsert("zv.AgenteStatusSnapshot", ["ColetadoUtc", "GrupoId", "AgenteId"], linhas)
    log.info("status de agentes: %d fotos", qtd)
    return qtd


# ---------------------------------------------------------------- contatos dos tickets
def linha_contato(contato_id: str, c: Json | None) -> Linha:
    if not c:
        return {"ContatoId": contato_id, "Nome": None, "Telefone": None, "Email": None, "CustomData": None,
                "Encontrado": 0}
    canais = c.get("channels") or {}
    nome = " ".join(p for p in (c.get("firstName"), c.get("lastName")) if p) or None
    return {
        "ContatoId": contato_id, "Nome": nome,
        "Telefone": canais.get("mobile") or canais.get("landline") or canais.get("whatsapp"),
        "Email": canais.get("email"),
        "CustomData": json.dumps(c.get("customData") or {}, ensure_ascii=False), "Encontrado": 1,
    }


def contatos_dos_tickets(api: ZenviaAPI, banco: Banco, inicio: str, fim: str, paralelismo: int = 6) -> int:
    """Busca telefone e dados dos candidatos dos tickets do período. Só chama a API para quem ainda não está
    no banco (os contatos ficam guardados), então a segunda execução do mesmo período é instantânea."""
    _, linhas = banco.consultar(
        "SELECT DISTINCT j.value FROM zv.Ticket t, json_each(t.ClienteIds) j "
        "WHERE t.CriadoEm >= ? AND t.CriadoEm < ? "
        "AND j.value NOT IN (SELECT ContatoId FROM zv.Contato)",
        f"{inicio} 00:00:00", f"{date.fromisoformat(fim) + timedelta(days=1)} 00:00:00")
    faltando = [i for (i,) in linhas if i]
    if not faltando:
        return 0
    with ThreadPoolExecutor(max_workers=paralelismo) as pool:
        resultados = list(pool.map(lambda i: linha_contato(i, api.contato(i)), faltando))
    qtd = banco.upsert("zv.Contato", ["ContatoId"], resultados, carimbo="AtualizadoUtc")
    log.info("contatos dos tickets: %d novos (%d sem cadastro na Zenvia)", qtd,
             sum(1 for r in resultados if not r["Encontrado"]))
    return qtd


# ---------------------------------------------------------------- tickets
def linha_ticket(t: Json) -> Linha:
    status = t.get("status") or {}
    primeira = t.get("firstAction") or {}
    return {
        "TicketId": t["id"], "Tipo": t.get("type"), "Origem": t.get("origin"), "Assunto": t.get("subject"),
        "ClienteIds": json.dumps(t.get("clients") or []), "DonoId": t.get("ownerId"),
        "EquipeId": _id(t.get("ownerTeam")), "Equipe": _nome(t.get("ownerTeam")),
        "CategoriaId": _id(t.get("category")), "Categoria": _nome(t.get("category")),
        "UrgenciaId": _id(t.get("urgency")), "Urgencia": _nome(t.get("urgency")),
        "StatusId": status.get("id"), "Status": status.get("name"), "StatusTipo": status.get("type"),
        "ServicoId": _id(t.get("service")), "Servico": _nome(t.get("service")),
        "Justificativa": _nome(t.get("justification")), "SlaPolitica": _nome(t.get("agreement")),
        "SlaPrimeiraRespostaMin": t.get("responseTime"), "SlaSolucaoMin": t.get("solutionTime"),
        "PrazoPrimeiraResposta": para_local(t.get("responseAt")),
        "PrimeiraRespostaReal": para_local(t.get("realResponseAt")),
        "PrazoSolucao": para_local(t.get("solutionAt")),
        "CriadoEm": para_local(t.get("createdAt")), "CriadoPorId": t.get("createdById"),
        "AtualizadoEm": para_local(t.get("updatedAt")), "ResolvidoEm": para_local(t.get("resolvedAt")),
        "ReabertoEm": para_local(t.get("reopenedAt")), "FechadoEm": para_local(t.get("closedAt")),
        "PrimeiraAcao": primeira.get("name") or primeira.get("type"),
        "PrimeiraAcaoEm": para_local(primeira.get("createdAt")),
        "Json": json.dumps(t, ensure_ascii=False),
    }


def _historico_ticket(api: ZenviaAPI, ticket_id: str) -> tuple[list[Linha], list[Linha]]:
    status = [{
        "TicketId": ticket_id, "AtualizadoEm": para_local(m["updatedAt"]), "StatusId": m["status"]["id"],
        "Status": m["status"].get("name"), "StatusTipo": m["status"].get("type"),
        "Justificativa": _nome(m.get("justification")),
        "PermanenciaSeg": m.get("permanencyTimeFullTime"), "PermanenciaUtilSeg": m.get("permanencyTimeWorkingTime"),
        "AlteradoPorId": m.get("updatedById"),
    } for m in api.ticket_mudancas_status(ticket_id) if m.get("updatedAt") and _id(m.get("status")) is not None]
    donos = [{
        "TicketId": ticket_id, "AtualizadoEm": para_local(m["updatedAt"]), "DonoId": m.get("ownerId") or "",
        "EquipeId": _id(m.get("ownerTeam")), "Equipe": _nome(m.get("ownerTeam")),
        "PermanenciaSeg": m.get("permanencyTimeFullTime"), "PermanenciaUtilSeg": m.get("permanencyTimeWorkingTime"),
        "AlteradoPorId": m.get("updatedById"),
    } for m in api.ticket_mudancas_dono(ticket_id) if m.get("updatedAt")]
    return status, donos


def tickets(api: ZenviaAPI, banco: Banco, inicio: str, fim: str, *, detalhes: bool = False,
            paralelismo: int = 6) -> dict[str, int]:
    encontrados: dict[str, Json] = {}
    for dia in dias(inicio, fim):
        for t in api.tickets(criado_em=dia):
            encontrados[t["id"]] = t
        for t in api.tickets(atualizado_em=dia):
            encontrados[t["id"]] = t
    resultado = {"tickets": banco.upsert("zv.Ticket", ["TicketId"],
                                         map(linha_ticket, encontrados.values()), carimbo="ColetadoUtc")}
    if detalhes and encontrados:
        status: list[Linha] = []
        donos: list[Linha] = []
        with ThreadPoolExecutor(max_workers=paralelismo) as pool:
            for s, d in pool.map(lambda tid: _historico_ticket(api, tid), encontrados):
                status.extend(s)
                donos.extend(d)
        resultado["mudancas_status"] = banco.upsert(
            "zv.TicketStatusMudanca", ["TicketId", "AtualizadoEm", "StatusId"], status)
        resultado["mudancas_dono"] = banco.upsert(
            "zv.TicketDonoMudanca", ["TicketId", "AtualizadoEm", "DonoId"], donos)
    log.info("tickets: %s", resultado)
    return resultado
