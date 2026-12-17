"""Gera o Excel dos relatórios com fórmulas vivas.

Cada relatório declara colunas de fórmula com marcadores por NOME de coluna, e o gerador
traduz para referências de célula:

  {Aceites}            célula da coluna "Aceites" na mesma linha          -> K2
  {R16:Equipe}         coluna inteira de dados de outro relatório          -> 'R16 Tickets'!$E$2:$E$90
  {@JanelaHoras}       parâmetro da aba Parametros                         -> Parametros!$B$4

Assim a regra fica legível no código ("={Aceites}/{Atendido}") e a planilha recalcula sozinha
quando alguém corrige um número, filtra a tabela ou troca um parâmetro.
"""
from __future__ import annotations

import logging
import re
import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.indexed_list import IndexedList
from openpyxl.worksheet.table import Table, TableColumn, TableStyleInfo

log = logging.getLogger(__name__)

FORMATOS = {
    "int": "#,##0",
    "dec": "#,##0.0",
    "pct": "0.0%",
    "pp": '+0.0" pp";-0.0" pp";0.0" pp"',
    "dt": "dd/mm/yyyy hh:mm:ss",
    "data": "dd/mm/yyyy",
    "hora": "hh:mm:ss",
    "hhmm": "hh:mm",
    "dur": "[h]:mm:ss",
    "txt": "@",
}
MAX_LINHAS = 1_048_000
LIMITE_PADRAO = 200_000
MAX_TEXTO = 32_000
FONTE = "Arial"
_MARCADOR = re.compile(r"\{([^{}]+)\}")


@dataclass
class ColunaFormula:
    nome: str
    formula: str                 # começa com "=", marcadores {Coluna}, {R16:Coluna}, {@Parametro}
    formato: str | None = None   # chave de FORMATOS
    apos: str | None = None      # insere logo depois desta coluna; None = no fim


@dataclass
class Relatorio:
    codigo: str                  # R01..R17, também nome da tabela do Excel
    aba: str                     # até 31 caracteres
    descricao: str
    dados: pd.DataFrame
    formulas: list[ColunaFormula] = field(default_factory=list)
    # coluna -> soma | media | contagem | formula | "=SIM" (conta células iguais a SIM, só linhas visíveis)
    totais: dict[str, str] = field(default_factory=dict)
    formatos: dict[str, str] = field(default_factory=dict)  # coluna -> chave de FORMATOS

    def colunas(self) -> list[str]:
        ordem = list(self.dados.columns)
        for f in self.formulas:
            ordem.insert(ordem.index(f.apos) + 1 if f.apos in ordem else len(ordem), f.nome)
        return ordem


@dataclass(frozen=True)
class Parametro:
    chave: str
    rotulo: str
    valor: Any
    formato: str | None = None
    nota: str = ""


@dataclass
class _Layout:
    aba: str
    letras: dict[str, str]
    ultima: int                  # última linha de dados (>= 2)


def _valor(v: Any) -> Any:
    if v is None or v is pd.NaT or v is pd.NA:
        return None
    if isinstance(v, float) and np.isnan(v):
        return None
    if isinstance(v, pd.Timestamp):
        return v.to_pydatetime()
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, np.floating):
        return float(v)
    if isinstance(v, np.bool_):
        return bool(v)
    if isinstance(v, str):
        v = ILLEGAL_CHARACTERS_RE.sub("", v)
        return v[:MAX_TEXTO]
    return v


def _formato_padrao(serie: pd.Series) -> str | None:
    if pd.api.types.is_datetime64_any_dtype(serie):
        return "dt"
    if pd.api.types.is_bool_dtype(serie):
        return None
    if pd.api.types.is_integer_dtype(serie):
        return "int"
    if pd.api.types.is_float_dtype(serie):
        return "dec"
    amostra = serie.dropna().head(50)
    if len(amostra) and all(isinstance(x, (datetime, date)) for x in amostra):
        return "dt"
    return None


