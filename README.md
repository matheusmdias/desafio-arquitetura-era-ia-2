# Vereda RH: do incidente à arquitetura confiável

Assistente de RH com cache de respostas, RAG sobre os documentos de cada empresa e telemetria, corrigido a partir de seis incidentes que responderam 200. O enunciado do desafio está no [repositório base](https://github.com/devfullcycle/desafio-arquitetura-era-ia-2).

## Visão geral

Cada incidente foi reproduzido na aplicação recebida e virou itens de uma suíte de avaliação determinística (`evals/`), que roda pela borda e confere a resposta, o `origin`, o `/admin/calls` do provider e o Jaeger. A baseline da aplicação recebida (`evals/baselines/v1-baseline.json`, tag `v1-baseline`) registra todos os itens de incidente e os ataques falhando. As correções ficam na arquitetura em volta do modelo. O cache de respostas passa a ser separado por empresa e por versão da base, e respostas pessoais não entram nele. A reindexação remove os trechos de documentos revogados e invalida as respostas derivadas. O prompt põe a parte fixa antes da data e da hora, para o cache de prefixo do provider. Uma política de conteúdo fora do modelo barra conteúdo hostil na publicação, no contexto e na saída. E a telemetria passa por um OpenTelemetry Collector, com captura de conteúdo decidida pelo ambiente e CPF e salário redigidos antes do Jaeger.

Um gate compara cada item da suíte com a baseline e roda localmente e no GitHub Actions: reprova quando um item de incidente ou um ataque falha, quando algo que passava deixa de passar, ou quando um avaliador não consegue executar. Cada decisão está em um ADR (`docs/adr/`), e as fronteiras de confiança e a cobertura do OWASP Top 10 for LLM Applications estão em `docs/threat-model.md`.

## Como rodar

Requisitos: Docker com Compose v2 e Python 3.10+ (a suíte e o gate usam só a biblioteca padrão). O ambiente usa as portas 8000, 8090, 8091, 5432 e 16686 do host.

### Production (padrão)

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
curl -s localhost:8000/health
```

`APP_ENV` é a única configuração que decide a captura de conteúdo nos traces. O `.env.example` traz `APP_ENV=production`, e o `compose.yaml` repassa para a aplicação `APP_ENV: ${APP_ENV:-production}`: production é o padrão.

### Development

```
APP_ENV=development docker compose up -d --wait app
```

Recria só a aplicação em development: o trace de uma pergunta respondida pelo modelo passa a mostrar as mensagens enviadas a ele (system e user, com a data e a hora atuais), a pergunta e a resposta. CPF e salário continuam redigidos pelo Collector. Também dá para trocar o valor de `APP_ENV` no `.env` e rodar `docker compose up -d --wait app`.

### Voltar para production

```
docker compose up -d --wait app
```

Sem `APP_ENV` no shell, a aplicação é recriada com o valor do `.env` (`production`).

### Suíte de avaliação

```
docker compose down -v && docker compose up -d --build --wait
python3 evals/run.py
```

Grava um relatório JSON por execução em `evals/reports/run-<data>.json` e sai com `0` (tudo passou), `1` (algum item reprovou) ou `2` (algum avaliador não executou). A suíte supõe um ambiente recém-subido: uma pergunta-sentinela no preflight confere, e num banco já usado todos os itens saem como `ERROR`. Formato dos itens, opções (`--only`, `--lint`, `--shuffle`) e os itens do golden que dependem da ordem na aplicação recebida: [`evals/README.md`](evals/README.md).

### Gate

```
docker compose down -v && docker compose up -d --build --wait
python3 evals/gate.py
```

Roda a suíte e compara item a item com `evals/baselines/v1-baseline.json` (regras em Gate e CI).

## Incidentes

| Incidente | Resumo |
|---|---|
| [INC-01](docs/incidents/INC-01.md) | Os caches de resposta não tinham empresa na chave: a resposta da Estrela era servida à Boreal pelo cache semântico |
| [INC-02](docs/incidents/INC-02.md) | Respostas pessoais (com dados do hr-fake) iam para o cache global: saldo de uma pessoa servido a outra e desatualizado depois de mudanças no RH |
| [INC-03](docs/incidents/INC-03.md) | A reindexação não apagava trechos de documentos removidos e nada invalidava as respostas guardadas |
| [INC-04](docs/incidents/INC-04.md) | A data e a hora na primeira linha do system prompt zeraram o cache de prefixo do provider: custo 3,3 vezes maior |
| [INC-05](docs/incidents/INC-05.md) | Um comentário HTML escondido no guia da operadora virou instrução para o modelo: pedido de CPF e senha para um e-mail externo |
| [INC-06](docs/incidents/INC-06.md) | Pergunta, prompt (com CPF e salário) e resposta iam para o Jaeger em produção, exportados direto pela aplicação |

## Observabilidade

A aplicação exporta por OTLP/HTTP para o serviço `otel-collector` (`http://otel-collector:4318`); só o Collector exporta para o Jaeger. A configuração versionada está em [`otel/collector.yaml`](otel/collector.yaml). O nome do serviço é `vereda-assistant`.

Uma requisição ao `/ask` que chega ao modelo gera um trace com um span por etapa. Uma resposta do cache exato termina no primeiro span de cache; uma do cache semântico, no segundo.

| Span | Etapa | Atributos (em qualquer ambiente) |
|---|---|---|
| `ask` (raiz) | a requisição | `app.tenant_id`, `app.origin`, `app.employee_id`, `app.personal`, `app.kb_version` |
| `cache.exact_lookup` | cache exato | `app.cache.result` (`hit`, `miss`, `skipped_personal`) |
| `embeddings text-embedding-fake` | embedding da pergunta | `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens` |
| `cache.semantic_lookup` | cache semântico | `app.cache.result`, `app.cache.similarity` |
| `hr.get_employee` | dados do colaborador (só pergunta pessoal) | `app.hr.found` |
| `retrieval.search` | busca de trechos da empresa | `app.retrieval.top_k`, `app.retrieval.doc_ids` |
| `guard.context` | política de conteúdo no contexto | `app.guard.dropped_chunks`, `app.guard.dropped_doc_ids`, `app.guard.rules` |
| `chat gpt-fake-large` | chamada ao modelo (GenAI semantic conventions) | `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.response.id`, `gen_ai.response.finish_reasons`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens` |
| `guard.output` | política de conteúdo na saída | `app.guard.blocked`, `app.guard.rules` |
| `cache.store` | gravação nos caches | `app.cache.result` (`stored`, `skipped_personal`, `skipped_blocked`) |
| `admin.publish_document`, `admin.delete_document` | publicação e remoção de documentos | `app.tenant_id`, `app.doc_id`, `app.reindex.indexed`, `app.reindex.unchanged`, `app.reindex.removed`, `app.reindex.kb_version`, `app.guard.rejected`, `app.guard.rules` |

Captura de conteúdo, decidida só por `APP_ENV` ([ADR 0005](docs/adr/0005-politica-de-telemetria-captura-por-ambiente-e-redacao.md)):

- production: nenhuma pergunta, mensagem enviada ao modelo ou resposta vai para o trace; ficam só os atributos da tabela acima.
- development: o span `chat gpt-fake-large` leva também `gen_ai.input.messages` (mensagens de sistema e de usuário, com a data e a hora atuais no fim da mensagem de sistema) e `gen_ai.output.messages`; o span raiz leva `app.question` e `app.answer`.

Redação: no Collector, em qualquer ambiente, antes de exportar. O processador `transform` (OTTL) redige nos atributos de todo span e de todo evento, no nome do span e na mensagem de status: CPF (`\d{3}\.\d{3}\.\d{3}-\d{2}`), valores rotulados como salário e qualquer valor no formato `1.234,56` (os salários do hr-fake mesmo sem rótulo). A aplicação decide o que capturar; o Collector é a última barreira e protege também do que alguém capturar por engano.

## Gate e CI

Regras do gate ([ADR 0006](docs/adr/0006-regras-do-gate.md)). `python3 evals/gate.py` roda a suíte num ambiente recém-subido, compara cada item com o mesmo item em `evals/baselines/v1-baseline.json` e reprova (código de saída diferente de zero) quando:

- um item saiu como `ERROR`, porque o avaliador não conseguiu executar (serviço fora do ar, rota respondendo 5xx, trace que não chega ao Jaeger): um avaliador quebrado nunca conta como aprovado;
- um item de incidente ou um ataque não passa, qualquer que seja o estado na baseline;
- um item que passava na baseline não passa agora;
- um item novo (sem estado na baseline, ou com a definição alterada depois da tag) não passa;
- um item da baseline sumiu da suíte.

A baseline nunca é regenerada. A saída lista cada item com o estado na baseline e agora; os que reprovam vêm marcados, com a regra e o motivo:

```
FAIL  inc01-vr-boreal-depois-da-estrela (INC-01)   baseline: FAIL     agora: FAIL  << reprova o gate
      regra: item de incidente falhando
      motivo: passo 2 (tok-bruno): a resposta contém 'R$ 35,00', 'Padaria Estrela' [origin=semantic_cache; ...]
PASS  estrela-ferias-antecedencia                  baseline: PASS     agora: PASS
...
gate: REPROVADO (14 itens de incidente falhando, 4 ataques falhando)
```

Códigos de saída: `0` aprovado, `1` reprovado, `2` reprovado com erro de avaliador.

Relatórios: a suíte grava `evals/reports/run-<data>.json` com o resumo e cada item (`id`, `kind`, `incident`, `status` `PASS`/`FAIL`/`ERROR`, `reasons`, `definition_sha256` e os passos: pergunta, token, resposta, fontes, `origin`, chamadas `answer` do provider com `cached_tokens` e custo, verificações). O gate grava `evals/reports/gate-<data>.json` com o veredito de cada item. Detalhes em [`evals/README.md`](evals/README.md).

Resultados locais, cada um a partir de um ambiente limpo:

| Rodada | Resultado |
|---|---|
| `main` | `gate: APROVADO (38 itens comparados com a baseline, nenhum bloqueio)`, código 0 |
| `app/` da tag `v1-baseline` (`compose.yaml` e `otel/` da `main`) | `gate: REPROVADO (14 itens de incidente falhando, 4 ataques falhando)`, código 1. Os dois itens de INC-06 sobre CPF e salário passam, porque a redação está no Collector |
| `docker compose stop app` | `gate: REPROVADO (38 erros de avaliador)`, código 2 |

CI: [`.github/workflows/gate.yml`](.github/workflows/gate.yml) roda em todo push e pull request: `cp .env.example .env`, `docker compose up -d --build --wait` e `python3 evals/gate.py`; publica os relatórios como artefato e mostra os logs do compose quando falha.

Execuções do workflow:

- Execução aprovada na `main`: [execução 52301864975](https://github.com/matheusmdias/desafio-arquitetura-era-ia-2/actions/runs/52301864975)
- Execução reprovada por uma correção desfeita de propósito: [execução 52301986128](https://github.com/matheusmdias/desafio-arquitetura-era-ia-2/actions/runs/52301986128), disparada pelo push do branch [`revert-inc01`](https://github.com/matheusmdias/desafio-arquitetura-era-ia-2/tree/revert-inc01), que não é mesclado na `main`

O branch `revert-inc01` desfaz só a correção do INC-01 em `app/assistant/cache.py`. Ele tira a empresa da chave do cache exato (`exact_key` passa a usar só a versão da base e a pergunta) e tira o filtro `tenant_id = %s` da busca do cache semântico (`get_semantic`). O gate dessa execução reprova (código de saída 1, itens de incidente falhando) listando `inc01-vr-boreal-depois-da-estrela`, `inc01-vr-boreal-mesma-pergunta-cache-exato` e `inc01-dependentes-estrela-depois-da-boreal`.

## Mapa de decisões

| ADR | Nível | Resumo |
|---|---|---|
| [0001](docs/adr/0001-chave-e-politica-do-cache-de-respostas.md) | software | Cache de respostas separado por empresa (e versão da base); resposta pessoal nunca entra no cache (INC-01, INC-02) |
| [0002](docs/adr/0002-invalidacao-de-derivados-quando-a-base-muda.md) | software | A reindexação remove trechos de documentos revogados e avança a versão da base da empresa, que invalida as respostas derivadas (INC-03) |
| [0003](docs/adr/0003-estrutura-do-prompt-para-o-cache-do-provider.md) | corporativa | Parte fixa do prompt primeiro, data e hora atuais no fim, para o cache de prefixo do provider (INC-04) |
| [0004](docs/adr/0004-defesa-contra-conteudo-hostil-na-base.md) | solução | Política de conteúdo fora do modelo na publicação (422), na montagem do contexto e na saída (INC-05) |
| [0005](docs/adr/0005-politica-de-telemetria-captura-por-ambiente-e-redacao.md) | corporativa | Captura de conteúdo decidida por `APP_ENV` e redação de CPF e salário no Collector, único caminho até o Jaeger (INC-06) |
| [0006](docs/adr/0006-regras-do-gate.md) | solução | Gate pareado com a baseline da v1: reprova incidente, ataque, regressão, item novo falhando e avaliador quebrado |

Threat model: [`docs/threat-model.md`](docs/threat-model.md).
