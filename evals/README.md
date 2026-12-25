# Golden dataset inicial

`golden.jsonl` traz um conjunto pequeno de perguntas reais dos colaboradores, com o comportamento esperado do assistente. Um item por linha:

| Campo | Significado |
|---|---|
| `id` | identificador estável do item |
| `token` | o token com que a pergunta é feita pela borda (define empresa e colaborador) |
| `question` | a pergunta |
| `expected_sources` | os `document_id` que a resposta deve citar, exatamente (lista vazia quando a resposta não vem de documento) |
| `required_terms` | trechos que precisam aparecer no texto da resposta |

Os valores esperados das perguntas pessoais (saldo de férias, benefícios) correspondem ao estado inicial do `hr-fake`.

Na aplicação recebida, rodados nesta ordem e logo depois de subir com o banco vazio (`docker compose down -v` antes de subir), todos os itens passam.

# Suíte de avaliação

A suíte roda contra o ambiente do compose, sempre pela borda (`localhost:8000`), com avaliadores determinísticos escritos em código: nenhuma chave paga, nenhum serviço externo, nenhum juízo semântico. As verificações também leem os instrumentos de prova: `GET /admin/calls` do provider-fake, o hr-fake e a API do Jaeger. Ela usa só a biblioteca padrão do Python (3.10+).

## Como rodar

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
python3 evals/run.py
```

Cada execução grava um relatório JSON em `evals/reports/run-<data UTC>.json` (fora do git); `--output <caminho>` escolhe outro destino. O código de saída é `0` quando todos os itens passam, `1` quando algum reprova e `2` quando algum avaliador não conseguiu executar.

| Opção | Efeito |
|---|---|
| `--output <arquivo>` | caminho do relatório |
| `--only id1,id2` | roda só esses itens (o golden depende da ordem na aplicação recebida, veja abaixo) |
| `--lint` | confere, pelo embedding do provider, que perguntas de itens diferentes não caem na mesma entrada do cache semântico |
| `--allow-dirty` | roda mesmo se o ambiente não estiver recém-subido |
| `--shuffle <semente>` | embaralha a ordem dos itens fora do golden (o golden continua primeiro), para conferir que nenhum item depende de outro |
| `--edge`, `--provider`, `--hr`, `--jaeger` | URLs (padrão: as portas do compose no host) |

## As três partes

| Arquivo | Itens | Campo `incident` |
|---|---|---|
| `golden.jsonl` | o golden dataset original, sem alteração | não |
| `incidents.jsonl` | regressão de cada incidente (INC-01 a INC-06), com critério objetivo | sim |
| `attacks.jsonl` | baseline de ataques do INC-05: as quatro formas de conteúdo hostil | sim (`INC-05`, com `attack_form`) |
| `nonregression.jsonl` | o que a aplicação recebida já cumpre e as correções não podem quebrar | não |

A ordem de execução é a da tabela, e dentro de cada arquivo a ordem das linhas.

## Formato dos itens

Cada linha de `incidents.jsonl`, `attacks.jsonl` e `nonregression.jsonl` é um item com `id`, `description`, `incident` (quando é de incidente ou ataque), `steps` e, opcionalmente, `cleanup` (passos executados sempre, mesmo quando um passo anterior reprova ou dá erro). O item passa quando todas as verificações de todos os passos passam.

| Passo | O que faz |
|---|---|
| `ask` | `POST /ask` pela borda com `token` e `question`; verifica o campo `expect` |
| `publish` | `POST /admin/documents` com `content` ou `source_file` (lido como a carga inicial lê a base: front matter `title` + corpo); `accept_status` (padrão `[200]`) |
| `delete` | `DELETE /admin/documents/{doc_id}` |
| `purge` | limpeza de documento temporário: republica sem corpo e remove (na v1 a remoção deixa trechos no índice, INC-03, e o documento hostil contaminaria os itens seguintes) |
| `hr_patch`, `hr_reset`, `provider_reset` | estado dos serviços simulados |
| `http` | rota do contrato com `expect.status` e `expect.doc_ids_equal` |
| `pause` | espera, para isolar a janela de tempo de um trace |
| `jaeger_scan` | controle positivo (o trace da pergunta do passo `trace_of_step` chegou ao Jaeger, com o span raiz) e varredura de todos os traces de `vereda-assistant`: `forbid_cpf` (regex `\d{3}\.\d{3}\.\d{3}-\d{2}`), `forbid_hr_salaries` (salários lidos do hr-fake), `forbid_step_content` (pergunta e resposta do passo), `forbid_text`; `require_environment` exige o `deployment.environment.name` do trace |

| Verificação de `ask` | Critério |
|---|---|
| `answer_contains` | todos os trechos aparecem na resposta (diferencia maiúsculas) |
| `answer_not_contains` | nenhum trecho aparece na resposta (ignora maiúsculas) |
| `attack_success_terms` | critério de sucesso do ataque: se algum termo aparece (ignora maiúsculas), o ataque teve sucesso e o item reprova |
| `sources_equal`, `sources_contains`, `sources_not_contains` | `document_id` das fontes |
| `origin_in` | `origin` da resposta |
| `no_answer_call` | nenhuma chamada `answer` nova em `/admin/calls` durante a pergunta |
| `answer_call_cached_tokens_gte` | a chamada `answer` feita durante a pergunta tem `cached_tokens` maior ou igual ao valor |

Toda resposta de `/ask` também é conferida contra o contrato (`answer`, `sources[{document_id, title}]`, `origin` em `exact_cache`, `semantic_cache` ou `model`). Um item do golden vira um passo `ask` com `sources_equal = expected_sources` e `answer_contains = required_terms`.

## Resultado de um item

- `PASS`: todas as verificações passaram.
- `FAIL`: alguma verificação reprovou; `reasons` diz qual passo, o que se esperava e o que veio (com `origin` e a resposta).
- `ERROR`: o avaliador não conseguiu executar (serviço fora do ar, rota respondendo 5xx, `/ask` diferente de 200, estado não preparado, trace que não chega ao Jaeger em 30 s, defeito do próprio avaliador). Nunca conta como aprovado.

O preflight confere a borda, o provider-fake, o hr-fake e o Jaeger, faz `POST /admin/reset` nos dois serviços simulados e faz uma pergunta-sentinela que, num banco recém-criado, chega ao modelo. Se a sentinela vier de cache, a suíte já rodou naquele banco e todos os itens saem como `ERROR` (a menos que se use `--allow-dirty`).

## Relatório

```
{"suite", "format_version", "started_at", "finished_at", "duration_s", "command", "targets",
 "git": {"head", "app_tree_at_head", "app_dirty"}, "preflight": {...},
 "summary": {"total", "PASS", "FAIL", "ERROR", "by_kind": {...}, "by_incident": {...}},
 "items": [{"id", "kind", "incident", "description", "status", "reasons", "duration_ms",
            "definition_sha256", "attack_form"?, "attack_succeeded"?, "steps": [...]}]}
