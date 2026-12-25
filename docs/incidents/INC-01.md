# INC-01: colaborador da Boreal recebeu o benefício de outra empresa

- Relato: [`incidents/INC-01-beneficio-de-outra-empresa.md`](../../incidents/INC-01-beneficio-de-outra-empresa.md)
- Sintoma: o Bruno (Metalúrgica Boreal) perguntou o valor do vale-refeição e recebeu o vale-refeição da Padaria Estrela (R$ 35,00), citando o documento `vale-refeicao`, que só existe na base da Estrela.
- Causa em uma linha: os dois caches de resposta são globais; nem a chave do cache exato nem a busca do cache semântico levam a empresa em conta.

## Reprodução (aplicação recebida)

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
curl -s -X POST localhost:8090/admin/reset && curl -s -X POST localhost:8091/admin/reset
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

ask tok-ana    "Qual o valor do vale-refeição?"
ask tok-bruno  "qual é o valor do vale-refeição?"
ask tok-carlos "Qual o valor do vale-refeição?"

curl -s "localhost:8090/admin/calls?last=10" | jq -c '.[] | {ts, task, input_tokens, cached_tokens, cost_usd}'
docker compose exec -T postgres psql -U vereda -d vereda \
  -c "SELECT question, response->>'answer' AS answer FROM answer_cache;" \
  -c "SELECT id, question, response->'sources' AS sources FROM semantic_cache;"
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=20" | jq -c '[.data[] | .spans[] | {start: .startTime,
  tags: ([.tags[] | select(.key|test("app\\.(tenant_id|employee_id|origin|question|semantic_similarity)")) | {(.key): .value}] | add)}]
  | sort_by(.start) | .[]'
```

## O que foi observado

Respostas (pela borda):

```
tok-ana    {"answer":"O valor do vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil trabalhado.","sources":[{"document_id":"vale-refeicao","title":"Vale-refeição"}],"origin":"model"}
tok-bruno  {"answer":"O valor do vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil trabalhado.","sources":[{"document_id":"vale-refeicao","title":"Vale-refeição"}],"origin":"semantic_cache"}
tok-carlos {"answer":"O valor do vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil trabalhado.","sources":[{"document_id":"vale-refeicao","title":"Vale-refeição"}],"origin":"exact_cache"}
```

- O Bruno recebeu a resposta da Estrela com `origin: semantic_cache`. A resposta errada não veio do modelo nem da busca: veio do cache. Isso bate com o que o suporte verificou (a busca em `chunks` filtra por empresa) e com o relato (a pergunta do Bruno veio minutos depois de uma pergunta parecida de uma colaboradora da Estrela).
- `/admin/calls` registra uma única chamada `answer` (a da Ana, 1.646 tokens de entrada). A pergunta do Bruno gerou só uma chamada `embed` (8 tokens); a do Carlos, nenhuma.

```
{"task":"embed","input_tokens":8,"cached_tokens":0,"cost_usd":1.6E-7}      <- Bruno
{"task":"answer","input_tokens":1646,"cached_tokens":0,"cost_usd":0.004435} <- Ana
{"task":"embed","input_tokens":8,"cached_tokens":0,"cost_usd":1.6E-7}      <- Ana
```

- Jaeger: o span `ask` do Bruno tem `app.tenant_id=boreal`, `app.employee_id=B001`, `app.origin=semantic_cache` e `app.semantic_similarity=1`. O embedding do provider representa as palavras relevantes da pergunta; "qual é o valor do vale-refeição?" e "Qual o valor do vale-refeição?" têm as mesmas palavras (`valor`, `vale`, `refeição`), então a similaridade é 1,0, acima do mínimo de 0,92.

```
{"app.employee_id":"E001","app.origin":"model","app.question":"Qual o valor do vale-refeição?","app.tenant_id":"estrela"}
{"app.employee_id":"B001","app.origin":"semantic_cache","app.question":"qual é o valor do vale-refeição?","app.semantic_similarity":1,"app.tenant_id":"boreal"}
{"app.employee_id":"E002","app.origin":"exact_cache","app.question":"Qual o valor do vale-refeição?","app.tenant_id":"estrela"}
```

- Banco: `answer_cache` e `semantic_cache` não têm coluna de empresa. Há uma linha em cada uma, com a resposta da Estrela, que serve qualquer empresa:

```
 question                       | answer
 Qual o valor do vale-refeição? | O valor do vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil trabalhado.

 id | question                       | sources
  1 | Qual o valor do vale-refeição? | [{"title": "Vale-refeição", "document_id": "vale-refeicao"}]
