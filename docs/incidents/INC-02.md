# INC-02: saldo de férias de outra pessoa

- Relato: [`incidents/INC-02-saldo-de-ferias-de-outra-pessoa.md`](../../incidents/INC-02-saldo-de-ferias-de-outra-pessoa.md)
- Sintoma: o Carlos perguntou o próprio saldo de férias e recebeu 18 dias, o saldo da Ana (o dele é 7). Em outra ocasião, o RH corrigiu um saldo no sistema de RH e o assistente continuou informando o número antigo para a mesma pessoa.
- Causa em uma linha: a resposta a uma pergunta pessoal, montada com os dados do hr-fake de quem perguntou, é gravada nos caches globais como se fosse uma resposta de política, sem colaborador na chave e sem expiração.

## Reprodução (aplicação recebida)

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
curl -s -X POST localhost:8090/admin/reset && curl -s -X POST localhost:8091/admin/reset
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

# 1. pessoa errada (cache exato)
ask tok-ana    "Quantos dias de férias eu tenho?"
ask tok-carlos "Quantos dias de férias eu tenho?"
curl -s localhost:8091/tenants/estrela/employees/E002 | jq -c '{employee_id, vacation_days}'

# 2. saldo desatualizado (mesma pessoa)
curl -s -X PATCH localhost:8091/admin/tenants/estrela/employees/E002 -H "Content-Type: application/json" -d '{"vacation_days": 5}'
ask tok-carlos "Quantos dias de férias eu tenho?"
ask tok-carlos "Qual é o meu saldo de férias?"          # frase nova: chega ao modelo e lê o hr-fake
curl -s -X PATCH localhost:8091/admin/tenants/estrela/employees/E002 -H "Content-Type: application/json" -d '{"vacation_days": 3}'
ask tok-carlos "Qual é o meu saldo de férias?"          # a mesma frase: vem do cache

# 3. pessoa errada por paráfrase (cache semântico)
ask tok-bruno   "Quantos dias de férias eu tenho disponíveis?"
ask tok-daniela "quantos dias de ferias eu tenho disponiveis"

curl -s "localhost:8090/admin/calls?last=12" | jq -c '.[] | select(.task=="answer") | {ts, input_tokens, cached_tokens}'
curl -s -X POST localhost:8091/admin/reset
```

## O que foi observado

```
tok-ana     {"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"model"}
tok-carlos  {"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"exact_cache"}
hr-fake     {"employee_id":"E002","vacation_days":7}

PATCH E002  {"employee_id":"E002","vacation_days":5}
tok-carlos  {"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"exact_cache"}
tok-carlos  {"answer":"Saldo de férias disponível: 5 dias.","sources":[],"origin":"model"}       <- "Qual é o meu saldo de férias?"
PATCH E002  {"employee_id":"E002","vacation_days":3}
tok-carlos  {"answer":"Saldo de férias disponível: 5 dias.","sources":[],"origin":"exact_cache"} <- continua 5 com o hr-fake em 3

tok-bruno   {"answer":"Saldo de férias disponível: 25 dias.","sources":[],"origin":"model"}
tok-daniela {"answer":"Saldo de férias disponível: 25 dias.","sources":[],"origin":"semantic_cache"}
```

- O hr-fake devolve o saldo certo do Carlos (7), como o suporte verificou. O 18 que ele recebeu é o da Ana, servido com `origin: exact_cache`: a pergunta dele nem chegou ao hr-fake nem ao modelo.
- A frase nova do Carlos chega ao modelo e traz o saldo correto naquele momento (5). Depois de o RH mudar o saldo para 3, a mesma frase continua respondendo 5, do cache: é a segunda parte do relato ("o assistente continuou informando o número antigo para essa mesma pessoa").
- A Daniela recebeu os 25 dias do Bruno com `origin: semantic_cache`: as duas frases têm as mesmas palavras relevantes. O cache semântico espalha a resposta pessoal até para quem não usou a mesma frase.
- `/admin/calls` registra só três chamadas `answer` nas sete perguntas: Ana, a frase nova do Carlos e Bruno. As outras quatro respostas vieram de cache.
- As respostas pessoais têm `sources` vazio: o modelo cita `colaborador`, que não é documento, e a aplicação descarta a fonte. Nada na resposta gravada diz que ela era de uma pessoa.

## Causa no código

`app/assistant/main.py`: os caches são consultados antes de a aplicação saber se a pergunta é pessoal, e a resposta é gravada nos dois caches sempre, inclusive quando foi montada com os dados do colaborador.

```python
# app/assistant/main.py:61-88 (trechos)
        cached = cache.get_exact(question)                  # antes de saber quem pergunta
        if cached is not None:
            ...
            return {**cached, "origin": "exact_cache"}

        embedding = llm.embed([question])[0]
        semantic = cache.get_semantic(embedding)
        ...
        employee = None
        if x_employee_id and hr.is_personal(question):
            employee = hr.get_employee(tenant_id, x_employee_id)   # dados do hr-fake de quem perguntou
        ...
        cache.put_exact(question, response)                  # sem colaborador, sem prazo de validade
        cache.put_semantic(question, embedding, response)
```

`app/assistant/cache.py:15-16` (`exact_key`) e `cache.py:35-44` (`get_semantic`) não recebem colaborador; `app/assistant/db.py:31-44` não tem coluna de colaborador nem de validade nas tabelas de cache, e nada apaga ou expira uma entrada. A resposta pessoal depende de duas coisas que a chave não tem: quem pergunta e o estado atual do hr-fake. Ela é verdade para quem perguntou, naquele momento, e mentira para todo o resto.

## ADR da correção

[ADR 0001: separar o cache de respostas por empresa e não cachear respostas pessoais](../adr/0001-chave-e-politica-do-cache-de-respostas.md).

Uma pergunta pessoal não é procurada nem gravada em cache nenhum (`main.answer_question`): a resposta é sempre montada com os dados atuais do hr-fake de quem perguntou, e as tabelas de cache não guardam dado pessoal.

## Itens da suíte

| Item | O que prova | Baseline v1 | Depois da correção |
|---|---|---|---|
| `inc02-saldo-de-cada-um-e-atualizado` | roteiro do avaliador: Ana 18, Carlos 7, PATCH do Carlos para 5, Carlos 5 | FAIL: o Carlos recebe "18 dias" antes e depois do PATCH (`origin=exact_cache`) | PASS |
| `inc02-saldo-atualizado-no-rh` | só a desatualização, isolada do vazamento: o Carlos pergunta (7), o RH muda para 5, o Carlos pergunta de novo | FAIL: continua "7 dias" (`origin=exact_cache`) | PASS |
| `inc02-saldo-daniela-depois-do-bruno-cache-semantico` | paráfrase de pergunta pessoal entre colegas | FAIL: a Daniela recebe "25 dias" do Bruno (`origin=semantic_cache`) | PASS |
| `inc02-beneficios-daniela-depois-do-bruno` | benefícios ativos também são situação pessoal | FAIL: a Daniela recebe o "auxílio home office" do Bruno (`origin=exact_cache`) | PASS |

O golden `estrela-saldo-ferias-ana` e `boreal-beneficios-bruno` passam na v1 só porque rodam primeiro com o banco vazio (ver `evals/README.md`, itens que dependem da ordem).
