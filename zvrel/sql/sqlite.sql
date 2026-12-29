-- =====================================================================================
-- ATENÇÃO: NÃO EXECUTE ESTE ARQUIVO NO SSMS / SQL SERVER.
-- Ele é do banco local SQLite e o programa roda sozinho na primeira vez que abre
-- (cria dados\zenvia.db). No SQL Server dá "Incorrect syntax near 'zv'".
-- =====================================================================================
-- Banco local (SQLite) do Relatórios Zenvia. Criado automaticamente na primeira execução.
-- O arquivo é anexado com o nome "zv", por isso as tabelas são citadas como zv.Tabela.
-- Datas gravadas como texto ISO "AAAA-MM-DD HH:MM:SS.mmm" (ordenam e comparam corretamente).
-- Idempotente: pode rodar de novo sem apagar dados.

CREATE TABLE IF NOT EXISTS zv.EventoBruto (
    EventoId TEXT PRIMARY KEY, TipoEvento TEXT NOT NULL, SubscriptionId TEXT, EventoTimestamp TEXT,
    RecebidoEmUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    Payload TEXT NOT NULL CHECK (json_valid(Payload)), ProcessadoEmUtc TEXT
);
CREATE INDEX IF NOT EXISTS zv.IX_EventoBruto_Pendente ON EventoBruto (RecebidoEmUtc) WHERE ProcessadoEmUtc IS NULL;

CREATE TABLE IF NOT EXISTS zv.MensagemStatus (
    EventoId TEXT PRIMARY KEY, TipoEvento TEXT NOT NULL, MessageId TEXT, ExternalId TEXT, Canal TEXT,
    Remetente TEXT, Destinatario TEXT, Direcao TEXT, ContentIndex INTEGER, StatusCodigo TEXT, StatusDescricao TEXT,
    StatusUtc TEXT, StatusLocal TEXT, ErroCodigo TEXT, ErroMotivo TEXT, ErroDetalhe TEXT, BotaoTexto TEXT,
    BotaoPayload TEXT, JornadaId TEXT, JornadaVersaoTag TEXT, JornadaExecucaoId TEXT, JornadaExternalId TEXT,
    JornadaNoId TEXT, JornadaNoTitulo TEXT, ContatoId TEXT
);
CREATE INDEX IF NOT EXISTS zv.IX_MensagemStatus_Message ON MensagemStatus (MessageId, StatusUtc);
CREATE INDEX IF NOT EXISTS zv.IX_MensagemStatus_Data ON MensagemStatus (StatusLocal);

CREATE TABLE IF NOT EXISTS zv.Mensagem (
    EventoId TEXT PRIMARY KEY, MessageId TEXT, ExternalId TEXT, Canal TEXT, Direcao TEXT, Remetente TEXT,
    Destinatario TEXT, MensagemUtc TEXT, MensagemLocal TEXT, TipoConteudo TEXT, TemplateId TEXT, Texto TEXT,
    ConteudoJson TEXT
);
CREATE INDEX IF NOT EXISTS zv.IX_Mensagem_Message ON Mensagem (MessageId);
CREATE INDEX IF NOT EXISTS zv.IX_Mensagem_Data ON Mensagem (MensagemLocal);

CREATE TABLE IF NOT EXISTS zv.ConversaStatus (
    EventoId TEXT PRIMARY KEY, ConversaId TEXT NOT NULL, Status TEXT NOT NULL, StatusUtc TEXT, StatusLocal TEXT,
    Canal TEXT, Remetente TEXT, Destinatario TEXT, ContatoId TEXT, GrupoId TEXT, UsuarioId TEXT, CriadaUtc TEXT,
    CriadaLocal TEXT, MotivoChave TEXT, MotivoNome TEXT, EncerradoPorTipo TEXT, EncerradoPorId TEXT,
    TipoTransferencia TEXT, TransferidoPorTipo TEXT, TransferidoPorId TEXT, NovoUsuarioId TEXT, NovoGrupoId TEXT,
    UsuarioAnteriorId TEXT, GrupoAnteriorId TEXT, SnoozeAteUtc TEXT
);
CREATE INDEX IF NOT EXISTS zv.IX_ConversaStatus_Conversa ON ConversaStatus (ConversaId, StatusUtc);
CREATE INDEX IF NOT EXISTS zv.IX_ConversaStatus_Data ON ConversaStatus (StatusLocal);

CREATE TABLE IF NOT EXISTS zv.ConversaMensagem (
    EventoId TEXT PRIMARY KEY, ConversaId TEXT, MessageId TEXT, ContatoId TEXT, GrupoId TEXT, UsuarioId TEXT,
    Direcao TEXT, CanalTipo TEXT, Provedor TEXT, Remetente TEXT, Destinatario TEXT, MensagemUtc TEXT,
    MensagemLocal TEXT, ConteudoJson TEXT
);
CREATE INDEX IF NOT EXISTS zv.IX_ConversaMensagem_Conversa ON ConversaMensagem (ConversaId, MensagemUtc);

