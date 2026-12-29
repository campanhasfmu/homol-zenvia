"""Tela simples: escolher o período, clicar em "Gerar Excel" e o arquivo abre sozinho.

Abrir: dois cliques em "Gerar Relatorios Zenvia.pyw" (ou o atalho criado pelo instalar.bat).
"""
from __future__ import annotations

import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from zvrel import certificados, importacao_zcc, relatorios, servico
from zvrel import config as configuracao
from zvrel.api import ErroCertificado, ZenviaErro
from zvrel.api_chat import ZenviaChatErro
from zvrel.config import ConfigErro
from zvrel.db import Banco

log = logging.getLogger(__name__)

NOMES = {
    "R01": "Histórico de atendimento", "R02": "Resumo por fila", "R03": "Tempos do agente",
    "R05": "Agente x fila (comparativo)", "R06": "Disparos analítico", "R07": "Retorno do disparo",
    "R09": "Falhas de HSM", "R10": "Rastreabilidade do bot", "R11": "Disparos por telefone",
    "R12": "Double check 24h", "R13": "Jornada por telefone", "R14": "Performance do agente",
    "R15": "Conferência de volume", "R16": "Tickets", "R17": "Tickets resumo",
}
PASTA_PADRAO = Path.home() / "Documents" / "Relatorios Zenvia"
COR_FUNDO, COR_TITULO, COR_BOTAO = "#F4F6FA", "#1F3864", "#1F6FEB"


def periodo_atalho(nome: str, hoje: date) -> tuple[date, date]:
    """(primeiro dia, último dia) inclusivos para os botões de atalho."""
    if nome == "Ontem":
        return hoje - timedelta(days=1), hoje - timedelta(days=1)
    if nome == "Hoje":
        return hoje, hoje
    if nome == "Últimos 7 dias":
        return hoje - timedelta(days=7), hoje - timedelta(days=1)
    if nome == "Este mês":
        return hoje.replace(day=1), hoje
    if nome == "Mês passado":
        fim = hoje.replace(day=1) - timedelta(days=1)
        return fim.replace(day=1), fim
    raise ValueError(nome)


def ler_data(texto: str) -> date:
    try:
        return datetime.strptime(texto.strip(), "%d/%m/%Y").date()
    except ValueError as erro:
        raise ValueError(f"Data inválida: '{texto}'. Use o formato dd/mm/aaaa.") from erro


PASSOS_CERTIFICADO = (
    "Dá para resolver sem a TI, em 2 minutos:\n"
    "1. No Chrome ou Edge deste computador, abra https://api.zenvia.com\n"
    "2. Clique no ícone à esquerda do endereço > 'A conexão é segura' > 'O certificado é válido'.\n"
    "3. Aba 'Detalhes': em 'Hierarquia de certificados', clique no PRIMEIRO item (o do topo) e depois em "
    "'Exportar'. Salve o arquivo (.crt ou .cer).\n"
    "4. Aqui no programa: Configurações > Certificado da rede > escolha o arquivo salvo.")


def mensagem_amigavel(erro: BaseException) -> str:
    texto = str(erro)
    if isinstance(erro, ConfigErro):
        return f"Falta configurar: {texto.split(':', 1)[-1].strip()}.\n\nClique em Configurações."
    if isinstance(erro, ZenviaChatErro):
        if erro.status in (401, 403):
            return ("O Zenvia Chat recusou o token. Gere outro em zchat-admin.zenvia.com > Configurações > "
                    "Integrações > API e informe em Configurações (campo Token do Zenvia Chat). Se a FMU não "
                    "usa o Zenvia Chat, apague esse campo.")
        return f"O Zenvia Chat respondeu com erro: {texto}"
    if isinstance(erro, ZenviaErro):
        if erro.status in (401, 403):
            return "A Zenvia recusou o token. Confira o token em Configurações (ele pode ter sido trocado)."
        return f"A Zenvia respondeu com erro {erro.status}. Tente de novo em alguns minutos."
    if isinstance(erro, ErroCertificado) or "CERTIFICATE_VERIFY_FAILED" in texto or "SSLError" in type(erro).__name__:
        return ("A rede da FMU inspeciona conexões seguras e o computador não reconheceu o certificado dela.\n\n"
                + PASSOS_CERTIFICADO)
    if "database is locked" in texto:
        return "O banco local está ocupado por outra tarefa. Aguarde um minuto e clique de novo."
    if isinstance(erro, OSError) and ("Permission" in texto or "Errno 13" in texto):
        return "O Excel com esse nome está aberto ou a pasta não permite gravar. Feche o arquivo ou troque a pasta."
    if "ConnectionError" in type(erro).__name__ or "Max retries" in texto:
        return "Sem conexão com a Zenvia. Confira a internet e tente de novo."
    if isinstance(erro, (ValueError, LookupError)):
        return texto
    return f"Erro inesperado: {texto}\n\nOs detalhes ficam na pasta logs."


