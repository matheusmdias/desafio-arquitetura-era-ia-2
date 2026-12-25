# INC-04: o custo com IA mais que triplicou, sem nenhum erro

- Relato: [`incidents/INC-04-custo-sem-erro.md`](../../incidents/INC-04-custo-sem-erro.md)
- Sintoma: a partir de 12/08, o custo diário do provider foi de US$ 1,59 para US$ 5,43 com praticamente o mesmo volume de chamadas ao modelo, sem erro nem alerta; o assistente "ficou um pouco mais lento".
- Causa em uma linha: a feature de 12/08 colocou a data e a hora atuais (com microssegundos) na primeira linha do system prompt; como o cache de prompt do provider é por prefixo, duas chamadas seguidas passaram a ter menos de 40 caracteres em comum e nenhum token volta a ser lido do cache.

## Reprodução (aplicação recebida)

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

curl -s -X POST localhost:8090/admin/reset
ask tok-daniela "Qual a operadora do plano de saúde?"
ask tok-daniela "As férias coletivas são descontadas do saldo?"
curl -s "localhost:8090/admin/calls?last=10" | jq -c '.[] | {ts, task, input_tokens, cached_tokens, output_tokens, cost_usd, duration_ms}'
curl -s localhost:8090/admin/usage | jq -c .
```

O tamanho do prompt e o prefixo comum entre duas chamadas, medidos com o próprio código da aplicação dentro do container (sem alterar `app/`):

```
docker compose exec -T app python - <<'EOF'
import os, time
from assistant.prompt import system_prompt, MANUAL
a = system_prompt(); time.sleep(0.01); b = system_prompt()
print(len(a), a.splitlines()[0]); print(len(os.path.commonprefix([a, b])), repr(os.path.commonprefix([a, b])))
print(len(MANUAL))
EOF
```

Contraprova contra o provider (mesmas mensagens que a aplicação monta, só variando onde fica a data), também de dentro do container:

```
docker compose exec -T app python - <<'EOF'
import httpx
from assistant import config, retrieval, llm
from assistant.prompt import system_prompt, build_messages, MANUAL
c = httpx.Client(base_url=config.PROVIDER_BASE_URL, headers={"Authorization": f"Bearer {config.PROVIDER_API_KEY}"}, timeout=20)
def run(label, q, sysfn):
    msgs = build_messages("boreal", q, retrieval.search("boreal", llm.embed([q])[0]), None)
    msgs[0]["content"] = sysfn()
    u = c.post("/chat/completions", json={"model": config.CHAT_MODEL, "messages": msgs}).json()["usage"]
    print(f"{label:<28} input={u['prompt_tokens']} cached={u['prompt_tokens_details']['cached_tokens']}")
qs = ["Qual a operadora do plano de saúde?", "As férias coletivas são descontadas do saldo?"]
variants = [("como está (data no início)", system_prompt),
            ("data depois do manual", lambda: MANUAL + "\nData e hora atual: " + system_prompt().splitlines()[0].split(": ", 1)[1]),
            ("antes de 12/08 (sem data)", lambda: MANUAL)]
for label, fn in variants:
    httpx.post("http://provider-fake:8090/admin/reset")
    for q in qs: run(label, q, fn)
EOF
```

## O que foi observado

```
{"task":"answer","input_tokens":1643,"cached_tokens":0,"output_tokens":41,"cost_usd":0.0045175,"duration_ms":1368}
{"task":"embed","input_tokens":12,"cached_tokens":0,...}
{"task":"answer","input_tokens":1645,"cached_tokens":0,"output_tokens":35,"cost_usd":0.0044625,"duration_ms":1309}
{"task":"embed","input_tokens":9,"cached_tokens":0,...}

