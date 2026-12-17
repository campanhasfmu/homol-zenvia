from __future__ import annotations

import json
import logging
import os
import re
import time
import threading
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

import streamlit as st
import base64

# The Zenvia Chat API and the original FMU dashboard logic are reused unchanged.
from zvrel.db import Banco
from zvrel.painel import Painel, Parametros, Pedido
from zvrel.painel_coleta import Coletor, preparar_banco, gravar
from zvrel.api import ZenviaAPI
from zvrel import coleta
from zvrel.repositorio import Repositorio
from zvrel.relatorios import Contexto
from zvrel.consolidacao import classificar_tabulacao
import pandas as pd
import csv

# Zenvia Chat timestamps are interpreted in Brasilia time by the original project.
os.environ.setdefault("TZ", "America/Sao_Paulo")
if hasattr(time, "tzset"):
    time.tzset()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("zenvia_streamlit")

st.set_page_config(
    page_title="Tráfego e Performance | Central WhatsApp FMU",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
    <style>
      #MainMenu, footer, header[data-testid="stHeader"], [data-testid="stToolbar"],
      [data-testid="stDecoration"], [data-testid="stStatusWidget"],
      [data-testid="stSidebar"], [data-testid="collapsedControl"] {display:none !important;}
      .block-container {padding:0 !important; max-width:100% !important;}
      [data-testid="stAppViewContainer"], .stApp, [data-testid="stMain"] {
        background:#f4f6f8 !important; color:#20252b !important;
      }
      iframe {border:0 !important; width:100% !important;}
      div[data-testid="stVerticalBlock"] {gap:0 !important;}
      /* Filtros nativos posicionados em um card branco compacto */
      [data-testid="stVerticalBlockBorderWrapper"] {
        background:#fff !important; border:1px solid #e7ebee !important;
        border-radius:12px !important; padding:10px 12px !important;
        box-shadow:0 2px 10px rgba(31,45,61,.045) !important;
      }
      [data-testid="stHorizontalBlock"] {align-items:end !important; gap:9px !important;}
      [data-testid="stDateInput"] label, [data-testid="stSelectbox"] label {
        color:#20252b !important; font-size:11px !important; font-weight:600 !important;
        margin-bottom:4px !important;
      }
      [data-testid="stDateInput"] input {
        height:38px !important; min-height:38px !important; background:#fff !important;
        color:#111 !important; border:1px solid #20252b !important;
        border-radius:8px !important; font-size:12px !important;
      }
      [data-testid="stDateInput"] button {
        height:36px !important; background:#fff !important; border:0 !important;
        color:#111 !important; box-shadow:none !important;
      }
      [data-testid="stDateInput"] button svg {color:#111 !important; fill:#111 !important;}
      [data-testid="stSelectbox"] [data-baseweb="select"] > div {
        height:38px !important; min-height:38px !important; background:#fff !important;
        color:#111 !important; border:1px solid #20252b !important;
        border-radius:8px !important; box-shadow:none !important; font-size:12px !important;
      }
      [data-testid="stSelectbox"] [data-baseweb="select"] * {color:#111 !important;}
      [data-testid="stSelectbox"] [data-baseweb="select"] svg {fill:#111 !important;}
      [data-testid="stButton"] button {
        height:38px !important; min-height:38px !important; border-radius:8px !important;
        background:#39a975 !important; border:1px solid #39a975 !important;
        color:#fff !important; font-weight:650 !important; font-size:12px !important;
      }
      @media(max-width:850px) {
        [data-testid="stHorizontalBlock"] {flex-wrap:wrap !important;}
        [data-testid="stHorizontalBlock"] > [data-testid="column"] {
          min-width:150px !important; flex:1 1 150px !important;
        }
      }
    </style>
    """,
    unsafe_allow_html=True,
)

def _secret(name: str, default: str = "") -> str:
    """Read Streamlit Secrets first, then environment variables."""
    try:
        value = st.secrets.get(name, default)
    except Exception:
        value = default
    return str(value or os.environ.get(name, default)).strip()


@st.cache_resource(show_spinner=False)
def iniciar_runtime(token: str, intervalo: int, dias_historico: int):
    """One shared collector/database per Streamlit process, shared by all viewers."""
    db_path = Path(os.environ.get("ZVREL_DB_PATH", "/tmp/zenvia_fmu_painel.db"))
    banco = Banco(db_path)
    preparar_banco(banco)
    coletor = Coletor(
        token,
        banco,
        intervalo=max(int(intervalo), 30),
        dias_historico=max(int(dias_historico), 1),
    )
    # O runtime e compartilhado pelo cache_resource; inicia o coletor uma unica vez.
    coletor.start()
    painel = Painel(banco, Parametros.do_ambiente(), coletor)
    return banco, coletor, painel


@st.cache_resource(show_spinner=False)
def estado_cache_mensal():
    # Cache compartilhado entre sessões enquanto o processo do Streamlit estiver ativo.
    return {
        "lock": threading.RLock(), "mes": None, "token_hash": None,
        "tickets": {}, "dias_carregados": set(),
        "hoje_atualizado_em": None, "erro": None, "dimensoes_ok": False,
    }


def _nome_servico(valor):
    if isinstance(valor, dict):
        return valor.get("name") or valor.get("title") or valor.get("id") or ""
    return str(valor or "")


def _buscar_tickets_dia(api: ZenviaAPI, dia: date) -> dict:
    """Busca tickets criados e atualizados em um único dia."""
    encontrados = {}
    chave = dia.isoformat()
    for ticket in api.tickets(criado_em=chave):
        if ticket.get("id"):
            encontrados[str(ticket["id"])] = ticket
    for ticket in api.tickets(atualizado_em=chave):
        if ticket.get("id"):
            encontrados[str(ticket["id"])] = ticket
    return encontrados


def _atualizar_cache_tickets(token: str, hoje: date, banco, *, atualizar_hoje: bool = False) -> dict:
    """Carrega o mês completo com gravação incremental por dia e mantém cache entre filtros."""
    if not token:
        raise RuntimeError("Token da API de tickets não configurado. Adicione ZENVIA_API_TOKEN aos Secrets.")

    estado = estado_cache_mensal()
    primeiro_dia = hoje.replace(day=1)
    chave_mes = primeiro_dia.strftime("%Y-%m")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

    with estado["lock"]:
        if estado.get("mes") != chave_mes or estado.get("token_hash") != token_hash:
            estado.update({"mes": chave_mes, "token_hash": token_hash, "tickets": {},
                           "dias_carregados": set(), "hoje_atualizado_em": None,
                           "erro": None, "dimensoes_ok": False})

        # Sincroniza a dimensão de agentes uma vez por mês para resolver ownerId em nomes,
        # usando a mesma dimensão consultada pelo R16.
        if not estado.get("dimensoes_ok"):
            try:
                with ZenviaAPI(token) as api:
                    agentes = {}
                    for grupo in api.grupos():
                        for agente in api.agentes_do_grupo(str(grupo.get("id") or "")):
                            agente_id = str(agente.get("id") or "").strip()
                            if agente_id:
                                agentes[agente_id] = {
                                    "AgenteId": agente_id,
                                    "Nome": agente.get("firstName"),
                                    "Sobrenome": agente.get("lastName"),
                                }
                    banco.upsert("zv.Agente", ["AgenteId"], agentes.values(), carimbo="AtualizadoUtc")
                estado["dimensoes_ok"] = True
            except Exception:
                log.exception("Falha ao sincronizar dimensões (agentes) da Zenvia")

        faltantes = [
            primeiro_dia + timedelta(days=n)
            for n in range((hoje - primeiro_dia).days)
            if (primeiro_dia + timedelta(days=n)).isoformat() not in estado["dias_carregados"]
        ]
        precisa_hoje = atualizar_hoje or estado["hoje_atualizado_em"] is None
        tarefas = faltantes + ([hoje] if precisa_hoje else [])
        falhas = []

        # Processa e salva cada dia separadamente. Uma falha pontual não descarta
        # os demais resultados do mês e os dias com erro serão tentados novamente.
        for dia in tarefas:
            try:
                with ZenviaAPI(token) as api:
                    resultado = _buscar_tickets_dia(api, dia)
                estado["tickets"].update(resultado)
                if dia == hoje:
                    estado["hoje_atualizado_em"] = datetime.now(ZoneInfo("America/Sao_Paulo")).isoformat()
                else:
                    estado["dias_carregados"].add(dia.isoformat())
            except Exception as exc:
                falhas.append(f"{dia:%d/%m}: {exc}")
                log.exception("Falha ao carregar tickets de %s", dia.isoformat())

        estado["erro"] = "; ".join(falhas) if falhas else None
        esperados = max((hoje - primeiro_dia).days, 0)
        log.info("cache mensal de tickets: %s/%s dias históricos, hoje atualizado=%s, total=%s tickets, falhas=%s",
                 len(estado["dias_carregados"]), esperados,
                 bool(estado["hoje_atualizado_em"]), len(estado["tickets"]), len(falhas))
        return {
            "tickets": dict(estado["tickets"]),
            "erro": estado.get("erro"),
            "atualizado_em": estado.get("hoje_atualizado_em"),
            "dias_carregados": len(estado["dias_carregados"]),
            "dias_esperados": esperados,
        }


def _indicadores_do_cache(cache: dict, ini: date, fim: date) -> dict:
    """Calcula os indicadores do intervalo usando somente os tickets já armazenados em memória."""
    ajustes = {}
    for caminho in (Path(__file__).parent / "dados" / "tabulacoes.csv",
                    Path(__file__).parent / "tabulacoes.csv"):
        if caminho.exists():
            try:
                tabela = pd.read_csv(caminho, sep=";", dtype=str, encoding="utf-8-sig").fillna("")
                if {"Tabulação", "Grupo"}.issubset(tabela.columns):
                    ajustes = dict(zip(tabela["Tabulação"].str.strip(),
                                       tabela["Grupo"].str.strip().str.upper()))
                    break
            except Exception:
                log.exception("Não foi possível ler os ajustes manuais de tabulação: %s", caminho)

    contagens = {"ACEITE": 0, "RECUSA": 0, "AGENDAMENTO": 0, "IMPRODUTIVA NEGOCIO": 0}
    por_ticket = {}
    for ticket in cache.get("tickets", {}).values():
        criado = ticket.get("createdAt")
        if not criado:
            continue
        try:
            dt = datetime.fromisoformat(str(criado).replace("Z", "+00:00"))
            data_local = dt.astimezone(ZoneInfo("America/Sao_Paulo")).date() if dt.tzinfo else dt.date()
        except (ValueError, TypeError):
            continue
        if not (ini <= data_local <= fim):
            continue
        servico = _nome_servico(ticket.get("service")).strip()
        grupo = classificar_tabulacao(servico, ajustes)
        if grupo in contagens:
            contagens[grupo] += 1
        # Snapshot com os campos-base da R16 para as novas abas de tabulação.
        por_ticket[str(ticket.get("id"))] = {
            "grupo": grupo, "criado": dt.isoformat(),
            "dono_id": str(ticket.get("ownerId") or "").strip() or None,
            "servico": servico,
        }

    aceite, recusa = contagens["ACEITE"], contagens["RECUSA"]
    agendamento, improdutivo = contagens["AGENDAMENTO"], contagens["IMPRODUTIVA NEGOCIO"]
    encerrados = aceite + recusa + agendamento + improdutivo
    produtivos = aceite + recusa + agendamento
    return {"aceite": aceite, "recusa": recusa, "encerrados": encerrados,
            "produtivos": produtivos,
            "conv_produtivos": aceite / produtivos if produtivos else None,
            "conv_geral": aceite / encerrados if encerrados else None,
            "por_ticket": por_ticket}


def _dados_tabulacoes_r16(indicadores: dict, banco, fila_selecionada: str = "") -> dict:
    """Agrega a base R16 por Dono e Departamento (Chat), sem cruzar com métricas do Chat."""
    por_ticket = (indicadores or {}).get("por_ticket", {})
    if not por_ticket:
        return {"agentes": [], "filas": [], "top_servicos": []}

    nomes_agentes = {}
    departamentos = {}
    try:
        _, agentes_db = banco.consultar(
            "SELECT AgenteId, Nome, Sobrenome FROM zv.Agente WHERE AgenteId IS NOT NULL")
        for agente_id, nome, sobrenome in agentes_db:
            if agente_id:
                nome_completo = " ".join(str(p).strip() for p in (nome, sobrenome)
                                         if p and str(p).strip())
                nomes_agentes[str(agente_id).strip()] = nome_completo or str(agente_id).strip()
    except Exception:
        log.exception("Não foi possível carregar os nomes dos donos da R16")

    try:
        _, linhas_chat = banco.consultar(
            "SELECT TicketId, CriadoEm, DepartamentoNome FROM zv.ChatAtendimento "
            "WHERE TicketId IS NOT NULL AND TicketId <> '' ORDER BY CriadoEm")
        for ticket_id, criado, departamento in linhas_chat:
            chave = str(ticket_id or "").strip()
            if chave:
                departamentos[chave] = str(departamento or "").strip() or "(sem fila)"
    except Exception:
        log.exception("Não foi possível carregar Departamento (Chat) da R16")

    grupos = {"ACEITE", "RECUSA", "AGENDAMENTO", "IMPRODUTIVA NEGOCIO"}
    def novo_grupo():
        return {"aceite": 0, "recusa": 0, "agendamento": 0, "improdutivo": 0}

    por_agente, por_fila, servicos = {}, {}, {}
    for ticket_id, info in por_ticket.items():
        servico = str(info.get("servico") or "").strip()
        dono_id = str(info.get("dono_id") or "").strip()
        # Evita exibir IDs internos como nomes quando não há correspondência na dimensão R16.
        dono = nomes_agentes.get(dono_id, "SEM DONO")
        fila = departamentos.get(str(ticket_id).strip(), "(sem fila)")
        if fila_selecionada and fila != fila_selecionada:
            continue
        if servico:
            servicos[servico] = servicos.get(servico, 0) + 1

        grupo = str(info.get("grupo") or "").strip().upper()
        if grupo not in grupos:
            continue

        chave_contagem = {
            "ACEITE": "aceite",
            "RECUSA": "recusa",
            "AGENDAMENTO": "agendamento",
            "IMPRODUTIVA NEGOCIO": "improdutivo",
        }[grupo]
        por_agente.setdefault(dono, novo_grupo())[chave_contagem] += 1
        por_fila.setdefault(fila, novo_grupo())[chave_contagem] += 1

    def finalizar(chave, nome, contagem):
        aceite = contagem["aceite"]
        recusa = contagem["recusa"]
        agendamento = contagem["agendamento"]
        improdutivo = contagem["improdutivo"]
        produtivos = aceite + recusa + agendamento
        totais = produtivos + improdutivo
        return {
            chave: nome,
            "aceite": aceite,
            "recusa": recusa,
            "agendamento": agendamento,
            "improdutivo": improdutivo,
            "produtivos": produtivos,
            "totais": totais,
            "conversao": aceite / produtivos if produtivos else None,
        }

    agentes = [finalizar("agente", nome, n) for nome, n in por_agente.items()]
    filas = [finalizar("fila", nome, n) for nome, n in por_fila.items()]
    agentes.sort(key=lambda x: (x["produtivos"], x["totais"]), reverse=True)
    filas.sort(key=lambda x: (x["produtivos"], x["totais"]), reverse=True)
    top_servicos = [
        {"servico": nome, "quantidade": qtd}
        for nome, qtd in sorted(servicos.items(), key=lambda x: x[1], reverse=True)[:5]
    ]
    return {"agentes": agentes, "filas": filas, "top_servicos": top_servicos}


def _anexar_metricas_tabulacao(dados: dict, banco, indicadores: dict, fila_selecionada: str = "") -> None:
    """Distribui tabulações usando as mesmas chaves da R16: Dono e Departamento (Chat)."""
    por_ticket = (indicadores or {}).get("por_ticket", {})
    if not por_ticket:
        return

    # R16.Dono = ownerId do ticket convertido para nome pela dimensão zv.Agente.
    _, agentes = banco.consultar(
        "SELECT AgenteId, Nome, Sobrenome FROM zv.Agente WHERE AgenteId IS NOT NULL")
    nomes_agentes = {}
    for agente_id, nome, sobrenome in agentes:
        nome_completo = " ".join(str(p).strip() for p in (nome, sobrenome) if p and str(p).strip())
        if agente_id:
            nomes_agentes[str(agente_id).strip()] = nome_completo or str(agente_id).strip()

    # R16.Departamento (Chat) = departamento do atendimento mais recente vinculado ao TicketId.
    _, linhas_chat = banco.consultar(
        "SELECT TicketId, CriadoEm, DepartamentoNome FROM zv.ChatAtendimento "
        "WHERE TicketId IS NOT NULL AND TicketId <> '' ORDER BY CriadoEm")
    departamento_por_ticket = {}
    for ticket_id, criado, departamento in linhas_chat:
        chave = str(ticket_id).strip()
        if chave:
            departamento_por_ticket[chave] = departamento or "(sem fila)"

    grupos_validos = {"ACEITE", "RECUSA", "AGENDAMENTO", "IMPRODUTIVA NEGOCIO"}
    def novo():
        return {"aceite": 0, "recusa": 0, "agendamento": 0, "improdutivo": 0}

    por_agente, por_fila, por_slot = {}, {}, {}
    for ticket_id, info in por_ticket.items():
        ticket_id = str(ticket_id).strip()
        grupo = info.get("grupo")
        if grupo not in grupos_validos:
            continue

        # Dono segue exatamente o R16: ownerId -> zv.Agente.Nome + Sobrenome.
        dono_id = str(info.get("dono_id") or "").strip()
        dono = nomes_agentes.get(dono_id, dono_id or "SEM DONO")
        # Departamento (Chat) é o campo de departamento associado ao TicketId na R16.
        fila = departamento_por_ticket.get(ticket_id, "(sem fila)")
        if fila_selecionada and fila != fila_selecionada:
            continue

        dt = datetime.fromisoformat(info["criado"])
        slot = f"{dt.hour:02d}:{'30' if dt.minute >= 30 else '00'}"
        destino = {"ACEITE": "aceite", "RECUSA": "recusa", "AGENDAMENTO": "agendamento",
                   "IMPRODUTIVA NEGOCIO": "improdutivo"}[grupo]
        por_agente.setdefault(dono, novo())[destino] += 1
        por_fila.setdefault(fila, novo())[destino] += 1
        por_slot.setdefault(slot, novo())[destino] += 1

    def finalizar(contagem):
        aceite, recusa = contagem["aceite"], contagem["recusa"]
        produtivos = aceite + recusa + contagem["agendamento"]
        totais = produtivos + contagem["improdutivo"]
        return {"aceite": aceite, "recusa": recusa, "atend_produtivos": produtivos,
                "atend_totais": totais, "conversao": aceite / produtivos if produtivos else None}

    for linha in dados.get("agentes", []):
        nome_agente = str(linha.get("agente") or "").strip()
        linha.update(finalizar(por_agente.get(nome_agente, novo())))
    for linha in dados.get("filas", []):
        nome_fila = str(linha.get("fila") or "").strip()
        linha.update(finalizar(por_fila.get(nome_fila, novo())))
    for linha in dados.get("intra", []):
        horario = str(linha.get("h") or "").strip()
        linha.update(finalizar(por_slot.get(horario, novo())))


def _html_painel(dados: dict, indicadores_api: dict | None = None) -> str:
    """Render the dashboard using a data snapshot calculated in Python."""
    html_path = Path(__file__).parent / "zvrel" / "web" / "painel.html"
    html = html_path.read_text(encoding="utf-8")
    payload = json.dumps(dados, ensure_ascii=False, default=str).replace("</", "<\\/")
    # Streamlit owns the filters and refresh cadence. Keep the original dashboard's
    # tabs, tables, charts, KPI cards and visual identity inside the HTML component.
    html = html.replace(
        '<style>',
        '<style>\n'
        'header{display:none !important;} .filtros,.filter-panel{display:none !important;} '
        '.topline{display:flex !important;background:#fff !important;color:#111 !important;'
        'border:1px solid #edf0f2 !important;border-radius:12px !important;'
        'padding:16px 18px !important;margin:0 0 16px !important;'
        'box-shadow:0 2px 10px rgba(31,45,61,.045) !important;} '
        '.page-title{color:#111 !important;} '
        '.page-sub,.status-line{color:#5f6871 !important;}',
        1,
    )
    html = html.replace(
        '<div class="filtros">',
        '<div class="filtros" style="display:none">',
        1,
    )
    html = html.replace(
        '<div id="aviso"></div>',
        '<div id="aviso" style="display:none"></div>',
        1,
    )
    replacement = r"""
function carregar(){
  D = window.__PAINEL_DATA__ || {};
  if(!D || !D.meta){ $('status').textContent='Aguardando dados da API Zenvia…'; return; }
  montarFiltros(); renderAgora(); avisoColeta();
  if(D.vazio){
    $('status').textContent='Sem atendimentos no período'+(D.meta.carga_inicial&&D.meta.carga_inicial!=='ok'?' · '+D.meta.carga_inicial:'');
    return;
  }
  renderGeral(); renderIntervalo(); renderAgentes(); renderAgDia(); renderAgIntra(); renderFilas();
  renderTabulacoesAgentes(); renderTabulacoesFilas();
  $('status').textContent=`Zenvia Chat · última coleta ${D.meta.lido_em || '–'}`;
}
"""
    html, count = re.subn(
        r"async function carregar\(\)\s*\{.*?\n\}",
        replacement,
        html,
        count=1,
        flags=re.S,
    )
    if count != 1:
        raise RuntimeError("Não foi possível adaptar a função de atualização do painel original.")
    html = html.replace(
        "carregar();\n</script>",
        f"window.__PAINEL_DATA__ = {payload};\ncarregar();\n</script>",
        1,
    )
    return html


def painel_tempo_real():
    token = _secret("ZENVIA_CHAT_TOKEN")
    if not token:
        st.error("Token do Zenvia Chat não configurado. Adicione ZENVIA_CHAT_TOKEN aos Secrets do Streamlit.")
        st.code('ZENVIA_CHAT_TOKEN = "seu_token"', language="toml")
        st.stop()

    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    primeiro_dia = hoje.replace(day=1)
    dias_mes = (hoje - primeiro_dia).days + 1
    intervalo = int(_secret("PAINEL_INTERVALO_SEG", "60") or 60)

    try:
        _, coletor, painel = iniciar_runtime(token, intervalo, dias_mes)
    except Exception as exc:
        log.exception("Falha ao iniciar o coletor Zenvia")
        st.error(f"Não foi possível iniciar a conexão com a Zenvia: {exc}")
        st.stop()

    # Os filtros são o primeiro elemento visível da página.
    # Os filtros continuam sendo widgets reais do Streamlit; apenas sua apresentação
    # foi reorganizada para ocupar o card branco no cabeçalho do painel.
    with st.container(border=True):
        st.caption("Filtros do relatório")
        c_ini, c_fim, c_fila, c_dia, c_atualizar = st.columns(
            [1.0, 1.0, 1.7, 1.15, 0.82], vertical_alignment="bottom"
        )
        with c_ini:
            ini = st.date_input(
                "Data inicial", value=hoje, min_value=primeiro_dia,
                max_value=hoje, key="f_ini_mensal"
            )
        with c_fim:
            fim = st.date_input(
                "Data final", value=hoje, min_value=primeiro_dia,
                max_value=hoje, key="f_fim_mensal"
            )
        with c_fila:
            opcoes_fila = painel.filas(primeiro_dia)
            fila = st.selectbox(
                "Fila", ["Todas as filas", *opcoes_fila], key="f_fila"
            )
        if ini > fim:
            st.error("A data inicial não pode ser posterior à data final.")
            st.stop()

        dias_periodo = [ini + timedelta(days=n) for n in range((fim - ini).days + 1)]
        with c_dia:
            dia = st.selectbox(
                "Dia intradiário", dias_periodo,
                index=len(dias_periodo) - 1,
                format_func=lambda d: d.strftime("%d/%m/%Y"),
                key="f_dia_mensal"
            )
        with c_atualizar:
            atualizar = st.button("Atualizar", use_container_width=True)

    if coletor.ultimo_erro:
        st.warning(f"Falha na última coleta: {coletor.ultimo_erro}")

    token_api = _secret("ZENVIA_API_TOKEN")
    cache_tickets = None
    try:
        with st.spinner("Preparando cache mensal da Zenvia (somente na primeira carga)..."):
            cache_tickets = _atualizar_cache_tickets(token_api, hoje, coletor.banco, atualizar_hoje=atualizar)
    except Exception as exc:
        st.error(f"Não foi possível atualizar os tickets da Zenvia: {exc}")

    if atualizar:
        try:
            # Dias anteriores permanecem em cache. Só o dia atual é consultado novamente.
            if ini <= hoje <= fim:
                with coletor._fabrica() as api_chat:
                    total_chat = coletor.coletar_periodo(api_chat, hoje, hoje)
                    andamento = [i for i in api_chat.em_andamento() if isinstance(i, dict) and i.get("id") is not None]
                    gravar(coletor.banco, andamento, ativo=True)
                    from zvrel import chat
                    coletor.andamento = [chat.linha(i) for i in andamento]
                    coletor.ultima_coleta = datetime.now(ZoneInfo("America/Sao_Paulo"))
                    coletor.ultimo_erro = None
                    coletor.versao += 1
                st.success(f"Atualização concluída: {total_chat} atendimentos novos/atualizados de hoje. Histórico anterior preservado em cache.")
            else:
                st.success("Os dias anteriores já estão carregados. Nenhuma nova consulta histórica foi necessária.")
        except Exception as exc:
            log.exception("Falha na atualização manual do dia atual")
            st.error(f"Falha ao atualizar os dados do dia atual: {exc}")

    if coletor.carga_inicial != "ok":
        st.info(f"Carregando histórico do mês: {coletor.carga_inicial}. Os dados já carregados podem ser consultados enquanto o processo continua.")
    elif coletor.ultima_coleta:
        st.caption(f"Histórico do mês carregado · última coleta Chat: {coletor.ultima_coleta:%d/%m/%Y %H:%M:%S}")

    pedido = Pedido(ini=ini, fim=fim, fila="" if fila == "Todas as filas" else fila, dia=dia)
    try:
        dados = painel.dados(pedido)
    except Exception as exc:
        log.exception("Falha ao montar indicadores")
        st.error(f"Falha ao calcular o painel: {exc}")
        st.stop()

    if cache_tickets:
        if cache_tickets.get("erro"):
            st.warning(
                "Alguns dias da base de Tickets não foram carregados. "
                "Os dias concluídos permanecem disponíveis e os dias com falha serão tentados novamente. "
                f"Detalhes: {cache_tickets['erro']}"
            )
        elif cache_tickets.get("dias_carregados", 0) < cache_tickets.get("dias_esperados", 0):
            st.info(
                f"Carregando histórico de Tickets: {cache_tickets.get('dias_carregados', 0)} de "
                f"{cache_tickets.get('dias_esperados', 0)} dias históricos."
            )
        dados["indicadores_api"] = _indicadores_do_cache(cache_tickets, ini, fim)
        dados["tabulacoes_r16"] = _dados_tabulacoes_r16(
            dados["indicadores_api"], coletor.banco,
            "" if fila == "Todas as filas" else fila
        )
    else:
        dados["indicadores_api"] = {}
        dados["tabulacoes_r16"] = {"agentes": [], "filas": [], "top_servicos": []}
    # As tabelas de Intervalo, Agentes e Filas usam somente dados do Zenvia Chat.
    html_painel = _html_painel(dados)
    html_src = "data:text/html;base64," + base64.b64encode(
        html_painel.encode("utf-8")
    ).decode("ascii")
    st.iframe(html_src, height=2550)


painel_tempo_real()
