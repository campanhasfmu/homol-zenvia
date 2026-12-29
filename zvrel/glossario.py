"""Aba Glossário: o que é cada aba, de que base vem, o que é uma linha e o que significa cada coluna.

Regra de negócio da FMU que orienta tudo:
- TRÁFEGO (volume, fila, espera, TMA, abandono, agente) vem das CONVERSAS: Zenvia Chat; sem ele, tickets/conversas.
- TABULAÇÃO (Aceite, Recusa, Agendamento...) vem do TICKET: o Serviço escolhido pelo agente.
As duas se ligam pelo número do ticket que o Zenvia Chat informa em cada protocolo.
"""
from __future__ import annotations

import re

import pandas as pd

from .planilha import Relatorio

TRAFEGO = "Tráfego (conversas: Zenvia Chat; sem ele, tickets ou conversas da API)"
TABULACAO = "Tabulação (tickets: Serviço escolhido pelo agente)"
TRAFEGO_TAB = "Tráfego (conversas) + Tabulação (ticket ligado ao protocolo)"
DISPAROS = "Disparos HSM (relatório de envio exportado da Zenvia ou webhook)"

# codigo -> (objetivo, base, uma linha =, como usar)
ABAS: dict[str, tuple[str, str, str, str]] = {
    "R00": ("Mostra quantos registros cada fonte trouxe no período e, quando algo veio vazio, o motivo e o que fazer.",
            "Todas", "uma fonte de dados", "Abra primeiro. Se uma aba estiver vazia, a resposta está aqui."),
    "R01": ("Histórico analítico de atendimentos com tempos, fila, agente, candidato e tabulação.", TRAFEGO_TAB,
            "um atendimento (protocolo do Zenvia Chat, ticket ou ciclo de conversa)",
            "Filtre por Fila, Agente, Situação ou Grupo da Tabulação. É a base de conferência das abas de tráfego."),
    "R02": ("Resumo de tráfego por fila: volume, atendimento humano, espera, TMA e conversão.", TRAFEGO_TAB,
            "uma fila (departamento do Zenvia Chat)",
            "Acompanhe % Atendido por Agente e Tempo Médio em Fila. Conversão usa a tabulação do ticket."),
    "R03": ("Tempo logado, disponível e em pausa por agente e dia.",
            "Fotos de status dos agentes (coleta a cada N minutos)", "um agente em um dia",
            "Precisão = intervalo da coleta (aba Parametros). Sem coleta agendada, fica vazia."),
    "R05": ("Compara a conversão de cada agente com a dos demais agentes da mesma fila.", TRAFEGO_TAB,
            "um agente em uma fila (só atendimentos humanos)",
            "Filtre 'Abaixo da Média' com 'Confiabilidade da Amostra' = OK para achar quem precisa de apoio."),
    "R06": ("Cada evento de status de cada disparo (enviado, entregue, lido, falha).", DISPAROS,
            "um evento de status de um disparo", "Filtre o telefone para rastrear o que aconteceu com um candidato."),
    "R07": ("Para cada disparo, se o candidato voltou e foi atendido dentro da janela de horas.",
            f"{DISPAROS} + {TRAFEGO_TAB}", "um disparo",
            "Mude a janela na aba Parametros. Mede o retorno da campanha em atendimento e tabulação."),
    "R09": ("Disparos que falharam, com motivo e ação sugerida.", DISPAROS, "um disparo com falha",
            "Use para limpar o mailing (números inválidos, sem WhatsApp, bloqueios)."),
    "R10": ("Passagens de cada telefone pelo atendimento, separando bot e atendimento humano.", TRAFEGO,
            "um telefone", "Telefones com muitas passagens e pouco atendimento humano indicam retenção no bot."),
    "R11": ("Funil de entrega por telefone: disparos, enviados, entregues, lidos e falhas.", DISPAROS,
            "um telefone", "Base para frequência de contato e qualidade do número."),
    "R12": ("Se cada telefone já pode receber novo disparo (regra de 24 horas).", DISPAROS, "um telefone",
            "O status muda conforme a hora em que a planilha é aberta (fórmula com AGORA())."),
    "R13": ("Jornada do candidato: primeira e última passagem e primeiro/último atendimento humano.", TRAFEGO_TAB,
            "um telefone", "Mostra recorrência e como a tabulação mudou entre o 1º e o último atendimento."),
    "R14": ("Desempenho do agente: volume, conversão, transferências, TMA e dias sem atender.", TRAFEGO_TAB,
            "um agente (só atendimentos humanos)", "Compare % Conversão (Aceite/Tabulado) entre agentes."),
    "R15": ("Confere o volume oficial de mensagens da Zenvia com os disparos registrados no programa.",
            "Relatório oficial da Zenvia (API) + " + DISPAROS, "um dia e canal",
            "Cobertura baixa = faltou importar relatório de envio ou o webhook ficou fora do ar."),
    "R16": ("Tickets do período com tabulação, situação, SLA e o contexto do Zenvia Chat.", TABULACAO,
            "um ticket", "Base oficial de tabulação. Corrija/filtre aqui: a R17 recalcula sozinha."),
    "R18": ("Curva de chegadas por fila, dia da semana e intervalo de 30 min, com carga e agentes necessários.",
            TRAFEGO, "uma fila, dia da semana e intervalo de 30 minutos",
            "Base de dimensionamento: ajuste Ocupação e Simultaneidade na aba Parametros. Use 4 semanas ou mais "
            "para a média por dia ficar estável."),
    "R17": ("Resumo de tickets por equipe e dono: SLA e tabulação (Aceites, Recusas...).", TABULACAO,
            "uma equipe e dono", "Tudo é fórmula sobre a R16 (CONT.SES). Visão oficial de conversão por tabulação."),
}

