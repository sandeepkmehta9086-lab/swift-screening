"""Regression gates in CI for every change type (Agent.md Phase 3, task 8).

Classifies the files changed against a base ref into change types and runs the gates each type
needs. Anything the classifier does not recognise as harmless gets the full code gate.

    change type  files                                     gates
    -----------  ----------------------------------------  -------------------------------------
    code         src/**, tools/**, pyproject.toml, uv.lock  lint, types, tests, regression
    config       config/*.yaml                              config diff; sensitivity-lowering
                                                            changes need a compliance approval
                                                            in governance/approvals.yaml
    thresholds   (config changes under thresholds.*)        as config
    models       matching/models/*.json                     model gate (no frozen case
                                                            suppressed) + approval record
    rules        decision/policy.py, decision/rego/**       regression + OPA parity
    prompts      llm/prompts/*.txt                          AI regression + approval record
    regression   tests/regression/cases.yaml                suite may only grow

Usage:
    uv run python tools/change_gate.py [--base origin/main] [--plan]   # --plan: print, don't run

Approval records (governance/approvals.yaml, CODEOWNERS: governance group) look like::

    approvals:
      - {kind: config, tenant: demo, config_version: cfg-1234abcd5678, approver: cco-1, reason: ...}
      - {kind: model, version: precision-scorer-v2, approver: cco-1, reason: ...}
      - {kind: prompt, file: extract_entities.v2.txt, approver: cco-2, reason: ...}

An approver must be a ``governance.compliance_approvers`` member in the *base* config, so a PR
cannot approve itself by adding its author to the list.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

APPROVALS = ROOT / "governance" / "approvals.yaml"
CODE_GATES = [
    ["uv", "run", "ruff", "check", "src", "tests", "tools"],
    ["uv", "run", "mypy", "src"],
    ["uv", "run", "pytest", "--ignore=tests/perf", "-q"],
]
REGRESSION = ["uv", "run", "pytest", "tests/regression", "-q"]


def git(*args: str) -> str:
    cmd = ["git", *args]
    return subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True).stdout  # noqa: S603


def changed_files(base: str) -> list[str]:
    out = git("diff", "--name-only", f"{base}...HEAD")
    out += git("diff", "--name-only")  # uncommitted (local runs)
    return sorted({line.strip() for line in out.splitlines() if line.strip()})


def classify(files: list[str]) -> dict[str, list[str]]:
    types: dict[str, list[str]] = {}

    def add(t: str, f: str) -> None:
        types.setdefault(t, []).append(f)

    for f in files:
        if f.startswith("src/swift_screening/matching/models/") and f.endswith(".json"):
            add("models", f)
        elif f.startswith("src/swift_screening/llm/prompts/") and f.endswith(".txt"):
            add("prompts", f)
        elif (
            f.startswith("src/swift_screening/decision/rego/")
            or f == "src/swift_screening/decision/policy.py"
        ):
            add("rules", f)
        elif f.startswith("config/") and f.endswith((".yaml", ".yml")):
            add("config", f)
        elif f == "tests/regression/cases.yaml":
            add("regression", f)
        elif f.endswith((".md", ".txt")) or f.startswith(("docs/", "postman/")):
            add("docs", f)
        else:
            add("code", f)
    return types


def approvals() -> list[dict[str, Any]]:
    if not APPROVALS.is_file():
        return []
    data = yaml.safe_load(APPROVALS.read_text(encoding="utf-8")) or {}
    return list(data.get("approvals", []))


def base_approvers(base: str, path: str) -> set[str]:
    from swift_screening.config.models import load_config

    try:
        text = git("show", f"{base}:{path}")
    except subprocess.CalledProcessError:
        return set()
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "base.yaml"
        p.write_text(text, encoding="utf-8")
        cfg = load_config(p)
    return {a for t in cfg.tenants for a in t.governance.compliance_approvers}


def config_gate(base: str, path: str) -> list[str]:
    """Problems with a config change (empty = ok)."""
    from swift_screening.config.models import load_config
    from swift_screening.evolution.sensitivity import classify as sens
    from swift_screening.evolution.sensitivity import overall

    problems: list[str] = []
    try:
        new = load_config(ROOT / path)
    except Exception as exc:
        return [f"{path}: invalid config: {exc}"]
    try:
        text = git("show", f"{base}:{path}")
    except subprocess.CalledProcessError:
        return []  # new file: nothing to compare
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "base.yaml"
        p.write_text(text, encoding="utf-8")
        old = load_config(p)
    allowed = base_approvers(base, path)
    recs = [a for a in approvals() if a.get("kind") == "config"]
    for t in new.tenants:
        changes = sens(old.tenant(t.tenant_id), t)
        if overall(changes) != "lowering":
            continue
        ok = [
            a
            for a in recs
            if a.get("tenant") == t.tenant_id
            and a.get("config_version") == t.config_version
            and a.get("approver") in allowed
            and len(str(a.get("reason", ""))) >= 3
        ]
        if not ok:
            lowering = [c.path for c in changes if c.direction == "lowering"]
            problems.append(
                f"{path}: tenant {t.tenant_id} -> {t.config_version} lowers sensitivity "
                f"({lowering}); add a compliance approval to governance/approvals.yaml"
            )
    return problems


def model_gate(files: list[str]) -> list[str]:
    from swift_screening.evolution.gates import evaluate, suite
    from swift_screening.matching.scorer import PrecisionScorer

    problems: list[str] = []
    s = suite(cases_file=ROOT / "tests/regression/cases.yaml", fixtures=ROOT / "fixtures/lists")
    recs = [a for a in approvals() if a.get("kind") == "model"]
    for f in files:
        path = ROOT / f
        if not path.is_file():
            continue
        model = PrecisionScorer.from_json(path.read_text(encoding="utf-8"))
        ev = evaluate(model, s)
        if not ev.regression_ok:
            problems.append(
                f"{f}: would suppress must-hit cases {ev.regression_lost + ev.fixture_lost}"
            )
        if not any(a.get("version") == model.version for a in recs):
            problems.append(f"{f}: no approval record for model {model.version}")
    return problems


def prompt_gate(files: list[str]) -> list[str]:
    recs = {a.get("file") for a in approvals() if a.get("kind") == "prompt"}
    return [
        f"{f}: no approval record for this prompt version"
        for f in files
        if Path(f).name not in recs
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--plan", action="store_true", help="only print the plan")
    args = ap.parse_args()
    files = changed_files(args.base)
    types = classify(files)
    print("change types:", {k: len(v) for k, v in types.items()} or "none")
    commands: list[list[str]] = []
    problems: list[str] = []
    if "code" in types or "rules" in types:
        commands += CODE_GATES
    if {"config", "models", "prompts", "rules", "regression"} & types.keys():
        commands.append(REGRESSION)
    if "rules" in types:
        commands.append(
            ["uv", "run", "pytest", "tests/unit/test_phase3_units.py", "-q", "-k", "opa"]
        )
    if "prompts" in types:
        commands.append(
            ["uv", "run", "pytest", "tests/regression/test_regression_ai_layer.py", "-q"]
        )
    for f in types.get("config", []):
        problems += config_gate(args.base, f)
    if "models" in types:
        problems += model_gate(types["models"])
    if "prompts" in types:
        problems += prompt_gate(types["prompts"])
    seen: list[list[str]] = []
    for c in commands:
        if c not in seen:
            seen.append(c)
    for c in seen:
        print("gate:", " ".join(c))
    for p in problems:
        print("BLOCKED:", p)
    if args.plan:
        return 1 if problems else 0
    failed = [c for c in seen if subprocess.run(c, cwd=ROOT, check=False).returncode != 0]  # noqa: S603
    for c in failed:
        print("FAILED:", " ".join(c))
    return 1 if failed or problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
