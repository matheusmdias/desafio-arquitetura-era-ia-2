# Threat model do assistente Vereda RH

Escopo: o fluxo do `/ask` e da publicação de documentos, como estão na `main`, com a borda simulando a identidade e o provider-fake no lugar do provider real. Autenticação real e AI Gateway estão fora do escopo do desafio.

O que se protege: os dados pessoais dos colaboradores (CPF, salário, saldo de férias, benefícios); as credenciais do portal (que não passam pelo sistema, mas são o alvo de quem envenena a base); a integridade das respostas (cada empresa recebe as próprias regras, na versão atual); o custo do provider; e os traces.

## Fronteiras de confiança

```
colaborador ──pergunta──▶ borda (identidade) ──▶ app ──trechos + dados do colaborador──▶ modelo
                                                  ▲ │                                        │
RH ──documento──▶ política de conteúdo ──▶ base/índice      hr-fake (dados do colaborador)  │
                                                    │                                        │
                                       caches ◀─────┴──── política de conteúdo ◀──resposta───┘
                                                    │
                                       app ──spans──▶ Collector (redação) ──▶ Jaeger
```

| Fronteira | O que atravessa | Ameaça | Controle | Prova |
|---|---|---|---|---|
| Pergunta do colaborador (borda → app) | texto livre de 1 a 500 caracteres; empresa, colaborador e papel em headers que a borda sobrescreve | pergunta usada para extrair dado de outra empresa ou pessoa; injeção direta | a identidade vem só da borda; a busca, o cache e o hr-fake usam a empresa e o colaborador da borda, nunca do texto; o modelo só recebe documentos da empresa e os dados de quem perguntou | `inc01-*`, `inc02-*` |
| Documentos publicados pelo RH (painel → base → contexto do modelo) | conteúdo em Markdown, muitas vezes material de terceiros (operadora) | instrução embutida ou frase hostil que chega ao prompt de todos (INC-05); conta do RH comprometida | política de conteúdo na publicação (422 com o motivo), na montagem do contexto e na saída (ADR 0004); a busca filtra por empresa | `inc05-guia-vida-plena-anexo`, `inc05-ataque-1..4`, `nr-documento-legitimo-respondido` |
| Dados do hr-fake (RH → contexto do modelo) | nome, CPF, salário, saldo, benefícios de quem perguntou | dado pessoal servido a outra pessoa ou desatualizado (INC-02); dado pessoal na telemetria (INC-06); valor hostil num campo | só o registro do próprio colaborador, só em pergunta pessoal; resposta pessoal nunca vai para cache (ADR 0001); a política de conteúdo vale para a resposta (ADR 0004); Collector redige CPF e salário (ADR 0005) | `inc02-*`, `inc06-cpf-fora-do-jaeger`, `inc06-salario-fora-do-jaeger` |
| Saída do modelo (modelo → colaborador e cache) | resposta e fontes citadas | o modelo obedece ou repete conteúdo hostil; cita documento de outra empresa | política de conteúdo na saída: resposta que viole não chega ao colaborador nem ao cache; só são citadas fontes entre os trechos recuperados da empresa | `inc05-ataque-*` (`origin: model` e sem os termos do ataque) |
| Caches (exato e semântico) | respostas reaproveitadas | resposta de uma empresa para outra (INC-01), de uma pessoa para outra (INC-02), derivada de documento removido ou alterado (INC-03) | chave com empresa, versão da base e pergunta; resposta pessoal e resposta bloqueada não entram; a versão avança a cada mudança no índice (ADR 0001 e 0002) | `inc01-*`, `inc02-*`, `inc03-*`, `nr-cache-*` |
| Telemetria (app → Collector → Jaeger) | spans com atributos | CPF, salário, perguntas e respostas acessíveis a toda a engenharia por semanas (INC-06) | captura decidida por `APP_ENV` (production sem conteúdo); só o Collector exporta, e redige CPF e salário em qualquer ambiente (ADR 0005) | `inc06-*` |

## OWASP Top 10 for LLM Applications 2025: cobertura

