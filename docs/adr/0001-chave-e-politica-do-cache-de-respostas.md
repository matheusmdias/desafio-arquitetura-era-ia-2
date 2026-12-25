# 0001. Separar o cache de respostas por empresa e não cachear respostas pessoais

- Status: aceita
- Data: 2026-12-25
- Nível: software (fica dentro da aplicação: `cache.py`, o fluxo do `/ask` em `main.py` e as tabelas de cache)
- Incidentes: [INC-01](../incidents/INC-01.md) e [INC-02](../incidents/INC-02.md)

## Contexto

Os dois caches de resposta eram globais. No INC-01, a chave do cache exato era só a pergunta normalizada e o cache semântico procurava o vizinho mais próximo na tabela inteira: o Bruno (Boreal) perguntou "qual é o valor do vale-refeição?" e recebeu, com `origin: semantic_cache` e similaridade 1,0, o vale-refeição de R$ 35,00 da Padaria Estrela. A busca de trechos filtrava por empresa (o suporte estava certo); o erro estava em uma resposta guardada ser servida a quem não deveria.

No INC-02, a resposta a uma pergunta pessoal (montada com os dados do hr-fake de quem perguntou) era gravada nos mesmos caches: o Carlos recebeu os 18 dias da Ana do cache exato, a Daniela recebeu os 25 dias do Bruno do cache semântico, e depois de o RH mudar o saldo o assistente continuou respondendo o número antigo.

Uma resposta só pode ser reaproveitada por quem receberia exatamente a mesma resposta: a chave precisa conter tudo de que ela depende. A resposta de política depende da empresa (documentos e nome da empresa no prompt), da versão da base dela (ADR 0002) e da pergunta. A resposta pessoal depende, além disso, de quem pergunta e do estado do hr-fake naquele momento. E os caches precisam continuar valendo para o que pode ser reaproveitado: desligar o cache resolve os dois incidentes e devolve o custo do INC-04.

## Opções consideradas

1. Desligar os caches. Resolve INC-01 e INC-02, mas toda pergunta volta a chamar o modelo, e a mesma pergunta de política feita por um colega deixa de vir do cache. Viola uma restrição do sistema.
2. Empresa na chave do cache exato e filtro por empresa no semântico; respostas pessoais também cacheadas, com o colaborador e um hash do registro do hr-fake na chave. Exige consultar o hr-fake antes do cache em toda pergunta pessoal, reaproveita só a mesma pessoa repetindo a mesma pergunta com os mesmos dados, e passa a guardar dados pessoais (saldo, benefícios) nas tabelas de cache.
3. Empresa na chave do cache exato e filtro por empresa no semântico; respostas pessoais nunca são procuradas nem gravadas em cache.

## Decisão

Opção 3.

- Cache exato: `chave = sha256(empresa, versão da base, pergunta normalizada)` (`cache.exact_key`).
- Cache semântico: a busca do vizinho mais próximo é `WHERE tenant_id = %s AND kb_version = %s` (`cache.get_semantic`).
- As duas tabelas guardam `tenant_id` e `kb_version`.
- Pergunta pessoal (`hr.is_personal`, com colaborador identificado pela borda): o fluxo pula a consulta aos dois caches e a gravação (`main.answer_question`). A resposta é sempre montada com os dados atuais do hr-fake de quem perguntou.

A opção 2 compraria pouco: o reaproveitamento seria da mesma pessoa repetindo a pergunta, que já paga a consulta ao hr-fake, e o preço seria guardar dado pessoal em repouso e manter a chave correta sempre que o hr-fake ganhar um campo novo. Não cachear resposta pessoal elimina a classe de defeito. O custo extra de cada pergunta pessoal (sempre vai ao modelo) é amortecido pelo cache de prompt do provider (ADR 0003): com o prefixo reaproveitado, uma chamada custa cerca de US$ 0,0013 em vez de US$ 0,0045.

## Consequências

- Uma resposta gerada para uma empresa nunca é servida a outra, nem pelo cache exato nem pelo semântico.
- Uma resposta pessoal nunca é servida a outra pessoa nem fica desatualizada quando o hr-fake muda; as tabelas de cache não guardam dado pessoal.
- A mesma pergunta de política, ou uma paráfrase, feita por outro colaborador da mesma empresa continua vindo do cache, sem chamada ao modelo.
- Toda pergunta pessoal chama o hr-fake e o modelo.
- A política depende da classificação de pergunta pessoal que já existia (`hr.is_personal`, por palavras-chave, defeito fora de escopo). Uma pergunta pessoal sem "eu/meu/minha" é tratada como política: não recebe dados do hr-fake, então também não há dado pessoal para vazar pelo cache. Se no futuro dados do colaborador entrarem no prompt por outro caminho, o desvio do cache precisa acompanhar.
- Respostas que dependem da data (o modelo recebe a data e a hora) não são modeladas na chave; hoje nenhuma política depende do dia.

## Evidência

- Suíte: `inc01-vr-boreal-depois-da-estrela`, `inc01-vr-boreal-mesma-pergunta-cache-exato`, `inc01-dependentes-estrela-depois-da-boreal`, `inc02-saldo-de-cada-um-e-atualizado`, `inc02-saldo-atualizado-no-rh`, `inc02-saldo-daniela-depois-do-bruno-cache-semantico` e `inc02-beneficios-daniela-depois-do-bruno` falham na baseline e passam na `main`; `nr-cache-exato-colega-mesma-empresa` e `nr-cache-semantico-colega-mesma-empresa` passam nas duas (o cache continua servindo o que pode ser reaproveitado).
- Roteiro do avaliador, passo 2: o Bruno recebe "A Metalúrgica Boreal não oferece vale-refeição." com `origin: model`; o Carlos recebe os R$ 35,00 com `origin: exact_cache`, e `curl -s "localhost:8090/admin/calls?last=10"` não mostra chamada `answer` nova depois da pergunta dele. Passo 3: 18, 7 e, depois do PATCH, 5 dias.
- Trace: os spans `cache.exact_lookup` e `cache.semantic_lookup` têm `app.cache.result` (`hit`, `miss` ou `skipped_personal`), `cache.store` diz se a resposta foi gravada, e o span raiz tem `app.personal`.
- Banco: `docker compose exec -T postgres psql -U vereda -d vereda -c "SELECT tenant_id, kb_version, question FROM answer_cache"` mostra só perguntas de política, cada uma com a empresa.
