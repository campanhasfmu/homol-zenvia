"""Enriquecimento dos atendimentos para planejamento: localização pelo DDD, calendário (feriados), recontato do
candidato e campanha (HSM) que antecedeu o atendimento.

Tudo calculado sobre a base de tráfego já consolidada (uma linha por atendimento), sem consultar a Zenvia.
"""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache

import pandas as pd

# DDD -> UF (Anatel)
_UF_POR_DDD = {
    **dict.fromkeys(range(11, 20), "SP"), 21: "RJ", 22: "RJ", 24: "RJ", 27: "ES", 28: "ES",
    **dict.fromkeys((31, 32, 33, 34, 35, 37, 38), "MG"), **dict.fromkeys(range(41, 47), "PR"),
    47: "SC", 48: "SC", 49: "SC", 51: "RS", 53: "RS", 54: "RS", 55: "RS", 61: "DF", 62: "GO", 64: "GO",
    63: "TO", 65: "MT", 66: "MT", 67: "MS", 68: "AC", 69: "RO", **dict.fromkeys((71, 73, 74, 75, 77), "BA"),
    79: "SE", 81: "PE", 87: "PE", 82: "AL", 83: "PB", 84: "RN", 85: "CE", 88: "CE", 86: "PI", 89: "PI",
    91: "PA", 93: "PA", 94: "PA", 92: "AM", 97: "AM", 95: "RR", 96: "AP", 98: "MA", 99: "MA",
}
_REGIAO = {"SP": "Sudeste", "RJ": "Sudeste", "ES": "Sudeste", "MG": "Sudeste", "PR": "Sul", "SC": "Sul",
           "RS": "Sul", "DF": "Centro-Oeste", "GO": "Centro-Oeste", "MT": "Centro-Oeste", "MS": "Centro-Oeste",
           "AC": "Norte", "RO": "Norte", "TO": "Norte", "PA": "Norte", "AM": "Norte", "RR": "Norte", "AP": "Norte",
           "BA": "Nordeste", "SE": "Nordeste", "PE": "Nordeste", "AL": "Nordeste", "PB": "Nordeste",
           "RN": "Nordeste", "CE": "Nordeste", "PI": "Nordeste", "MA": "Nordeste"}


def localizacao(telefone_tratado: object) -> tuple[str | None, str | None, str | None]:
    """(DDD, UF, Praça). Praça separa Grande SP (DDD 11) do interior e dos outros estados."""
    t = str(telefone_tratado or "")
    if not (t.isdigit() and t.startswith("55") and len(t) >= 12):
        return None, None, None
    ddd = int(t[2:4])
    uf = _UF_POR_DDD.get(ddd)
    if uf is None:
        return str(ddd), None, None
    praca = "Grande SP (11)" if ddd == 11 else ("Interior SP" if uf == "SP" else f"Outros estados - {_REGIAO[uf]}")
    return str(ddd), uf, praca


def _pascoa(ano: int) -> date:
    a, b, c = ano % 19, ano // 100, ano % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    mes = (h + m - 7 * n + 114) // 31
    dia = (h + m - 7 * n + 114) % 31 + 1
    return date(ano, mes, dia)


@lru_cache(maxsize=32)
def feriados(ano: int) -> dict[date, str]:
    """Feriados nacionais, do estado e da cidade de São Paulo (sede da FMU) e pontos facultativos do Carnaval."""
    p = _pascoa(ano)
    dias = {
        date(ano, 1, 1): "Confraternização Universal", date(ano, 1, 25): "Aniversário de São Paulo",
        date(ano, 4, 21): "Tiradentes", date(ano, 5, 1): "Dia do Trabalho",
        date(ano, 7, 9): "Revolução Constitucionalista (SP)", date(ano, 9, 7): "Independência",
        date(ano, 10, 12): "Nossa Senhora Aparecida", date(ano, 11, 2): "Finados",
        date(ano, 11, 15): "Proclamação da República", date(ano, 11, 20): "Consciência Negra",
        date(ano, 12, 25): "Natal",
        p - timedelta(days=48): "Carnaval (segunda)", p - timedelta(days=47): "Carnaval (terça)",
        p - timedelta(days=46): "Quarta-feira de Cinzas (meio período)", p - timedelta(days=2): "Sexta-feira Santa",
        p + timedelta(days=60): "Corpus Christi",
    }
    return dias


def feriado(dia: object) -> str | None:
    if dia is None or pd.isna(dia):
        return None
    d = pd.Timestamp(dia).date()
    return feriados(d.year).get(d)