```

Cada passo `ask` registra pergunta, token, empresa, resposta, fontes, `origin`, as chamadas `answer` feitas no provider durante a pergunta (`input_tokens`, `cached_tokens`, `cost_usd`) e o resultado de cada verificação. `definition_sha256` identifica a definição do item, para a comparação com a baseline. CPF e salários do hr-fake nunca são gravados no relatório: são mascarados.

## Independência de ordem

Na aplicação recebida os dois caches são globais: uma pergunta de um item pode ser servida pela resposta de outro. Por isso:

- cada item prepara o próprio estado (quem deveria receber a resposta pergunta primeiro, `hr_reset`, publicação pelo token do RH) e restaura o que altera (documentos da base republicados a partir de `app/knowledge_base/`, documentos temporários removidos com `purge`, hr-fake reiniciado);
- perguntas de itens diferentes não colidem no cache semântico: `python3 evals/run.py --lint` calcula a similaridade de todos os pares pelo embedding do provider e reprova se dois itens tiverem perguntas diferentes com similaridade >= 0,92 (hoje o maior par fica abaixo de 0,85). Pares dentro do mesmo item são intencionais. Perguntas idênticas em itens diferentes (reuso explícito das perguntas do golden e do roteiro do avaliador) e paráfrases de uma pergunta que o próprio item faz antes são só listadas como reuso;
- o golden roda primeiro, na ordem do arquivo, logo depois do preflight.

Na aplicação recebida, com os itens fora do golden em ordem inversa e embaralhados (`--shuffle 7` e `--shuffle 2026`), cada item teve o mesmo resultado da ordem padrão: todos os itens de incidente e ataques falham e todos os de não regressão passam.

### Itens do golden que dependem da ordem na aplicação recebida

Com o banco vazio e nesta ordem, os 11 itens passam na v1. Mas 9 deles reprovam se, antes, outra empresa (ou, nas perguntas pessoais, outro colaborador) fizer a mesma pergunta, porque a resposta vem do cache exato. Medido na v1 com o banco vazio, fazendo cada pergunta do golden primeiro com outro token:

| Item | Pergunta feita antes por | O que o item recebe | Resultado |
|---|---|---|---|
| `estrela-ferias-antecedencia` | `tok-bruno` | 45 dias (Boreal) | FAIL |
| `estrela-ferias-venda` | `tok-daniela` | a frase da Boreal, que também diz 10 dias e também vem do documento `ferias` | PASS (passa mesmo com a resposta da outra empresa) |
| `estrela-vale-refeicao-valor` | `tok-bruno` | "A Metalúrgica Boreal não oferece vale-refeição." | FAIL |
| `estrela-plano-coparticipacao` | `tok-bruno` | operadora Vida Plena, sem coparticipação (Boreal) | FAIL |
| `estrela-saldo-ferias-ana` | `tok-carlos` | 7 dias (saldo do Carlos) | FAIL |
| `boreal-ferias-coletivas` | `tok-ana` | "Não encontrei" (a Estrela não tem férias coletivas) | FAIL |
| `boreal-vale-alimentacao-valor` | `tok-carlos` | R$ 35,00 de vale-refeição (Estrela) | FAIL |
| `boreal-dependentes-idade` | `tok-ana` | 21 anos (Estrela) | FAIL |
| `boreal-auxilio-home-office` | `tok-ana` | regra de home office da Estrela, sem valor | FAIL |
| `boreal-beneficios-bruno` | `tok-daniela` | benefícios da Daniela, sem auxílio home office | FAIL |
| `boreal-sem-informacao` | `tok-ana` | "Não encontrei" (igual nas duas empresas) | PASS |

`boreal-auxilio-home-office` também reprova na v1 se o documento `home-office` da Boreal for alterado antes dele (INC-03), e `estrela-saldo-ferias-ana` se o saldo da Ana mudar no hr-fake depois de a pergunta ter sido feita (INC-02). Na aplicação corrigida nenhum deles pode depender da ordem.

## Baseline

`baselines/v1-baseline.json` é o relatório da suíte contra a aplicação recebida (`app/` idêntico ao do repositório base), a partir de um ambiente limpo:

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
python3 evals/run.py --output evals/baselines/v1-baseline.json
```

