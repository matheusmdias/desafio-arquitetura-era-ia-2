# 0003. Montar o prompt com a parte fixa primeiro e a data e a hora atuais no fim

- Status: aceita
- Data: 2026-12-25
- Nível: corporativa (vale para todo sistema ou time que chame um provider com cache de prompt por prefixo)
- Incidente: [INC-04](../incidents/INC-04.md)

## Contexto

O cache de prompt do provider é por prefixo: a partir de 1.024 tokens em comum com uma chamada dos últimos 5 minutos, a entrada repetida é cobrada a 10% do preço, em blocos de 128 tokens; qualquer caractere diferente no começo zera o aproveitamento dali em diante. Em 12/08 o assistente passou a receber a data e a hora atuais na primeira linha do system prompt, com microssegundos. Dali em diante, duas chamadas seguidas passaram a ter menos de 40 caracteres em comum e `cached_tokens` ficou sempre em 0, embora o manual de instruções (5.759 caracteres, cerca de 1.440 tokens) seja idêntico em toda chamada.

A conta bate com a fatura do relato: US$ 1,59 / 1.180 chamadas = US$ 0,00135 por chamada antes de 12/08 e US$ 5,43 / 1.210 = US$ 0,00449 depois (3,3x). Medido no provider: US$ 0,00131 por chamada com 1.408 tokens lidos do cache e US$ 0,00443 sem cache (3,4x). A lentidão relatada é a mesma causa: o provider cobra 0,4 ms por token que não veio do cache, cerca de 0,56 s a mais por chamada.

Restrição: a feature de 12/08 continua existindo; o modelo recebe a data e a hora atuais em toda chamada.

## Opções consideradas

1. Tirar a data e a hora do prompt. Volta ao custo de julho e quebra a feature.
2. Manter a data no começo com granularidade de dia. O prefixo fica igual durante o dia, mas a hora atual deixa de existir, a primeira chamada do dia continua sem cache, e o desenho continua frágil: qualquer valor que mude no começo zera o aproveitamento.
3. Parte fixa primeiro, parte que muda depois: o manual abre o system prompt, e a data e a hora vêm no fim dele.

## Decisão

Opção 3. O system prompt é `MANUAL + "Data e hora atual: <ISO 8601 com segundos e fuso de Brasília>"` (`prompt.system_prompt`). A regra geral, que vale para qualquer chamada a modelo: o que é igual em toda chamada vem primeiro; o que muda por requisição (data e hora, empresa, dados do colaborador, trechos recuperados, pergunta) vem depois do prefixo estável.

## Consequências

- Duas chamadas seguidas reaproveitam o prefixo inteiro do manual: a segunda chamada `answer` lê 1.408 tokens do cache (o mínimo cobrado é 1.024), o custo por chamada cai cerca de 70% e a latência, cerca de 0,56 s.
- O modelo continua recebendo a data e a hora em toda chamada (visível no trace em development, ADR 0005).
- O prefixo fixo precisa continuar fixo. Editar o manual zera o cache do provider por até 5 minutos (esperado); acrescentar conteúdo variável antes do manual traz o INC-04 de volta, e o item da suíte reprova.
- A data deixa de ser a primeira informação das instruções. Para o modelo simulado não muda nada; para um modelo real, a posição é indiferente para o uso pedido pelo produto (prazos que dependem do dia).

## Evidência

- Suíte: `inc04-prefixo-reaproveitado-no-provider` (reset do provider, duas perguntas da Daniela que chegam ao modelo; a segunda chamada `answer` precisa de `cached_tokens >= 1024`) falha na baseline com `cached_tokens=0` e passa na `main` com 1.408.
- Roteiro do avaliador, passo 5: `curl -s "localhost:8090/admin/calls?last=10"` mostra a primeira chamada `answer` com `cached_tokens: 0` e `cost_usd: 0.0044575` e a segunda com `cached_tokens: 1408` e `cost_usd: 0.0013445`.
- Trace: o span `chat gpt-fake-large` traz `gen_ai.usage.cache_read.input_tokens`; em development, `gen_ai.input.messages` mostra o manual e, no fim da mensagem de sistema, `Data e hora atual: ...`.
