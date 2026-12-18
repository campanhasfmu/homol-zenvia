# Painel FMU — migração para Zenvia Conversations (NCA)

Esta versão substitui o fluxo de dados antigo do painel por consultas de leitura da API Conversations v2.

## Como executar localmente
1. Instale Python 3.10+.
2. Execute `executar_local.bat`.
3. No primeiro uso, crie `.streamlit/secrets.toml` com:
   ```toml
   ZENVIA_API_TOKEN = "SEU_X_API_TOKEN"
   ```
4. Abra o endereço local mostrado pelo Streamlit.

No Streamlit Cloud, configure `ZENVIA_API_TOKEN` em App settings > Secrets.

Também é aceito `ZENVIA_CHAT_TOKEN` como fallback para manter compatibilidade temporária com o nome de segredo anterior.

## Primeira etapa implementada
- Cada linha de `/conversations` representa um atendimento.
- `groupId` é relacionado a `id` de `/groups`.
- `userId` é relacionado a `id` retornado por `/groups/{groupId}/agents`.
- `/groups/{groupId}/closing-reasons` é separado em N1 e N2 pelo delimitador literal ` - `.
- Filtros de data, fila e agente.
- KPIs de atendimentos, status atualmente ativo, encerrados e transferidos (status atual).
- Visão por fila, agente, status e dia.

## Regras e limitações explícitas
- `Em Atendimento Agora` considera status atuais STARTED, CLAIMED, DISTRIBUTED_TO_USER, QUEUED, SNOOZED e UNSNOOZED. Validar com operação se a fila deve contar como atendimento em andamento.
- `Atendimentos Encerrados` considera status CLOSED.
- `Transferidos (status atual)` conta apenas conversas cujo status atual seja TRANSFERRED; não é contagem histórica de transferências.
- Agentes sem correspondência de userId são mantidos com identificação pelo próprio ID.
- A lista de motivos fornece catálogo N1/N2, mas não associa por si só um motivo a cada conversa. A contagem de tabulações por atendimento depende do evento CONVERSATION_STATUS e seu campo de motivo de encerramento.
- A seção CONVERSATION_MESSAGE descreve evento de mensagem via webhook; não é endpoint GET para histórico de mensagens.

## Cache e atualização
Os dados ficam em cache por 5 minutos e a atualização manual limpa o cache. Não há atualização automática em segundo plano.

## Segurança
O token é lido dos Secrets/ambiente e nunca é exibido no painel ou salvo no repositório.
