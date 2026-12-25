# 0002. Versionar a base de cada empresa e remover os trechos de documentos que deixaram de existir

- Status: aceita
- Data: 2026-12-25
- Nível: software (fica dentro da aplicação: a reindexação em `knowledge.py` e a chave do cache em `cache.py`)
- Incidente: [INC-03](../incidents/INC-03.md)

## Contexto

O RH da Estrela removeu o `auxilio-academia`, o documento sumiu da lista, mas o assistente continuou dizendo que o auxílio era de R$ 80,00 e citando o documento. Na aplicação recebida:

- `reindex()` percorria só as linhas de `documents`. O documento removido nunca era visitado, e os dois trechos dele ficaram órfãos em `chunks`: uma pergunta que ninguém tinha feito ("Como funciona o auxílio academia da empresa?") recebia R$ 80,00 com `origin: model`.
- As respostas guardadas nunca eram invalidadas: a pergunta já feita vinha do cache exato e uma paráfrase do semântico. O mesmo acontecia com documento alterado: o índice passava a ter só o trecho de R$ 200,00 do `home-office`, mas a pergunta já feita continuava recebendo R$ 150,00 do cache.

O índice e as respostas guardadas são estado derivado dos documentos. Os dois precisam mudar quando a base muda, inclusive no caso esquecido, a remoção.

## Opções consideradas

1. Apagar os trechos órfãos e dar prazo de validade (TTL) às respostas do cache. A resposta errada continua sendo servida até expirar, e o requisito é que nenhuma resposta cite o documento removido depois da remoção.
2. Apagar os trechos órfãos e, do cache, só as respostas que citam o documento alterado ou removido. Não cobre o "Não encontrei" guardado antes de um documento novo existir, nem a resposta que muda porque um trecho novo passa a ser o mais relevante; e exige manter um índice reverso de fontes.
3. Apagar todo o cache da empresa a cada publicação ou remoção. Simples, mas uma pergunta em andamento durante a publicação grava, depois da limpeza, uma resposta calculada com a base antiga.
4. Apagar os trechos órfãos e versionar a base de cada empresa: a versão entra na chave do cache e avança a cada mudança no índice.

## Decisão

Opção 4.

- `reindex()` deixa o índice igual aos documentos: indexa os novos e alterados (apagando e regravando os trechos do documento numa transação), pula os sem mudança e apaga os trechos cujo `doc_id` não está mais em `documents` (`removed` no resumo da reindexação).
- Se o índice mudou (algo indexado ou removido), a versão da base da empresa avança em `kb_versions` e as entradas de versões anteriores são apagadas (só para liberar espaço: elas já não são encontradas). Republicar um documento igual não muda nada e preserva o cache.
- O `/ask` lê a versão da base antes de tudo; ela entra na chave do cache exato e no filtro do semântico (ADR 0001). Uma pergunta em andamento durante uma publicação grava a resposta na versão antiga, que nunca mais é servida.
- Como a invalidação é feita pela reindexação, todo caminho que muda o índice (publicação, remoção, carga inicial) invalida as respostas derivadas.

## Consequências

- Depois da remoção, nenhuma resposta cita o documento nem repete o seu conteúdo, seja a pergunta nova ou já feita.
- Depois de uma alteração, as respostas usam a versão nova, inclusive para perguntas já feitas; não sobra trecho velho no índice.
- Não é preciso saber quais respostas dependiam de qual documento.
- Qualquer mudança em um documento invalida todas as respostas guardadas da empresa: depois de uma publicação, as próximas perguntas vão ao modelo. Publicações são raras perto do volume de perguntas, e o cache de prompt do provider (ADR 0003) barateia essas chamadas.
- Cada `/ask` faz uma consulta a mais (a versão da base).

## Evidência

- Suíte: `inc03-academia-mesma-pergunta-apos-remocao` (cache exato), `inc03-academia-pergunta-parecida-apos-remocao` (cache semântico), `inc03-academia-pergunta-nova-apos-remocao` (índice) e `inc03-home-office-versao-alterada-mesma-pergunta` falham na baseline e passam na `main`; `nr-versao-alterada-pergunta-nova` e `nr-base-de-documentos-restaurada` passam nas duas.
- Roteiro do avaliador, passo 4: a remoção responde `"removed": ["auxilio-academia"], "kb_version": 2`; as duas perguntas sobre o auxílio recebem "Não encontrei essa informação nos documentos da sua empresa." com `origin: model`; depois da nova versão do `home-office`, a Daniela recebe R$ 200,00.
- Banco, depois da remoção: `docker compose exec -T postgres psql -U vereda -d vereda -c "SELECT count(*) FROM chunks WHERE doc_id = 'auxilio-academia'"` devolve 0, e `SELECT * FROM kb_versions` mostra a versão da empresa avançando.
- Trace: o span `admin.delete_document` traz `app.reindex.removed` e `app.reindex.kb_version`; o span raiz de cada `/ask` traz `app.kb_version`.
