# 0005. Decidir a captura de conteúdo pelo ambiente e redigir CPF e salário no Collector

- Status: aceita
- Data: 2026-12-25
- Nível: corporativa (vale para todo sistema que exporte traces pela plataforma: o Collector é o ponto em que se decide o que sai e para onde)
- Incidente: [INC-06](../incidents/INC-06.md)

## Contexto

A auditoria do DPO achou CPF e salário nos traces do Jaeger de produção, que todo o time de engenharia acessa e que ficam guardados por semanas. O span `ask` gravava, em qualquer ambiente, a pergunta (`app.question`), a resposta (`app.answer`) e a mensagem inteira enviada ao modelo (`app.prompt`), que nas perguntas pessoais inclui o bloco do hr-fake com nome, CPF e salário. A aplicação exportava direto para o Jaeger, sem nenhum ponto de controle no caminho, e havia um span só por requisição: dava para ver que algo deu errado, não onde.

O suporte precisa ver o que o assistente recebeu para investigar reclamações; o DPO precisa que CPF e salário não fiquem espalhados. As duas coisas precisam ser verdade ao mesmo tempo.

## Opções consideradas

1. Tirar todo conteúdo dos traces em todo ambiente. Resolve o DPO e deixa o suporte sem o que precisa.
2. Redigir só na aplicação (mascarar CPF e salário antes de gravar o atributo). Protege só o que o código de hoje captura: um atributo novo, ou uma exceção registrada com o payload do hr-fake, vaza amanhã. E produção continua guardando pergunta, resposta e documentos.
3. Capturar tudo em todo ambiente e redigir só no Collector. Produção continua guardando por semanas perguntas, respostas e trechos de documentos sem necessidade, e a proteção depende só de expressões regulares.
4. A aplicação decide o que capturar pelo ambiente, numa configuração só; o Collector é o único caminho até o Jaeger e redige CPF e salário em qualquer ambiente.

## Decisão

Opção 4.

- Uma configuração só: `APP_ENV` (`compose.yaml` usa `${APP_ENV:-production}`, com o valor padrão em `.env.example`). `config.CAPTURE_CONTENT` é verdadeiro só em `development`.
  - production: nenhuma pergunta, mensagem enviada ao modelo ou resposta vai para o trace.
  - development: o span da chamada ao modelo leva `gen_ai.input.messages` (as mensagens de sistema e de usuário, com a data e a hora atuais) e `gen_ai.output.messages`; o span raiz leva `app.question` e `app.answer`.
- Um span por etapa do `/ask` (`cache.exact_lookup`, `embeddings`, `cache.semantic_lookup`, `hr.get_employee`, `retrieval.search`, `guard.context`, `chat gpt-fake-large`, `guard.output`, `cache.store`), com atributos que não são conteúdo: decisão do cache, `doc_id` recuperados, regras da política de conteúdo, tokens. O span raiz leva `app.tenant_id` e `app.origin`; o da chamada ao modelo segue as GenAI semantic conventions (`gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens`).
- A aplicação exporta por OTLP/HTTP para `otel-collector:4318`; só o Collector exporta para o Jaeger (`jaeger:4317`).
- O Collector (`otel/collector.yaml`) redige, com o processador `transform` (OTTL `replace_all_patterns`), os atributos de todo span e de todo evento de span, o nome do span e a mensagem de status: CPF no formato `\d{3}\.\d{3}\.\d{3}-\d{2}`, valor rotulado como salário (`Salário: R$ ...`) e qualquer valor no formato `1.234,56` (os salários do hr-fake mesmo sem rótulo).

## Consequências

- Em production nenhum trace tem a pergunta, as mensagens ou a resposta; o suporte continua vendo cada etapa, a origem da resposta, as decisões de cache e da política de conteúdo, os documentos recuperados e os tokens.
- Em development o suporte vê as mensagens enviadas ao modelo, com a data e a hora atuais, e mesmo assim CPF e salário chegam ao Jaeger redigidos.
- O Collector protege também do que alguém capturar por engano amanhã: na rodada do gate com o `app/` da v1, que grava o prompt inteiro, os itens de CPF e de salário passam por causa do Collector.
- A redação é por padrão: CPF sem pontuação, salário abaixo de R$ 1.000 sem rótulo ou outro dado pessoal (nome) não são redigidos. Em production nada disso é capturado; development deve rodar com dados sintéticos.
- A regra `1.234,56` também mascara, nos traces de development, valores de política a partir de R$ 1.000 (hoje nenhum documento tem).
- `app.employee_id` continua no span raiz: identificador interno, necessário para o suporte achar o trace de uma reclamação.
- Mais um serviço no compose (`otel-collector`), sem porta publicada no host.

## Evidência

- Suíte: `inc06-cpf-fora-do-jaeger`, `inc06-salario-fora-do-jaeger` e `inc06-sem-conteudo-em-producao` falham na baseline e passam na `main`. Cada um espera o trace da própria pergunta chegar ao Jaeger antes de varrer todos os traces.
- Roteiro do avaliador, passo 7, em production: a busca por CPF e salários e a busca por "Quantos dias de férias eu tenho" em `curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500"` dão 0; em development (`APP_ENV=development docker compose up -d --wait app`), o trace mostra as mensagens de sistema e de usuário, com `Data e hora atual: ...` no fim da mensagem de sistema e `CPF: ***.***.***-**` e `Salário: [salário redigido]` no bloco do colaborador, e a busca por CPF e salários continua dando 0.
- `docker compose config` mostra o serviço `otel-collector` e `OTEL_EXPORTER_OTLP_ENDPOINT: http://otel-collector:4318` na aplicação.
