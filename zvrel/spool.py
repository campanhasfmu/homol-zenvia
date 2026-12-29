"""Diário em disco dos eventos de webhook.

O receptor grava cada evento aqui (append + fsync) e responde 200 na hora; um descarregador
manda os lotes para o SQL Server. Assim a resposta à Zenvia nunca depende do banco
(limite de 1 s) e nada se perde se o SQL cair: o lote fica no disco até ser gravado.

Ciclo de um arquivo:  atual.jsonl -> lote-<ts>.jsonl -> lote-<ts>.<pid>.drenando -> apagado
O passo para .drenando é um rename atômico, então dois processos nunca gravam o mesmo lote.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

Registro = dict[str, Any]
LOTE_TRAVADO_SEG = 600


class Spool:
    def __init__(self, pasta: Path):
        self.pasta = Path(pasta)
        self.pasta.mkdir(parents=True, exist_ok=True)
        self._atual = self.pasta / "atual.jsonl"
        self._trava = threading.Lock()

    def gravar(self, registro: Registro) -> None:
        linha = json.dumps(registro, ensure_ascii=False) + "\n"
        with self._trava, self._atual.open("a", encoding="utf-8") as f:
            f.write(linha)
            f.flush()
            os.fsync(f.fileno())

    def _fechar_atual(self) -> None:
        with self._trava:
            if self._atual.exists() and self._atual.stat().st_size:
                os.replace(self._atual, self.pasta / f"lote-{time.time_ns()}.jsonl")

    def _reivindicar(self) -> list[Path]:
        meus = []
        for arquivo in sorted(self.pasta.glob("lote-*.jsonl")):
            destino = arquivo.with_name(f"{arquivo.stem}.{os.getpid()}.drenando")
            try:
                os.replace(arquivo, destino)
            except FileNotFoundError:
                continue
            meus.append(destino)
        # Lote que ficou no meio por queda do processo: volta para a fila depois de um tempo
        limite = time.time() - LOTE_TRAVADO_SEG
        for arquivo in self.pasta.glob("lote-*.drenando"):
            if arquivo not in meus and arquivo.stat().st_mtime < limite:
                log.warning("recuperando lote travado: %s", arquivo.name)
                os.replace(arquivo, arquivo.with_name(arquivo.name.split(".")[0] + ".jsonl"))
        return sorted(meus)

    def drenar(self, gravar_lote: Callable[[list[Registro]], Any]) -> int:
        """Envia os lotes pendentes. Em erro, devolve o lote para a fila e propaga."""
        self._fechar_atual()
        total = 0
        for arquivo in self._reivindicar():
            linhas = arquivo.read_text(encoding="utf-8").splitlines()
            registros = [json.loads(linha) for linha in linhas if linha.strip()]
            try:
                if registros:
                    gravar_lote(registros)
            except Exception:
                os.replace(arquivo, arquivo.with_name(arquivo.name.split(".")[0] + ".jsonl"))
                raise
            arquivo.unlink()
            total += len(registros)
        return total

    def pendentes(self) -> int:
        return sum(1 for _ in self.pasta.glob("lote-*")) + int(self._atual.exists())


class Descarregador(threading.Thread):
    """Thread que drena o spool para o banco a cada 'intervalo' segundos."""

    def __init__(self, spool: Spool, gravar_lote: Callable[[list[Registro]], Any], intervalo: float = 2.0):
        super().__init__(name="descarregador", daemon=True)
        self._spool = spool
        self._gravar = gravar_lote
        self._intervalo = intervalo
        self._parar = threading.Event()

    def run(self) -> None:
        while not self._parar.wait(self._intervalo):
            self.ciclo()
        self.ciclo()

    def ciclo(self) -> None:
        try:
            qtd = self._spool.drenar(self._gravar)
            if qtd:
                log.info("gravados no banco: %d eventos", qtd)
        except Exception:
            log.exception("falha ao gravar no banco; eventos mantidos em disco para nova tentativa")

    def parar(self) -> None:
        self._parar.set()
        self.join(timeout=30)