# Definições por coluna; ("Rxx", coluna) tem prioridade sobre a definição geral
COLUNAS: dict[str | tuple[str, str], str] = {
    # ---- R00
    "Fonte de dados": "Origem do dado (API, Zenvia Chat, relatório exportado, webhook, coleta agendada).",
    "No período": "Quantidade de registros dessa fonte dentro do período do relatório.",
    ("R00", "Situação"): "OK = veio dado; Vazio = não veio; Sem token = fonte não configurada; Informativo = só aviso.",
    "O que fazer": "Ação para a fonte voltar a ter dado, quando necessário.",
    # ---- atendimento (R01)
    "DataHora Criação": "Quando o atendimento começou (chegada do candidato / abertura do protocolo). Horário de "
                        "Brasília.",
    "DataHora Entrada Fila": "Quando o atendimento entrou na fila (Zenvia Chat: igual à criação).",
    "DataHora Atendimento": "Quando foi distribuído a um agente (criação + tempo em fila).",
    "DataHora Encerramento": "Quando o atendimento foi encerrado (Zenvia Chat: hora em que passou a ENDED).",
    "Tempo em Fila (s)": "Espera do candidato até um agente assumir, em segundos (TME).",
    "Tempo em Fila (hh:mm:ss)": "Mesmo tempo em fila, em horas:minutos:segundos.",
    "TMA (s)": "Tempo Médio de Atendimento do protocolo: tempo de conversa com o agente, em segundos.",
    "TMA (hh:mm:ss)": "TMA em horas:minutos:segundos.",
    "Duração Total (s)": "Da criação ao encerramento (fila + conversa + pausas), em segundos.",
    "Duração (hh:mm:ss)": "Duração total em horas:minutos:segundos.",
    ("R01", "Situação"): "ENCERRADO, EM ABERTO, NÃO ATENDIDO (perdido/expirado), DESCARTADO ou TABULADO SEM "
                         "ENCERRAR (ticket com tabulação mas não resolvido).",
    "Fila Id": "Código da fila/departamento na Zenvia.",
    "Fila": "Nome da fila: departamento do Zenvia Chat (ou equipe do ticket quando não há Chat).",
    "Conversa Id": "Protocolo do Zenvia Chat (ou número do ticket / id da conversa).",
    "Ciclo": "Número do ciclo dentro da mesma conversa (sempre 1 no Zenvia Chat e nos tickets).",
    "Contato Id": "Código do candidato na Zenvia.",
    "Telefone Real": "Telefone como veio da Zenvia.",
    "Telefone Tratado": "Telefone padronizado com 55 + DDD + número, para cruzar bases.",
    "Telefone Status": "Resultado da padronização (válido, fixo, 0800, inválido...).",
    "Número FMU": "Número da FMU que atendeu ou disparou.",
    "Canal": "Canal do atendimento (whatsapp, web chat, chat...).",
    "Agente Id": "Código do agente na Zenvia.",
    "Agente": "Nome do agente (Zenvia Chat; ou dados\\nomes_agentes.csv para tickets).",
    ("R01", "Atendido por Agente"): "1 = houve atendimento humano; 0 = ficou no bot, não foi atendido ou foi "
                                    "descartado.",
    "Transferências": "Quantidade de transferências entre agentes/filas.",
    "Tabulação Chave": "Texto original da tabulação (Serviço do ticket ou tag do Chat).",
    "Tabulação": "Tabulação do atendimento: Serviço do ticket ligado ao protocolo (ou tag do Chat).",
    "Grupo da Tabulação": "Grupo de negócio da tabulação (ACEITE, RECUSA, AGENDAMENTO, IMPRODUTIVA NEGOCIO, "
                          "ABANDONO, ALUNO), conforme dados\\tabulacoes.csv. Em tráfego, conta uma vez por ticket "
                          "(no protocolo mais recente); vazio = sem tabulação ou já contado em outro protocolo.",
    "Encerrado Por": "Quem encerrou (agente, cliente, sistema), quando a fonte informa.",
    "Fonte": "De onde veio a linha: Zenvia Chat, Ticket, Webhook ou API.",
    "Ticket Id": "Número do ticket na Zenvia (liga o tráfego à tabulação).",
    # ---- enriquecimento (R01)
    "Feriado": "Nome do feriado nacional, do estado ou da cidade de São Paulo (inclui Carnaval e Cinzas) no dia "
               "do atendimento; vazio = dia comum.",
    "Data": "Dia do atendimento (sem hora).",
    ("R01", "Dia da Semana"): "Dia da semana numerado para ordenar (1-Seg ... 7-Dom).",
    "Hora": "Hora cheia de chegada (0 a 23).",
    "Intervalo (30 min)": "Intervalo de 30 minutos da chegada (08:00, 08:30...): base da curva de tráfego.",
    "Turno": "Madrugada (0-6h), Manhã (6-12h), Tarde (12-18h) ou Noite (18-24h).",
    "Expediente": "DENTRO ou FORA do horário da central (aba Parametros). Domingo e feriado = FORA.",
    "Faixa de Espera": "Faixa do tempo em fila: até 1 min, 1-5, 5-15, 15-60 min ou mais de 1 h.",
    "Faixa de TMA": "Faixa do TMA: até 5 min, 5-15, 15-30, 30-60 min ou mais de 1 h.",
    "Sentido": "RECEPTIVO (o candidato procurou a FMU) ou ATIVO (o agente iniciou: ticket aberto pelo agente ou "
               "conversa ativa no Zenvia Chat). Vazio = a fonte não informa.",
    "DDD": "DDD do telefone do candidato.",
    "UF": "Estado do DDD.",
    "Praça": "Grande SP (DDD 11), Interior SP ou Outros estados (com a região).",
    "Nº do Contato do Candidato": "Ordem deste atendimento entre os atendimentos do mesmo telefone no período "
                                  "carregado (1 = primeiro contato).",
    "Horas desde Contato Anterior": "Horas desde o atendimento anterior do mesmo telefone.",
    "Voltou em até 24h": "SIM se o mesmo telefone abriu outro atendimento em até 24 h (indício de que o assunto "
                         "não foi resolvido no primeiro contato).",
    "Voltou em até 7 dias": "SIM se o mesmo telefone voltou em até 7 dias.",
    "Veio de Disparo": "SIM se o telefone recebeu um HSM do período até [Janela de retorno] horas antes do "
                       "atendimento.",
    "Campanha de Origem": "Jornada, template ou arquivo do último HSM que antecedeu o atendimento.",
    "Horas após Disparo": "Horas entre esse HSM e o início do atendimento.",
    # ---- R18
    ("R18", "Dia da Semana"): "Dia da semana da chegada (1-Seg ... 7-Dom).",
    "Intervalo": "Intervalo de 30 minutos da chegada.",
    "Dias no Período": "Quantas vezes esse dia da semana aparece no período (divisor da média).",
    "Volume": "Atendimentos que chegaram nesse intervalo no período inteiro.",
    ("R18", "Atendido por Agente"): "Desses, quantos tiveram atendimento humano.",
    "Volume Médio por Dia": "Volume ÷ Dias no Período: chegadas esperadas nesse intervalo em um dia típico.",
    ("R18", "% do Volume da Fila"): "Participação do intervalo no volume total da fila.",
    "Carga (Erlang)": "Volume Médio por Dia × TMA ÷ 1.800 s: agentes ocupados em média no intervalo.",
    "Agentes Necessários (aprox.)": "Carga ÷ (Ocupação × Simultaneidade), arredondado para cima. Estimativa de "
                                    "carga pura, sem fila-alvo (não é Erlang C).",
    "Candidato": "Nome do candidato no cadastro da Zenvia.",
    "E-mail": "E-mail do candidato no cadastro da Zenvia.",
    "Fluxo Id": "Fluxo do bot em que a conversa passou.",
    # ---- agregados de tráfego (R02, R05, R14)
    "Volume Total": "Atendimentos que entraram na fila no período (inclui não atendidos).",
    "Contatos Únicos": "Telefones distintos atendidos (um candidato com 3 protocolos conta 1).",
    ("R02", "Atendido por Agente"): "Atendimentos com atendimento humano.",
    "Não Atendido por Agente": "Volume Total menos Atendido por Agente (bot, abandono, perdido).",
    "% Atendido por Agente": "Atendido por Agente ÷ Volume Total (nível de atendimento humano).",
    "Em Aberto": "Atendimentos ainda não encerrados no momento da geração.",
    "WhatsApp/Chat": "Atendimentos pelo WhatsApp ou chat.",
    "Outros Canais": "Atendimentos por outros canais (web chat, e-mail...).",
    "Tabulados": "Atendimentos/tickets com tabulação classificada em algum grupo (cada ticket conta uma vez).",
    "Aceites": "Tabulações do grupo ACEITE (matrícula/inscrição aceita).",
    "Recusas": "Tabulações do grupo RECUSA (candidato não seguiu: preço, distância, curso, outra IES...).",
    "% Conversão (Aceite/Atendido)": "Aceites ÷ atendimentos humanos (visão COMM: conversão sobre o tráfego).",
    "% Conversão (Aceite/Tabulado)": "Aceites ÷ Tabulados (conversão sobre o que o agente classificou; não penaliza "
                                     "atendimento sem tabulação).",
    "TMA Médio (s)": "Média do TMA dos atendimentos, em segundos (ignora valores vazios ou negativos).",
    "TMA Médio (hh:mm:ss)": "TMA médio em horas:minutos:segundos.",
    "Tempo Médio em Fila (s)": "Média da espera em fila, em segundos (TME).",
    "Última Data de Atendimento": "Último atendimento registrado em todo o histórico guardado.",
    "Dias sem Atendimento": "Dias desde o último atendimento, contados no dia em que a planilha é aberta.",
    "Volume Agente na Fila": "Atendimentos humanos do agente nessa fila.",
    "Volume Total da Fila": "Atendimentos humanos de todos os agentes nessa fila.",
    "% do Volume da Fila": "Participação do agente no volume da fila.",
    "Volume Total do Agente": "Atendimentos humanos do agente em todas as filas.",
    "% Representativo Agente Fila": "Quanto do trabalho do agente está nessa fila.",
    "% Conversão do Agente na Fila": "Aceites do agente ÷ volume do agente na fila.",
    "% Conversão dos Demais Agentes": "Aceites dos outros agentes da fila ÷ volume dos outros agentes.",
    "Gap de Conversão (pp)": "Diferença em pontos percentuais entre o agente e os demais.",
    "Status vs. Demais Agentes": "Acima, Na ou Abaixo da Média da fila; Sem Comparativo se só ele atende a fila.",
    "Confiabilidade da Amostra": "Amostra Pequena (<5 atendimentos) = conclusão frágil.",
    "Aceites Totais da Fila": "Aceites de todos os agentes da fila.",
    "Aceites Totais Gerais": "Aceites de todas as filas.",
    "% da Fila no Resultado Geral": "Participação da fila no total de aceites.",
    "TMA com Outlier (>4h)": "SIM se algum atendimento passou de 4 horas (distorce a média).",
    "Atendido pelo Agente": "Atendimentos humanos do agente.",
    # ---- R03
    "Dia": "Data (horário de Brasília).",
    "Primeiro Login (aprox.)": "Primeira foto em que o agente apareceu logado no dia.",
    "Último Logout (aprox.)": "Última foto em que o agente apareceu logado no dia.",
    "Fotos Logado": "Quantidade de coletas em que o agente estava logado.",
    "Fotos Disponível": "Coletas em que estava disponível para atender.",
    "Fotos em Pausa": "Coletas em que estava em pausa ou pré-pausa.",
    "Tempo Logado": "Fotos Logado × intervalo da coleta.",
    "Tempo Disponível": "Fotos Disponível × intervalo da coleta.",
    "Tempo em Pausa": "Fotos em Pausa × intervalo da coleta.",
    "% Pausa": "Fotos em Pausa ÷ Fotos Logado.",
    "Janela Login-Logout": "Do primeiro login ao último logout do dia.",
    "Tempo Fora na Janela": "Janela Login-Logout menos Tempo Logado (ausências no meio do dia).",
    # ---- disparos
    "Message Id": "Identificador do disparo na Zenvia (ou gerado a partir do relatório exportado).",
    "Data Disparo": "Quando o HSM foi enviado. Horário de Brasília.",
    "Tipo Disparo": "RÉGUA AUTOMÁTICA (JORNADA) quando veio de uma Jornada; senão DISPARO API / MANUAL.",
    "Telefone Destino": "Telefone para onde o HSM foi enviado, como veio da Zenvia.",
    "Template": "Modelo HSM usado.",
    "Jornada Nó": "Passo da régua (Jornada) que disparou; no relatório exportado, o nome do arquivo.",
    "Jornada External Id": "Identificador externo da execução da Jornada.",
    "External Id": "Identificador externo do disparo (campanha/mailing).",
    "Evento": "Status recebido: SENT, DELIVERED, READ, CLICKED ou falha (REJECTED, NOT_DELIVERED...).",
    "Data Evento": "Quando o status aconteceu (no relatório exportado, igual à data do disparo).",
    "Minutos após Disparo": "Data Evento − Data Disparo, em minutos.",
    "Descrição Evento": "Texto do status; 'Implícito pelo status final' quando deduzido do relatório exportado.",
    "Erro Código": "Código de erro da Meta/Zenvia.",
    "Erro Detalhe": "Descrição do erro.",
    "Motivo Falha": "Motivo da falha em linguagem de negócio.",
    "Botão Clicado": "Resposta/botão escolhido pelo candidato.",
    "Status Final": "Melhor status alcançado: READ, DELIVERED, SENT ou FAILED.",
    "Status Final Disparo": "Melhor status alcançado pelo disparo.",
    "Teve Retorno?": "SIM se o candidato teve atendimento até [Janela de retorno] horas após o disparo.",
    "Data Retorno": "Primeiro atendimento do mesmo telefone após o disparo.",
    "Minutos até Retorno": "Data Retorno − Data Disparo, em minutos.",
    ("R07", "Atendido por Agente"): "SIM se o retorno teve atendimento humano.",
    "MESSAGE_ID": "Identificador do disparo.",
    "TELEFONE_DESTINO": "Telefone de destino como veio da Zenvia.",
    "TELEFONE_TRATADO": "Telefone padronizado (55 + DDD + número).",
    "TELEFONE_DISPARO": "Número da FMU que disparou.",
    "CAMPANHA": "Nó da Jornada, nome do arquivo exportado ou template.",
    "MAILING": "Identificador externo da campanha/mailing.",
    "DATA_ENVIO": "Quando o HSM foi enviado.",
    "DATA_FALHA": "Quando a falha foi registrada.",
    "MINUTOS_ATE_FALHA": "DATA_FALHA − DATA_ENVIO, em minutos.",
    "TIPO_DISPARO": "Régua automática (Jornada) ou disparo API/manual.",
    "STATUS_ZENVIA": "Status de falha devolvido pela Zenvia.",
    "CODIGO_ERRO": "Código de erro da Meta/Zenvia.",
    "MOTIVO_FALHA": "Motivo da falha em linguagem de negócio.",
    "ACAO_SUGERIDA": "O que fazer com o número/mailing.",
    "DETALHE_COMPLETO": "Texto completo do erro.",
    "Nro de telefone do Candidato": "Telefone do candidato (tratado).",
    "Telefone": "Telefone do candidato (tratado).",
    "Disparos": "HSMs enviados ao telefone no período (equivale ao CommSent da COMM).",
    "Sent": "Disparos aceitos pelo WhatsApp.",
    "Delivered": "Disparos entregues no aparelho.",
    "Read": "Disparos lidos.",
    "Clicked": "Disparos com clique/resposta em botão.",
    "Failed": "Disparos que falharam.",
    "% Entrega": "Delivered ÷ Disparos.",
    "% Leitura (sobre entregues)": "Read ÷ Delivered.",
    "% Falha": "Failed ÷ Disparos.",
    "Data Disparo Mais Recente": "Último HSM enviado ao telefone.",
    "Horas desde o Último Disparo": "Horas entre o último disparo e o momento em que a planilha é aberta.",
    "Status Disparo 24h": "NÃO PODE DISPARAR se o último disparo tem menos de 24 h; senão PODE DISPARAR.",
    "Número FMU Mais Recente": "Número da FMU do último disparo.",
    "Template Mais Recente": "Template do último disparo.",
    "Jornada Mais Recente": "Nó da Jornada do último disparo.",
    "Régua Automática": "SIM se o telefone recebeu algum disparo de Jornada.",
    "Disparo Manual": "SIM se recebeu algum disparo fora de Jornada.",
    # ---- R10 / R13
    "Qtde Total de Passagens": "Atendimentos (protocolos) do telefone no período, com ou sem humano.",
    "Qtde de Atendimentos Humanos": "Passagens com atendimento humano.",
    "Qtde Somente Bot": "Passagens sem atendimento humano.",
    "% Atendimento Humano": "Atendimentos humanos ÷ total de passagens.",
    "Qtd WhatsApp/Chat": "Passagens pelo WhatsApp/chat.",
    "Qtd Outros Canais": "Passagens por outros canais.",
    "Última Passagem": "Data/hora da passagem mais recente.",
    "Primeira Passagem": "Data/hora da primeira passagem no período.",
    "Dias entre 1ª e Última Passagem": "Intervalo em dias entre a primeira e a última passagem.",
    "Telefone de Entrada": "Telefone como chegou na passagem mais recente.",
    "Atendimento Humano Mais Recente": "SIM se a passagem mais recente teve agente.",
    "Situação Mais Recente": "Situação da passagem mais recente.",
    "Fila Mais Recente": "Fila da passagem mais recente.",
    "Tabulação Mais Recente": "Tabulação da passagem mais recente.",
    "1º Atendimento Humano": "Primeiro atendimento com agente no período.",
    "Último Atendimento Humano": "Último atendimento com agente no período.",
    "Tabulação 1º Atend. Humano": "Tabulação do primeiro atendimento humano.",
    "Tabulação Últ. Atend. Humano": "Tabulação do último atendimento humano.",
    # ---- R15
    ("R15", "Data"): "Dia (horário de Brasília).",
    ("R15", "Canal"): "Canal de mensagens (whatsapp, sms...).",
    "Saída Oficial Zenvia": "Mensagens enviadas segundo o relatório oficial da Zenvia.",
    "Entrada Oficial Zenvia": "Mensagens recebidas segundo o relatório oficial da Zenvia.",
    "Disparos Registrados": "Disparos que o programa recebeu (relatório exportado importado ou webhook).",
    "Diferença": "Saída Oficial − Disparos Registrados.",
    "% Cobertura": "Disparos Registrados ÷ Saída Oficial.",
    # ---- R16 / R17 (tabulação)
    "Criado Em": "Abertura do ticket (horário de Brasília).",
    "Origem": "Como o ticket nasceu: CHAT (conversa) ou AGENT_IN_SYSTEM (aberto pelo agente).",
    "Assunto": "Assunto do ticket.",
    "Equipe": "Equipe dona do ticket na Zenvia.",
    "Dono": "Agente dono do ticket (nome pelo Zenvia Chat ou nomes_agentes.csv).",
    "Categoria": "Categoria do ticket (ex.: Inside Sales).",
    "Serviço": "TABULAÇÃO escolhida pelo agente no ticket (fonte oficial da tabulação).",
    ("R16", "Grupo da Tabulação"): "Grupo de negócio do Serviço (ACEITE, RECUSA...), conforme dados\\tabulacoes.csv.",
    ("R16", "Situação"): "ENCERRADO (resolvido/fechado/cancelado), TABULADO SEM ENCERRAR (tem Serviço, mas segue "
                         "aberto) ou EM ABERTO.",
    "Urgência": "Urgência do ticket.",
    "Status": "Status do ticket na Zenvia.",
    "Status Tipo": "Tipo do status: NEW, OPEN, PENDING, RESOLVED, CLOSED, CANCELED.",
    "Justificativa": "Justificativa registrada no status.",
    "Política SLA": "Política de SLA aplicada ao ticket.",
    "Prazo 1ª Resposta": "Prazo de primeira resposta pela política de SLA.",
    "Primeira Resposta Em": "1ª resposta registrada no ticket; se vazia, a 1ª resposta do agente no Zenvia Chat.",
    "1ª Resposta (min)": "Primeira Resposta Em − Criado Em, em minutos.",
    "SLA 1ª Resposta": "NO PRAZO, FORA DO PRAZO, VENCIDO SEM RESPOSTA, AGUARDANDO ou SEM SLA.",
    "Origem 1ª Resposta": "Ticket ou Zenvia Chat (de onde veio a hora da 1ª resposta).",
    "Prazo Solução": "Prazo de solução pela política de SLA.",
    "Concluído Em": "Quando o ticket foi resolvido ou fechado.",
    "Horas até Concluir": "Concluído Em − Criado Em, em horas.",
    "SLA Solução": "NO PRAZO, FORA DO PRAZO, VENCIDO EM ABERTO, EM ABERTO NO PRAZO ou SEM SLA.",
    "Reaberto Em": "Quando o ticket foi reaberto.",
    "Reaberto": "SIM se foi reaberto.",
    "Mudanças de Status": "Quantas vezes o status mudou.",
    "Trocas de Dono": "Quantas vezes o dono mudou (a 1ª é a atribuição inicial).",
    "Protocolos no Chat": "Quantos protocolos do Zenvia Chat estão ligados a este ticket.",
    "Departamento (Chat)": "Departamento (fila) do protocolo mais recente no Zenvia Chat.",
    "Agente (Chat)": "Agente do protocolo mais recente no Zenvia Chat.",
    "Abertos no Período": "Tickets criados no período para a equipe e dono.",
    "Concluídos": "Tickets com Status Tipo RESOLVED ou CLOSED.",
    "Cancelados": "Tickets com Status Tipo CANCELED.",
    ("R17", "Em Aberto"): "Abertos − Concluídos − Cancelados.",
    "Reabertos": "Tickets reabertos.",
    "1ª Resposta Média (min)": "Média da 1ª resposta em minutos.",
    "Horas Médias até Concluir": "Média de horas até concluir.",
    "% 1ª Resposta no Prazo": "Tickets NO PRAZO ÷ tickets medidos (no prazo, fora e vencidos).",
    "% Solução no Prazo": "Soluções NO PRAZO ÷ tickets medidos.",
    "Vencidos em Aberto": "Tickets abertos com prazo de solução vencido.",
    ("R17", "Tabulados"): "Tickets com Grupo da Tabulação preenchido.",
    "Tabulados sem Encerrar": "Tickets com tabulação que continuam abertos (afetam SLA e TMA).",
    "Agendamentos": "Tabulações do grupo AGENDAMENTO (retorno combinado).",
    "Improdutivas": "Tabulações do grupo IMPRODUTIVA NEGOCIO (sem oportunidade de venda).",
    "Abandonos": "Tabulações do grupo ABANDONO.",
    "Alunos": "Tabulações do grupo ALUNO (já é aluno: não é captação).",
    "% Tabulado sem Encerrar": "Tabulados sem Encerrar ÷ Tabulados.",
    "% Conversão Produtiva": "Aceites ÷ (Aceites + Recusas + Agendamentos): conversão só entre candidatos com "
                             "decisão de negócio, sem improdutivos, abandonos e alunos.",
    "% Improdutivo": "(Improdutivas + Abandonos + Alunos) ÷ Tabulados: quanto do esforço não era oportunidade.",
}