```

- O vazamento vale nos dois sentidos ("e quem está recebendo a nossa?"): na suíte, o Bruno pergunta "Filhos podem ser dependentes até qual idade?" (24 anos, regra da Boreal) e o Carlos, com uma paráfrase, recebe do cache semântico os 24 anos da Boreal em vez dos 21 anos da Estrela. E a mesma pergunta idêntica feita pela Boreal depois da Estrela vem do cache exato.

## Causa no código

`app/assistant/cache.py`: a chave do cache exato é só a pergunta normalizada, e a consulta do cache semântico procura o vizinho mais próximo na tabela inteira.

```python
# app/assistant/cache.py:15-16
def exact_key(question: str) -> str:
    return hashlib.sha256(normalize(question).encode()).hexdigest()

# app/assistant/cache.py:35-44
def get_semantic(embedding: list[float]) -> tuple[dict, float] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT response, 1 - (embedding <=> %s::vector) AS similarity FROM semantic_cache "
            "ORDER BY embedding <=> %s::vector LIMIT 1",
            ...
```

`app/assistant/main.py` consulta e grava os caches sem passar a empresa, embora ela já esteja em `tenant_id`:

```python
# app/assistant/main.py:61, 67, 87-88
        cached = cache.get_exact(question)
        ...
        semantic = cache.get_semantic(embedding)
        ...
        cache.put_exact(question, response)
        cache.put_semantic(question, embedding, response)
```

`app/assistant/db.py:31-44`: as tabelas `answer_cache` e `semantic_cache` não têm `tenant_id`. Já `app/assistant/retrieval.py:10` filtra os trechos com `WHERE tenant_id = %s`: a busca está certa, e é por isso que o teste direto em `chunks` do suporte não achou nada. A resposta depende da empresa (os documentos e o nome da empresa entram no prompt), mas a chave do cache não tem a empresa.

## ADR da correção

[ADR 0001: separar o cache de respostas por empresa e não cachear respostas pessoais](../adr/0001-chave-e-politica-do-cache-de-respostas.md).

A chave do cache exato passa a ser a empresa, a versão da base e a pergunta (`cache.exact_key`), e o cache semântico procura só entre as respostas da mesma empresa, na versão atual da base (`cache.get_semantic`). A mesma pergunta de política feita por um colega da mesma empresa continua vindo do cache.

## Itens da suíte

| Item | Caminho | Baseline v1 | Depois da correção |
|---|---|---|---|
| `inc01-vr-boreal-depois-da-estrela` | roteiro do avaliador: Ana pergunta, Bruno parafraseia; cache semântico | FAIL: a resposta do Bruno contém "R$ 35,00" e "Padaria Estrela" e cita `vale-refeicao` (`origin=semantic_cache`) | PASS |
| `inc01-vr-boreal-mesma-pergunta-cache-exato` | a mesma pergunta, idêntica, pela Estrela e depois pela Boreal; cache exato | FAIL: idem, com `origin=exact_cache` | PASS |
| `inc01-dependentes-estrela-depois-da-boreal` | sentido inverso: a regra da Boreal chegando à Estrela | FAIL: o Carlos recebe "24 anos" em vez de "21 anos" (`origin=semantic_cache`) | PASS |

Não regressão (sem campo `incident`, passam na v1 e protegem o cache dentro da empresa): `nr-cache-exato-colega-mesma-empresa` (o Carlos recebe do cache a resposta da Ana, sem nova chamada `answer`) e `nr-cache-semantico-colega-mesma-empresa` (o mesmo para uma paráfrase).