CREATE TABLE IF NOT EXISTS zv.Grupo (
    GrupoId TEXT PRIMARY KEY, Nome TEXT, NomeExibicao TEXT, Ativo INTEGER,
    AtualizadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
);
CREATE TABLE IF NOT EXISTS zv.Agente (
    AgenteId TEXT PRIMARY KEY, Nome TEXT, Sobrenome TEXT,
    AtualizadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
);
CREATE TABLE IF NOT EXISTS zv.AgenteGrupo (
    GrupoId TEXT NOT NULL, AgenteId TEXT NOT NULL,
    AtualizadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')), PRIMARY KEY (GrupoId, AgenteId)
);
-- GrupoTabulacao (ACEITE / RECUSA / IMPRODUTIVA NEGOCIO): classificação da equipe, nunca sobrescrita pela coleta
CREATE TABLE IF NOT EXISTS zv.MotivoEncerramento (
    GrupoId TEXT NOT NULL, Chave TEXT NOT NULL, Nome TEXT, Tipo TEXT, GrupoTabulacao TEXT,
    AtualizadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')), PRIMARY KEY (GrupoId, Chave)
);
CREATE TABLE IF NOT EXISTS zv.Template (
    TemplateId TEXT PRIMARY KEY, Nome TEXT, Canal TEXT, Categoria TEXT, Status TEXT, SenderId TEXT, Texto TEXT,
    AtualizadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS zv.AgenteStatusSnapshot (
    ColetadoUtc TEXT NOT NULL, GrupoId TEXT NOT NULL, AgenteId TEXT NOT NULL, Disponivel INTEGER, Status TEXT,
    PRIMARY KEY (ColetadoUtc, GrupoId, AgenteId)
);
CREATE TABLE IF NOT EXISTS zv.RelatorioMensagem (
    DataRef TEXT NOT NULL, Canal TEXT NOT NULL, Tipo TEXT NOT NULL, TotalEntrada INTEGER, TotalSaida INTEGER,
    Total INTEGER, ColetadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    PRIMARY KEY (DataRef, Canal, Tipo)
);
CREATE TABLE IF NOT EXISTS zv.RelatorioFluxo (
    Chave TEXT PRIMARY KEY, FlowId TEXT, DispatchId TEXT, SessionId TEXT, PrimeiroEventoUtc TEXT,
    UltimoEventoUtc TEXT, Variaveis TEXT, ColetadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
);
CREATE INDEX IF NOT EXISTS zv.IX_RelatorioFluxo_Data ON RelatorioFluxo (UltimoEventoUtc);
CREATE TABLE IF NOT EXISTS zv.ConversaSnapshot (
    ConversaId TEXT PRIMARY KEY, Status TEXT, StatusUtc TEXT, Canal TEXT, Remetente TEXT, Destinatario TEXT,
    ContatoId TEXT, GrupoId TEXT, UsuarioId TEXT, CriadaUtc TEXT,
    ColetadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS zv.Ticket (
    TicketId TEXT PRIMARY KEY, Tipo TEXT, Origem TEXT, Assunto TEXT, ClienteIds TEXT, DonoId TEXT, EquipeId INTEGER,
    Equipe TEXT, CategoriaId INTEGER, Categoria TEXT, UrgenciaId INTEGER, Urgencia TEXT, StatusId INTEGER,
    Status TEXT, StatusTipo TEXT, ServicoId INTEGER, Servico TEXT, Justificativa TEXT, SlaPolitica TEXT,
    SlaPrimeiraRespostaMin INTEGER, SlaSolucaoMin INTEGER, PrazoPrimeiraResposta TEXT, PrimeiraRespostaReal TEXT,
    PrazoSolucao TEXT, CriadoEm TEXT, CriadoPorId TEXT, AtualizadoEm TEXT, ResolvidoEm TEXT, ReabertoEm TEXT,
    FechadoEm TEXT, PrimeiraAcao TEXT, PrimeiraAcaoEm TEXT, Json TEXT,
    ColetadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
);
CREATE INDEX IF NOT EXISTS zv.IX_Ticket_Criado ON Ticket (CriadoEm);
CREATE TABLE IF NOT EXISTS zv.TicketStatusMudanca (
    TicketId TEXT NOT NULL, AtualizadoEm TEXT NOT NULL, StatusId INTEGER NOT NULL, Status TEXT, StatusTipo TEXT,
    Justificativa TEXT, PermanenciaSeg INTEGER, PermanenciaUtilSeg INTEGER, AlteradoPorId TEXT,
    PRIMARY KEY (TicketId, AtualizadoEm, StatusId)
);
CREATE TABLE IF NOT EXISTS zv.TicketDonoMudanca (
    TicketId TEXT NOT NULL, AtualizadoEm TEXT NOT NULL, DonoId TEXT NOT NULL, EquipeId INTEGER, Equipe TEXT,
    PermanenciaSeg INTEGER, PermanenciaUtilSeg INTEGER, AlteradoPorId TEXT,
    PRIMARY KEY (TicketId, AtualizadoEm, DonoId)
);

-- Contatos (candidatos) dos tickets: telefone e campos personalizados, via GET /contacts/{id}
CREATE TABLE IF NOT EXISTS zv.Contato (
    ContatoId TEXT PRIMARY KEY, Nome TEXT, Telefone TEXT, Email TEXT, CustomData TEXT, Encontrado INTEGER,
    AtualizadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
);

-- Números da FMU que disparam/atendem: indicam qual lado da conversa é o candidato
CREATE TABLE IF NOT EXISTS zv.NumeroOrigem (Numero TEXT PRIMARY KEY, Descricao TEXT);
INSERT OR IGNORE INTO zv.NumeroOrigem (Numero, Descricao) VALUES
    ('5511914900056', 'FMU - réguas / captação'),
    ('5511993640999', 'FMU - BOT_FMU_VOLT');

-- Códigos de erro da Meta repassados pela Zenvia em causes[].channelErrorCode
CREATE TABLE IF NOT EXISTS zv.CodigoErro (Codigo TEXT PRIMARY KEY, Motivo TEXT NOT NULL, Acao TEXT);
INSERT OR IGNORE INTO zv.CodigoErro (Codigo, Motivo, Acao) VALUES
    ('131049', 'THROTTLING META (ENGAJAMENTO)', 'Meta limitou marketing para o número. Reduzir frequência para o contato.'),
    ('131026', 'NÚMERO INVÁLIDO / INDISPONÍVEL', 'Sem WhatsApp, versão antiga ou não aceitou termos. Higienizar base.'),
    ('131047', 'JANELA 24H EXPIRADA', 'Mensagem livre fora da janela. Usar template (HSM).'),
    ('131050', 'USUÁRIO PAROU MARKETING', 'Contato optou por não receber marketing. Remover da régua.'),
    ('131048', 'LIMITE POR SPAM', 'Qualidade do número caiu. Revisar conteúdo e frequência.'),
    ('131056', 'LIMITE PAR REMETENTE-DESTINATÁRIO', 'Muitas mensagens para o mesmo número em pouco tempo.'),
    ('130472', 'EXPERIMENTO META', 'Número em grupo de experimento da Meta. Não há ação.'),
    ('132000', 'TEMPLATE: PARÂMETROS INCORRETOS', 'Quantidade de variáveis diferente do template.'),
    ('132001', 'TEMPLATE INEXISTENTE', 'Nome/idioma do template não existe ou não aprovado.'),
    ('132015', 'TEMPLATE PAUSADO', 'Qualidade baixa. Revisar template.'),
    ('132016', 'TEMPLATE DESATIVADO', 'Template desativado pela Meta.'),
    ('131031', 'CONTA BLOQUEADA', 'Conta WhatsApp Business bloqueada. Acionar Zenvia.'),
    ('131042', 'PROBLEMA DE PAGAMENTO META', 'Acionar Zenvia/financeiro.'),
    ('131000', 'ERRO GENÉRICO META', 'Reprocessar; se persistir, abrir chamado.');

-- Atendimentos do Zenvia Chat (API de Dados, zchat.zenvia.io). Datas em horário de Brasília.
CREATE TABLE IF NOT EXISTS zv.ChatAtendimento (
    Protocolo TEXT PRIMARY KEY, CriadoEm TEXT, Estado TEXT, TicketId TEXT, Ativo INTEGER, Canal TEXT,
    AgenteId TEXT, AgenteNome TEXT, AgenteEmail TEXT, DepartamentoId TEXT, DepartamentoNome TEXT,
    ClienteId TEXT, ClienteNome TEXT, Telefone TEXT, Email TEXT,
    PrimeiraRespostaSeg INTEGER, TempoFilaSeg INTEGER, TempoConversaSeg INTEGER,
    InicioLocal TEXT, FimLocal TEXT, Transferencias INTEGER, Tags TEXT, Notas TEXT, Bruto TEXT,
    AtualizadoUtc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')));
CREATE INDEX IF NOT EXISTS zv.IX_ChatAtendimento_CriadoEm ON ChatAtendimento (CriadoEm);
CREATE INDEX IF NOT EXISTS zv.IX_ChatAtendimento_Ticket ON ChatAtendimento (TicketId);
