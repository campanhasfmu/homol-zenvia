# Painel de Tráfego e Performance FMU — Streamlit

Esta versão executa o painel diretamente no Streamlit Cloud e consulta a API de Dados do Zenvia Chat. **Não utiliza exportação Excel nem o `instalar.bat` para alimentar o painel.**

## Arquivos para o GitHub

Envie todos os arquivos e pastas deste pacote para a raiz do repositório:

- `app.py` — aplicação Streamlit, filtros, atualização e integração com o coletor.
- `requirements.txt` — dependências instaladas pelo Streamlit Cloud.
- `zvrel/` — módulos originais da Zenvia, cálculos, banco SQLite, coletor e HTML do painel.

Não é necessário enviar `tests/`, `instalar.bat`, `.env` ou os arquivos BAT da versão Windows para esta implantação.

## Configurar no Streamlit Community Cloud

1. Faça upload dos arquivos acima para o repositório GitHub.
2. No Streamlit Community Cloud, crie/edite a aplicação apontando para `app.py` na raiz.
3. Abra **App → Settings → Secrets**.
4. Cadastre o token próprio da API de Dados do Zenvia Chat:

```toml
ZENVIA_CHAT_TOKEN = "COLE_AQUI_O_TOKEN_DO_ZENVIA_CHAT"
```

Opcionalmente, configure:

```toml
PAINEL_INTERVALO_SEG = "60"
PAINEL_DIAS_HISTORICO = "35"
PAINEL_META_FILA_SEG = "120"
PAINEL_META_TPR_SEG = "60"
PAINEL_EXPEDIENTE_INICIO = "8"
PAINEL_EXPEDIENTE_FIM = "21"
PAINEL_SABADO_FIM = "14"
PAINEL_VOLUME_MINIMO = "20"
PAINEL_DIAS_PADRAO = "7"
```

O token é o **Token do Zenvia Chat / API de Dados**, gerado em `zchat-admin.zenvia.com → Configurações → Integrações → API`. Não confundir com o token da API Zenvia v2 usado pelos relatórios R00–R18.

## Como funciona

- Ao iniciar, um coletor compartilhado consulta os últimos 35 dias (configurável).
- A cada 60 segundos (configurável, mínimo 30 s), consulta o histórico de hoje e os atendimentos em andamento.
- A cada 15 minutos, reconsulta ontem para capturar encerramentos tardios.
- O painel mantém as seis abas originais: Visão geral, Intervalo, Agentes, Agentes · diário, Agentes · intradiário e Filas.
- Os filtros de período, fila e dia intradiário ficam no Streamlit.
- O botão **Atualizar agora** atualiza a visualização; a coleta continua seguindo o intervalo configurado.
- A visualização é atualizada automaticamente a cada 30 segundos enquanto a aplicação está ativa.

## Limitação importante: persistência

Esta versão usa SQLite em `/tmp/zenvia_fmu_painel.db` para manter o banco dentro do processo/instância do Streamlit. O SQLite local do Streamlit Community Cloud **não é armazenamento persistente garantido**: uma reinicialização, recriação ou troca de instância pode apagar o histórico armazenado. Nesse caso, o coletor refaz a carga dos últimos 35 dias pela API.

Para operação corporativa contínua, com histórico preservado entre reinicializações, será necessário conectar um banco externo persistente (por exemplo, PostgreSQL/Supabase) ou hospedar o coletor em serviço persistente. Isso não exige mudar a API Zenvia, mas requer credenciais/infraestrutura próprias.

O Streamlit Community Cloud também pode suspender aplicações sem atividade. A coleta não deve ser considerada um serviço 24/7 garantido apenas por estar dentro do app.

## Segurança

- Nunca coloque o token diretamente em `app.py`, `requirements.txt` ou no repositório.
- Use exclusivamente **Streamlit Secrets**.
- O painel contém dados pessoais de candidatos (nome, telefone, e-mail e identificadores). Antes de publicar, confirme que o uso do Streamlit Community Cloud e o compartilhamento privado foram autorizados pelas políticas da FMU.
- Restrinja o compartilhamento do app às pessoas autorizadas.

## Diagnóstico

Se aparecer “Token do Zenvia Chat não configurado”, revise o nome `ZENVIA_CHAT_TOKEN` nos Secrets.

Se a coleta falhar, confira se o token é o da API de Dados do Zenvia Chat e se está ativo. A tela mantém os últimos dados disponíveis e exibe o erro mais recente.
