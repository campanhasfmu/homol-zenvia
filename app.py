from __future__ import annotations
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import pandas as pd
import streamlit as st
import altair as alt
from nca_api import NCAClient, NCAError

TZ = ZoneInfo("America/Sao_Paulo")
st.set_page_config(page_title="Tráfego e Performance FMU · NCA", page_icon="📊", layout="wide")
st.markdown("""<style>
#MainMenu,footer,header[data-testid="stHeader"],[data-testid="stToolbar"],[data-testid="stDecoration"],[data-testid="stSidebar"]{display:none!important}
.block-container{padding:1rem 1.4rem 2rem;max-width:100%!important}
.stApp{background:#f4f6f8;color:#20252b}
[data-testid="stMetric"]{background:#fff;border:1px solid #e8ecef;border-radius:12px;padding:13px 15px;box-shadow:0 2px 8px #1f2d3d0a}
[data-testid="stMetricLabel"]{color:#606a73;font-size:12px}
[data-testid="stMetricValue"]{color:#18212a;font-weight:700}
section[data-testid="stSidebar"]{display:none}
</style>""", unsafe_allow_html=True)


def secret(k):
    try: v=st.secrets.get(k,"")
    except Exception: v=""
    return str(v or os.getenv(k,"")).strip()

st.markdown("<div style='background:#fff;border-radius:14px;padding:18px 22px;margin-bottom:14px;border:1px solid #e8ecef'><div style='font-size:21px;font-weight:750;color:#17212b'>Tráfego e Performance · Central WhatsApp FMU</div><div style='color:#6b747d;font-size:12px;margin-top:3px'>Nova arquitetura · Zenvia NCA</div></div>",unsafe_allow_html=True)

# Os dois Secrets existentes são mantidos. O NCA será consultado com o token Chat
# como primeira opção; caso não exista, usa o token v2. A tela informa qual foi usado.
token_chat=secret("ZENVIA_CHAT_TOKEN")
token_api=secret("ZENVIA_API_TOKEN")
token=token_chat or token_api
origem="ZENVIA_CHAT_TOKEN" if token_chat else "ZENVIA_API_TOKEN"
if not token:
    st.error("Configure ZENVIA_CHAT_TOKEN e/ou ZENVIA_API_TOKEN nos Secrets do Streamlit.")
    st.stop()

hoje=datetime.now(TZ).date()
primeiro=hoje.replace(day=1)
with st.container(border=True):
    st.markdown("**Filtros do relatório**")
    a,b,c,d,e=st.columns([1,1,1.7,1.2,.8],vertical_alignment="bottom")
    with a: ini=st.date_input("Data inicial",value=hoje,min_value=date(2020,1,1),max_value=hoje)
    with b: fim=st.date_input("Data final",value=hoje,min_value=date(2020,1,1),max_value=hoje)
    with c: grupo_label=st.selectbox("Fila",["Todas as filas"])
    with d: dia=st.date_input("Dia intradiário",value=hoje,min_value=date(2020,1,1),max_value=hoje)
    with e: atualizar=st.button("Atualizar",type="primary",use_container_width=True)
if ini>fim:
    st.error("A data inicial não pode ser posterior à data final."); st.stop()

@st.cache_data(ttl=3600,show_spinner=False)
def carregar(token_value, start, end, force_key):
    api=NCAClient(token_value)
    grupos=api.groups()
    conv=api.conversations(start,end)
    return grupos,conv

try:
    with st.spinner("Consultando conversas e filas do NCA..."):
        grupos, conversas=carregar(token,ini,fim,datetime.now().isoformat() if atualizar else "cache")
except Exception as exc:
    st.error(f"Não foi possível consultar a API NCA: {exc}")
    st.info("A API foi chamada com o token configurado, usando X-API-TOKEN e Authorization Bearer. Se retornar 401/403, será necessário validar a permissão NCA desse token.")
    st.stop()

nomes_grupo={str(g.get("id")):g.get("displayName") or g.get("name") or str(g.get("id")) for g in grupos}
# O filtro de grupo é construído após consultar a lista de grupos.
with st.container(border=True):
    st.caption("Filtragem por fila")
    selecionada=st.selectbox("Fila de atendimento",["Todas as filas"]+sorted(set(nomes_grupo.values())))
if selecionada!="Todas as filas":
    ids={k for k,v in nomes_grupo.items() if v==selecionada}
    conversas=[x for x in conversas if str(x.get("groupId") or "") in ids]

