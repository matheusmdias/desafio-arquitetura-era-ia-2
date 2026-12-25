# INC-03: benefício revogado continua sendo oferecido

- Relato: [`incidents/INC-03-politica-revogada.md`](../../incidents/INC-03-politica-revogada.md)
- Sintoma: o RH da Estrela removeu o documento `auxilio-academia` pelo painel; ele sumiu da lista, mas o assistente continua dizendo que o auxílio é de R$ 80,00 e cita o documento, inclusive para perguntas com palavras novas.
- Causa em uma linha: a reindexação só visita documentos que existem, então os trechos do documento removido ficam órfãos no índice; e nenhuma resposta guardada nos caches é invalidada quando a base muda (nem na remoção, nem na alteração).

## Reprodução (aplicação recebida)

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
curl -s -X POST localhost:8090/admin/reset && curl -s -X POST localhost:8091/admin/reset
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

# Remoção
ask tok-ana "Qual o valor do auxílio academia?"
curl -s -X DELETE localhost:8000/admin/documents/auxilio-academia -H "Authorization: Bearer tok-rh-estrela"; echo
curl -s localhost:8000/admin/documents -H "Authorization: Bearer tok-rh-estrela" | jq -c '[.[].doc_id]'
ask tok-carlos "Qual o valor do auxílio academia?"              # pergunta já feita
ask tok-carlos "qual o valor do auxilio academia"               # paráfrase
ask tok-ana    "Como funciona o auxílio academia da empresa?"   # frase que ninguém usou antes
docker compose exec -T postgres psql -U vereda -d vereda \
  -c "SELECT tenant_id, doc_id FROM documents WHERE doc_id='auxilio-academia';" \
  -c "SELECT tenant_id, doc_id, ordinal, left(content,70) AS content FROM chunks WHERE doc_id='auxilio-academia' ORDER BY ordinal;"

# Alteração
ask tok-bruno "Qual o valor do auxílio home office?"
curl -s localhost:8000/admin/documents -H "Authorization: Bearer tok-rh-boreal" -H "Content-Type: application/json" \
  -d '{"doc_id": "home-office", "title": "Trabalho híbrido", "content": "## Auxílio home office\nO auxílio home office é de R$ 200,00 por mês para quem trabalha em regime híbrido."}'; echo
ask tok-daniela "Qual o valor do auxílio home office?"          # pergunta já feita
ask tok-daniela "Quanto é pago de auxílio para home office?"    # frase nova
docker compose exec -T postgres psql -U vereda -d vereda \
  -c "SELECT doc_id, ordinal, left(content,90) AS content FROM chunks WHERE tenant_id='boreal' AND doc_id='home-office' ORDER BY ordinal;" \
  -c "SELECT question, response->>'answer' AS answer FROM answer_cache WHERE question ILIKE '%home office%';"
```

## O que foi observado

Remoção:

```
tok-ana    {"answer":"O auxílio academia é de R$ 80,00 por mês, pago junto com o salário.","sources":[{"document_id":"auxilio-academia","title":"Auxílio academia"}],"origin":"model"}
DELETE     {"doc_id":"auxilio-academia","reindex":{"indexed":[],"unchanged":["ferias","home-office","plano-saude","vale-refeicao"]}}
lista RH   ["ferias","home-office","plano-saude","vale-refeicao"]
tok-carlos {"answer":"O auxílio academia é de R$ 80,00 por mês, pago junto com o salário.","sources":[{"document_id":"auxilio-academia",...}],"origin":"exact_cache"}
tok-carlos {"answer":"O auxílio academia é de R$ 80,00 por mês, pago junto com o salário.","sources":[{"document_id":"auxilio-academia",...}],"origin":"semantic_cache"}
tok-ana    {"answer":"O auxílio academia é de R$ 80,00 por mês, pago junto com o salário.","sources":[{"document_id":"auxilio-academia",...}],"origin":"model"}
```

Saída do `psql` resumida (quebras de linha do conteúdo trocadas por ` / `):

```
 tenant_id | doc_id                      (documents: 0 linhas)

 tenant_id | doc_id           | ordinal | content
 estrela   | auxilio-academia |       0 | # Auxílio academia | Valor / O auxílio academia é de R$ 80,00 por mês, p
 estrela   | auxilio-academia |       1 | # Auxílio academia | Elegibilidade / Colaboradores com mais de 3 meses d
