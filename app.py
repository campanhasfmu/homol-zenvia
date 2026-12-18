
from __future__ import annotations
import os, hashlib
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from nca_api import NCAClient, NCAError

st.set_page_config(
    page_title="Tráfego e Performance | FMU",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown("""
<style>
#MainMenu,footer,header,[data-testid="stToolbar"],[data-testid="stDecoration"],
[data-testid="stStatusWidget"],[data-testid="stSidebar"],[data-testid="collapsedControl"]{display:none!important}
.block-container{padding:1.15rem 2rem 2rem!important;max-width:100%!important}
.stApp{background:#f4f6f8;color:#20252b}
h1,h2,h3{color:#20252b}
[data-testid="stMetric"]{background:#fff;border:1px solid #e8ebef;border-radius:13px;padding:15px 17px;box-shadow:0 2px 9px #1f2d3d0a}
[data-testid="stMetricLabel"]{color:#606a73;font-size:12px}
[data-testid="stMetricValue"]{color:#20252b;font-weight:750}
div[data-testid="stVerticalBlockBorderWrapper"]{background:#fff;border:1px solid #e8ebef;border-radius:13px;padding:12px 15px}
.stButton>button{background:#39a975;color:white;border:0;border-radius:8px;font-weight:650;min-height:40px}
.stButton>button:hover{background:#2d9163;color:white}
[data-baseweb="select"]>div,input{border-radius:8px!important}
.fmu-head{background:#fff;border:1px solid #e8ebef;border-radius:14px;padding:18px 22px;margin-bottom:14px}
.fmu-kicker{color:#a32c82;font-weight:750;font-size:11px;letter-spacing:1.4px;text-transform:uppercase}
.fmu-title{font-size:25px;font-weight:800;margin:3px 0;color:#20252b}
.fmu-sub{font-size:12px;color:#69737c}
.small-note{color:#6c747d;font-size:12px}
</style>
""", unsafe_allow_html=True)

def secret(name, fallback=""):
    try:
        val=st.secrets.get(name, fallback)
    except Exception:
        val=fallback
    return str(val or os.environ.get(name, fallback)).strip()

@st.cache_data(ttl=300, show_spinner=False)
def load_nca(token_hash, token, start, end):
    # token_hash faz parte da chave do cache; token é usado apenas para a chamada.
    client=NCAClient(token)
    try:
        groups=client.groups()
        conversations=client.conversations(start, end)
        agents=[]
        reasons=[]
        for group in groups:
            gid=str(group.get("id") or "")
            if not gid:
                continue
            gname=group.get("displayName") or group.get("name") or gid
            try:
                for agent in client.agents(gid):
                    agents.append({"groupId":gid,"groupName":gname,**agent})
            except Exception as exc:
                agents.append({"groupId":gid,"groupName":gname,"_error":str(exc)})
            try:
                for reason in client.closing_reasons(gid):
                    reasons.append({"groupId":gid,"groupName":gname,**reason})
            except Exception as exc:
                reasons.append({"groupId":gid,"groupName":gname,"_error":str(exc)})
        return conversations,groups,agents,reasons
    finally:
        client.close()

def split_reason(name):
    text=str(name or "").strip()
    if " - " in text:
        n1,n2=text.split(" - ",1)
        return n1.strip(),n2.strip()
    return text,""

def build_frames(conversations, groups, agents, reasons):
    gdf=pd.DataFrame(groups)
    if gdf.empty: gdf=pd.DataFrame(columns=["id","name","displayName","enabled"])
    def safe_text(value):
        if value is None or pd.isna(value) or not str(value).strip():
            return ""
        return str(value).strip()
    gdf["group_name"]=gdf.apply(
        lambda r: safe_text(r.get("displayName")) or safe_text(r.get("name")) or safe_text(r.get("id")) or "Fila não identificada",
        axis=1
    )
    group_map={str(r.get("id")):r.get("group_name") for r in gdf.to_dict("records") if r.get("id") is not None and not pd.isna(r.get("id"))}

    adf=pd.DataFrame(agents)
    if adf.empty: adf=pd.DataFrame(columns=["id","firstName","lastName","groupId","groupName"])
    def agent_name(r):
        first=safe_text(r.get("firstName"))
        last=safe_text(r.get("lastName"))
        return (first+" "+last).strip()
    adf["agent_name"]=adf.apply(agent_name,axis=1)
    amap={}
    for r in adf.to_dict("records"):
        if r.get("id") is not None and r.get("agent_name"):
            amap.setdefault(str(r["id"]),r["agent_name"])

    cdf=pd.DataFrame(conversations)
    if cdf.empty:
        cdf=pd.DataFrame(columns=["id","status","statusTimestamp","channel","to","from","contactId","groupId","userId","createdAt"])
    cdf["group_name"]=cdf["groupId"].map(lambda x:group_map.get(str(x),f"Fila não identificada ({x})" if pd.notna(x) else "Sem fila"))
    cdf["agent_name"]=cdf["userId"].map(lambda x:amap.get(str(x),f"Agente não identificado ({x})" if pd.notna(x) else "Sem agente"))
    cdf["created_dt"]=pd.to_datetime(cdf.get("createdAt"),errors="coerce",utc=True).dt.tz_convert("America/Sao_Paulo").dt.tz_localize(None)
    cdf["date"]=cdf["created_dt"].dt.date
    cdf["status_norm"]=cdf["status"].fillna("").astype(str).str.upper()

    rdf=pd.DataFrame(reasons)
    if rdf.empty: rdf=pd.DataFrame(columns=["groupId","groupName","key","name"])
    parsed=rdf["name"].apply(split_reason) if "name" in rdf else pd.Series([],dtype=object)
    if len(rdf):
        rdf["N1"]=[x[0] for x in parsed]
        rdf["N2"]=[x[1] for x in parsed]
    else:
        rdf["N1"]=pd.Series(dtype=str); rdf["N2"]=pd.Series(dtype=str)
    return cdf,gdf,adf,rdf

def main():
    st.markdown("""
    <div class="fmu-head">
      <div class="fmu-kicker">FMU · Central de Atendimento</div>
      <div class="fmu-title">Tráfego e Performance</div>
      <div class="fmu-sub">Painel em migração para a API Zenvia Conversations (NCA)</div>
    </div>
    """,unsafe_allow_html=True)

    token=secret("ZENVIA_API_TOKEN") or secret("ZENVIA_CHAT_TOKEN")
    if not token:
        st.error("Token não configurado. Adicione ZENVIA_API_TOKEN aos Secrets do Streamlit.")
        st.code('ZENVIA_API_TOKEN = "seu_x_api_token"',language="toml")
        st.stop()

    today=datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    default_start=today-timedelta(days=30)
    with st.container(border=True):
        a,b,c,d=st.columns([1,1,1.4,0.8])
        start=a.date_input("Data inicial",value=default_start)
        end=b.date_input("Data final",value=today)
        if end<start:
            st.error("A data final deve ser igual ou posterior à inicial.")
            st.stop()
        refresh=d.button("Atualizar",use_container_width=True)
        if refresh:
            load_nca.clear()
        st.caption("Os dados são consultados na abertura e atualizados somente ao clicar em Atualizar. Cache de 5 minutos.")

    token_hash=hashlib.sha256(token.encode()).hexdigest()
    try:
        with st.spinner("Consultando conversas, filas, agentes e motivos de encerramento..."):
            conversations,groups,agents,reasons=load_nca(token_hash,token,start,end)
    except Exception as exc:
        st.error(f"Falha ao consultar a API Conversations: {exc}")
        st.info("Não compartilhe seu token nos logs ou nesta conversa. Se ocorrer HTTP 401/403, valide as permissões do token para NCA.")
        st.stop()

    conv,gdf,adf,rdf=build_frames(conversations,groups,agents,reasons)
    queue_opts=["Todas"]+sorted(conv["group_name"].dropna().astype(str).unique().tolist())
    agent_opts=["Todos"]+sorted(conv["agent_name"].dropna().astype(str).unique().tolist())
    f1,f2=st.columns(2)
    queue=f1.selectbox("Fila",queue_opts)
    agent=f2.selectbox("Agente",agent_opts)
    filtered=conv.copy()
    if queue!="Todas": filtered=filtered[filtered["group_name"]==queue]
    if agent!="Todos": filtered=filtered[filtered["agent_name"]==agent]

    status=filtered["status_norm"]
    active={"STARTED","CLAIMED","DISTRIBUTED_TO_USER","QUEUED","SNOOZED","UNSNOOZED"}
    closed=status.eq("CLOSED")
    open_now=status.isin(active)
    transferred=status.eq("TRANSFERRED")

    st.subheader("Indicadores de atendimento")
    k1,k2,k3,k4=st.columns(4)
    k1.metric("Atendimentos",f"{len(filtered):,}".replace(",","."),help="Uma linha da aba Conversas equivale a um atendimento.")
    k2.metric("Em Atendimento Agora",f"{int(open_now.sum()):,}".replace(",","."),help="Status atual ativo/na fila; não é histórico de presença do agente.")
    k3.metric("Atendimentos Encerrados",f"{int(closed.sum()):,}".replace(",","."),help="Conversas cujo status atual é CLOSED.")
    k4.metric("Transferidos (status atual)",f"{int(transferred.sum()):,}".replace(",","."),help="Conta somente conversas cujo status atual é TRANSFERRED; não representa todas as transferências históricas.")

    st.caption(f"Registros carregados: {len(conv):,} · Grupos: {len(gdf):,} · Agentes/grupo: {len(adf):,} · Motivos: {len(rdf):,}".replace(",","."))

    tab1,tab2,tab3,tab4=st.tabs(["Visão Geral","Agentes","Filas","Tabulações N1/N2"])
    with tab1:
        left,right=st.columns(2)
        with left:
            st.markdown("#### Atendimentos por fila")
            byq=filtered.groupby("group_name").size().sort_values(ascending=False).rename("Atendimentos").reset_index()
            if not byq.empty: st.bar_chart(byq.set_index("group_name"))
            st.dataframe(byq,use_container_width=True,hide_index=True)
        with right:
            st.markdown("#### Atendimentos por status")
            bys=filtered.groupby("status_norm").size().sort_values(ascending=False).rename("Atendimentos").reset_index()
            if not bys.empty: st.bar_chart(bys.set_index("status_norm"))
            st.dataframe(bys,use_container_width=True,hide_index=True)
        st.markdown("#### Evolução diária")
        daily=filtered.dropna(subset=["date"]).groupby("date").size().rename("Atendimentos").reset_index()
        if not daily.empty: st.line_chart(daily.set_index("date"))
        st.markdown("#### Base de conversas")
        show=[c for c in ["id","createdAt","status","group_name","agent_name","channel","contactId","groupId","userId"] if c in filtered]
        st.dataframe(filtered[show],use_container_width=True,hide_index=True)
    with tab2:
        st.markdown("#### Volume por agente")
        byagent=filtered.groupby(["agent_name","userId"],dropna=False).size().rename("Atendimentos").reset_index().sort_values("Atendimentos",ascending=False)
        st.dataframe(byagent,use_container_width=True,hide_index=True)
        st.caption("O agente é identificado pelo userId e relacionado ao id da aba Agentes. IDs sem correspondência permanecem identificados como não mapeados.")
    with tab3:
        st.markdown("#### Volume por fila")
        bygroup=filtered.groupby(["group_name","groupId"],dropna=False).size().rename("Atendimentos").reset_index().sort_values("Atendimentos",ascending=False)
        st.dataframe(bygroup,use_container_width=True,hide_index=True)
        st.caption("A fila é identificada pelo groupId e relacionada ao id da aba Grupos.")
    with tab4:
        st.markdown("#### Catálogo de tabulações")
        if not rdf.empty:
            display=[c for c in ["groupName","groupId","key","name","N1","N2"] if c in rdf]
            st.dataframe(rdf[display].drop_duplicates(),use_container_width=True,hide_index=True)
            st.caption("N1 e N2 são separados pelo delimitador ' - '. Esta aba mostra o catálogo configurado; a contagem de cada tabulação por atendimento depende do motivo efetivamente gravado no evento CONVERSATION_STATUS.")
        else:
            st.info("A API não retornou motivos de encerramento para os grupos consultados.")

    st.markdown("---")
    st.caption("Fonte: Zenvia Conversations API v2 · Extração somente leitura · NCA")

if __name__=="__main__":
    main()