def _traduzir(formula: str, linha: int, layout: _Layout, layouts: dict[str, _Layout],
              parametros: dict[str, str]) -> str:
    def trocar(m: re.Match) -> str:
        alvo = m.group(1)
        if alvo.startswith("@"):
            return parametros[alvo[1:]]
        if ":" in alvo:
            codigo, coluna = alvo.split(":", 1)
            outro = layouts[codigo]
            letra = outro.letras[coluna]
            return f"'{outro.aba}'!${letra}$2:${letra}${outro.ultima}"
        return f"{layout.letras[alvo]}{linha}"
    return _MARCADOR.sub(trocar, formula)


def _compilar(formula: str, layout: _Layout, layouts: dict[str, _Layout], parametros: dict[str, str]) -> str:
    """Resolve referências a outras abas e parâmetros uma vez só; sobra '{0}' para o número da linha."""
    partes, posicao = [], 0
    for m in _MARCADOR.finditer(formula):
        partes.append(_escapar(formula[posicao:m.start()]))
        alvo = m.group(1)
        if alvo.startswith("@") or ":" in alvo:
            partes.append(_escapar(_traduzir(m.group(0), 0, layout, layouts, parametros)))
        else:
            partes.append(layout.letras[alvo] + "{0}")
        posicao = m.end()
    partes.append(_escapar(formula[posicao:]))
    return "".join(partes)


def _escapar(texto: str) -> str:
    return texto.replace("{", "{{").replace("}", "}}")


def _validar(relatorios: Sequence[Relatorio]) -> None:
    codigos = [r.codigo for r in relatorios]
    if len(set(codigos)) != len(codigos):
        raise ValueError("códigos de relatório repetidos")
    for r in relatorios:
        if len(r.aba) > 31 or re.search(r"[\[\]:*?/\\]", r.aba):
            raise ValueError(f"nome de aba inválido: {r.aba!r}")
        colunas = r.colunas()
        repetidas = {c for c in colunas if colunas.count(c) > 1}
        if repetidas:
            raise ValueError(f"{r.codigo}: colunas repetidas {repetidas}")


def salvar(relatorios: Sequence[Relatorio], parametros: Sequence[Parametro], caminho: Path,
           limite_linhas: int = LIMITE_PADRAO) -> Path:
    """Grava em modo streaming (write_only), com memória constante.

    Relatório acima de 'limite_linhas' vai inteiro para CSV ao lado do Excel (ponto e vírgula,
    UTF-8 com BOM, abre direto no Excel em português) e a aba aponta para o arquivo: planilha com
    centenas de milhares de linhas fica lenta para abrir e um mês de eventos passa do limite do Excel.
    """
    _validar(relatorios)
    caminho = Path(caminho)
    caminho.parent.mkdir(parents=True, exist_ok=True)
    grandes = {r.codigo: _exportar_csv(r, caminho) for r in relatorios if len(r.dados) > limite_linhas}
    relatorios = [_aviso_csv(r, grandes[r.codigo]) if r.codigo in grandes else r for r in relatorios]

    layouts = {r.codigo: _Layout(r.aba, {c: get_column_letter(i) for i, c in enumerate(r.colunas(), 1)},
                                 max(2, min(len(r.dados), MAX_LINHAS) + 1)) for r in relatorios}
    linha_param = {p.chave: f"Parametros!$B${i}" for i, p in enumerate(parametros, 2)}

    wb = Workbook(write_only=True)
    _fonte_padrao(wb)
    estilos = _Estilos(wb)
    _aba_indice(wb.create_sheet("Indice"), relatorios, estilos)
    _aba_parametros(wb.create_sheet("Parametros"), parametros, estilos)
    for r in relatorios:
        _aba_relatorio(wb.create_sheet(r.aba), r, layouts, linha_param, estilos)
    wb.save(caminho)
    log.info("planilha gerada: %s", caminho)
    return caminho


def _exportar_csv(r: Relatorio, caminho_excel: Path) -> Path:
    destino = caminho_excel.with_name(f"{caminho_excel.stem}_{r.codigo}.csv")
    r.dados.to_csv(destino, sep=";", decimal=",", index=False, encoding="utf-8-sig", date_format="%d/%m/%Y %H:%M:%S")
    log.warning("%s: %d linhas, acima do limite do Excel configurado; gravado em %s", r.codigo, len(r.dados), destino)
    return destino


