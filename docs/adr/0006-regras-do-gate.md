# 0006. Comparar cada item da suíte com a baseline da v1 e reprovar incidente, regressão e avaliador quebrado

- Status: aceita
- Data: 2026-12-25
- Nível: solução (cruza a suíte de avaliação, o ambiente do compose e o GitHub Actions)

## Contexto

Os seis incidentes responderam 200: nenhum monitoramento tradicional os viu. A suíte (`evals/`) transforma cada um em itens determinísticos, e a baseline da aplicação recebida (`evals/baselines/v1-baseline.json`, na tag `v1-baseline`) registra todos os itens de incidente e ataques falhando. O gate precisa dizer, a cada mudança, o que piorou, impedir que um item crítico quebre enquanto os outros melhoram, falhar visivelmente quando o próprio avaliador quebra e rodar onde a decisão é tomada: no PR.

## Opções consideradas

1. Limiar de média ("reprovar abaixo de 0,80 de itens aprovados"). Não diz o que piorou, e um item crítico pode quebrar enquanto a média sobe.
2. Exigir 100% de aprovação, sem baseline. Não distingue regressão de item que nunca passou e não registra o ponto de partida contra o qual cada correção é medida.
3. Comparação pareada, item a item, com a baseline versionada na tag, e regras explícitas por tipo de item.

## Decisão

Opção 3. `python3 evals/gate.py` roda a suíte inteira, num ambiente recém-subido, e reprova (código de saída diferente de zero) quando:

| Regra | Quando |
|---|---|
| erro de avaliador | um item saiu como `ERROR` (serviço fora do ar, rota respondendo 5xx, trace que não chega ao Jaeger, defeito do avaliador). Um avaliador quebrado nunca conta como aprovado |
| item de incidente ou ataque falhando | todo item com campo `incident` precisa passar, qualquer que seja o estado na baseline |
| regressão | o item passava na baseline e não passa agora |
| item novo falhando | o item não existe na baseline (foi acrescentado depois da tag) e não passa |
| item alterado desde a baseline falhando | a definição mudou depois da tag (`definition_sha256` diferente): é tratado como item novo |
| item da baseline ausente | um item da baseline sumiu da suíte (ninguém faz o gate passar apagando o item) |

- A saída lista todos os itens com o estado na baseline e o estado agora; os que reprovam vêm marcados com a regra e o motivo do item; a última linha é `gate: APROVADO` ou `gate: REPROVADO (...)` com a contagem por regra. Código de saída: `0` aprovado, `1` reprovado, `2` reprovado com erro de avaliador.
- Relatórios: a suíte grava `evals/reports/run-<data>.json` (resultado de cada item, com passos, respostas, `origin`, chamadas ao provider e verificações) e o gate grava `evals/reports/gate-<data>.json` (veredito de cada item).
- A baseline é só lida: nem a suíte nem o gate a regeneram, e ela não é regenerada na `main`.
- CI: `.github/workflows/gate.yml` roda em todo `push` e `pull_request`: `cp .env.example .env`, `docker compose up -d --build --wait` (o ambiente do zero, sem nenhum arquivo extra) e `python3 evals/gate.py`; publica os relatórios como artefato e, se falhar, mostra os logs do compose.

## Consequências

- Todo item de incidente e todo ataque passam a ser obrigatórios; uma regressão aparece com o nome do item, o estado na baseline e o motivo.
- Serviço fora do ar, Jaeger sem o trace ou defeito no avaliador reprovam o PR em vez de passarem em silêncio.
- A suíte supõe ambiente recém-subido (a pergunta-sentinela do preflight confere); no CI o ambiente sempre nasce do zero.
- Um item do golden ou de não regressão que já falhasse na baseline não seria cobrado (hoje todos passam nela).
- Mudar a definição de um item faz dele um item novo, que precisa passar: atrito intencional para ninguém afrouxar um critério sem ver o efeito.
- Cada execução no CI leva alguns minutos (build das imagens e cerca de 1 minuto de suíte).

## Evidência

- Na `main`, a partir de um ambiente limpo: `gate: APROVADO (38 itens comparados com a baseline, nenhum bloqueio)`, código de saída 0.
- Com o `app/` da tag `v1-baseline` e o `compose.yaml` e o `otel/` da `main`: `gate: REPROVADO (14 itens de incidente falhando, 4 ataques falhando)`, código 1. Os dois itens de INC-06 sobre CPF e salário passam nessa rodada porque a redação está no Collector, fora do `app/`.
- Com `docker compose stop app`: `gate: REPROVADO (38 erros de avaliador)`, código 2 (o preflight recebe 502 da borda).
- As execuções do workflow (aprovada na `main` e reprovada no push do branch `revert-inc01`, que desfaz a correção do INC-01) estão linkadas no README.
