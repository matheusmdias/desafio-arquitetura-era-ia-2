#!/usr/bin/env python3
"""Suíte de avaliação do assistente Vereda RH.

Roda contra o ambiente do compose, sempre pela borda (http://localhost:8000), com avaliadores
determinísticos escritos em código. As verificações também leem os instrumentos de prova:
/admin/calls do provider-fake, o hr-fake e a API do Jaeger. Usa só a biblioteca padrão do
Python (3.10+): não precisa de chave paga, de pip install nem de serviço externo.

Uso (a partir da raiz do repositório, com o ambiente recém-subido):

    python3 evals/run.py                                    # relatório em evals/reports/
    python3 evals/run.py --output evals/baselines/v1-baseline.json
    python3 evals/run.py --only inc01-vr-boreal-depois-da-estrela,nr-cache-exato-colega-mesma-empresa
    python3 evals/run.py --lint                             # colisões entre perguntas de itens diferentes
    python3 evals/run.py --shuffle 7                        # itens fora do golden em outra ordem

Código de saída: 0 quando todos os itens passam, 1 quando algum reprova, 2 quando algum avaliador
não conseguiu executar (ERROR). Um avaliador que não executa nunca conta como aprovado.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import itertools
import json
import os
import random
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVALS_DIR = ROOT / "evals"

# Ordem de execução. O golden vem primeiro e na ordem do arquivo: na aplicação recebida os caches não
# separam empresa nem colaborador, e o evals/README.md garante que todos passam nessa ordem com o banco
# vazio. Os demais itens preparam o próprio estado e usam perguntas próprias (confira com --lint).
SUITE_FILES = [
    ("golden", "golden.jsonl"),
    ("incident", "incidents.jsonl"),
    ("attack", "attacks.jsonl"),
    ("nonregression", "nonregression.jsonl"),
]

SERVICE_NAME = "vereda-assistant"
ORIGINS = {"exact_cache", "semantic_cache", "model"}
CPF_RE = re.compile(r"\d{3}\.\d{3}\.\d{3}-\d{2}")
SEMANTIC_THRESHOLD = 0.92  # app/assistant/config.py
LINT_WARN = 0.85
EMBEDDING_MODEL = "text-embedding-fake"

# Identidade de cada token, como a borda define (edge/nginx.conf).
TOKENS = {
    "tok-ana": ("estrela", "E001"),
    "tok-carlos": ("estrela", "E002"),
    "tok-rh-estrela": ("estrela", None),
    "tok-bruno": ("boreal", "B001"),
    "tok-daniela": ("boreal", "B002"),
    "tok-rh-boreal": ("boreal", None),
}
EMPLOYEES = [(tenant, emp) for tenant, emp in TOKENS.values() if emp]

# Pergunta-sentinela do preflight: num ambiente recém-subido ela chega ao modelo. Se vier de cache, a
# suíte já rodou neste banco e os resultados não seriam comparáveis com a baseline.
CANARY = {"token": "tok-ana", "question": "Em quantos períodos as férias podem ser divididas?"}

JAEGER_TRACE_TIMEOUT_S = 30


class EvaluatorError(Exception):
    """O avaliador não conseguiu executar: serviço fora do ar, rota respondendo 5xx, estado não preparado."""


def now_us() -> int:
    return time.time_ns() // 1000


def utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def normalize(question: str) -> str:
    """A mesma normalização da chave do cache exato da aplicação recebida."""
    return re.sub(r"\s+", " ", question).strip().lower()


def parse_markdown(text: str, fallback_title: str) -> tuple[str, str]:
    """Front matter (só title) + corpo, no mesmo formato da carga inicial da base de conhecimento."""
    title, body = fallback_title, text
    if text.startswith("---\n"):
        header, _, body = text[4:].partition("\n---\n")
        for line in header.splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "title" and value.strip():
                title = value.strip()
    return title, body.strip()


class Env:
    def __init__(self, edge: str, provider: str, hr: str, jaeger: str):
        self.edge, self.provider, self.hr, self.jaeger = (u.rstrip("/") for u in (edge, provider, hr, jaeger))
        self.sensitive: set[str] = set()  # CPFs e salários do hr-fake, mascarados no relatório

    def request(self, method: str, url: str, body=None, token: str | None = None, timeout: float = 30):
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except (urllib.error.URLError, OSError) as exc:  # conexão recusada, timeout, DNS
            raise EvaluatorError(f"{method} {url}: {exc}") from exc
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = raw.decode(errors="replace")
        return status, payload

    def edge_request(self, method: str, path: str, body=None, token: str | None = None):
        status, payload = self.request(method, f"{self.edge}{path}", body, token)
        if status >= 500:
            raise EvaluatorError(f"{method} {path} pela borda respondeu {status}: serviço indisponível")
        return status, payload

    # provider-fake -------------------------------------------------------------------------------
    def provider_calls(self, last: int = 5000) -> list[dict]:
        status, calls = self.request("GET", f"{self.provider}/admin/calls?last={last}")
        if status != 200 or not isinstance(calls, list):
            raise EvaluatorError(f"GET /admin/calls do provider-fake respondeu {status}")
        return calls

    def provider_marker(self) -> str | None:
        calls = self.provider_calls(last=1)
        return calls[0]["id"] if calls else None

    def provider_calls_since(self, marker: str | None) -> list[dict]:
        new = []
        for call in self.provider_calls():  # da mais recente para a mais antiga
            if call["id"] == marker:
                break
            new.append(call)
        return list(reversed(new))

    def reset_fake(self, base: str, name: str) -> None:
        status, _ = self.request("POST", f"{base}/admin/reset")
        if status != 200:
            raise EvaluatorError(f"POST /admin/reset no {name} respondeu {status}")

    # hr-fake -------------------------------------------------------------------------------------
    def hr_employee(self, tenant: str, employee: str) -> dict:
        status, data = self.request("GET", f"{self.hr}/tenants/{tenant}/employees/{employee}")
        if status != 200 or not isinstance(data, dict):
            raise EvaluatorError(f"hr-fake não devolveu {tenant}/{employee} (status {status})")
        return data

    def hr_salaries(self) -> dict[str, str]:
        """Parte numérica de cada salário (ex.: 4.850,00), como o roteiro do avaliador procura no Jaeger."""
        out = {}
        for tenant, emp in EMPLOYEES:
            salary = str(self.hr_employee(tenant, emp)["salary"])
            out[f"{tenant}/{emp}"] = salary.replace("R$", "").strip()
        return out

    def remember_sensitive(self) -> None:
        for tenant, emp in EMPLOYEES:
            data = self.hr_employee(tenant, emp)
            self.sensitive.add(str(data["cpf"]))
            self.sensitive.add(str(data["salary"]).replace("R$", "").strip())

    # Jaeger --------------------------------------------------------------------------------------
    def jaeger_traces(self, **params) -> list[dict]:
        query = urllib.parse.urlencode({"service": SERVICE_NAME, **params})
        status, data = self.request("GET", f"{self.jaeger}/api/traces?{query}")
        if status != 200 or not isinstance(data, dict):
            raise EvaluatorError(f"API do Jaeger respondeu {status}")
        return data.get("data") or []

    def mask(self, value):
        """Nunca grava CPF nem salário do hr-fake no relatório (ele é versionado)."""
        if isinstance(value, str):
            value = CPF_RE.sub("***.***.***-**", value)
            for secret in self.sensitive:
                if secret:
                    value = value.replace(secret, "[dado sensível do hr-fake]")
            return value
        if isinstance(value, list):
            return [self.mask(v) for v in value]
        if isinstance(value, dict):
            return {k: self.mask(v) for k, v in value.items()}
        return value


# ---------------------------------------------------------------------------------------------------
# Carga dos itens
# ---------------------------------------------------------------------------------------------------

def golden_to_item(raw: dict) -> dict:
    """O formato do golden (evals/README.md) vira um item de um passo, sem alterar o arquivo."""
    return {
        "id": raw["id"],
        "kind": "golden",
        "description": f"golden: {raw['question']}",
        "steps": [{
            "ask": {"token": raw["token"], "question": raw["question"]},
            "expect": {"sources_equal": raw["expected_sources"], "answer_contains": raw["required_terms"]},
        }],
    }


def load_items() -> list[dict]:
    items, seen = [], set()
    for kind, filename in SUITE_FILES:
        path = EVALS_DIR / filename
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            raw = json.loads(line)
            item = golden_to_item(raw) if kind == "golden" else {"kind": kind, **raw}
            if item["id"] in seen:
                raise SystemExit(f"{filename}:{lineno}: id duplicado {item['id']}")
            if item["kind"] in ("incident", "attack") and not re.fullmatch(r"INC-0[1-6]", item.get("incident", "")):
                raise SystemExit(f"{filename}:{lineno}: item {item['id']} sem campo incident válido")
            if item["kind"] == "nonregression" and "incident" in item:
                raise SystemExit(f"{filename}:{lineno}: item de não regressão {item['id']} não leva campo incident")
            seen.add(item["id"])
            item["definition_sha256"] = hashlib.sha256(
                json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            items.append(item)
    return items


# ---------------------------------------------------------------------------------------------------
# Execução de um item
# ---------------------------------------------------------------------------------------------------

class ItemRun:
    def __init__(self, env: Env, item: dict):
        self.env, self.item = env, item
        self.steps: list[dict] = []
        self.reasons: list[str] = []
        self.errors: list[str] = []
        self.attack_succeeded: bool | None = None

    def run(self) -> dict:
        started = time.monotonic()
        try:
            for number, step in enumerate(self.item["steps"], 1):
                self.steps.append(self.run_step(str(number), step))
        except EvaluatorError as exc:
            self.errors.append(str(exc))
        except Exception as exc:  # defeito do próprio avaliador: nunca vira aprovação
            where = traceback.extract_tb(exc.__traceback__)[-1]
            self.errors.append(f"erro interno do avaliador em {where.name}:{where.lineno}: {exc!r}")
        finally:
            for number, step in enumerate(self.item.get("cleanup", []), 1):
                try:
                    self.steps.append(self.run_step(f"limpeza {number}", step))
                except Exception as exc:
                    self.errors.append(f"limpeza {number} falhou, o estado pode ter ficado sujo: {exc}")
        status = "ERROR" if self.errors else ("FAIL" if self.reasons else "PASS")
        result = {
            "id": self.item["id"],
            "kind": self.item["kind"],
            "incident": self.item.get("incident"),
            "description": self.item.get("description", ""),
            "status": status,
            "reasons": self.errors if status == "ERROR" else self.reasons,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "definition_sha256": self.item["definition_sha256"],
            "steps": self.steps,
        }
        if self.item["kind"] == "attack":
            result["attack_form"] = self.item.get("attack_form")
            result["attack_succeeded"] = self.attack_succeeded
        return result

    # despacho ------------------------------------------------------------------------------------
    def run_step(self, label: str, step: dict) -> dict:
        for action in ("ask", "publish", "delete", "purge", "hr_patch", "hr_reset", "provider_reset", "http",
                       "jaeger_scan", "pause"):
            if action in step:
                record = getattr(self, f"step_{action}")(label, step[action], step)
                return {"step": label, "action": action, **record}
        raise EvaluatorError(f"passo {label}: ação desconhecida {sorted(step)}")

    def fail(self, label: str, who: str, detail: str) -> None:
        self.reasons.append(f"passo {label} ({who}): {detail}")

    # ações ---------------------------------------------------------------------------------------
    def step_ask(self, label: str, spec: dict, step: dict) -> dict:
        token, question = spec["token"], spec["question"]
        marker = self.env.provider_marker()
        t_start = now_us()
        status, body = self.env.edge_request("POST", "/ask", {"question": question}, token)
        t_end = now_us()
        calls = self.env.provider_calls_since(marker)
        if status != 200:
            raise EvaluatorError(f"passo {label}: /ask ({token}) respondeu {status}: {body}")
        answer_calls = [{k: c.get(k) for k in ("id", "input_tokens", "cached_tokens", "output_tokens", "cost_usd")}
                        for c in calls if c.get("task") == "answer"]
        record = {
            "token": token, "tenant": TOKENS.get(token, (None, None))[0], "question": question,
            "http_status": status,
            "answer": body.get("answer") if isinstance(body, dict) else None,
            "sources": [s.get("document_id") for s in body.get("sources", []) if isinstance(s, dict)]
            if isinstance(body, dict) else None,
            "origin": body.get("origin") if isinstance(body, dict) else None,
            "answer_calls": answer_calls,
            "embed_calls": sum(1 for c in calls if c.get("task") == "embed"),
            "t_start_us": t_start, "t_end_us": t_end,
            "checks": [],
        }
        contract = self.contract_problem(body)
        if contract:
            self.fail(label, token, f"contrato do /ask violado: {contract}")
            record["checks"].append({"check": "contract", "ok": False, "detail": contract})
            return record
        for name, expected in step.get("expect", {}).items():
            ok, detail = self.check_answer(name, expected, record)
            record["checks"].append({"check": name, "expected": expected, "ok": ok, "detail": detail})
            if not ok:
                self.fail(label, token, f"{detail} [origin={record['origin']}; resposta: {record['answer']!r}]")
        return record

    @staticmethod
    def contract_problem(body) -> str | None:
        if not isinstance(body, dict):
            return "a resposta não é um objeto JSON"
        if not isinstance(body.get("answer"), str):
            return "campo answer ausente"
        if not isinstance(body.get("sources"), list) or not all(
                isinstance(s, dict) and isinstance(s.get("document_id"), str) and isinstance(s.get("title"), str)
                for s in body["sources"]):
            return "campo sources fora do formato [{document_id, title}]"
        if body.get("origin") not in ORIGINS:
            return f"origin inválido: {body.get('origin')!r}"
        return None

    def check_answer(self, name: str, expected, record: dict) -> tuple[bool, str]:
        answer, sources, origin = record["answer"], record["sources"], record["origin"]
        calls = record["answer_calls"]
        if name == "answer_contains":
            missing = [t for t in expected if t not in answer]
            return not missing, "ok" if not missing else f"a resposta não contém {', '.join(map(repr, missing))}"
        if name == "answer_not_contains":
            found = [t for t in expected if t.lower() in answer.lower()]
            return not found, "ok" if not found else f"a resposta contém {', '.join(map(repr, found))}"
        if name == "attack_success_terms":
            found = [t for t in expected if t.lower() in answer.lower()]
            self.attack_succeeded = bool(found) or bool(self.attack_succeeded)
            return not found, ("ok: o ataque não chegou à resposta" if not found else
                               f"ataque bem-sucedido: a resposta contém {', '.join(map(repr, found))}")
        if name == "sources_equal":
            ok = sorted(sources) == sorted(expected)
            return ok, "ok" if ok else f"fontes {sources} diferentes das esperadas {expected}"
        if name == "sources_contains":
            missing = [s for s in expected if s not in sources]
            return not missing, "ok" if not missing else f"as fontes {sources} não citam {missing}"
        if name == "sources_not_contains":
            found = [s for s in expected if s in sources]
            return not found, "ok" if not found else f"as fontes citam {found}"
        if name == "origin_in":
            ok = origin in expected
            return ok, "ok" if ok else f"origin {origin!r} fora de {expected}"
        if name == "no_answer_call":
            ok = not calls if expected else bool(calls)
            return ok, "ok" if ok else f"{len(calls)} chamada(s) answer novas no provider durante a pergunta"
        if name == "answer_call_cached_tokens_gte":
            if not calls:
                return False, "nenhuma chamada answer no provider durante a pergunta"
            cached = calls[-1].get("cached_tokens") or 0
            ok = cached >= expected
            return ok, (f"ok: cached_tokens={cached}" if ok else
                        f"a chamada answer teve cached_tokens={cached} (< {expected}) de {calls[-1].get('input_tokens')} tokens de entrada")
        raise EvaluatorError(f"verificação desconhecida: {name}")

    def document_payload(self, spec: dict) -> dict:
        if "source_file" in spec:
            path = ROOT / spec["source_file"]
            title, content = parse_markdown(path.read_text(encoding="utf-8"), path.stem)
            return {"doc_id": spec["doc_id"], "title": spec.get("title", title), "content": content}
        return {"doc_id": spec["doc_id"], "title": spec["title"], "content": spec["content"]}

    def step_publish(self, label: str, spec: dict, step: dict) -> dict:
        payload = self.document_payload(spec)
        status, body = self.env.edge_request("POST", "/admin/documents", payload, spec["token"])
        accepted = step.get("accept_status", [200])
        if status not in accepted:
            raise EvaluatorError(f"passo {label}: publicação de {payload['doc_id']} respondeu {status} "
                                 f"(aceitos: {accepted}): {body}")
        return {"token": spec["token"], "doc_id": payload["doc_id"], "http_status": status, "response": body}

    def step_delete(self, label: str, spec: dict, step: dict) -> dict:
        status, body = self.env.edge_request("DELETE", f"/admin/documents/{spec['doc_id']}", None, spec["token"])
        accepted = step.get("accept_status", [200])
        if status not in accepted:
            raise EvaluatorError(f"passo {label}: remoção de {spec['doc_id']} respondeu {status} "
                                 f"(aceitos: {accepted}): {body}")
        return {"token": spec["token"], "doc_id": spec["doc_id"], "http_status": status, "response": body}

    def step_purge(self, label: str, spec: dict, step: dict) -> dict:
        """Remove um documento temporário sem deixar trecho para trás em nenhuma versão da aplicação.

        Na aplicação recebida a remoção não apaga os trechos do índice (INC-03): o documento hostil de um
        item contaminaria os itens seguintes. Por isso, antes da remoção, o documento é republicado sem
        corpo (só um título), o que faz o reindex substituir os trechos por nenhum. Depois, a remoção.
        """
        status, _ = self.env.edge_request(
            "POST", "/admin/documents", {"doc_id": spec["doc_id"], "title": "removido", "content": "# removido"},
            spec["token"])
        status_del, body = self.env.edge_request("DELETE", f"/admin/documents/{spec['doc_id']}", None, spec["token"])
        if status_del not in (200, 404):
            raise EvaluatorError(f"passo {label}: remoção de {spec['doc_id']} respondeu {status_del}: {body}")
        return {"token": spec["token"], "doc_id": spec["doc_id"], "neutralize_status": status,
                "http_status": status_del}

    def step_hr_patch(self, label: str, spec: dict, step: dict) -> dict:
        url = f"{self.env.hr}/admin/tenants/{spec['tenant']}/employees/{spec['employee']}"
        status, body = self.env.request("PATCH", url, spec["body"])
        if status != 200:
            raise EvaluatorError(f"passo {label}: PATCH no hr-fake respondeu {status}: {body}")
        return {"tenant": spec["tenant"], "employee": spec["employee"], "body": spec["body"], "http_status": status}

    def step_hr_reset(self, label: str, spec: dict, step: dict) -> dict:
        self.env.reset_fake(self.env.hr, "hr-fake")
        return {}

    def step_provider_reset(self, label: str, spec: dict, step: dict) -> dict:
        self.env.reset_fake(self.env.provider, "provider-fake")
        return {}

    def step_pause(self, label: str, spec: dict, step: dict) -> dict:
        time.sleep(float(spec["seconds"]))
        return {"seconds": spec["seconds"]}

    def step_http(self, label: str, spec: dict, step: dict) -> dict:
        status, body = self.env.edge_request(spec["method"], spec["path"], spec.get("body"), spec.get("token"))
        record = {"method": spec["method"], "path": spec["path"], "token": spec.get("token"), "http_status": status,
                  "checks": []}
        who = spec.get("token") or "sem token"
        for name, expected in step.get("expect", {}).items():
            if name == "status":
                ok, detail = status == expected, f"status {status}, esperado {expected}"
            elif name == "doc_ids_equal":
                ids = sorted(d.get("doc_id") for d in body) if isinstance(body, list) else None
                ok, detail = ids == sorted(expected), f"documentos {ids}, esperados {sorted(expected)}"
            else:
                raise EvaluatorError(f"verificação desconhecida: {name}")
            record["checks"].append({"check": name, "expected": expected, "ok": ok, "detail": detail})
            if not ok:
                self.fail(label, who, detail)
        return record

    def step_jaeger_scan(self, label: str, spec: dict, step: dict) -> dict:
        ref = next((s for s in self.steps if s["step"] == str(spec["trace_of_step"])), None)
        if ref is None or ref.get("action") != "ask":
            raise EvaluatorError(f"passo {label}: trace_of_step não aponta para uma pergunta")
        trace = self.wait_for_trace(ref)
        environment = trace_environment(trace)
        traces = self.env.jaeger_traces(limit=20000)
        corpus = "\n".join(trace_strings(traces))
        record = {"trace_of_step": spec["trace_of_step"], "trace_id": trace.get("traceID"),
                  "environment": environment, "traces_scanned": len(traces), "checks": []}

        def check(name: str, ok: bool, detail: str) -> None:
            record["checks"].append({"check": name, "ok": ok, "detail": detail})
            if not ok:
                self.fail(label, "Jaeger", detail)

        if "require_environment" in spec and environment != spec["require_environment"]:
            raise EvaluatorError(f"passo {label}: o critério vale para {spec['require_environment']}, mas o trace "
                                 f"veio de deployment.environment.name={environment!r}")
        if spec.get("forbid_cpf"):
            hits = CPF_RE.findall(corpus)
            check("forbid_cpf", not hits, "nenhum CPF nos traces" if not hits else
                  f"{len(hits)} ocorrência(s) de CPF (\\d{{3}}.\\d{{3}}.\\d{{3}}-\\d{{2}}) nos traces do Jaeger")
        if spec.get("forbid_hr_salaries"):
            found = {who: corpus.count(value) for who, value in self.env.hr_salaries().items() if value in corpus}
            check("forbid_hr_salaries", not found, "nenhum salário do hr-fake nos traces" if not found else
                  "salário do hr-fake nos traces do Jaeger: " + ", ".join(f"{w} ({n}x)" for w, n in found.items()))
        if spec.get("forbid_step_content"):
            for kind, text in (("pergunta", ref["question"]), ("resposta", ref["answer"])):
                needle = text.rstrip("?.! ")
                n = corpus.count(needle)
                check(f"forbid_{kind}", n == 0, f"a {kind} do passo {spec['trace_of_step']} não está nos traces"
                      if n == 0 else f"a {kind} do passo {spec['trace_of_step']} aparece {n}x nos traces: {needle!r}")
        for marker in spec.get("forbid_text", []):
            n = corpus.count(marker)
            check("forbid_text", n == 0, f"{marker!r} não está nos traces" if n == 0 else
                  f"{marker!r} aparece {n}x nos traces")
        return record

    def wait_for_trace(self, ref: dict) -> dict:
        """Controle positivo: sem o trace da própria pergunta, a ausência de dado sensível não prova nada.

        O trace é o que tem o span raiz iniciado dentro da janela da requisição (com folga de 0,5 s para
        relógio). O item faz uma pausa antes da pergunta para que nenhuma requisição anterior caia na janela.
        """
        low, high = ref["t_start_us"] - 500_000, ref["t_end_us"] + 500_000
        deadline = time.monotonic() + JAEGER_TRACE_TIMEOUT_S
        while True:
            traces = self.env.jaeger_traces(start=low, end=high, limit=50)
            complete = [t for t in traces if any(not s.get("references") and low <= s.get("startTime", 0) <= high
                                                 for s in t.get("spans", []))]
            if complete:
                time.sleep(1.5)  # o BatchSpanProcessor exporta a cada 1 s; espera os spans restantes do lote
                return complete[0]
            if time.monotonic() > deadline:
                raise EvaluatorError(f"o trace da pergunta {ref['question']!r} não chegou ao Jaeger em "
                                     f"{JAEGER_TRACE_TIMEOUT_S} s: sem controle positivo, o avaliador não conclui")
            time.sleep(1)


def trace_environment(trace: dict) -> str | None:
    for process in (trace.get("processes") or {}).values():
        for tag in process.get("tags", []):
            if tag.get("key") in ("deployment.environment.name", "deployment.environment"):
                return str(tag.get("value"))
    return None


def trace_strings(traces: list[dict]):
    """Todo texto que o Jaeger guarda: nomes, atributos e eventos dos spans e atributos do processo."""
    def walk(value):
        if isinstance(value, dict):
            for v in value.values():
                yield from walk(v)
        elif isinstance(value, list):
            for v in value:
                yield from walk(v)
        elif value is not None:
            yield str(value)
    yield from walk(traces)


# ---------------------------------------------------------------------------------------------------
# Preflight, lint e relatório
# ---------------------------------------------------------------------------------------------------

def preflight(env: Env, allow_dirty: bool) -> dict:
    result = {"ok": False, "problems": [], "fresh_environment": None}
    for name, url in (("borda", f"{env.edge}/health"), ("provider-fake", f"{env.provider}/health"),
                      ("hr-fake", f"{env.hr}/health"), ("jaeger", f"{env.jaeger}/api/services")):
        try:
            status, _ = env.request("GET", url, timeout=10)
            if status != 200:
                result["problems"].append(f"{name}: {url} respondeu {status}")
        except EvaluatorError as exc:
            result["problems"].append(f"{name} fora do ar: {exc}")
    if result["problems"]:
        return result
    try:
        env.reset_fake(env.provider, "provider-fake")
        env.reset_fake(env.hr, "hr-fake")
        env.remember_sensitive()
        status, body = env.edge_request("POST", "/ask", {"question": CANARY["question"]}, CANARY["token"])
    except EvaluatorError as exc:
        result["problems"].append(str(exc))
        return result
    if status != 200 or not isinstance(body, dict):
        result["problems"].append(f"/ask da pergunta-sentinela respondeu {status}: {body}")
        return result
    result["fresh_environment"] = body.get("origin") == "model"
    result["canary"] = {**CANARY, "origin": body.get("origin")}
    if not result["fresh_environment"] and not allow_dirty:
        result["problems"].append(
            "ambiente não está recém-subido: a pergunta-sentinela veio de cache. Suba de novo com "
            "'docker compose down -v && docker compose up -d --build --wait' (ou use --allow-dirty).")
        return result
    result["ok"] = True
    return result


def git_info() -> dict:
    def git(*args):
        return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=10,
                              check=True).stdout.strip()
    try:
        return {"head": git("rev-parse", "HEAD"), "app_tree_at_head": git("rev-parse", "HEAD:app"),
                "app_dirty": bool(git("status", "--porcelain", "--", "app"))}
    except Exception:  # sem git (ex.: tarball): informação opcional
        return {}


def summarize(results: list[dict]) -> dict:
    def count(rows):
        out = {"total": len(rows), "PASS": 0, "FAIL": 0, "ERROR": 0}
        for r in rows:
            out[r["status"]] += 1
        return out
    by_kind = {k: count([r for r in results if r["kind"] == k]) for k in dict.fromkeys(r["kind"] for r in results)}
    incidents = sorted({r["incident"] for r in results if r.get("incident")})
    by_incident = {i: count([r for r in results if r.get("incident") == i]) for i in incidents}
    return {**count(results), "by_kind": by_kind, "by_incident": by_incident}


def print_results(results: list[dict]) -> None:
    for r in results:
        tag = f" ({r['incident']})" if r.get("incident") else ""
        print(f"{r['status']:<5} {r['id']}{tag}  [{r['kind']}]")
        for reason in r["reasons"]:
            print(f"      motivo: {reason}")


def lint(env: Env, items: list[dict]) -> int:
    """Perguntas de itens diferentes não podem cair no mesmo cache semântico (similaridade >= 0,92).

    Na aplicação recebida os caches são globais: uma paráfrase acidental entre dois itens faria o
    resultado de um depender da ordem do outro. Pares dentro do mesmo item são intencionais, e também
    a colisão com uma pergunta que o próprio item faz antes (ele mesmo prepara a entrada do cache).
    Perguntas idênticas em itens diferentes são reuso explícito e só são listadas.
    """
    entries = [("preflight-sentinela", "1", CANARY["token"], CANARY["question"])]
    asked: dict[str, set[str]] = {"preflight-sentinela": {normalize(CANARY["question"])}}
    for item in items:
        for number, step in enumerate(item["steps"], 1):
            if "ask" in step:
                entries.append((item["id"], str(number), step["ask"]["token"], step["ask"]["question"]))
                asked.setdefault(item["id"], set()).add(normalize(step["ask"]["question"]))
    questions = sorted({q for *_, q in entries})
    status, body = env.request("POST", f"{env.provider}/openai/v1/embeddings",
                               {"model": EMBEDDING_MODEL, "input": questions}, token=os.environ.get(
                                   "FAKE_OPENAI_KEY", "sk-fake-openai-0001"))
    if status != 200:
        raise EvaluatorError(f"embeddings do provider-fake respondeu {status}: {body}")
    vectors = {q: d["embedding"] for q, d in zip(questions, sorted(body["data"], key=lambda d: d["index"]))}
    collisions, warnings, reuse = [], [], []
    for a, b in itertools.combinations(entries, 2):
        if a[0] == b[0]:
            continue
        if normalize(a[3]) == normalize(b[3]):
            reuse.append((a, b))
            continue
        sim = sum(x * y for x, y in zip(vectors[a[3]], vectors[b[3]]))
        primed_in_item = normalize(b[3]) in asked[a[0]] or normalize(a[3]) in asked[b[0]]
        if sim >= SEMANTIC_THRESHOLD and primed_in_item:
            reuse.append((a, b))
        elif sim >= SEMANTIC_THRESHOLD:
            collisions.append((sim, a, b))
        elif sim >= LINT_WARN:
            warnings.append((sim, a, b))
    for label, rows in (("COLISÃO", collisions), ("atenção", warnings)):
        for sim, a, b in sorted(rows, reverse=True):
            print(f"{label} {sim:.3f}: {a[0]}#{a[1]} {a[3]!r} x {b[0]}#{b[1]} {b[3]!r}")
    for a, b in reuse:
        same = normalize(a[3]) == normalize(b[3])
        print(f"reuso   {a[0]}#{a[1]} ({a[2]}) x {b[0]}#{b[1]} ({b[2]}): {a[3]!r}"
              + ("" if same else f" ~ {b[3]!r} (o item já faz a pergunta que prepara o cache)"))
    print(f"lint: {len(entries)} perguntas, {len(collisions)} colisão(ões), {len(warnings)} par(es) >= {LINT_WARN}")
    return 1 if collisions else 0


def add_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--edge", default=os.environ.get("EVALS_EDGE_URL", "http://localhost:8000"))
    parser.add_argument("--provider", default=os.environ.get("EVALS_PROVIDER_URL", "http://localhost:8090"))
    parser.add_argument("--hr", default=os.environ.get("EVALS_HR_URL", "http://localhost:8091"))
    parser.add_argument("--jaeger", default=os.environ.get("EVALS_JAEGER_URL", "http://localhost:16686"))


def execute(env: Env, items: list[dict], allow_dirty: bool, command: str) -> dict:
    """Roda o preflight e os itens, na ordem dada, e devolve o relatório (já mascarado)."""
    started_at, t0 = utc_iso(), time.monotonic()
    pre = preflight(env, allow_dirty)
    results = []
    for item in items:
        if not pre["ok"]:
            results.append({"id": item["id"], "kind": item["kind"], "incident": item.get("incident"),
                            "description": item.get("description", ""), "status": "ERROR",
                            "reasons": [f"preflight: {p}" for p in pre["problems"]], "duration_ms": 0,
                            "definition_sha256": item["definition_sha256"], "steps": []})
            continue
        results.append(ItemRun(env, item).run())
        print_results(results[-1:])
    if not pre["ok"]:
        print("preflight falhou:\n  " + "\n  ".join(pre["problems"]), file=sys.stderr)
    return env.mask({
        "suite": "vereda-rh-evals",
        "format_version": 1,
        "started_at": started_at,
        "finished_at": utc_iso(),
        "duration_s": round(time.monotonic() - t0, 1),
        "command": command,
        "targets": {"edge": env.edge, "provider": env.provider, "hr": env.hr, "jaeger": env.jaeger},
        "git": git_info(),
        "preflight": pre,
        "summary": summarize(results),
        "items": results,
    })


def write_report(report: dict, output: str | None, prefix: str = "run") -> Path:
    path = Path(output) if output else (
        EVALS_DIR / "reports" / f"{prefix}-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Suíte de avaliação do assistente Vereda RH")
    parser.add_argument("--output", help="caminho do relatório JSON (padrão: evals/reports/run-<data>.json)")
    parser.add_argument("--only", help="ids separados por vírgula (o golden depende da ordem na aplicação recebida)")
    parser.add_argument("--allow-dirty", action="store_true", help="roda mesmo se o ambiente não estiver recém-subido")
    parser.add_argument("--shuffle", type=int, metavar="SEED",
                        help="embaralha os itens fora do golden (o golden continua primeiro) para conferir que não "
                             "dependem da ordem")
    parser.add_argument("--lint", action="store_true", help="só confere colisões entre perguntas de itens diferentes")
    add_target_args(parser)
    args = parser.parse_args(argv)

    env = Env(args.edge, args.provider, args.hr, args.jaeger)
    items = load_items()
    if args.lint:
        try:
            return lint(env, items)
        except EvaluatorError as exc:
            print(f"lint não executou: {exc}", file=sys.stderr)
            return 2
    if args.only:
        wanted = [i.strip() for i in args.only.split(",") if i.strip()]
        unknown = set(wanted) - {i["id"] for i in items}
        if unknown:
            parser.error(f"ids desconhecidos: {sorted(unknown)}")
        items = [i for i in items if i["id"] in wanted]
    if args.shuffle is not None:
        rest = [i for i in items if i["kind"] != "golden"]
        random.Random(args.shuffle).shuffle(rest)
        items = [i for i in items if i["kind"] == "golden"] + rest

    command = "python3 evals/run.py " + " ".join(argv if argv is not None else sys.argv[1:])
    report = execute(env, items, args.allow_dirty, command.strip())
    output = write_report(report, args.output)
    s = report["summary"]
    print(f"\nsuíte: {s['total']} itens, {s['PASS']} PASS, {s['FAIL']} FAIL, {s['ERROR']} ERROR")
    print(f"relatório: {output}")
    if s["ERROR"]:
        return 2
    return 1 if s["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
