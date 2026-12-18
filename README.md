# Painel de Tráfego e Performance FMU — NCA

Versão independente para validação no ambiente NCA da Zenvia. Não altera nem depende do projeto legado.

## Publicação
1. Crie um repositório GitHub separado.
2. Envie `app.py`, `nca_api.py` e `requirements.txt`.
3. Crie um app no Streamlit Community Cloud apontando para `app.py`.
4. Configure os Secrets:

```toml
ZENVIA_CHAT_TOKEN = "token_existente_1"
ZENVIA_API_TOKEN = "token_existente_2"
```

A primeira versão tenta `ZENVIA_CHAT_TOKEN`; se vazio, utiliza `ZENVIA_API_TOKEN`. O mesmo token é enviado nos cabeçalhos `X-API-TOKEN` e `Authorization: Bearer`, pois a documentação geral descreve X-API-TOKEN, enquanto as operações NCA aparecem marcadas como JWT TOKEN. Não coloque tokens no GitHub.

## O que esta versão entrega
- Consulta `GET /v2/groups` e `GET /v2/conversations`.
- Paginação de conversas (100 por página), filtro local por `createdAt` no fuso de São Paulo.
- Filtros por período, fila e dia intradiário.
- KPIs de conversas do período, abertas, encerradas, transferidas e filas habilitadas.
- Abas Visão Geral, Intervalo, Agentes, Filas e Dados NCA.
- Atualização manual; cache de 1 hora, invalidado pelo botão Atualizar.

## Limitações conhecidas / próxima etapa
A listagem de conversas retorna status atual, `statusTimestamp`, `groupId`, `userId`, `createdAt` e canal. Ela não fornece o histórico completo de estados, mensagens, tempos de espera/atendimento ou motivo de encerramento. Portanto, esta versão não inventa Aceite/Recusa/Agendamento, conversão, TPR/TMT ou transferências históricas. Para reconstruir esses indicadores, será necessário integrar o webhook NCA `CONVERSATION_STATUS` e `CONVERSATION_MESSAGE` (ou endpoints adicionais que a Zenvia habilite), persistindo os eventos em banco durável. Os agentes são carregados por grupo no endpoint `GET /v2/groups/{groupId}/agents`; a associação de `userId` a nomes será refinada após validar os IDs reais retornados pela conta.

## Segurança e operação
O app é somente leitura. Não envia mensagens, não transfere nem encerra conversas. O cache do Streamlit é temporário e não substitui banco histórico persistente.
