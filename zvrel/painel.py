"""Painel de Tráfego e Performance em tempo real (Central WhatsApp FMU) sobre o Zenvia Chat.

    zvrel painel            -> sobe o coletor contínuo + o servidor web (padrão http://<computador>:8050)

O navegador dos gestores abre a página e ela chama /api/dados a cada 1 ou 5 min. Os números saem do banco local
(zv.ChatAtendimento, alimentado pelo coletor) e da fotografia do /ongoing (fila e atendimento agora).

Definições (iguais em todas as abas):
- Atendimento: 1 protocolo do Zenvia Chat, contado no dia/intervalo em que foi criado.
- Fila: tempo em fila do protocolo (queued_time). TPR: tempo até a 1ª resposta do agente (first_answer_time).
- TMA: tempo de conversa (talking_time). TMR: média do tempo entre a mensagem do cliente e a resposta do agente
  (só quando o histórico expandido traz as mensagens).
- % ≤ meta: protocolos com o tempo dentro da meta ÷ protocolos que têm o tempo.
- Em andamento (concorrência): chats com agente entre a distribuição (criação + fila) e o encerramento; chats
  abertos em dias anteriores que seguem sem encerrar entram.
- Fora do horário: criado fora do expediente (seg-sex e sábado nas horas do .env; domingo e feriado = fora).
"""
from __future__ import annotations

import base64
import hmac
import logging
import math
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from importlib import resources
from typing import Any

import numpy as np
import pandas as pd

from .db import Banco
from .enriquecimento import feriado

log = logging.getLogger(__name__)
DIAS_SEM = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
SLOTS = 48
MEIA_HORA = timedelta(minutes=30)
NAO_ATENDIDO = {"MISSED", "UNAVAILABLE", "NOT_ANSWER", "EXPIRED", "CANCELED", "DISCARDED"}


def _env_int(nome: str, padrao: int) -> int:
    try:
        return int(os.environ.get(nome, "").strip() or padrao)
    except ValueError:
        return padrao


@dataclass
class Parametros:
    meta_fila: int = 120          # segundos
    meta_tpr: int = 60            # segundos
    exp_ini: int = 8              # hora de abertura (seg-sáb)
    exp_fim: int = 21             # hora de fechamento seg-sex
    sab_fim: int = 14             # hora de fechamento sábado
    min_volume: int = 20          # agente com menos atendimentos no período fica como "Amostra pequena"
    dias_padrao: int = 7          # período padrão ao abrir o painel
    feriados: bool = True

    @classmethod
    def do_ambiente(cls) -> Parametros:
        return cls(_env_int("PAINEL_META_FILA_SEG", 120), _env_int("PAINEL_META_TPR_SEG", 60),
                   _env_int("PAINEL_EXPEDIENTE_INICIO", 8), _env_int("PAINEL_EXPEDIENTE_FIM", 21),
                   _env_int("PAINEL_SABADO_FIM", 14), _env_int("PAINEL_VOLUME_MINIMO", 20),
                   _env_int("PAINEL_DIAS_PADRAO", 7))

    @property
    def horario(self) -> str:
        return (f"seg–sex {self.exp_ini:02d}h–{self.exp_fim:02d}h · sáb {self.exp_ini:02d}h–{self.sab_fim:02d}h"
                " · dom/feriado fora")

    def fecha(self, d: date) -> int:
        """Hora de fechamento do dia (0 = não abre)."""
        if d.weekday() == 6 or (self.feriados and feriado(d)):
            return 0
        return self.sab_fim if d.weekday() == 5 else self.exp_fim

    def aberto(self, momento: datetime) -> bool:
        fim = self.fecha(momento.date())
        return bool(fim) and self.exp_ini <= momento.hour < fim

    def slot_aberto(self, d: date, slot: int) -> bool:
        fim = self.fecha(d)
        return bool(fim) and self.exp_ini * 2 <= slot < fim * 2


# ------------------------------------------------------------------ utilidades
def limpo(v: Any) -> Any:
    """Tudo que vai para o JSON: sem NaN, sem numpy."""
    if isinstance(v, dict):
        return {k: limpo(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [limpo(x) for x in v]
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating, float)):
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else round(f, 4)
    if isinstance(v, (np.bool_,)):
        return bool(v)
    if v is None or isinstance(v, (str, bool, int)):
        return v
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    return v