def _aviso_csv(r: Relatorio, arquivo: Path) -> Relatorio:
    aviso = pd.DataFrame({"Aviso": [
        f"Este relatório tem {len(r.dados):,} linhas e foi gravado em CSV para abrir rápido:".replace(",", "."),
        arquivo.name,
        "As colunas calculadas por fórmula nesta aba não vão para o CSV; use --limite-linhas maior para tê-las aqui.",
    ]})
    return Relatorio(r.codigo, r.aba, f"{r.descricao} [CSV: {arquivo.name}]", aviso)


def _fonte_padrao(wb: Workbook) -> None:
    """Arial como fonte padrão do arquivo: células sem estilo próprio já saem em Arial."""
    wb._fonts = IndexedList([Font(name=FONTE, size=10)])  # noqa: SLF001 - não há API pública para isso


class _Estilos:
    def __init__(self, wb: Workbook):
        self.wb = wb
        self.cabecalho_fonte = Font(name=FONTE, size=10, bold=True, color="FFFFFF")
        self.cabecalho_fundo = PatternFill("solid", fgColor="1F3864")
        self.cabecalho_alinhamento = Alignment(vertical="center", wrap_text=True)
        self.negrito = Font(name=FONTE, size=10, bold=True)
        self.entrada = Font(name=FONTE, size=10, color="0000FF")
        self.nota = Font(name=FONTE, size=10, italic=True, color="595959")
        self.link = Font(name=FONTE, size=10, color="0563C1", underline="single")
        self.borda_total = Border(top=Side(style="medium", color="1F3864"))

    def celula(self, ws, valor: Any, *, formato: str | None = None, fonte: Font | None = None,
               borda: Border | None = None) -> Any:
        if formato is None and fonte is None and borda is None:
            return valor
        cel = WriteOnlyCell(ws, value=valor)
        if formato:
            cel.number_format = formato
        if fonte:
            cel.font = fonte
        if borda:
            cel.border = borda
        return cel

    def cabecalho(self, ws, colunas: Sequence[str]) -> list:
        linha = []
        for nome in colunas:
            cel = WriteOnlyCell(ws, value=nome)
            cel.font, cel.fill, cel.alignment = self.cabecalho_fonte, self.cabecalho_fundo, self.cabecalho_alinhamento
            linha.append(cel)
        return linha


def _aba_parametros(ws, parametros: Sequence[Parametro], e: _Estilos) -> None:
    for letra, largura in zip("ABC", (34, 22, 90), strict=True):
        ws.column_dimensions[letra].width = largura
    ws.append(e.cabecalho(ws, ["Parâmetro", "Valor", "Observação"]))
    for p in parametros:
        ws.append([e.celula(ws, p.rotulo, fonte=e.negrito),
                   e.celula(ws, _valor(p.valor), formato=FORMATOS.get(p.formato or ""), fonte=e.entrada),
                   e.celula(ws, p.nota, fonte=e.nota)])


def _aba_indice(ws, relatorios: Sequence[Relatorio], e: _Estilos) -> None:
    for letra, largura in zip("ABCD", (9, 30, 95, 10), strict=True):
        ws.column_dimensions[letra].width = largura
    ws.append(e.cabecalho(ws, ["Código", "Relatório", "Descrição", "Linhas"]))
    for r in relatorios:
        link = WriteOnlyCell(ws, value=r.aba)
        link.hyperlink = f"#'{r.aba}'!A1"
        link.font = e.link
        linhas = min(len(r.dados), MAX_LINHAS)
        total = f"=ROWS('{r.aba}'!$A$2:$A${linhas + 1})" if linhas else 0
        ws.append([e.celula(ws, r.codigo, fonte=e.negrito), link, r.descricao,
                   e.celula(ws, total, formato=FORMATOS["int"])])


