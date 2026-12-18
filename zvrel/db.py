"""Banco local SQLite: um arquivo na pasta do programa, sem servidor, sem DBA, sem instalar nada.

- Criado e atualizado automaticamente (zvrel/sql/sqlite.sql) na primeira conexão.
- Modo WAL: o receptor de webhooks grava enquanto alguém gera relatório, sem travar.
- Upsert em lote: INSERT ... ON CONFLICT DO UPDATE, numa transação por lote.
- O arquivo é anexado como "zv", então as tabelas continuam sendo zv.Tabela.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from importlib import resources
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

Linha = dict[str, Any]
_NOME_VALIDO = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
AGORA_SQL = "strftime('%Y-%m-%d %H:%M:%f', 'now')"
TAMANHO_BLOCO = 5000


def _ident(nome: str) -> str:
    if not _NOME_VALIDO.match(nome):
        raise ValueError(f"identificador inválido: {nome!r}")
    return ".".join(f"[{p}]" for p in nome.split("."))


def para_sql(valor: Any) -> Any:
    """Converte para o que o SQLite guarda: datas em texto ISO (ordenável), bool em 0/1."""
    if valor is None:
        return None
    if isinstance(valor, datetime):
        return valor.isoformat(sep=" ", timespec="milliseconds")
    if isinstance(valor, date):
        return valor.isoformat()
    if isinstance(valor, bool):
        return int(valor)
    if isinstance(valor, (dict, list)):
        return json.dumps(valor, ensure_ascii=False)
    if hasattr(valor, "item"):                       # numpy -> python
        return valor.item()
    if valor != valor:                               # NaN / NaT
        return None
    return valor


def montar_upsert(tabela: str, colunas: Sequence[str], chaves: Sequence[str], *, preservar: Iterable[str] = (),
                  carimbo: str | None = None, somente_inserir: bool = False) -> str:
    """'preservar' = colunas gravadas só na inclusão (ex.: classificação manual)."""
    preservar = set(preservar)
    lista = ", ".join(_ident(c) for c in colunas)
    marcadores = ", ".join("?" for _ in colunas)
    sets = [f"{_ident(c)} = excluded.{_ident(c)}" for c in colunas if c not in chaves and c not in preservar]
    if carimbo:
        sets.append(f"{_ident(carimbo)} = {AGORA_SQL}")
    conflito = "DO NOTHING" if somente_inserir or not sets else f"DO UPDATE SET {', '.join(sets)}"
    esquema, nome = tabela.split(".") if "." in tabela else ("zv", tabela)
    return (f"INSERT INTO {_ident(esquema)}.{_ident(nome)} ({lista}) VALUES ({marcadores}) "
            f"ON CONFLICT ({', '.join(_ident(c) for c in chaves)}) {conflito}")


def _deduplicar(linhas: Iterable[Linha], chaves: Sequence[str]) -> list[Linha]:
    unicas: dict[tuple, Linha] = {}
    for linha in linhas:
        unicas[tuple(linha[c] for c in chaves)] = linha
    return list(unicas.values())


class Banco:
    def __init__(self, caminho: str | Path):
        self.caminho = Path(caminho)
        self.caminho.parent.mkdir(parents=True, exist_ok=True)
        self._colunas: dict[str, set[str]] = {}
        self.criar_estrutura()

    @contextmanager
    def conexao(self) -> Iterator[sqlite3.Connection]:
        cn = sqlite3.connect(":memory:", timeout=60, isolation_level=None)
        try:
            cn.execute("ATTACH DATABASE ? AS zv", (str(self.caminho),))
            cn.execute("PRAGMA zv.journal_mode=WAL")
            cn.execute("PRAGMA zv.synchronous=NORMAL")
            cn.execute("PRAGMA busy_timeout=60000")
            yield cn
        finally:
            cn.close()

    def criar_estrutura(self) -> None:
        script = resources.files("zvrel").joinpath("sql", "sqlite.sql").read_text(encoding="utf-8")
        with self.conexao() as cn:
            cn.executescript(script)

    def _colunas_da_tabela(self, cn: sqlite3.Connection, tabela: str) -> set[str]:
        if tabela not in self._colunas:
            esquema, nome = tabela.split(".")
            linhas = cn.execute(f"PRAGMA {_ident(esquema)}.table_info({_ident(nome)})").fetchall()
            if not linhas:
                raise LookupError(f"tabela {tabela} não existe")
            self._colunas[tabela] = {linha[1] for linha in linhas}
        return self._colunas[tabela]

    def upsert(self, tabela: str, chaves: Sequence[str], linhas: Iterable[Linha], *,
               preservar: Iterable[str] = (), carimbo: str | None = None, somente_inserir: bool = False) -> int:
        unicas = _deduplicar(linhas, chaves)
        if not unicas:
            return 0
        colunas = list(unicas[0])
        sql = montar_upsert(tabela, colunas, chaves, preservar=preservar, carimbo=carimbo,
                            somente_inserir=somente_inserir)
        with self.conexao() as cn:
            desconhecidas = set(colunas) - self._colunas_da_tabela(cn, tabela)
            if desconhecidas:
                raise KeyError(f"{tabela} não tem as colunas {sorted(desconhecidas)}")
            for i in range(0, len(unicas), TAMANHO_BLOCO):
                bloco = [tuple(para_sql(linha.get(c)) for c in colunas) for linha in unicas[i:i + TAMANHO_BLOCO]]
                cn.execute("BEGIN IMMEDIATE")
                try:
                    cn.executemany(sql, bloco)
                    cn.execute("COMMIT")
                except Exception:
                    cn.execute("ROLLBACK")
                    raise
        return len(unicas)

    def inserir_eventos(self, eventos: list[Linha]) -> int:
        """Eventos brutos de webhook; repetidos (retentativas da Zenvia) são ignorados."""
        return self.upsert("zv.EventoBruto", ["EventoId"], eventos, somente_inserir=True)

    def consultar(self, sql: str, *params: Any) -> tuple[list[str], list[tuple]]:
        with self.conexao() as cn:
            cur = cn.execute(sql, tuple(para_sql(p) for p in params))
            return [c[0] for c in cur.description], cur.fetchall()

    def executar(self, sql: str, *params: Any) -> int:
        with self.conexao() as cn:
            return cn.execute(sql, tuple(para_sql(p) for p in params)).rowcount

    def backup(self, pasta: Path, manter: int = 7) -> Path:
        """Cópia consistente do banco (mesmo com o receptor gravando), guardando as últimas 'manter'."""
        pasta.mkdir(parents=True, exist_ok=True)
        destino = pasta / f"zenvia_{datetime.now():%Y%m%d}.db"
        origem = sqlite3.connect(self.caminho, timeout=60)
        copia = sqlite3.connect(destino)
        try:
            origem.backup(copia)
        finally:
            copia.close()
            origem.close()
        for antigo in sorted(pasta.glob("zenvia_*.db"))[:-manter]:
            antigo.unlink()
        return destino