def hh(slot: int) -> str:
    return f"{slot // 2:02d}:{'30' if slot % 2 else '00'}"


def ddmm(d: date) -> str:
    return f"{d:%d/%m}"


def _med(s: pd.Series) -> float | None:
    s = s.dropna()
    return float(s.median()) if len(s) else None


def _p90(s: pd.Series) -> float | None:
    s = s.dropna()
    return float(s.quantile(0.9)) if len(s) else None


def _ok(s: pd.Series, meta: int) -> float | None:
    s = s.dropna()
    return float((s <= meta).mean()) if len(s) else None


def _taxa(s: pd.Series) -> float | None:
    return float(s.mean()) if len(s) else None


# ------------------------------------------------------------------ leitura do banco
COLUNAS = ("c.Protocolo, c.CriadoEm, c.Estado, c.Ativo, c.AgenteId, c.AgenteNome, c.DepartamentoNome, "
           "c.PrimeiraRespostaSeg, c.TempoFilaSeg, c.TempoConversaSeg, c.FimLocal, c.Transferencias, "
           "p.QtdMsgs, p.QtdMsgsCliente, p.QtdMsgsAgente, p.TmrSeg, p.Inatividade")


def ler(banco: Banco, inicio: datetime, fim: datetime) -> pd.DataFrame:
    cols, linhas = banco.consultar(
        f"SELECT {COLUNAS} FROM zv.ChatAtendimento c LEFT JOIN zv.ChatPainel p ON p.Protocolo = c.Protocolo "
        "WHERE c.CriadoEm >= ? AND c.CriadoEm < ?", inicio, fim)
    return pd.DataFrame(linhas, columns=cols)