def enriquecer(atendimentos: pd.DataFrame, disparos: pd.DataFrame | None, janela_horas: int) -> pd.DataFrame:
    """Acrescenta DDD, UF, Praça, Feriado, recontato do candidato e campanha que antecedeu o atendimento."""
    a = atendimentos.copy()
    novas = ["DDD", "UF", "Praca", "Feriado", "NumeroContato", "HorasDesdeAnterior", "VoltouEm24h",
             "VoltouEm7d", "VeioDeDisparo", "CampanhaOrigem", "HorasAposDisparo"]
    if a.empty:
        return a.assign(**{c: None for c in novas})
    loc = [localizacao(t) for t in a["TelefoneTratado"]]
    a["DDD"], a["UF"], a["Praca"] = ([x[i] for x in loc] for i in range(3))
    criado = pd.to_datetime(a["DataCriacao"], errors="coerce")
    a["Feriado"] = [feriado(d) for d in criado]

    # Recontato: ordem do atendimento na vida do telefone e se ele voltou logo depois (proxy de resolução)
    ordem = a.assign(_t=criado).sort_values("_t")
    com_tel = ordem[ordem["TelefoneTratado"].notna() & ordem["_t"].notna()]
    g = com_tel.groupby("TelefoneTratado")["_t"]
    anterior = g.shift(1)
    proximo = g.shift(-1)
    a["NumeroContato"] = (g.cumcount() + 1).reindex(a.index)
    a["HorasDesdeAnterior"] = ((com_tel["_t"] - anterior).dt.total_seconds() / 3600).round(1).reindex(a.index)
    horas_ate_proximo = ((proximo - com_tel["_t"]).dt.total_seconds() / 3600).reindex(a.index)
    tem_tel = a["TelefoneTratado"].notna() & criado.notna()
    a["VoltouEm24h"] = pd.Series(None, index=a.index, dtype=object)
    a["VoltouEm7d"] = pd.Series(None, index=a.index, dtype=object)
    a.loc[tem_tel, "VoltouEm24h"] = (horas_ate_proximo[tem_tel] <= 24).map({True: "SIM", False: "NÃO"})
    a.loc[tem_tel, "VoltouEm7d"] = (horas_ate_proximo[tem_tel] <= 24 * 7).map({True: "SIM", False: "NÃO"})

    # Campanha: último HSM enviado ao mesmo telefone antes do atendimento, dentro da janela
    a["VeioDeDisparo"], a["CampanhaOrigem"], a["HorasAposDisparo"] = None, None, None
    d = disparos if disparos is not None else pd.DataFrame()
    if not d.empty and {"TelefoneTratado", "DataDisparo"} <= set(d.columns) and tem_tel.any():
        d = d[d["TelefoneTratado"].notna() & d["DataDisparo"].notna()].copy()
        campanha = pd.Series(None, index=d.index, dtype=object)
        for coluna in ("JornadaNoTitulo", "TemplateNome", "ExternalId"):      # primeira que tiver valor
            if coluna in d.columns:
                campanha = campanha.where(campanha.notna(), d[coluna].astype(object))
        d = d.assign(DataDisparo=pd.to_datetime(d["DataDisparo"]).astype("datetime64[ns]"),
                     TelefoneTratado=d["TelefoneTratado"].astype(object), Campanha=campanha)
        base = a.loc[tem_tel, ["TelefoneTratado"]].assign(
            _t=criado[tem_tel].astype("datetime64[ns]"), TelefoneTratado=lambda x: x["TelefoneTratado"].astype(object),
            _i=a.index[tem_tel])
        juntos = pd.merge_asof(base.sort_values("_t"), d[["TelefoneTratado", "DataDisparo", "Campanha"]]
                               .sort_values("DataDisparo"), left_on="_t", right_on="DataDisparo",
                               by="TelefoneTratado", direction="backward",
                               tolerance=pd.Timedelta(hours=janela_horas)).set_index("_i")
        horas = ((juntos["_t"] - juntos["DataDisparo"]).dt.total_seconds() / 3600).round(1)
        a.loc[juntos.index, "VeioDeDisparo"] = juntos["DataDisparo"].notna().map({True: "SIM", False: "NÃO"})
        a.loc[juntos.index, "CampanhaOrigem"] = juntos["Campanha"]
        a.loc[juntos.index, "HorasAposDisparo"] = horas.where(juntos["DataDisparo"].notna())
    return a