PREFIXOS = {"Contato ": "Campo personalizado do cadastro do candidato na Zenvia: ",
            "Fluxo ": "Variável preenchida no fluxo do bot: "}


def definicao(codigo: str, coluna: str) -> str:
    if (codigo, coluna) in COLUNAS:
        return COLUNAS[(codigo, coluna)]
    if coluna in COLUNAS:
        return COLUNAS[coluna]
    for prefixo, texto in PREFIXOS.items():
        if coluna.startswith(prefixo):
            return texto + coluna[len(prefixo):]
    return ""


def _legivel(formula: str) -> str:
    texto = re.sub(r"\{@(\w+)\}", r"Parametros[\1]", formula)
    texto = re.sub(r"\{(R\d\d):([^}]+)\}", r"\1[\2]", texto)
    # Sem o "=" inicial: no Excel o texto ficaria como fórmula de verdade
    return re.sub(r"\{([^}]+)\}", r"[\1]", texto).lstrip("=")


def gerar(relatorios: list[Relatorio]) -> Relatorio:
    linhas = []
    for r in relatorios:
        objetivo, base, grao, uso = ABAS.get(r.codigo, (r.descricao, "", "", ""))
        linhas.append({"Aba": r.aba, "Coluna": "(visão geral da aba)", "Tipo": "Aba", "Base de Dados": base,
                       "Definição": f"{objetivo} Uma linha = {grao}.", "Fórmula / Como usar": uso})
        formulas = {f.nome: f.formula for f in r.formulas}
        for coluna in r.colunas():
            linhas.append({
                "Aba": r.aba, "Coluna": coluna, "Tipo": "Fórmula" if coluna in formulas else "Dado",
                "Base de Dados": base, "Definição": definicao(r.codigo, coluna),
                "Fórmula / Como usar": _legivel(formulas[coluna]) if coluna in formulas else "",
            })
    return Relatorio("GLOSSARIO", "Glossario", "O que é cada aba e cada coluna, de que base vem e como é calculada.",
                     pd.DataFrame(linhas))