def _aba_relatorio(ws, r: Relatorio, layouts: dict[str, _Layout], parametros: dict[str, str], e: _Estilos) -> None:
    layout = layouts[r.codigo]
    colunas = r.colunas()
    formulas = {f.nome: f for f in r.formulas}
    dados = r.dados
    if len(dados) > MAX_LINHAS:
        log.warning("%s: %d linhas; o Excel comporta %d, o restante foi cortado", r.codigo, len(dados), MAX_LINHAS)
        dados = dados.head(MAX_LINHAS)

    formatos: dict[str, str | None] = {}
    for c in colunas:
        if c in r.formatos:
            formatos[c] = FORMATOS[r.formatos[c]]
        elif c in formulas:
            formatos[c] = FORMATOS.get(formulas[c].formato or "")
        else:
            chave = _formato_padrao(dados[c])
            formatos[c] = FORMATOS[chave] if chave else None

    # Em write_only, larguras e painel congelado precisam vir antes da primeira linha
    for c in colunas:
        amostra = [len(str(v)) for v in dados[c].head(200)] if c in dados.columns and len(dados) else []
        largura = max([len(c) * 0.9] + [min(x, 60) for x in amostra]) + 2
        if formatos[c] == FORMATOS["dt"]:
            largura = max(largura, 19)
        ws.column_dimensions[layout.letras[c]].width = min(max(largura, 9), 62)
    ws.freeze_panes = "B2" if len(colunas) > 8 else "A2"

    ws.append(e.cabecalho(ws, colunas))
    if dados.empty:
        ws.append([e.celula(ws, "Sem dados no período", fonte=e.nota)])
        return

    plano = [(_compilar(formulas[c].formula, layout, layouts, parametros) if c in formulas else None,
              formatos[c], None if c in formulas else dados[c].tolist()) for c in colunas]
    celula = e.celula
    for n in range(len(dados)):
        linha = n + 2
        ws.append([celula(ws, modelo.format(linha) if modelo is not None else _valor(vals[n]), formato=fmt)
                   for modelo, fmt, vals in plano])
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="In write-only mode")
        ws.add_table(_tabela(r.codigo, colunas, len(dados)))
    if r.totais:
        ws.append(_linha_total(ws, r, colunas, formatos, layout, layouts, parametros, len(dados) + 2, e))


def _tabela(codigo: str, colunas: Sequence[str], n_linhas: int) -> Table:
    """Em write_only o openpyxl não lê o cabeçalho: os nomes das colunas da tabela vão explícitos,
    senão o Excel acusa conflito com as células e oferece 'reparar' o arquivo."""
    tabela = Table(displayName=f"T_{codigo}", ref=f"A1:{get_column_letter(len(colunas))}{n_linhas + 1}")
    tabela.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=True)
    tabela.tableColumns = [TableColumn(id=i, name=nome) for i, nome in enumerate(colunas, 1)]
    return tabela


def _linha_total(ws, r: Relatorio, colunas, formatos, layout, layouts, parametros, linha: int, e: _Estilos) -> list:
    funcoes = {"soma": 109, "media": 101, "contagem": 103}
    formulas = {f.nome: f for f in r.formulas}
    saida = []
    for i, c in enumerate(colunas, 1):
        tipo = r.totais.get(c)
        letra = layout.letras[c]
        valor: Any = None
        formato = None
        if tipo in funcoes:
            subtotal = f"SUBTOTAL({funcoes[tipo]},{letra}2:{letra}{linha - 1})"
            # Média de coluna sem nenhum valor (ex.: tempo em fila ainda não coletado) fica em branco, não #DIV/0!
            valor = f'=IFERROR({subtotal},"")' if tipo == "media" else f"={subtotal}"
            formato = formatos[c]
        elif tipo == "formula" and c in formulas:
            valor, formato = _traduzir(formulas[c].formula, linha, layout, layouts, parametros), formatos[c]
        elif tipo and tipo.startswith("="):
            faixa, primeira = f"{letra}2:{letra}{linha - 1}", f"{letra}2"
            valor = (f'=SUMPRODUCT(SUBTOTAL(103,OFFSET({primeira},ROW({faixa})-ROW({primeira}),0)),'
                     f'--({faixa}="{tipo[1:]}"))')
            formato = FORMATOS["int"]
        elif i == 1:
            valor = "TOTAL (linhas visíveis)"
        saida.append(e.celula(ws, valor, formato=formato, fonte=e.negrito, borda=e.borda_total))
    return saida
