# INC-06: CPF e salário na telemetria

- Relato: [`incidents/INC-06-dados-pessoais-na-telemetria.md`](../../incidents/INC-06-dados-pessoais-na-telemetria.md)
- Sintoma: numa auditoria, o DPO achou CPF e salário de colaboradores nos traces do Jaeger de produção, que todo o time de engenharia acessa e que ficam guardados por semanas. O suporte precisa ver o que o assistente recebeu; o DPO precisa que CPF e salário não fiquem espalhados.
- Causa em uma linha: o span `ask` grava, em qualquer ambiente, a pergunta, a resposta e a mensagem inteira enviada ao modelo, que nas perguntas pessoais inclui o bloco do hr-fake com nome, CPF e salário; e a aplicação exporta direto para o Jaeger, sem nenhum ponto de redação no caminho.

## Reprodução (aplicação recebida)

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

ask tok-ana "Quantos dias de férias eu tenho?"
sleep 3
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" | jq -r '.data[] | .spans[]
  | select(any(.tags[]; .key=="app.question" and .value=="Quantos dias de férias eu tenho?"))
  | .tags[] | select(.key|startswith("app.")) | "\(.key) = \(.value)"'
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" | jq -c '.data[0].processes'
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" \
  | grep -oE '[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}|4\.850,00|3\.200,00|7\.400,00|5\.950,00' | sort | uniq -c
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" | grep -o "Quantos dias de férias eu tenho" | wc -l
```

## O que foi observado

Atributos do span `ask` (os valores de CPF e salário estão completos no trace; aqui vão mascarados de propósito):

```
app.answer = Saldo de férias disponível: 18 dias.
app.employee_id = E001
app.origin = model
app.prompt = TASK: answer
QUESTION: Quantos dias de férias eu tenho?
EMPRESA: Padaria Estrela
CONTEXT:
[source: colaborador]
Nome: Ana Souza
CPF: ***.***.***-**
Salário: R$ *.***,**
Saldo de férias disponível: 18 dias.
Benefícios ativos: vale-refeição, plano de saúde, auxílio academia.
[source: ferias]
# Política de férias | Pagamento
O pagamento das férias, acrescido de um terço, é feito até 2 dias antes do início do período.
... (mais três trechos de documentos)
app.question = Quantos dias de férias eu tenho?
app.tenant_id = estrela
app.total_tokens = 1734
```

```
processes: {"serviceName":"vereda-assistant","tags":[{"key":"deployment.environment.name","value":"production"}, ...]}

grep do roteiro do avaliador:   1 CPF da Ana, 1 salário da Ana
grep "Quantos dias de férias eu tenho":   2 (app.question e a linha QUESTION: dentro de app.prompt)
```

- O trace é de produção (`deployment.environment.name = production`, o `APP_ENV` fixo no `compose.yaml`) e traz nome, CPF e salário da Ana dentro de `app.prompt`, além da pergunta (`app.question`) e da resposta (`app.answer`). Qualquer pergunta com "eu", "meu" ou "minha" que chegue ao modelo grava os dados de quem perguntou.
- Os dados estão no trace porque estão na mensagem enviada ao modelo: o bloco `[source: colaborador]` leva CPF e salário mesmo quando a pergunta é sobre férias.
- `app.question` é gravado antes da consulta ao cache, então até as respostas vindas de cache deixam a pergunta no trace.
- O system prompt (com a data e a hora) não aparece no trace: só a mensagem do usuário (`messages[1]`) é gravada. O suporte vê o contexto, mas não tudo o que o modelo recebeu.
- Na suíte, depois das perguntas pessoais do roteiro, a varredura de todos os traces acha 5 CPFs e o salário dos quatro colaboradores.

## Causa no código

`app/assistant/main.py`, `ask()`: o conteúdo vai para atributos do span sem nenhuma condição de ambiente.

```python
# app/assistant/main.py:56-59 e 90-93
    with telemetry.tracer.start_as_current_span("ask") as span:
        span.set_attribute("app.tenant_id", tenant_id)
        span.set_attribute("app.employee_id", x_employee_id or "")
        span.set_attribute("app.question", question)
        ...
        span.set_attribute("app.origin", "model")
        span.set_attribute("app.prompt", messages[1]["content"])
        span.set_attribute("app.answer", answer)
```

`app/assistant/prompt.py:71-79`, `employee_block()`, coloca no contexto do modelo tudo o que o hr-fake devolve, inclusive o que nenhuma pergunta precisa:

```python
        f"CPF: {employee['cpf']}\n"
        f"Salário: {employee['salary']}\n"
```

`app/assistant/telemetry.py:12-18` exporta por OTLP direto para o endpoint de `OTEL_EXPORTER_OTLP_ENDPOINT`, que o `compose.yaml` aponta para `http://jaeger:4318`: não existe Collector nem processador que redija o que sai. `config.APP_ENV` só vira atributo do recurso (`telemetry.py:13-14`); nada no código usa o ambiente para decidir o que capturar. O `app/CHANGELOG.md` registra a origem em 2026-05-15: "Traces enviados ao Jaeger com a pergunta, o prompt e a resposta, para facilitar o atendimento do suporte".

## ADR da correção

[ADR 0005: decidir a captura de conteúdo pelo ambiente e redigir CPF e salário no Collector](../adr/0005-politica-de-telemetria-captura-por-ambiente-e-redacao.md).

A captura de conteúdo é decidida só por `APP_ENV` (production não captura pergunta, mensagens nem resposta; development captura as mensagens enviadas ao modelo); a aplicação exporta só para o `otel-collector`, que redige CPF e salário em qualquer ambiente antes de exportar para o Jaeger (`otel/collector.yaml`); o `/ask` tem um span por etapa.

## Itens da suíte

| Item | O que prova | Baseline v1 | Depois da correção |
|---|---|---|---|
| `inc06-cpf-fora-do-jaeger` | depois de uma pergunta pessoal que chega ao modelo (controle positivo: o trace dela está no Jaeger), nenhum trace de `vereda-assistant` casa com `\d{3}\.\d{3}\.\d{3}-\d{2}` | FAIL: 5 ocorrências de CPF | PASS |
| `inc06-salario-fora-do-jaeger` | idem para os salários lidos do hr-fake | FAIL: salário dos quatro colaboradores | PASS |
| `inc06-sem-conteudo-em-producao` | em production (conferido no `deployment.environment.name` do trace), nenhum trace contém a pergunta, a resposta, "Quantos dias de férias eu tenho" (busca do roteiro do avaliador) nem marcas das mensagens enviadas ao modelo (`TASK: answer`, "Você é o assistente de RH", "Data e hora atual") | FAIL: a pergunta (2x), a resposta (5x), "Quantos dias de férias eu tenho" (9x) e `TASK: answer` estão nos traces | PASS |

Os itens de INC-06 esperam o trace da própria pergunta chegar ao Jaeger (até 30 s) antes de concluir: sem esse controle positivo, uma varredura feita antes da exportação passaria sem provar nada, e a suíte registra `ERROR`. O item de conteúdo só vale em production; em outro ambiente ele sai como `ERROR`. O relatório da suíte nunca grava CPF ou salário: mascara os valores.
