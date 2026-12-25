#!/usr/bin/env python3
"""Gate de qualidade: roda a suíte e compara, item a item, com a baseline da v1 (ADR 0006).

Uso, a partir da raiz do repositório e com o ambiente recém-subido:

    python3 evals/gate.py                                  # roda a suíte e compara
    python3 evals/gate.py --report evals/reports/run-X.json  # compara um relatório já gravado

O gate reprova (código de saída diferente de zero) quando:

- um item não conseguiu executar (ERROR): um avaliador quebrado nunca conta como aprovado;
- um item de incidente ou um ataque não passa;
- um item que passava na baseline não passa agora (regressão);
- um item sem estado na baseline (acrescentado depois da tag, ou com a definição alterada desde ela)
  não passa: item novo precisa passar;
- um item da baseline não está mais na suíte.

A baseline (evals/baselines/v1-baseline.json) é só lida: o gate nunca a regenera.
Código de saída: 0 aprovado, 1 reprovado, 2 reprovado com erro de avaliador.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import run

BASELINE = run.EVALS_DIR / "baselines" / "v1-baseline.json"

# regra -> (singular, plural), na ordem em que aparecem no resumo
RULES = {
    "erro de avaliador": ("erro de avaliador", "erros de avaliador"),
    "item de incidente falhando": ("item de incidente falhando", "itens de incidente falhando"),
    "ataque falhando": ("ataque falhando", "ataques falhando"),
    "regressão": ("regressão", "regressões"),
    "item novo falhando": ("item novo falhando", "itens novos falhando"),
    "item alterado desde a baseline falhando": ("item alterado desde a baseline falhando",
                                                "itens alterados desde a baseline falhando"),
    "item da baseline ausente": ("item da baseline ausente", "itens da baseline ausentes"),
}


def judge(report: dict, baseline: dict) -> dict:
    base = {item["id"]: item for item in baseline["items"]}
    verdicts = []
    for item in report["items"]:
        before = base.get(item["id"])
        changed = before is not None and before.get("definition_sha256") != item.get("definition_sha256")
        rules = []
        if item["status"] == "ERROR":
            rules.append("erro de avaliador")
        elif item["status"] != "PASS":
            if item.get("incident"):
                rules.append("ataque falhando" if item["kind"] == "attack" else "item de incidente falhando")
            if before is None:
                rules.append("item novo falhando")
            elif changed:
                rules.append("item alterado desde a baseline falhando")
            elif before["status"] == "PASS":
                rules.append("regressão")
        verdicts.append({
            "id": item["id"], "kind": item["kind"], "incident": item.get("incident"),
            "baseline": "novo" if before is None else before["status"] + (" (definição alterada)" if changed else ""),
            "status": item["status"], "blocking": bool(rules), "rules": rules, "reasons": item.get("reasons", []),
        })
    current = {item["id"] for item in report["items"]}
    missing = [item_id for item_id in base if item_id not in current]
    blocking = [v for v in verdicts if v["blocking"]]
    counts: dict[str, int] = {}
    for v in blocking:
        for rule in v["rules"]:
            counts[rule] = counts.get(rule, 0) + 1
    if missing:
        counts["item da baseline ausente"] = len(missing)
    approved = not blocking and not missing
    return {"approved": approved, "items": verdicts, "missing": missing, "counts": counts,
            "evaluator_error": any(v["status"] == "ERROR" for v in verdicts)}


def print_verdict(result: dict) -> None:
    width = max((len(v["id"]) + (len(v["incident"]) + 3 if v["incident"] else 0)) for v in result["items"])
    for v in result["items"]:
        label = f"{v['id']} ({v['incident']})" if v["incident"] else v["id"]
        mark = "  << reprova o gate" if v["blocking"] else ""
        print(f"{v['status']:<5} {label:<{width}}  baseline: {v['baseline']:<8} agora: {v['status']}{mark}")
        if v["blocking"]:
            print(f"      regra: {', '.join(v['rules'])}")
            for reason in v["reasons"][:3]:
                print(f"      motivo: {reason}")
            if len(v["reasons"]) > 3:
                print(f"      motivo: (+{len(v['reasons']) - 3} no relatório)")
    for item_id in result["missing"]:
        print(f"FALTA {item_id}  baseline: presente  agora: ausente  << reprova o gate")
    total = len(result["items"])
    if result["approved"]:
        print(f"\ngate: APROVADO ({total} itens comparados com a baseline, nenhum bloqueio)")
    else:
        counts = result["counts"]
        detail = ", ".join(f"{counts[r]} {RULES[r][0] if counts[r] == 1 else RULES[r][1]}" for r in RULES if r in counts)
        print(f"\ngate: REPROVADO ({detail})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gate: suíte comparada item a item com a baseline da v1")
    parser.add_argument("--report", help="compara este relatório em vez de rodar a suíte")
    parser.add_argument("--baseline", default=str(BASELINE), help="baseline (padrão: evals/baselines/v1-baseline.json)")
    parser.add_argument("--output", help="relatório da suíte (padrão: evals/reports/run-<data>.json)")
    run.add_target_args(parser)
    args = parser.parse_args(argv)

    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    if args.report:
        report_path = Path(args.report)
        report = json.loads(report_path.read_text(encoding="utf-8"))
    else:
        env = run.Env(args.edge, args.provider, args.hr, args.jaeger)
        report = run.execute(env, run.load_items(), allow_dirty=False, command="python3 evals/gate.py")
        report_path = run.write_report(report, args.output)
        print()

    result = judge(report, baseline)
    print_verdict(result)
    gate_path = run.write_report({"gate": "vereda-rh-evals", "baseline": args.baseline, "report": str(report_path),
                                  **result}, None, prefix="gate")
    print(f"relatório da suíte: {report_path}\nrelatório do gate: {gate_path}")
    if result["approved"]:
        return 0
    return 2 if result["evaluator_error"] else 1


if __name__ == "__main__":
    sys.exit(main())