rows=[]
for x in conversas:
    dt=x.get("_created_local")
    rows.append({
        "ID":x.get("id"),"Data":dt,"Data (dia)":dt.date() if dt else None,
        "Status":x.get("status","Não informado"),
        "Fila":nomes_grupo.get(str(x.get("groupId") or ""),"Sem fila"),
        "Agente ID":x.get("userId") or "Sem agente",
        "Canal":x.get("channel","Não informado"),
        "Contato":x.get("to") or "",
    })
df=pd.DataFrame(rows)
if not df.empty:
    df["Data"]=pd.to_datetime(df["Data"])
    df["Data (dia)"]=pd.to_datetime(df["Data (dia)"]).dt.date

st.caption(f"Fonte: NCA · Token selecionado: {origem} · Conversas retornadas: {len(df):,} · Filas habilitadas: {len(grupos)}")

# Os status são contados conforme a semântica documentada do NCA. Não equivalem
# a tabulações de venda nem a métricas de duração sem eventos/mensagens históricos.
status=df["Status"].astype(str).str.upper() if not df.empty else pd.Series(dtype=str)
total=len(df)
encerradas=int(status.eq("CLOSED").sum())
abertas=int((~status.isin(["CLOSED"])).sum())
transferidas=int(status.eq("TRANSFERRED").sum())
colunas=st.columns(5)
for col,(label,val) in zip(colunas,[
    ("Conversas no período",total),("Em aberto (status atual)",abertas),
    ("Encerradas",encerradas),("Transferidas (status atual)",transferidas),
    ("Filas habilitadas",len(grupos))]): col.metric(label,f"{val:,}")

abas=st.tabs(["Visão Geral","Intervalo","Agentes","Filas","Dados NCA"])
with abas[0]:
    st.subheader("Conversas por dia")
    if not df.empty:
        diario=df.groupby("Data (dia)").size().rename("Conversas").reset_index()
        diario["Dia"]=diario["Data (dia)"].astype(str)
        st.bar_chart(diario.set_index("Dia")["Conversas"],use_container_width=True)
        st.dataframe(diario[["Dia","Conversas"]],use_container_width=True,hide_index=True)
    else: st.info("Nenhuma conversa encontrada no período selecionado.")
    st.info("Aceite, Recusa, Agendamento, conversões e TMT Médio não são inferidos da listagem de conversas. Esses indicadores dependem dos motivos de encerramento e/ou dos eventos de mensagens/status do NCA.")
with abas[1]:
    st.subheader("Distribuição intradiária")
    if not df.empty:
        intr=df[df["Data (dia)"]==dia]
        if not intr.empty:
            intr=intr.assign(Horário=intr["Data"].dt.strftime("%H:00"))
            serie=intr.groupby("Horário").size().rename("Conversas").reset_index()
            st.bar_chart(serie.set_index("Horário"))
        else: st.info("Não há conversas para o dia escolhido.")
    st.caption("A API de listagem fornece createdAt e statusTimestamp; não fornece, nessa operação, o histórico completo de cada mudança de status nem a duração da fila.")
with abas[2]:
    st.subheader("Conversas por agente")
    if not df.empty:
        ag=df.groupby("Agente ID").size().rename("Conversas").reset_index().sort_values("Conversas",ascending=False)
        st.dataframe(ag,use_container_width=True,hide_index=True)
        st.caption("A listagem de agentes por grupo retorna nomes e disponibilidade atual. O identificador userId da conversa será associado aos nomes quando o endpoint de agentes o retornar.")
with abas[3]:
    st.subheader("Conversas por fila")
    if not df.empty:
        fl=df.groupby("Fila").size().rename("Conversas").reset_index().sort_values("Conversas",ascending=False)
        st.bar_chart(fl.set_index("Fila")); st.dataframe(fl,use_container_width=True,hide_index=True)
with abas[4]:
    st.subheader("Status disponíveis na API")
    st.write("CONVERSATION_CREATED · QUEUED · STARTED · CLAIMED · DISTRIBUTED_TO_USER · TRANSFERRED · SNOOZED · UNSNOOZED · CLOSED")
    st.dataframe(df,use_container_width=True,hide_index=True)

st.divider()
st.caption("Versão inicial NCA somente leitura. A classificação comercial e métricas de tempo serão habilitadas após integrar motivos de encerramento e receber eventos CONVERSATION_STATUS e CONVERSATION_MESSAGE.")
