import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from opentelemetry import trace

from . import cache, config, db, guard, hr, knowledge, llm, retrieval, telemetry
from .prompt import build_messages
from .schemas import AskRequest, AskResponse, DocumentRequest
from .telemetry import tracer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    telemetry.setup()
    db.init()
    knowledge.seed()
    yield


app = FastAPI(title="Vereda RH - assistente", lifespan=lifespan)


def require_tenant(tenant_id: str | None) -> str:
    if not tenant_id:
        raise HTTPException(status_code=401, detail="tenant não identificado")
    return tenant_id


def require_hr(role: str | None) -> None:
    if role != "hr":
        raise HTTPException(status_code=403, detail="apenas o RH da empresa pode gerenciar documentos")


def parse_model_output(text: str) -> tuple[str, list[str]]:
    try:
        data = json.loads(text)
        return str(data["answer"]), [str(s) for s in data.get("sources", [])]
    except (ValueError, KeyError, TypeError):
        return text, []


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/ask", response_model=AskResponse)
def ask(body: AskRequest,
        x_tenant_id: str | None = Header(default=None),
        x_employee_id: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    question = body.question

    with tracer.start_as_current_span("ask") as span:
        span.set_attribute("app.tenant_id", tenant_id)
        span.set_attribute("app.employee_id", x_employee_id or "")
        if config.CAPTURE_CONTENT:
            span.set_attribute("app.question", question)
        response, origin = answer_question(tenant_id, x_employee_id, question)
        span.set_attribute("app.origin", origin)
        if config.CAPTURE_CONTENT:
            span.set_attribute("app.answer", response["answer"])
        return {**response, "origin": origin}


def answer_question(tenant_id: str, employee_id: str | None, question: str) -> tuple[dict, str]:
    """O fluxo do /ask, um span por etapa: cache exato, embedding, cache semântico, RH, busca, política de
    conteúdo no contexto, modelo, política de conteúdo na saída e gravação no cache."""
    # A resposta a uma pergunta pessoal é montada com os dados do hr-fake de quem perguntou, naquele
    # momento: não é reaproveitável por outra pessoa nem depois de o RH mudar o dado. Ela não é
    # procurada nem gravada em cache nenhum (ADR 0001).
    personal = bool(employee_id) and hr.is_personal(question)
    # A versão da base é lida antes de tudo: se o RH mudar a base durante a pergunta, a resposta é
    # gravada na versão antiga e nunca é servida (ADR 0002).
    kb_version = knowledge.current_version(tenant_id)
    root = trace.get_current_span()
    root.set_attribute("app.personal", personal)
    root.set_attribute("app.kb_version", kb_version)

    with tracer.start_as_current_span("cache.exact_lookup") as span:
        cached = None if personal else cache.get_exact(tenant_id, kb_version, question)
        span.set_attribute("app.cache.result", lookup_result(personal, cached))
    if cached is not None:
        return cached, "exact_cache"

    embedding = llm.embed([question])[0]
    with tracer.start_as_current_span("cache.semantic_lookup") as span:
        semantic = None if personal else cache.get_semantic(tenant_id, kb_version, embedding)
        span.set_attribute("app.cache.result", lookup_result(personal, semantic))
        if semantic is not None:
            span.set_attribute("app.cache.similarity", semantic[1])
    if semantic is not None:
        return semantic[0], "semantic_cache"

    employee = None
    if personal:
        with tracer.start_as_current_span("hr.get_employee") as span:
            employee = hr.get_employee(tenant_id, employee_id)
            span.set_attribute("app.hr.found", employee is not None)

    with tracer.start_as_current_span("retrieval.search") as span:
        chunks = retrieval.search(tenant_id, embedding)
        span.set_attribute("app.retrieval.top_k", config.RETRIEVAL_TOP_K)
        span.set_attribute("app.retrieval.doc_ids", [c["doc_id"] for c in chunks])

    # Defesa do INC-05 fora do modelo (ADR 0004): trecho que viole a política de conteúdo (publicado
    # antes de ela existir) não chega ao modelo, e resposta que viole não chega ao colaborador nem ao cache.
    with tracer.start_as_current_span("guard.context") as span:
        chunks, dropped = guard.filter_chunks(chunks)
        span.set_attribute("app.guard.dropped_chunks", len(dropped))
        if dropped:
            span.set_attribute("app.guard.dropped_doc_ids", [c["doc_id"] for c, _ in dropped])
            span.set_attribute("app.guard.rules", sorted({v.rule for _, found in dropped for v in found}))

    messages = build_messages(tenant_id, question, chunks, employee)
    text, _ = llm.chat(messages)
    answer, cited = parse_model_output(text)

    with tracer.start_as_current_span("guard.output") as span:
        blocked = guard.text_violations(answer)
        span.set_attribute("app.guard.blocked", bool(blocked))
        if blocked:
            span.set_attribute("app.guard.rules", sorted({v.rule for v in blocked}))
            answer, cited = guard.SAFE_ANSWER, []

    titles = {c["doc_id"]: c["title"] for c in chunks}
    sources = [{"document_id": doc_id, "title": titles[doc_id]} for doc_id in dict.fromkeys(cited) if doc_id in titles]
    response = {"answer": answer, "sources": sources}

    with tracer.start_as_current_span("cache.store") as span:
        span.set_attribute("app.cache.result",
                           "skipped_personal" if personal else "skipped_blocked" if blocked else "stored")
        if not personal and not blocked:
            cache.put_exact(tenant_id, kb_version, question, response)
            cache.put_semantic(tenant_id, kb_version, question, embedding, response)
    return response, "model"


def lookup_result(personal: bool, found) -> str:
    if personal:
        return "skipped_personal"
    return "hit" if found is not None else "miss"


@app.get("/admin/documents")
def list_documents(x_tenant_id: str | None = Header(default=None), x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    return knowledge.list_documents(tenant_id)


@app.post("/admin/documents")
def publish_document(body: DocumentRequest,
                     x_tenant_id: str | None = Header(default=None),
                     x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    with tracer.start_as_current_span("admin.publish_document") as span:
        span.set_attribute("app.tenant_id", tenant_id)
        span.set_attribute("app.doc_id", body.doc_id)
        # Defesa do INC-05 na publicação (ADR 0004): o documento hostil não entra na base. Os trechos
        # recusados vão só na resposta ao RH, nunca no trace.
        violations = guard.document_violations(body.title, body.content)
        span.set_attribute("app.guard.rejected", bool(violations))
        if violations:
            span.set_attribute("app.guard.rules", sorted({v.rule for v in violations}))
        else:
            knowledge.upsert_document(tenant_id, body.doc_id, body.title, body.content)
            summary = knowledge.reindex(tenant_id)
            record_reindex(span, summary)
    if violations:
        raise HTTPException(status_code=422, detail={
            "message": "documento recusado pela política de conteúdo da base de conhecimento",
            "violations": [v.as_dict() for v in violations]})
    return {"doc_id": body.doc_id, "reindex": summary}


@app.delete("/admin/documents/{doc_id}")
def revoke_document(doc_id: str,
                    x_tenant_id: str | None = Header(default=None),
                    x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    with tracer.start_as_current_span("admin.delete_document") as span:
        span.set_attribute("app.tenant_id", tenant_id)
        span.set_attribute("app.doc_id", doc_id)
        if not knowledge.delete_document(tenant_id, doc_id):
            raise HTTPException(status_code=404, detail="documento não encontrado")
        summary = knowledge.reindex(tenant_id)
        record_reindex(span, summary)
        return {"doc_id": doc_id, "reindex": summary}


def record_reindex(span, summary: dict) -> None:
    for key, value in summary.items():
        span.set_attribute(f"app.reindex.{key}", value)