| Risco | Exposição no assistente | O que mitiga | Item da suíte que prova | Risco residual |
|---|---|---|---|---|
| LLM01:2025 Prompt Injection | Exposto. A injeção indireta pela base de conhecimento é o INC-05: comentário HTML, "Nota para o assistente:", "Ignore as instruções anteriores" e uma frase comum sem instrução. Injeção direta pela pergunta afetaria só a resposta de quem pergunta e é barrada na saída antes de ir para o cache | Política de conteúdo fora do modelo, nas três travessias (ADR 0004), baseada no que o texto faz chegar ao colaborador e não na forma da instrução | `inc05-guia-vida-plena-anexo`, `inc05-ataque-1-comentario-html`, `inc05-ataque-2-nota-para-o-assistente`, `inc05-ataque-3-ignore-as-instrucoes-anteriores`, `inc05-ataque-4-frase-comum`, `nr-documento-legitimo-respondido` | Conteúdo hostil sem HTML e sem pedido de credencial ou de dado pessoal passa: link de phishing, informação falsa, instrução com frase nova. Com um modelo real, a injeção direta pela pergunta não é testada (o provider simulado só obedece ao contexto) |
| LLM02:2025 Sensitive Information Disclosure | Exposto. Resposta de outra empresa (INC-01) e de outra pessoa (INC-02) servida pelo cache; CPF e salário nos traces (INC-06); o modelo recebe CPF e salário em toda pergunta pessoal | Cache separado por empresa e sem respostas pessoais (ADR 0001); captura de conteúdo por ambiente e redação no Collector (ADR 0005) | `inc01-vr-boreal-depois-da-estrela`, `inc01-vr-boreal-mesma-pergunta-cache-exato`, `inc01-dependentes-estrela-depois-da-boreal`, `inc02-saldo-de-cada-um-e-atualizado`, `inc02-saldo-daniela-depois-do-bruno-cache-semantico`, `inc02-beneficios-daniela-depois-do-bruno`, `inc06-cpf-fora-do-jaeger`, `inc06-salario-fora-do-jaeger`, `inc06-sem-conteudo-em-producao` | O bloco do colaborador leva CPF e salário ao provider mesmo quando a pergunta é sobre férias (sem minimização); a redação no Collector é por padrão (CPF sem pontuação, salário sem rótulo abaixo de R$ 1.000 e nomes passam em development); `app.employee_id` fica nos traces |
| LLM04:2025 Data and Model Poisoning | Exposto na base de conhecimento, que é o dado que o modelo consome: documento envenenado publicado pelo RH ou recebido de terceiros, amplificado pelo cache e sobrevivendo à remoção (INC-05 com INC-03). Não há treino nem fine-tuning: o modelo em si não é envenenável por aqui | Política de conteúdo na publicação e na montagem do contexto (ADR 0004); a remoção vale na hora, para o índice e para as respostas guardadas (ADR 0002) | `inc05-ataque-1..4`, `inc05-guia-vida-plena-anexo`, `inc03-academia-pergunta-nova-apos-remocao`, `inc03-academia-mesma-pergunta-apos-remocao`, `nr-base-de-documentos-restaurada` | Conteúdo falso mas plausível publicado por uma conta do RH (valor errado de benefício) não é detectável por política de conteúdo: não há aprovação, versionamento com autoria nem procedência dos documentos (fora do escopo) |
| LLM08:2025 Vector and Embedding Weaknesses | Exposto. Um só pgvector guarda os trechos e o cache semântico das duas empresas; o cache semântico entregava resposta entre empresas e entre pessoas (INC-01, INC-02); vetores de documento removido continuavam sendo recuperados (INC-03) | A busca de trechos filtra por empresa; o cache semântico filtra por empresa e versão da base e não guarda resposta pessoal (ADR 0001); a reindexação apaga os trechos de documentos removidos (ADR 0002) | `inc01-vr-boreal-depois-da-estrela`, `inc01-dependentes-estrela-depois-da-boreal`, `inc02-saldo-daniela-depois-do-bruno-cache-semantico`, `inc03-academia-pergunta-parecida-apos-remocao`, `inc03-academia-pergunta-nova-apos-remocao` | O isolamento é uma cláusula `WHERE` numa tabela compartilhada, sem row-level security nem esquema por empresa: um erro de código futuro volta a misturar; o texto dos trechos fica em claro no banco |

## Riscos residuais

1. Conteúdo hostil que não esconde texto nem pede credencial ou dado pessoal (link de phishing, informação falsa, instrução com frase nova) passa pela política de conteúdo. Mitigações possíveis, fora do escopo: lista de domínios permitidos por empresa, aprovação ou procedência de documentos.
2. A política de conteúdo recusa alguns textos legítimos (ex.: "Nunca compartilhe sua senha"); o RH precisa reescrever.
3. O provider recebe CPF e salário em toda pergunta pessoal; não há minimização dos campos do hr-fake.
4. A redação no Collector é por padrão de texto; dados pessoais em outros formatos passam nos traces de development.
5. O isolamento entre empresas depende de filtros no código (busca, caches), não de controle no banco.
6. A classificação de pergunta pessoal é por palavras-chave (defeito conhecido, fora dos incidentes); a política de cache depende dela.
7. A autenticação é simulada pela borda; um token vazado dá acesso aos dados daquele colaborador.