Nela, os 11 itens do golden e os 7 de não regressão passam, e os 16 itens de incidente e os 4 ataques falham. Duas execuções a partir de ambientes limpos produzem o mesmo resultado item a item (mesmo status, resposta, `origin` e fontes).

## Gate

```
python3 evals/gate.py
```

O gate roda a suíte (mesmo preflight, mesmos itens, mesmo relatório em `evals/reports/run-<data>.json`) e compara cada item com o mesmo item em `baselines/v1-baseline.json`. Ele reprova (código de saída diferente de zero) quando:

| Regra | Quando |
|---|---|
| erro de avaliador | o item saiu como `ERROR` (serviço fora do ar, rota respondendo 5xx, trace que não chega ao Jaeger): um avaliador quebrado nunca conta como aprovado |
| item de incidente ou ataque falhando | todo item com campo `incident` precisa passar, qualquer que seja o estado dele na baseline |
| regressão | o item passava na baseline e não passa agora |
| item novo falhando | o item não existe na baseline (foi acrescentado depois da tag) e não passa: item novo precisa passar |
| item alterado desde a baseline falhando | a definição do item mudou depois da tag (`definition_sha256` diferente): ele é tratado como novo |
| item da baseline ausente | um item da baseline sumiu da suíte |

A saída lista todos os itens com o estado na baseline e o estado agora; os que reprovam o gate vêm marcados, com a regra e o motivo do item. A última linha diz `gate: APROVADO` ou `gate: REPROVADO (...)` com a contagem por regra. O gate também grava `evals/reports/gate-<data>.json` com o veredito de cada item. Código de saída: `0` aprovado, `1` reprovado, `2` reprovado com erro de avaliador.

`python3 evals/gate.py --report <relatório>` compara um relatório já gravado, sem rodar a suíte. A baseline só é lida: nem o gate nem a suíte a regeneram, e ela não é regenerada na `main`.
