"""Model registry with champion/challenger, gated promotion and one-command rollback
(Agent.md Phase 3, task 3; scenarios M.1, M.2, M.4, M.8).

File-based (``<registry_dir>/<kind>/``) so it needs no service; the layout maps 1:1 onto an
MLflow model registry (versions, a "champion" alias, a "challenger" alias, run reports), which
can replace it behind the same methods (see docs/adr/0004).

    registry.json            champion, challenger, previous champions (stack), history
    versions/<v>.json        the artifact (scorer JSON or prompt text) + sha256
    reports/<id>.json        gate evaluations (comparison reports)

Kinds: ``scorer`` (precision scorer models) and ``prompt`` (LLM prompt versions, M.8: a prompt
change is treated like a model change - gate report + sign-off before it becomes champion).

Rules enforced here, not by convention:
* promotion needs a passing gate report **for that exact artifact** (sha256) and a sign-off by
  someone in the approver list who did not register the version (four eyes);
* every registration, challenger change, promotion, refusal and rollback is written to the
  hash-chained audit log when a database is configured;
* rollback restores the previous champion in one call.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from swift_screening.health import alerts as ops
from swift_screening.health.alerts import OpsAlerts
from swift_screening.matching.scorer import DEFAULT_MODEL, PrecisionScorer

log = structlog.get_logger("swift_screening.registry")
KINDS = ("scorer", "prompt")
_LOCK = threading.Lock()


class RegistryError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class BrokenScorer:
    """Stands in for a model file that cannot be loaded (L.4): every call fails, so screening
    takes the deterministic-only fallback with ``SCORER_UNAVAILABLE`` and an ops alert."""

    def __init__(self, version: str, error: str) -> None:
        self.version = version
        self.error = error

    def score(self, *_: Any, **__: Any) -> list[float]:
        raise RuntimeError(f"scorer {self.version} unavailable: {self.error}")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class ModelRegistry:
    def __init__(
        self,
        root: str | Path,
        *,
        db: Any = None,
        alerts: OpsAlerts | None = None,
        approvers: Callable[[], list[str]] | None = None,
    ) -> None:
        self.root = Path(root)
        self.db = db
        self.alerts = alerts or OpsAlerts(db)
        # Who may sign off a promotion (union of the tenants' compliance approvers by default).
        self.approvers = approvers or (lambda: [])

    # ------------------------------------------------------------------ storage
    def _dir(self, kind: str) -> Path:
        if kind not in KINDS:
            raise RegistryError(422, f"unknown kind {kind!r}; expected one of {KINDS}")
        return self.root / kind

    def state(self, kind: str) -> dict[str, Any]:
        p = self._dir(kind) / "registry.json"
        if p.is_file():
            data: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
            return data
        return {"champion": None, "challenger": None, "previous": [], "history": []}

    def _save(self, kind: str, st: dict[str, Any]) -> None:
        _write(self._dir(kind) / "registry.json", json.dumps(st, indent=2, sort_keys=True))

    def _event(self, kind: str, st: dict[str, Any], event: str, **data: Any) -> dict[str, Any]:
        entry = {"event": event, "at": datetime.now(UTC).isoformat(), **data}
        st["history"].append(entry)
        if self.db is not None:
            self.db.append_audit(
                "_registry", f"model_{event}", f"{kind}:{data.get('version')}", entry
            )
        return entry

    def versions(self, kind: str) -> list[dict[str, Any]]:
        d = self._dir(kind) / "versions"
        out = []
        for p in sorted(d.glob("*.json")) if d.is_dir() else []:
            meta = json.loads(p.read_text(encoding="utf-8"))
            meta.pop("artifact", None)
            out.append(meta)
        return out

    def artifact(self, kind: str, version: str) -> dict[str, Any]:
        p = self._dir(kind) / "versions" / f"{_safe(version)}.json"
        if not p.is_file():
            raise RegistryError(404, f"{kind} {version} is not registered")
        data: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
        return data

    # ------------------------------------------------------------------ lifecycle
    def register(
        self, kind: str, version: str, artifact: str, *, by: str, note: str = ""
    ) -> dict[str, Any]:
        with _LOCK:
            p = self._dir(kind) / "versions" / f"{_safe(version)}.json"
            digest = sha256(artifact)
            if p.is_file():
                existing = json.loads(p.read_text(encoding="utf-8"))
                if existing["sha256"] != digest:
                    raise RegistryError(
                        409, f"{kind} {version} already registered with other content"
                    )
                return {k: v for k, v in existing.items() if k != "artifact"}
            if kind == "scorer":
                PrecisionScorer.from_json(artifact)  # must at least load
            meta = {
                "kind": kind,
                "version": version,
                "sha256": digest,
                "registered_by": by,
                "registered_at": datetime.now(UTC).isoformat(),
                "note": note,
            }
            _write(p, json.dumps({**meta, "artifact": artifact}, sort_keys=True))
            st = self.state(kind)
            self._event(kind, st, "registered", version=version, by=by, sha256=digest)
            self._save(kind, st)
            return meta

    def ensure_seeded(self) -> None:
        """First use: the bundled precision scorer becomes the scorer champion."""
        st = self.state("scorer")
        if st["champion"] is not None:
            return
        text = DEFAULT_MODEL.read_text(encoding="utf-8")
        version = PrecisionScorer.from_json(text).version
        self.register("scorer", version, text, by="bundled", note="shipped model")
        with _LOCK:
            st = self.state("scorer")
            st["champion"] = version
            self._event("scorer", st, "seeded", version=version, by="bundled")
            self._save("scorer", st)

    def set_challenger(self, kind: str, version: str | None, *, by: str) -> dict[str, Any]:
        with _LOCK:
            if version is not None:
                self.artifact(kind, version)
            st = self.state(kind)
            st["challenger"] = version
            self._event(kind, st, "challenger_set", version=version, by=by)
            self._save(kind, st)
            return st

    def save_report(self, kind: str, version: str, report: dict[str, Any]) -> str:
        art = self.artifact(kind, version)
        report_id = f"rpt_{uuid.uuid4().hex[:16]}"
        body = {
            "report_id": report_id,
            "kind": kind,
            "version": version,
            "sha256": art["sha256"],
            "created_at": datetime.now(UTC).isoformat(),
            **report,
        }
        _write(self._dir(kind) / "reports" / f"{report_id}.json", json.dumps(body, indent=2))
        return report_id

    def report(self, kind: str, report_id: str) -> dict[str, Any]:
        p = self._dir(kind) / "reports" / f"{_safe(report_id)}.json"
        if not p.is_file():
            raise RegistryError(404, "report not found")
        data: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
        return data

    def promote(
        self, kind: str, version: str, *, report_id: str, approver_id: str, reason: str
    ) -> dict[str, Any]:
        """Make ``version`` the champion. Refused (and the refusal audited) unless the report is
        for this exact artifact, every gate passed, and the sign-off is valid."""
        with _LOCK:
            art = self.artifact(kind, version)
            st = self.state(kind)
            problems: list[str] = []
            try:
                rep = self.report(kind, report_id)
            except RegistryError:
                rep = {}
                problems.append("gate report not found")
            if rep and (rep.get("version") != version or rep.get("sha256") != art["sha256"]):
                problems.append("gate report is for a different artifact")
            if rep and not rep.get("eligible_pending_signoff"):
                problems.append("gates failed: " + "; ".join(rep.get("reasons", [])))
            if approver_id not in self.approvers():
                problems.append("approver is not an authorised compliance approver")
            if approver_id == art.get("registered_by"):
                problems.append("four-eyes: the approver registered this version")
            if len(reason.strip()) < 3:
                problems.append("a sign-off reason is required")
            if problems:
                self._event(
                    kind,
                    st,
                    "promotion_refused",
                    version=version,
                    by=approver_id,
                    problems=problems,
                )
                self._save(kind, st)
                raise RegistryError(409, "promotion refused: " + "; ".join(problems))
            if st["champion"] and st["champion"] != version:
                st["previous"].append(st["champion"])
            st["champion"] = version
            if st.get("challenger") == version:
                st["challenger"] = None
            self._event(
                kind,
                st,
                "promoted",
                version=version,
                by=approver_id,
                reason=reason,
                report_id=report_id,
                sha256=art["sha256"],
            )
            self._save(kind, st)
            return st

    def rollback(self, kind: str, *, by: str, reason: str, auto: bool = False) -> dict[str, Any]:
        with _LOCK:
            st = self.state(kind)
            if not st["previous"]:
                raise RegistryError(409, "no previous champion to roll back to")
            bad = st["champion"]
            st["champion"] = st["previous"].pop()
            self._event(
                kind,
                st,
                "auto_rollback" if auto else "rolled_back",
                version=st["champion"],
                from_version=bad,
                by=by,
                reason=reason,
            )
            self._save(kind, st)
        if auto:
            self.alerts.raise_alert(
                ops.MODEL_AUTO_ROLLBACK,
                f"{kind} champion {bad} failed the nightly regression run; rolled back to "
                f"{st['champion']}",
                key=f"rollback:{kind}",
                severity="critical",
                details={"from": bad, "to": st["champion"], "reason": reason},
            )
        return st

    # ------------------------------------------------------------------ loading
    def load_scorer(self, version: str | None) -> Any:
        """A PrecisionScorer, or a BrokenScorer if the artifact is missing/corrupt (L.4)."""
        if version is None:
            return None
        try:
            art = self.artifact("scorer", version)
            if sha256(art["artifact"]) != art["sha256"]:
                raise ValueError("artifact checksum mismatch")
            return PrecisionScorer.from_json(art["artifact"])
        except Exception as exc:
            self.alerts.raise_alert(
                ops.SCORER_UNAVAILABLE,
                f"scorer {version} cannot be loaded ({type(exc).__name__}); deterministic only",
                key=f"scorer_load:{version}",
                severity="critical",
            )
            return BrokenScorer(version, type(exc).__name__)

    def champion_scorer(self) -> Any:
        return self.load_scorer(self.state("scorer")["champion"])

    def challenger_scorer(self) -> Any:
        return self.load_scorer(self.state("scorer")["challenger"])


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in name)


# ---------------------------------------------------------------------- gated workflows
def compare_scorers(
    registry: ModelRegistry,
    challenger_version: str,
    *,
    suite: Any,
    suppress_below: float = 0.25,
) -> tuple[str, dict[str, Any]]:
    """Evaluate champion and challenger on the gate suite, save the comparison report."""
    from swift_screening.evolution.gates import compare, evaluate

    st = registry.state("scorer")
    challenger = registry.load_scorer(challenger_version)
    champ = registry.load_scorer(st["champion"]) if st["champion"] else None
    ce = evaluate(champ, suite, suppress_below) if champ is not None else None
    report = compare(ce, evaluate(challenger, suite, suppress_below)).as_dict()
    report_id = registry.save_report("scorer", challenger_version, report)
    return report_id, report


def nightly(registry: ModelRegistry, *, suite: Any, suppress_below: float = 0.25) -> dict[str, Any]:
    """M.4: re-run the regression gate on the champion; on failure roll back (repeatedly, if
    needed) to the most recent previous champion that passes."""
    from swift_screening.evolution.gates import evaluate

    st = registry.state("scorer")
    if st["champion"] is None:
        return {"champion": None, "ok": True, "rolled_back": []}
    rolled: list[str] = []
    while True:
        version = registry.state("scorer")["champion"]
        ev = evaluate(registry.load_scorer(version), suite, suppress_below)
        if ev.regression_ok:
            return {"champion": version, "ok": True, "rolled_back": rolled, "eval": ev.as_dict()}
        if not registry.state("scorer")["previous"]:
            registry.alerts.raise_alert(
                ops.MODEL_AUTO_ROLLBACK,
                f"scorer champion {version} fails the regression gate and there is no previous "
                "champion to roll back to; shadow scores are unreliable",
                key="rollback:scorer",
                severity="critical",
            )
            return {"champion": version, "ok": False, "rolled_back": rolled, "eval": ev.as_dict()}
        lost = ev.regression_lost + ev.fixture_lost
        registry.rollback(
            "scorer", by="nightly", reason=f"regression gate failed: {lost[:5]}", auto=True
        )
        rolled.append(version)