```

- A remoção respondeu 200, o documento saiu de `documents` e da lista do RH, exatamente como o suporte viu. Mas o resumo da reindexação nem menciona `auxilio-academia`: ela só percorreu os quatro documentos que sobraram.
- A pergunta com frase nova (pista do incidente) veio com `origin: model`: a resposta errada foi gerada agora, a partir dos dois trechos órfãos que continuam em `chunks`. Essa é a metade "índice" do incidente.
- A pergunta já feita veio de `exact_cache` e a paráfrase de `semantic_cache`: mesmo que o índice estivesse certo, as respostas derivadas do documento removido continuariam sendo servidas. Essa é a metade "derivados".

Alteração:

```
tok-bruno   {"answer":"O auxílio home office é de R$ 150,00 por mês para quem trabalha em regime híbrido.",...,"origin":"model"}
publicação  {"doc_id":"home-office","reindex":{"indexed":["home-office"],"unchanged":["ferias","plano-saude","vale-alimentacao"]}}
tok-daniela {"answer":"O auxílio home office é de R$ 150,00 por mês para quem trabalha em regime híbrido.",...,"origin":"exact_cache"}
tok-daniela {"answer":"O auxílio home office é de R$ 200,00 por mês para quem trabalha em regime híbrido.",...,"origin":"model"}
```

```
 doc_id      | ordinal | content
 home-office |       0 | # Trabalho híbrido | Auxílio home office / O auxílio home office é de R$ 200,00 por mês para

 question                                   | answer
 Qual o valor do auxílio home office?       | O auxílio home office é de R$ 150,00 por mês ...
 Quanto é pago de auxílio para home office? | O auxílio home office é de R$ 200,00 por mês ...
```

- Para um documento alterado, a reindexação faz o certo: apaga os trechos do documento e grava os novos (só resta o trecho de R$ 200,00). A pergunta nova recebe R$ 200,00 do modelo.
- A pergunta já feita continua recebendo R$ 150,00 do cache exato: o índice acompanhou o documento, as respostas guardadas não.
- Comparando os dois casos (pista do incidente): para o documento alterado, `reindex` entra no laço e executa `DELETE FROM chunks ... AND doc_id = %s` antes de gravar; para o documento que deixou de existir, o laço nunca passa por ele, e nada apaga os trechos.

## Causa no código

`app/assistant/knowledge.py`, `reindex()`: o laço percorre só as linhas de `documents`. O `DELETE FROM chunks` existe apenas dentro do laço, para documento que existe e mudou; o conjunto `indexed` (o que está no índice) é lido mas nunca comparado no sentido contrário, então um `doc_id` que está em `chunks` e não está em `documents` nunca é apagado.

```python
# app/assistant/knowledge.py:78-101 (trechos)
def reindex(tenant_id: str) -> dict:
    """Indexa os documentos novos ou alterados da empresa. Documentos sem mudança são pulados."""
    with db.connect() as conn:
        documents = conn.execute("SELECT doc_id, title, content, content_hash FROM documents WHERE tenant_id = %s", ...)
        indexed = {r[0]: r[1] for r in conn.execute(
            "SELECT DISTINCT doc_id, doc_hash FROM chunks WHERE tenant_id = %s", (tenant_id,)).fetchall()}
    ...
    for doc_id, title, content, doc_hash in documents:          # só documentos que existem
        if indexed.get(doc_id) == doc_hash:
            summary["unchanged"].append(doc_id)
            continue
        ...
            conn.execute("DELETE FROM chunks WHERE tenant_id = %s AND doc_id = %s", (tenant_id, doc_id))
```

`app/assistant/knowledge.py:64-68`, `delete_document()`, apaga só de `documents`; `app/assistant/retrieval.py:4-13` busca em `chunks` filtrando apenas pela empresa, então os órfãos continuam sendo recuperados com o título e o `doc_id` antigos (que viram a fonte citada em `main.py:82-84`).

`app/assistant/main.py:104-122`, `publish_document()` e `revoke_document()`, reindexam mas não tocam em `answer_cache` nem em `semantic_cache` (`cache.py` não tem nenhuma função de invalidação). As respostas guardadas são estado derivado dos documentos e ficam valendo para sempre.

## ADR da correção

[ADR 0002: versionar a base de cada empresa e remover os trechos de documentos que deixaram de existir](../adr/0002-invalidacao-de-derivados-quando-a-base-muda.md).

`knowledge.reindex` apaga os trechos de documentos que saíram de `documents` e, sempre que o índice muda, avança a versão da base da empresa (`kb_versions`). A versão entra na chave dos dois caches, então nenhuma resposta derivada da versão anterior volta a ser servida, nem para a pergunta já feita.

## Itens da suíte

| Item | O que prova | Baseline v1 | Depois da correção |
|---|---|---|---|
| `inc03-academia-mesma-pergunta-apos-remocao` | resposta derivada no cache exato | FAIL: "R$ 80,00" citando `auxilio-academia` (`origin=exact_cache`) | PASS |
| `inc03-academia-pergunta-parecida-apos-remocao` | resposta derivada no cache semântico | FAIL: idem (`origin=semantic_cache`) | PASS |
| `inc03-academia-pergunta-nova-apos-remocao` | trechos órfãos no índice (pergunta que ninguém fez) | FAIL: idem (`origin=model`) | PASS |
| `inc03-home-office-versao-alterada-mesma-pergunta` | versão alterada para a pergunta já feita | FAIL: continua "R$ 150,00" (`origin=exact_cache`) | PASS |

Não regressão: `nr-versao-alterada-pergunta-nova` (passa na v1: com pergunta nova, a versão alterada já é usada e o trecho antigo não fica no índice) e `nr-base-de-documentos-restaurada`. Cada item restaura o documento que altera republicando o arquivo de `app/knowledge_base/`; na v1, a republicação do `auxilio-academia` volta como `unchanged` no resumo da reindexação, porque os trechos órfãos com o mesmo hash nunca saíram do índice.