def preparar(df: pd.DataFrame, p: Parametros, agora: datetime, abertos: set[str]) -> pd.DataFrame:
    if df.empty:
        return df.assign(Criado=pd.Series(dtype="datetime64[ns]"))
    d = df.copy()
    d["Criado"] = pd.to_datetime(d["CriadoEm"], errors="coerce")
    d = d[d["Criado"].notna()].copy()
    d["Fim"] = pd.to_datetime(d["FimLocal"], errors="coerce")
    for c in ("PrimeiraRespostaSeg", "TempoFilaSeg", "TempoConversaSeg", "Transferencias", "QtdMsgs",
              "QtdMsgsCliente", "QtdMsgsAgente", "TmrSeg", "Inatividade", "Ativo"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    nome = d["AgenteNome"].where(d["AgenteNome"].notna() & d["AgenteNome"].astype(str).str.strip().ne(""))
    d["Agente"] = nome.fillna(d["AgenteId"].map(lambda x: f"Agente {x}" if pd.notna(x) and str(x) else None))
    d["Fila"] = d["DepartamentoNome"].where(d["DepartamentoNome"].notna(), "(sem fila)").astype(str)
    d["Data"] = d["Criado"].dt.date
    d["Slot"] = d["Criado"].dt.hour * 2 + (d["Criado"].dt.minute >= 30).astype(int)
    estado = d["Estado"].astype(str).str.upper()
    d["inat"] = (d["Inatividade"].fillna(0).astype(int).eq(1) | estado.eq("EXPIRED")).astype(int)
    com_msgs = d["QtdMsgsCliente"].notna() & d["QtdMsgsAgente"].notna()
    sem_troca_msgs = (d["QtdMsgsCliente"].eq(0) | d["QtdMsgsAgente"].eq(0))
    d["sem_troca"] = np.where(com_msgs, sem_troca_msgs, d["PrimeiraRespostaSeg"].isna()).astype(int)
    d["transf"] = d["Transferencias"].fillna(0).gt(0).astype(int)
    d["fora"] = [0 if p.aberto(x.to_pydatetime()) else 1 for x in d["Criado"]]
    d["atendido"] = (d["Agente"].notna() & ~estado.isin(NAO_ATENDIDO)).astype(int)
    # janela em que o chat ocupa o agente: da distribuição ao encerramento
    d["IniAg"] = d["Criado"] + pd.to_timedelta(d["TempoFilaSeg"].fillna(0), unit="s")
    estimado = d["IniAg"] + pd.to_timedelta(d["TempoConversaSeg"].fillna(d["PrimeiraRespostaSeg"]).fillna(0),
                                            unit="s")
    aberto = d["Fim"].isna() & (d["Ativo"].eq(1) | d["Protocolo"].astype(str).isin(abertos))
    d["FimEf"] = d["Fim"].where(d["Fim"].notna(), estimado)
    d.loc[aberto, "FimEf"] = pd.Timestamp(agora)
    return d


def indicadores(g: pd.DataFrame, p: Parametros) -> dict:
    return {
        "volume": len(g), "agentes": int(g["Agente"].nunique()),
        "fila_med": _med(g["TempoFilaSeg"]), "fila_ok": _ok(g["TempoFilaSeg"], p.meta_fila),
        "tpr_med": _med(g["PrimeiraRespostaSeg"]), "tpr_p90": _p90(g["PrimeiraRespostaSeg"]),
        "tpr_ok": _ok(g["PrimeiraRespostaSeg"], p.meta_tpr), "tmr_med": _med(g["TmrSeg"]),
        "tma_med": _med(g["TempoConversaSeg"]), "msgs_med": _med(g["QtdMsgs"]),
        "inat": _taxa(g["inat"]), "sem_troca": _taxa(g["sem_troca"]), "transf": _taxa(g["transf"]),
        "fora": _taxa(g["fora"]),
    }


def ocupacao(d: pd.DataFrame, dia: date) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    """Para o dia: intervalo inicial/final de cada chat com agente e as matrizes por agente."""
    ini_dia = pd.Timestamp(dia)
    fim_dia = ini_dia + pd.Timedelta(days=1)
    c = d[d["Agente"].notna() & d["IniAg"].notna() & d["FimEf"].notna()]
    c = c[(c["IniAg"] < fim_dia) & (c["FimEf"] >= ini_dia)]
    if c.empty:
        return c.assign(s0=[], s1=[]), np.zeros(SLOTS, int), np.zeros(SLOTS, int)
    s0 = ((c["IniAg"].clip(lower=ini_dia) - ini_dia) / MEIA_HORA).astype(int).clip(0, SLOTS - 1)
    fim = c["FimEf"].where(c["FimEf"] > c["IniAg"], c["IniAg"])
    s1 = ((fim.clip(upper=fim_dia - pd.Timedelta(microseconds=1)) - ini_dia) / MEIA_HORA).astype(int).clip(0, SLOTS - 1)
    c = c.assign(s0=s0.values, s1=np.maximum(s0.values, s1.values))
    carga = np.zeros(SLOTS + 1, int)
    np.add.at(carga, c["s0"].values, 1)
    np.add.at(carga, c["s1"].values + 1, -1)
    carga = np.cumsum(carga)[:SLOTS]
    agentes = np.zeros(SLOTS, int)
    for _, g in c.groupby("Agente"):
        marca = np.zeros(SLOTS + 1, int)
        np.add.at(marca, g["s0"].values, 1)
        np.add.at(marca, g["s1"].values + 1, -1)
        agentes += (np.cumsum(marca)[:SLOTS] > 0).astype(int)
    return c, carga, agentes


# ------------------------------------------------------------------ montagem do JSON
@dataclass
class Pedido:
    ini: date | None = None
    fim: date | None = None
    fila: str = ""
    dia: date | None = None


@dataclass
class Painel:
    banco: Banco
    params: Parametros = field(default_factory=Parametros)
    coletor: Any = None
    _cache: OrderedDict = field(default_factory=OrderedDict)
    _trava: threading.Lock = field(default_factory=threading.Lock)

    def datas_disponiveis(self) -> list[str]:
        _, linhas = self.banco.consultar(
            "SELECT DISTINCT substr(CriadoEm, 1, 10) AS d FROM zv.ChatAtendimento WHERE CriadoEm IS NOT NULL "
            "ORDER BY d")
        return [r[0] for r in linhas if r[0]]

    def filas(self, desde: date) -> list[str]:
        _, linhas = self.banco.consultar(
            "SELECT DISTINCT COALESCE(DepartamentoNome, '(sem fila)') FROM zv.ChatAtendimento WHERE CriadoEm >= ? "
            "ORDER BY 1", datetime.combine(desde, datetime.min.time()))
        return [r[0] for r in linhas]

    def dados(self, pedido: Pedido, agora: datetime | None = None) -> dict:
        agora = agora or datetime.now()
        versao = getattr(self.coletor, "versao", 0)
        chave = (pedido.ini, pedido.fim, pedido.fila, pedido.dia, versao, agora.strftime("%Y%m%d%H%M"))
        with self._trava:
            if chave in self._cache:
                return self._cache[chave]
        resultado = limpo(self._montar(pedido, agora))
        with self._trava:
            self._cache[chave] = resultado
            while len(self._cache) > 32:
                self._cache.popitem(last=False)
        return resultado

    def _meta(self, datas: list[str], ini: date, fim: date, dia: date, ult: Any) -> dict:
        col = self.coletor
        lido = col.ultima_coleta.strftime("%d/%m %H:%M:%S") if col and col.ultima_coleta else "–"
        return {
            "arquivo": "Zenvia Chat (API de Dados)", "ult_msg": ult, "lido_em": lido,
            "coleta_erro": getattr(col, "ultimo_erro", None) if col else "coletor desligado (sem token do Zenvia Chat)",
            "carga_inicial": getattr(col, "carga_inicial", "–") if col else "–",
            "intervalo_coleta": getattr(col, "intervalo", None),
            "datas_disp": datas, "ini": ini.isoformat(), "fim": fim.isoformat(), "dia": dia.isoformat(),
            "filas": self.filas(ini - timedelta(days=60)), "meta_fila": self.params.meta_fila,
            "meta_tpr": self.params.meta_tpr, "horario": self.params.horario,
            "min_volume": self.params.min_volume,
        }

    def _montar(self, pedido: Pedido, agora: datetime) -> dict:
        p = self.params
        hoje = agora.date()
        datas = self.datas_disponiveis()
        ultimo = min(date.fromisoformat(datas[-1]), hoje) if datas else hoje
        fim = min(pedido.fim or ultimo, hoje)
        ini = pedido.ini or fim - timedelta(days=p.dias_padrao - 1)
        if ini > fim:
            ini, fim = fim, ini
        dia = pedido.dia if pedido.dia and ini <= pedido.dia <= fim else fim
        abertos = {str(x.get("Protocolo")) for x in (getattr(self.coletor, "andamento", None) or [])}
        bruto = ler(self.banco, datetime.combine(min(ini, dia) - timedelta(days=7), datetime.min.time()),
                    datetime.combine(max(fim, dia) + timedelta(days=1), datetime.min.time()))
        tudo = preparar(bruto, p, agora, abertos)
        if pedido.fila and not tudo.empty:
            tudo = tudo[tudo["Fila"].eq(pedido.fila)]
        base = tudo[(tudo["Data"] >= ini) & (tudo["Data"] <= fim)] if not tudo.empty else tudo
        ult = tudo["Criado"].max().strftime("%d/%m %H:%M") if not tudo.empty else "–"
        meta = self._meta(datas, ini, fim, dia, ult)
        agora_blk = self._agora(pedido.fila, agora)
        if base.empty:
            return {"meta": meta, "vazio": True, "agora": agora_blk}
        dias_periodo = [ini + timedelta(days=i) for i in range((fim - ini).days + 1)]
        return {
            "meta": meta, "agora": agora_blk,
            **self._geral(base, dias_periodo),
            **self._intervalo(tudo, base, dia, dias_periodo),
            **self._agentes(base, tudo, dia, dias_periodo),
            "filas": self._filas(base, agora_blk),
        }

    # ---------------------------------------------------------------- agora (fotografia do /ongoing)
    def _agora(self, fila: str, agora: datetime) -> dict:
        col = self.coletor
        lista = list(getattr(col, "andamento", None) or [])
        if fila:
            lista = [x for x in lista if (x.get("DepartamentoNome") or "(sem fila)") == fila]
        na_fila = [x for x in lista if not (x.get("AgenteNome") or x.get("AgenteId"))]
        atend = [x for x in lista if x.get("AgenteNome") or x.get("AgenteId")]
        esperas = [(agora - x["CriadoEm"]).total_seconds() for x in na_fila if isinstance(x.get("CriadoEm"), datetime)]
        por_fila: dict[str, dict] = {}
        for x in lista:
            f = por_fila.setdefault(x.get("DepartamentoNome") or "(sem fila)", {"na_fila": 0, "em_atend": 0})
            f["em_atend" if (x.get("AgenteNome") or x.get("AgenteId")) else "na_fila"] += 1
        por_agente: dict[str, int] = {}
        for x in atend:
            nome = x.get("AgenteNome") or f"Agente {x.get('AgenteId')}"
            por_agente[nome] = por_agente.get(nome, 0) + 1
        return {
            "disponivel": bool(col and col.ultima_coleta),
            "foto_em": col.ultima_coleta.strftime("%H:%M:%S") if col and col.ultima_coleta else None,
            "na_fila": len(na_fila), "em_atend": len(atend), "agentes": len(por_agente),
            "conc": len(atend) / len(por_agente) if por_agente else None,
            "maior_espera": max(esperas) if esperas else None, "por_fila": por_fila, "por_agente": por_agente,
        }

    # ---------------------------------------------------------------- visão geral
    def _geral(self, b: pd.DataFrame, dias_periodo: list[date]) -> dict:
        p = self.params
        k = indicadores(b, p)
        por_dia = b.groupby("Data").size()
        at = b[b["atendido"].eq(1)]
        agente_dias = at.groupby(["Data", "Agente"]).ngroups
        k.update({"dias": int(b["Data"].nunique()), "media_dia": len(b) / max(b["Data"].nunique(), 1),
                  "maior_dia": int(por_dia.max()), "maior_dia_data": ddmm(por_dia.idxmax()),
                  "atend_ag_dia": len(at) / agente_dias if agente_dias else None,
                  "atendidos": len(at), "nao_atendidos": int(len(b) - len(at))})
        diario = []
        for d in dias_periodo:
            g = b[b["Data"].eq(d)]
            if g.empty:
                continue
            ind = indicadores(g, p)
            ga = g[g["atendido"].eq(1)]
            slots = g.groupby("Slot").size()
            ind.update({"data": ddmm(d), "dia_sem": DIAS_SEM[d.weekday()],
                        "atend_ag": len(ga) / ga["Agente"].nunique() if ga["Agente"].nunique() else None,
                        "pico": int(slots.max()), "pico_h": hh(int(slots.idxmax()))})
            diario.append(ind)
        return {"kpis": k, "diario": diario}

    # ---------------------------------------------------------------- intervalo
    def _intervalo(self, tudo: pd.DataFrame, b: pd.DataFrame, dia: date, dias_periodo: list[date]) -> dict:
        p = self.params
        n_dias = len(dias_periodo)
        do_dia = tudo[tudo["Data"].eq(dia)]
        _, carga, agentes = ocupacao(tudo, dia)
        media_slot = b.groupby("Slot").size().reindex(range(SLOTS), fill_value=0) / max(n_dias, 1)
        it = []
        for s in range(SLOTS):
            g = do_dia[do_dia["Slot"].eq(s)]
            op = p.slot_aberto(dia, s)
            it.append({
                "h": hh(s), "volume": len(g), "media": float(media_slot[s]), "carga": int(carga[s]),
                "agentes": int(agentes[s]), "conc": (carga[s] / agentes[s]) if op and agentes[s] else None,
                "tpr_med": _med(g["PrimeiraRespostaSeg"]), "tpr_ok": _ok(g["PrimeiraRespostaSeg"], p.meta_tpr),
                "fila_ok": _ok(g["TempoFilaSeg"], p.meta_fila), "tma_med": _med(g["TempoConversaSeg"]), "op": op})
        concs = [r["conc"] for r in it if r["conc"] is not None]
        k = {"volume": len(do_dia), "agentes": int(agentes.max()) if len(agentes) else 0,
             "agentes_dia": int(do_dia["Agente"].nunique()), "pico_carga": int(carga.max()),
             "conc_media": float(np.mean(concs)) if concs else None,
             "tpr_med": _med(do_dia["PrimeiraRespostaSeg"]), "tpr_ok": _ok(do_dia["PrimeiraRespostaSeg"], p.meta_tpr),
             "tma_med": _med(do_dia["TempoConversaSeg"])}
        k["agentes"] = k["agentes_dia"]
        tabela = b.groupby(["Slot", "Data"]).size().unstack(fill_value=0)
        tabela = tabela.reindex(index=range(SLOTS), columns=dias_periodo, fill_value=0)
        heat = {"dias": [ddmm(d) for d in dias_periodo], "valores": tabela.values.astype(int).tolist(),
                "media": (tabela.sum(axis=1) / max(n_dias, 1)).tolist()}
        return {"intra": it, "intra_kpis": k, "heat": heat}

    # ---------------------------------------------------------------- agentes
    def _agentes(self, b: pd.DataFrame, tudo: pd.DataFrame, dia: date, dias_periodo: list[date]) -> dict:
        p = self.params
        a = b[b["Agente"].notna()]
        total = len(a)
        linhas = []
        for nome, g in a.groupby("Agente"):
            ind = indicadores(g, p)
            n_dias = int(g["Data"].nunique())
            ind.update({"agente": nome, "dias": n_dias, "atend_dia": len(g) / n_dias if n_dias else None,
                        "share": len(g) / total if total else None})
            linhas.append(ind)
        linhas.sort(key=lambda r: -r["volume"])
        validos = [r for r in linhas if r["volume"] >= p.min_volume]
        med_dia = float(np.median([r["atend_dia"] for r in validos])) if validos else None
        tprs = [r["tpr_ok"] for r in validos if r["tpr_ok"] is not None]
        med_tpr = float(np.median(tprs)) if tprs else None
        for r in linhas:
            if r["volume"] < p.min_volume or med_dia is None or med_tpr is None or r["tpr_ok"] is None:
                r["classe"] = "Amostra pequena"
                continue
            produtivo, rapido = r["atend_dia"] >= med_dia, r["tpr_ok"] >= med_tpr
            r["classe"] = ("Referência" if produtivo and rapido else "Produtivo, resposta lenta" if produtivo
                           else "Rápido, baixa produção" if rapido else "Atenção")
        nomes = [r["agente"] for r in linhas]
        vol = a.groupby(["Agente", "Data"]).size().unstack(fill_value=0).reindex(index=nomes, columns=dias_periodo,
                                                                                 fill_value=0)
        ok = (a.assign(_ok=a["PrimeiraRespostaSeg"].le(p.meta_tpr).where(a["PrimeiraRespostaSeg"].notna()))
              .groupby(["Agente", "Data"])["_ok"].mean().unstack().reindex(index=nomes, columns=dias_periodo))
        ag_dia = {"dias": [ddmm(d) for d in dias_periodo], "agentes": nomes, "volume": vol.values.tolist(),
                  "tpr_ok": [[None if pd.isna(x) else float(x) for x in linha] for linha in ok.values]}
        # intradiário por agente no dia escolhido
        c, _, _ = ocupacao(tudo, dia)
        do_dia = tudo[tudo["Data"].eq(dia) & tudo["Agente"].notna()]
        nomes_dia = sorted(set(c["Agente"]) | set(do_dia["Agente"]),
                           key=lambda n: (-int((do_dia["Agente"] == n).sum()), n))
        andamento, iniciados, totais = [], [], []
        for n in nomes_dia:
            g = c[c["Agente"].eq(n)]
            marca = np.zeros(SLOTS + 1, int)
            np.add.at(marca, g["s0"].values.astype(int), 1)
            np.add.at(marca, g["s1"].values.astype(int) + 1, -1)
            andamento.append(np.cumsum(marca)[:SLOTS].tolist())
            gi = do_dia[do_dia["Agente"].eq(n)]
            iniciados.append(gi.groupby("Slot").size().reindex(range(SLOTS), fill_value=0).tolist())
            totais.append(len(gi))
        ag_intra = {"agentes": nomes_dia, "total": totais, "andamento": andamento, "iniciados": iniciados}
        equipe = {"atend_dia_med": med_dia, "tpr_ok_med": med_tpr}
        return {"agentes": linhas, "ag_dia": ag_dia, "ag_intra": ag_intra, "equipe": equipe}

    # ---------------------------------------------------------------- filas
    def _filas(self, b: pd.DataFrame, agora_blk: dict) -> list[dict]:
        total = len(b)
        saida = []
        for nome, g in b.groupby("Fila"):
            ind = indicadores(g, self.params)
            agora = agora_blk["por_fila"].get(nome, {})
            ind.update({"fila": nome, "share": len(g) / total, "na_fila_agora": agora.get("na_fila", 0),
                        "em_atend_agora": agora.get("em_atend", 0)})
            saida.append(ind)
        return sorted(saida, key=lambda r: -r["volume"])


# ------------------------------------------------------------------ servidor web
def _data(valor: str | None) -> date | None:
    try:
        return date.fromisoformat(valor) if valor else None
    except ValueError:
        return None


def criar_app(painel: Painel, senha: str = ""):
    from flask import Flask, Response, jsonify, request

    app = Flask(__name__)
    pagina = resources.files("zvrel").joinpath("web", "painel.html").read_text(encoding="utf-8")

    @app.before_request
    def _autenticar():
        if not senha or request.path == "/api/saude":
            return None
        cab = request.headers.get("Authorization", "")
        if cab.startswith("Basic "):
            try:
                _, informada = base64.b64decode(cab[6:]).decode("utf-8").split(":", 1)
                if hmac.compare_digest(informada, senha):
                    return None
            except (ValueError, UnicodeDecodeError):
                pass
        return Response("Senha do painel necessária", 401, {"WWW-Authenticate": 'Basic realm="Painel FMU"'})

    @app.get("/")
    def _pagina():
        return Response(pagina, mimetype="text/html")

    @app.get("/api/dados")
    def _dados():
        a = request.args
        pedido = Pedido(_data(a.get("ini")), _data(a.get("fim")), a.get("fila", ""), _data(a.get("dia")))
        try:
            return jsonify(painel.dados(pedido))
        except Exception as erro:  # a página mostra o erro em vez de travar
            log.exception("falha ao montar o painel")
            return jsonify({"erro": f"Falha ao calcular o painel: {erro}"}), 500

    @app.get("/api/saude")
    def _saude():
        col = painel.coletor
        return jsonify({"ok": bool(col and col.ultima_coleta and not col.ultimo_erro),
                        "ultima_coleta": col.ultima_coleta.isoformat() if col and col.ultima_coleta else None,
                        "erro": getattr(col, "ultimo_erro", None) if col else "coletor desligado",
                        "carga_inicial": getattr(col, "carga_inicial", None) if col else None,
                        "em_andamento": len(getattr(col, "andamento", []) or []) if col else 0})

    @app.after_request
    def _sem_cache(resp):
        resp.headers["Cache-Control"] = "no-store"
        return resp

    return app


def executar(cfg) -> None:
    from waitress import serve

    from .painel_coleta import Coletor, preparar_banco

    banco = Banco(cfg.banco_local)
    preparar_banco(banco)
    coletor = None
    if cfg.chat_token:
        coletor = Coletor(cfg.chat_token, banco, intervalo=max(_env_int("PAINEL_INTERVALO_SEG", 60), 30),
                          dias_historico=_env_int("PAINEL_DIAS_HISTORICO", 35))
        coletor.start()
    else:
        log.warning("ZENVIA_CHAT_TOKEN vazio: o painel mostra só o que já está no banco, sem atualizar")
    painel = Painel(banco, Parametros.do_ambiente(), coletor)
    host = os.environ.get("PAINEL_HOST", "0.0.0.0")
    porta = _env_int("PAINEL_PORTA", 8050)
    log.info("painel no ar: http://localhost:%d (na rede: http://<nome-deste-computador>:%d)", porta, porta)
    serve(criar_app(painel, os.environ.get("PAINEL_SENHA", "").strip()), host=host, port=porta, threads=8)