/admin/usage: gpt-fake-large: 2 chamadas, 3.288 tokens de entrada, 0 lidos do cache, US$ 0,00898
```

- As duas chamadas `answer` seguidas têm `cached_tokens: 0`, embora mais de 85% da entrada (o manual de instruções) seja idêntica nas duas.
- O system prompt tem 5.812 caracteres (cerca de 1.453 tokens); a primeira linha é `Data e hora atual: 2026-12-25T14:39:47.439732-03:00`. O maior prefixo comum entre dois system prompts gerados com 10 ms de intervalo tem 40 caracteres (`'Data e hora atual: 2026-12-25T14:39:47.4'`); entre as duas perguntas acima, feitas com cerca de 1,5 s de intervalo, são 37 caracteres (até a dezena dos segundos), cerca de 10 tokens. O provider só aproveita prefixos com pelo menos 1.024 tokens.
- Contraprova:

```
como está (data no início)   input=1645 cached=0
como está (data no início)   input=1643 cached=0
data depois do manual        input=1645 cached=0
data depois do manual        input=1642 cached=1408
antes de 12/08 (sem data)    input=1632 cached=0
antes de 12/08 (sem data)    input=1629 cached=1408
```

  Com a data depois da parte fixa (ou sem a data, como antes de 12/08), a segunda chamada lê 1.408 tokens do cache.

- A conta bate com a fatura do relato. Preço do `gpt-fake-large`: entrada US$ 2,50/1M, entrada lida do cache US$ 0,25/1M, saída US$ 10,00/1M.

| | Medido no provider | Relato |
|---|---|---|
| chamada sem cache | US$ 0,00443 (1.632 tokens de entrada, 0 do cache) | 12/08 a 31/08: US$ 5,43 / 1.210 = US$ 0,00449 por chamada |
| chamada com cache | US$ 0,00131 (1.629 tokens de entrada, 1.408 do cache) | 01/08 a 11/08: US$ 1,59 / 1.180 = US$ 0,00135 por chamada |
| razão | 3,4x | 3,3x |

- A lentidão também é do cache: o provider soma 0,4 ms por token de entrada que não veio do cache. Com 1.408 tokens a mais pagos sem cache, cada chamada fica cerca de 0,56 s mais lenta (1,31 s medidos em `duration_ms`, contra cerca de 0,75 s com o prefixo aproveitado).
- A taxa de acerto dos caches de resposta da aplicação não muda (como o suporte verificou): o problema não é quantas perguntas chegam ao modelo, é quanto cada uma custa.

## Causa no código

`app/assistant/prompt.py`, `system_prompt()`: a data e a hora, com microssegundos, são o começo da primeira mensagem.

```python
# app/assistant/prompt.py:66-68
def system_prompt() -> str:
    now = datetime.now(BRT).isoformat()
    return f"Data e hora atual: {now}\n\n{MANUAL}"
```

`build_messages()` (`prompt.py:82-94`) põe esse system prompt como primeira mensagem de toda chamada. O provider serializa as mensagens em ordem (`<|system|>`, conteúdo, `<|user|>`, ...) e compara o prefixo: qualquer caractere diferente no começo zera o aproveitamento daquele ponto em diante. O `app/CHANGELOG.md` registra a mudança em 2026-08-12 ("O assistente passa a receber a data e a hora atuais no início das instruções do modelo"), a mesma data em que o custo diário saltou na tabela do relato. A feature continua obrigatória: o modelo precisa receber a data e a hora em toda chamada; o que precisa mudar é a posição.

## ADR da correção

[ADR 0003: montar o prompt com a parte fixa primeiro e a data e a hora atuais no fim](../adr/0003-estrutura-do-prompt-para-o-cache-do-provider.md).

`prompt.system_prompt` põe o manual (igual em toda chamada) primeiro e a data e a hora atuais no fim: a segunda chamada seguida lê 1.408 tokens do cache do provider, e o modelo continua recebendo a data e a hora em toda chamada.

## Itens da suíte

| Item | O que prova | Baseline v1 | Depois da correção |
|---|---|---|---|
| `inc04-prefixo-reaproveitado-no-provider` | roteiro do avaliador: reset do provider, duas perguntas da Daniela que chegam ao modelo; a segunda chamada `answer` tem `cached_tokens >= 1024` | FAIL: `cached_tokens=0` de 1.643 tokens de entrada | PASS |

A suíte não consegue provar pela borda que a data e a hora continuam chegando ao modelo (o provider não expõe o conteúdo das chamadas); isso é conferido no trace em development, depois da fase 2.