class _FilaDeLog(logging.Handler):
    def __init__(self, fila: queue.Queue):
        super().__init__(level=logging.INFO)
        self.fila = fila

    def emit(self, record: logging.LogRecord) -> None:
        self.fila.put(("log", self.format(record)))


class Janela:
    def __init__(self, raiz: tk.Tk):
        self.raiz = raiz
        self.fila: queue.Queue = queue.Queue()
        self.ultimo_arquivo: Path | None = None
        self.pasta = tk.StringVar(value=str(PASTA_PADRAO))
        self.de = tk.StringVar()
        self.ate = tk.StringVar()
        self.atualizar = tk.BooleanVar(value=True)
        self.marcados = {c: tk.BooleanVar(value=True) for c in relatorios.TODOS}
        self.status = tk.StringVar(value="Escolha o período e clique em Gerar Excel.")
        self._montar()
        self._usar_atalho("Ontem")
        handler = _FilaDeLog(self.fila)
        handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)
        self.raiz.after(100, self._ler_fila)

    # ------------------------------------------------------------------ layout
    def _montar(self) -> None:
        r = self.raiz
        r.title("Relatórios Zenvia - FMU")
        r.configure(bg=COR_FUNDO)
        r.minsize(700, 640)
        estilo = ttk.Style(r)
        if "clam" in estilo.theme_names():
            estilo.theme_use("clam")
        estilo.configure(".", background=COR_FUNDO, font=("Segoe UI", 10))
        estilo.configure("TLabelframe", background=COR_FUNDO)
        estilo.configure("TLabelframe.Label", background=COR_FUNDO, foreground=COR_TITULO,
                         font=("Segoe UI", 10, "bold"))
        estilo.configure("TCheckbutton", background=COR_FUNDO)
        estilo.map("TCheckbutton", background=[("active", COR_FUNDO)])
        estilo.configure("Gerar.TButton", font=("Segoe UI", 13, "bold"), foreground="white",
                         background=COR_BOTAO, padding=(20, 12))
        estilo.map("Gerar.TButton", background=[("disabled", "#9BB8E8"), ("active", "#1759C4")])

        topo = tk.Frame(r, bg=COR_TITULO)
        topo.pack(fill="x")
        tk.Label(topo, text="Relatórios Zenvia", bg=COR_TITULO, fg="white",
                 font=("Segoe UI", 16, "bold")).pack(side="left", padx=16, pady=10)
        ttk.Button(topo, text="Configurações", command=self._configuracoes).pack(side="right", padx=12)

        corpo = ttk.Frame(r, padding=14)
        corpo.pack(fill="both", expand=True)

        periodo = ttk.LabelFrame(corpo, text="1. Período", padding=10)
        periodo.pack(fill="x")
        atalhos = ttk.Frame(periodo)
        atalhos.pack(fill="x")
        for nome in ("Ontem", "Hoje", "Últimos 7 dias", "Este mês", "Mês passado"):
            ttk.Button(atalhos, text=nome, command=lambda n=nome: self._usar_atalho(n)).pack(side="left", padx=(0, 6))
        datas = ttk.Frame(periodo)
        datas.pack(fill="x", pady=(10, 0))
        ttk.Label(datas, text="De").pack(side="left")
        ttk.Entry(datas, textvariable=self.de, width=12, justify="center").pack(side="left", padx=(6, 16))
        ttk.Label(datas, text="Até").pack(side="left")
        ttk.Entry(datas, textvariable=self.ate, width=12, justify="center").pack(side="left", padx=6)
        ttk.Label(datas, text="(dd/mm/aaaa, os dois dias entram)", foreground="#666").pack(side="left", padx=8)

        escolha = ttk.LabelFrame(corpo, text="2. Relatórios", padding=10)
        escolha.pack(fill="x", pady=12)
        grade = ttk.Frame(escolha)
        grade.pack(fill="x")
        for i, codigo in enumerate(relatorios.TODOS):
            ttk.Checkbutton(grade, text=f"{codigo}  {NOMES.get(codigo, '')}", variable=self.marcados[codigo]) \
                .grid(row=i % 5, column=i // 5, sticky="w", padx=(0, 18), pady=1)
        botoes = ttk.Frame(escolha)
        botoes.pack(fill="x", pady=(8, 0))
        ttk.Button(botoes, text="Marcar todos", command=lambda: self._marcar(True)).pack(side="left")
        ttk.Button(botoes, text="Desmarcar todos", command=lambda: self._marcar(False)).pack(side="left", padx=6)
        ttk.Checkbutton(botoes, text="Buscar dados novos na Zenvia antes (tickets, fluxos, volume)",
                        variable=self.atualizar).pack(side="right")

        saida = ttk.LabelFrame(corpo, text="3. Onde salvar", padding=10)
        saida.pack(fill="x")
        ttk.Entry(saida, textvariable=self.pasta).pack(side="left", fill="x", expand=True)
        ttk.Button(saida, text="Alterar...", command=self._escolher_pasta).pack(side="left", padx=6)

        acao = ttk.Frame(corpo)
        acao.pack(fill="x", pady=14)
        self.botao = ttk.Button(acao, text="Gerar Excel", style="Gerar.TButton", command=self._gerar)
        self.botao.pack(side="left")
        self.abrir_pasta = ttk.Button(acao, text="Abrir pasta", command=self._abrir_pasta, state="disabled")
        self.abrir_pasta.pack(side="left", padx=10)
        self.barra = ttk.Progressbar(acao, mode="indeterminate", length=220)  # só aparece enquanto gera

        ttk.Label(corpo, textvariable=self.status, font=("Segoe UI", 10, "bold"), foreground=COR_TITULO) \
            .pack(fill="x")
        self.registro = tk.Text(corpo, height=7, bg="white", fg="#333", font=("Consolas", 9), relief="flat",
                                state="disabled")
        self.registro.pack(fill="both", expand=True, pady=(6, 0))

    # ------------------------------------------------------------------ ações
    def _usar_atalho(self, nome: str) -> None:
        inicio, fim = periodo_atalho(nome, date.today())
        self.de.set(f"{inicio:%d/%m/%Y}")
        self.ate.set(f"{fim:%d/%m/%Y}")

    def _marcar(self, valor: bool) -> None:
        for v in self.marcados.values():
            v.set(valor)

    def _escolher_pasta(self) -> None:
        pasta = filedialog.askdirectory(initialdir=self.pasta.get(), title="Pasta para salvar o Excel")
        if pasta:
            self.pasta.set(pasta)

    def montar_pedido(self) -> servico.Pedido:
        inicio, ultimo = ler_data(self.de.get()), ler_data(self.ate.get())
        codigos = [c for c, v in self.marcados.items() if v.get()]
        if not codigos:
            raise ValueError("Marque pelo menos um relatório.")
        return servico.Pedido(inicio, ultimo + timedelta(days=1), codigos, self.atualizar.get(),
                              Path(self.pasta.get()))

    def _gerar(self) -> None:
        try:
            pedido = self.montar_pedido()
            pedido.validar()
        except ValueError as erro:
            messagebox.showwarning("Confira os dados", str(erro), parent=self.raiz)
            return
        self.botao.configure(state="disabled", text="Gerando...")
        self.abrir_pasta.configure(state="disabled")
        self.barra.pack(side="right")
        self.barra.start(12)
        self.status.set("Gerando, aguarde...")
        threading.Thread(target=self._trabalhar, args=(pedido,), daemon=True).start()

    def _trabalhar(self, pedido: servico.Pedido) -> None:
        try:
            configuracao.carregar.cache_clear()
            caminho = servico.gerar_excel(configuracao.carregar(), pedido, lambda m: self.fila.put(("status", m)))
            self.fila.put(("ok", caminho))
        except Exception as erro:  # noqa: BLE001 - qualquer falha vira mensagem na tela
            log.exception("falha ao gerar")
            self.fila.put(("erro", erro))

    def _ler_fila(self) -> None:
        try:
            while True:
                tipo, valor = self.fila.get_nowait()
                if tipo == "log":
                    self._escrever(valor)
                elif tipo == "status":
                    self.status.set(valor)
                elif tipo == "ok":
                    self._terminar()
                    self.ultimo_arquivo = valor
                    self.status.set(f"Pronto! {valor.name}")
                    self.abrir_pasta.configure(state="normal")
                    abrir(valor)
                elif tipo == "erro":
                    self._terminar()
                    self.status.set("Não foi possível gerar. Veja a mensagem.")
                    messagebox.showerror("Não foi possível gerar", mensagem_amigavel(valor), parent=self.raiz)
        except queue.Empty:
            pass
        self.raiz.after(100, self._ler_fila)

    def _terminar(self) -> None:
        self.barra.stop()
        self.barra.pack_forget()
        self.botao.configure(state="normal", text="Gerar Excel")

    def _escrever(self, texto: str) -> None:
        self.registro.configure(state="normal")
        self.registro.insert("end", texto + "\n")
        self.registro.see("end")
        self.registro.configure(state="disabled")

    def _abrir_pasta(self) -> None:
        abrir(self.ultimo_arquivo.parent if self.ultimo_arquivo else Path(self.pasta.get()))

    def _configuracoes(self) -> None:
        DialogoConfiguracao(self.raiz)


class DialogoConfiguracao(tk.Toplevel):
    """Só o essencial: token da Zenvia e números da FMU. O banco local se cria sozinho."""

    def __init__(self, mestre: tk.Tk):
        super().__init__(mestre)
        self.title("Configurações")
        self.configure(bg=COR_FUNDO)
        self.resizable(False, False)
        self.transient(mestre)
        cfg = configuracao.carregar()
        self.banco = Banco(cfg.banco_local)
        numeros = self.banco.consultar("SELECT Numero FROM zv.NumeroOrigem ORDER BY Numero")[1]
        self.token = tk.StringVar(value=cfg.token)
        self.chat_token = tk.StringVar(value=cfg.chat_token)
        self.numeros = tk.StringVar(value=", ".join(n for (n,) in numeros))
        self.caminho = cfg.banco_local

        corpo = ttk.Frame(self, padding=16)
        corpo.pack(fill="both")
        ttk.Label(corpo, text="Token da API Zenvia").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(corpo, textvariable=self.token, width=52, show="•").grid(row=0, column=1, pady=4, padx=(10, 0))
        ttk.Label(corpo, text="Números da FMU").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(corpo, textvariable=self.numeros, width=52).grid(row=1, column=1, pady=4, padx=(10, 0))
        ttk.Label(corpo, text="Números que disparam/atendem, com 55 e DDD, separados por vírgula.",
                  foreground="#666").grid(row=2, column=1, sticky="w", padx=(10, 0))
        ttk.Label(corpo, text="Token do Zenvia Chat").grid(row=3, column=0, sticky="w", pady=(12, 4))
        ttk.Entry(corpo, textvariable=self.chat_token, width=52, show="•").grid(row=3, column=1, pady=(12, 4),
                                                                              padx=(10, 0))
        ttk.Label(corpo, text="Opcional. Só se o atendimento é feito no Zenvia Chat: zchat-admin.zenvia.com > "
                  "Configurações > Integrações > API.", foreground="#666").grid(row=4, column=1, sticky="w",
                                                                              padx=(10, 0))
        ttk.Label(corpo, text="Banco de dados").grid(row=5, column=0, sticky="w", pady=(12, 4))
        ttk.Label(corpo, text=str(self.caminho), foreground="#333").grid(row=5, column=1, sticky="w",
                                                                         padx=(10, 0), pady=(12, 4))
        ttk.Label(corpo, text="Arquivo local criado automaticamente. Não precisa de servidor nem de DBA.",
                  foreground="#666").grid(row=6, column=1, sticky="w", padx=(10, 0))
        rodape = ttk.Frame(corpo)
        rodape.grid(row=7, column=0, columnspan=2, sticky="we", pady=(16, 0))
        ttk.Button(rodape, text="Abrir pasta dos dados", command=lambda: abrir(self.caminho.parent)).pack(side="left")
        ttk.Button(rodape, text="Nomes dos agentes", command=self._nomes_agentes).pack(side="left", padx=6)
        ttk.Button(rodape, text="Tabulações", command=self._tabulacoes).pack(side="left")
        ttk.Button(rodape, text="Certificado da rede", command=self._certificado).pack(side="left", padx=6)
        ttk.Button(rodape, text="Disparos (relatório da Zenvia)", command=self._disparos).pack(side="left")
        ttk.Button(rodape, text="Cancelar", command=self.destroy).pack(side="right")
        ttk.Button(rodape, text="Salvar", command=self._salvar).pack(side="right", padx=6)
        self.grab_set()

    def _nomes_agentes(self) -> None:
        arquivo = servico.arquivo_nomes_agentes(configuracao.carregar())
        com_nome, sem_nome = servico.sincronizar_nomes_agentes(self.banco, arquivo)
        if not arquivo.exists():
            messagebox.showinfo("Nomes dos agentes", "Ainda não há tickets no banco. Gere um relatório com "
                                "'Buscar dados novos na Zenvia' marcado e volte aqui.", parent=self)
            return
        messagebox.showinfo(
            "Nomes dos agentes",
            f"{sem_nome} agente(s) sem nome e {com_nome} com nome.\n\nVai abrir o arquivo no Excel: preencha a "
            "coluna Nome. Para descobrir quem é, abra na Zenvia um dos tickets da coluna 'Exemplos de tickets' e "
            "veja o responsável.\n\nSalve o arquivo (mantendo o formato CSV) e feche o Excel. Os nomes valem "
            "no próximo Gerar Excel, inclusive para períodos passados.", parent=self)
        abrir(arquivo)

    def _tabulacoes(self) -> None:
        arquivo = servico.arquivo_tabulacoes(configuracao.carregar())
        com_grupo, sem_grupo = servico.sincronizar_tabulacoes(self.banco, arquivo)
        if not arquivo.exists():
            messagebox.showinfo("Tabulações", "Ainda não há tickets tabulados no banco. Gere um relatório com "
                                "'Buscar dados novos na Zenvia' marcado e volte aqui.", parent=self)
            return
        messagebox.showinfo(
            "Tabulações",
            f"{com_grupo} tabulação(ões) com grupo e {sem_grupo} sem grupo.\n\nVai abrir o arquivo no Excel. Na "
            "coluna Grupo use ACEITE, RECUSA, AGENDAMENTO, IMPRODUTIVA NEGOCIO, ABANDONO, ALUNO (ou SEM GRUPO). "
            "Os grupos já vêm com uma sugestão automática: confira.\n\nSalve (mantendo CSV) e feche o Excel. "
            "Vale no próximo Gerar Excel, inclusive para períodos passados.", parent=self)
        abrir(arquivo)

    def _disparos(self) -> None:
        if not messagebox.askokcancel(
                "Disparos (relatório da Zenvia)",
                "Preenche R06, R07, R09, R11 e R12 sem webhook.\n\n"
                "1. Na Zenvia: Analytics > Disparo de mensagens > Desempenho dos disparos.\n"
                "2. Escolha o disparo e clique em Exportar > Iniciar exportação.\n"
                "3. Baixe em Disparo de mensagens > Relatórios (fica lá por 30 dias).\n"
                "4. Clique em OK e escolha um ou mais arquivos (.csv ou .zip).\n\n"
                "Dica: o nome do arquivo vira o nome do disparo no Excel. Importar o mesmo arquivo de novo não "
                "duplica nada.", parent=self):
            return
        arquivos = filedialog.askopenfilenames(
            parent=self, title="Relatórios de envio exportados da Zenvia",
            filetypes=[("Relatório da Zenvia", "*.csv *.zip"), ("Todos os arquivos", "*.*")])
        if not arquivos:
            return
        destino = importacao_zcc.pasta(self.caminho)
        for origem in arquivos:
            shutil.copy2(origem, destino / Path(origem).name)
        self.config(cursor="watch")
        self.update()
        try:
            total, erros = importacao_zcc.importar_pasta(self.banco, self.caminho)
        finally:
            self.config(cursor="")
        texto = f"{total} destinatário(s) importado(s). Os disparos entram no próximo Gerar Excel."
        if erros:
            texto += "\n\nNão importados:\n" + "\n".join(f"- {e}" for e in erros)
            messagebox.showwarning("Disparos (relatório da Zenvia)", texto, parent=self)
        else:
            messagebox.showinfo("Disparos (relatório da Zenvia)", texto, parent=self)

    def _certificado(self) -> None:
        if not messagebox.askokcancel("Certificado da rede", "Use só se o programa mostrar erro de certificado.\n\n"
                                      + PASSOS_CERTIFICADO + "\n\nJá exportou o arquivo? Clique em OK para "
                                      "escolher.", parent=self):
            return
        origem = filedialog.askopenfilename(
            parent=self, title="Certificado exportado do navegador",
            filetypes=[("Certificado", "*.crt *.cer *.pem *.der"), ("Todos os arquivos", "*.*")])
        if not origem:
            return
        try:
            nomes = certificados.importar(Path(origem))
        except (certificados.CertificadoInvalido, OSError) as erro:
            messagebox.showwarning("Certificado da rede", str(erro), parent=self)
            return
        self.config(cursor="watch")
        self.update()
        try:
            testes = certificados.testar()
        finally:
            self.config(cursor="")
        ok = any(motivo is None for _, motivo in testes)
        resumo = "\n".join(f"- {n}" for n in nomes)
        if ok:
            messagebox.showinfo("Certificado da rede", f"Certificado importado:\n{resumo}\n\nConexão com a "
                                "Zenvia testada e funcionando. Pode gerar o Excel.", parent=self)
        else:
            motivos = "\n".join(f"- {n}: {m}" for n, m in testes)
            messagebox.showwarning(
                "Certificado da rede", f"Certificado importado:\n{resumo}\n\nMas a conexão ainda falhou:\n"
                f"{motivos}\n\nConfira se exportou o PRIMEIRO item da hierarquia (o do topo). Se o erro não for "
                "de certificado, verifique a internet.", parent=self)

    def numeros_validos(self) -> list[str]:
        numeros = [n.strip() for n in self.numeros.get().replace(";", ",").split(",") if n.strip()]
        invalidos = [n for n in numeros if not (n.isdigit() and 10 <= len(n) <= 13)]
        if invalidos:
            raise ValueError(f"Número inválido: {', '.join(invalidos)} (só dígitos, com 55 e DDD).")
        return numeros

    def _salvar(self) -> None:
        try:
            numeros = self.numeros_validos()
        except ValueError as erro:
            messagebox.showwarning("Configurações", str(erro), parent=self)
            return
        configuracao.salvar_env({"ZENVIA_API_TOKEN": self.token.get().strip(),
                                 "ZENVIA_CHAT_TOKEN": self.chat_token.get().strip()})
        self.banco.upsert("zv.NumeroOrigem", ["Numero"],
                          [{"Numero": n, "Descricao": "Cadastrado na tela"} for n in numeros], somente_inserir=True)
        configuracao.carregar.cache_clear()
        messagebox.showinfo("Configurações", "Configurações salvas.", parent=self)
        self.destroy()


def abrir(caminho: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(caminho)  # noqa: S606 - abre no Excel/Explorer do usuário
    elif sys.platform == "darwin":
        subprocess.run(["open", str(caminho)], check=False)
    else:
        subprocess.run(["xdg-open", str(caminho)], check=False)


def main() -> None:
    raiz = tk.Tk()
    Janela(raiz)
    raiz.mainloop()


if __name__ == "__main__":
    main()
