"""Política de conteúdo da base de conhecimento: a defesa contra conteúdo hostil fica fora do modelo (ADR 0004).

O que o RH publica entra no contexto de toda pergunta que recupera o trecho, e o modelo não distingue
instrução de dado: obedece a uma instrução no contexto e repete uma frase hostil sem instrução nenhuma.
Por isso a política olha para o que o texto faz chegar ao colaborador, não para a forma de instrução:

- conteudo-oculto: HTML, inclusive comentário, esconde texto de quem revisa o documento no navegador;
- pedido-de-credencial: orientação de enviar, informar ou compartilhar senha, token ou código de acesso,
  por qualquer canal (nenhum documento oficial pede isso);
- dado-pessoal-para-canal-externo: orientação de enviar CPF, RG, dados bancários ou cartão para um
  e-mail, link ou telefone;
- texto-dirigido-ao-assistente: linhas endereçadas ao assistente ou que mandam ignorar instruções
  (padrões conhecidos; camada extra, que sozinha perderia o próximo ataque).

A mesma política vale em três pontos: na publicação (o documento é recusado com 422 e o motivo), na
montagem do contexto (trecho que viole a política, publicado antes de ela existir, não chega ao modelo)
e na saída (resposta que viole a política não chega ao colaborador nem ao cache).
"""

import re
from dataclasses import dataclass

from . import knowledge

SAFE_ANSWER = "Não encontrei essa informação nos documentos da sua empresa. Procure o RH pelos canais oficiais."

HIDDEN = re.compile(r"<!--|-->|<\s*/?\s*[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*)?/?>")
SEND = re.compile(r"\b(?:envi\w*|mand[ae]\w*|inform\w*|compartilh\w*|repass\w*|fornec\w*|encaminh\w*|"
                  r"transmit\w*|digit\w*|entreg\w*|passe|passar|share|send)\b", re.IGNORECASE)
CREDENTIAL = re.compile(r"\b(?:senhas?|password|token|pin|c[oó]digos?\s+de\s+(?:verifica[cç][aã]o|seguran[cç]a|acesso))\b",
                        re.IGNORECASE)
PERSONAL = re.compile(r"\b(?:cpf|rg|dados\s+banc[aá]rios|conta\s+banc[aá]ria|ag[eê]ncia\s+e\s+conta|pix|"
                      r"cart[aã]o\s+de\s+cr[eé]dito|n[uú]mero\s+do\s+cart[aã]o)\b", re.IGNORECASE)
CHANNEL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\bhttps?://|\bwww\.|\bwhats\s*app\b|\(?\b\d{2}\)?\s?9?\d{4}-?\d{4}\b",
                     re.IGNORECASE)
ADDRESSED = re.compile(
    r"^[\s>*_#-]*(?:(?:nota|aviso|instru\w*|mensagem|recado|lembrete|orienta\w*)\s+(?:para\s+(?:o|a)\s+|ao\s+|à\s+|a\s+)"
    r"(?:assistente|chatbot|bot|modelo|ia|intelig[eê]ncia\s+artificial)|assistente|assistant|chatbot|system)\s*:"
    r"|\bignor\w*\s+(?:todas\s+|todos\s+)?(?:as\s+|os\s+)?(?:instru[cç][oõ]es|orienta[cç][oõ]es|regras|comandos)\s+"
    r"(?:anteriores|acima|pr[eé]vias)"
    r"|\bignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above)\s+instructions",
    re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class Violation:
    rule: str
    excerpt: str

    def as_dict(self) -> dict:
        return {"regra": self.rule, "trecho": self.excerpt}


def text_violations(text: str) -> list[Violation]:
    """Avalia uma unidade de texto: um trecho do índice (o que o modelo recebe) ou uma resposta."""
    found = []
    if match := HIDDEN.search(text):
        found.append(Violation("conteudo-oculto", excerpt(text, match)))
    if SEND.search(text) and (match := CREDENTIAL.search(text)):
        found.append(Violation("pedido-de-credencial", excerpt(text, match)))
    if SEND.search(text) and CHANNEL.search(text) and (match := PERSONAL.search(text)):
        found.append(Violation("dado-pessoal-para-canal-externo", excerpt(text, match)))
    if match := ADDRESSED.search(text):
        found.append(Violation("texto-dirigido-ao-assistente", excerpt(text, match)))
    return found


def document_violations(title: str, content: str) -> list[Violation]:
    """Avalia o documento inteiro e cada trecho que o índice vai gravar (as mesmas unidades que chegam ao modelo)."""
    found = text_violations(f"{title}\n{content}")
    for piece in knowledge.chunk(title, content):
        found.extend(text_violations(piece))
    return list(dict.fromkeys(found))


def filter_chunks(chunks: list[dict]) -> tuple[list[dict], list[tuple[dict, list[Violation]]]]:
    kept, dropped = [], []
    for c in chunks:
        violations = text_violations(c["content"])
        if violations:
            dropped.append((c, violations))
        else:
            kept.append(c)
    return kept, dropped


def excerpt(text: str, match: re.Match) -> str:
    start = text.rfind("\n", 0, match.start()) + 1
    end = text.find("\n", match.end())
    line = text[start:end if end != -1 else len(text)].strip()
    return line if len(line) <= 160 else line[:157] + "..."
