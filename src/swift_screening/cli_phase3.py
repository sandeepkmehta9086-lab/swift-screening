"""Phase 3 CLI commands (registered by ``cli.main``): list freshness and shrink approval, DLQ,
result replay, signed config versions, model registry (champion/challenger), drift, governance.

Every command prints JSON (one object) so it can be scripted and run from cron / CI. Exit code 0
means success; 1 a failed gate or check; 2 a usage / state error; 3 a refused approval.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from swift_screening.settings import Settings


def _out(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


class Ctx:
    """Service + database + registry + config manager for a CLI invocation."""

    def __init__(self, settings: Settings) -> None:
        from swift_screening.config.models import load_config
        from swift_screening.config.versioning import ConfigManager
        from swift_screening.evolution.registry import ModelRegistry
        from swift_screening.health.alerts import OpsAlerts
        from swift_screening.lists.store import ListStore
        from swift_screening.service import ScreeningService
        from swift_screening.storage.db import Database

        if settings.database_url.startswith("sqlite:///"):
            Path(settings.database_url.removeprefix("sqlite:///")).parent.mkdir(
                parents=True, exist_ok=True
            )
        self.settings = settings
        self.db = Database(settings.database_url)
        self.db.create_all()
        self.config = load_config(settings.config)
        self.alerts = OpsAlerts(self.db)
        self.manager = ConfigManager(
            settings.config,
            self.config,
            db=self.db,
            alerts=self.alerts,
            signing_key=settings.config_signing_key,
        )
        self.registry = ModelRegistry(
            settings.registry_dir,
            db=self.db,
            alerts=self.alerts,
            approvers=lambda: self.approvers(),
        )
        self.service = ScreeningService(
            ListStore(settings.list_store), self.config, self.db, alerts=self.alerts
        )

    def approvers(self) -> list[str]:
        return sorted({a for t in self.config.tenants for a in t.governance.compliance_approvers})

    def tenant(self, tenant_id: str) -> Any:
        t = self.config.tenant(tenant_id)
        if t is None:
            raise SystemExit(f"unknown tenant {tenant_id}")
        return t


# ---------------------------------------------------------------------- lists
def lists_refresh_all(args: argparse.Namespace, s: Settings) -> int:
    from swift_screening.health.freshness import ListRefresher, load_sources

    c = Ctx(s)
    src = args.sources or s.list_sources
    sources = load_sources(src) if src else []
    r = ListRefresher(c.service.store, sources, c.alerts, lambda: c.config)
    res = r.run_once()
    _out(res)
    bad = [x for x in res["refreshed"] if x["status"] != "ok"]
    return 1 if bad or any(x["stale"] for x in res["lists"]) else 0


def lists_pending(_: argparse.Namespace, s: Settings) -> int:
    from swift_screening.lists.store import ListStore

    store = ListStore(s.list_store)
    out = []
    for lid in store.list_ids():
        st = store.state(lid)
        if st.pending_version:
            snap = store.pending(lid)
            cur = store.current(lid)
            out.append(
                {
                    "list_id": lid,
                    "pending_version": st.pending_version,
                    "reason": st.pending_reason,
                    "current_entries": len(cur.entries) if cur else 0,
                    "pending_entries": len(snap.entries) if snap else None,
                }
            )
    _out(out)
    return 0


def lists_decide(args: argparse.Namespace, s: Settings) -> int:
    """Approve (apply) or reject a snapshot held back by the shrink guard (L.7)."""
    c = Ctx(s)
    if args.approver not in c.approvers():
        print(
            "REFUSED: approver is not a compliance approver in the tenant config", file=sys.stderr
        )
        return 3
    if len(args.reason.strip()) < 3:
        print("a --reason is required", file=sys.stderr)
        return 2
    store = c.service.store
    try:
        if args.lists_cmd == "approve":
            pending = store.state(args.list_id).pending_version
            diff = store.approve_pending(args.list_id)
            payload = {
                "list_id": args.list_id,
                "version": pending,
                "approver_id": args.approver,
                "reason": args.reason,
                "removed": len(diff.removed),
            }
            c.db.append_audit("_lists", "list_shrink_approved", args.list_id, payload)
        else:
            version = store.reject_pending(args.list_id)
            payload = {"list_id": args.list_id, "version": version, "approver_id": args.approver}
            c.db.append_audit("_lists", "list_shrink_rejected", args.list_id, payload)
    except LookupError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    _out(payload)
    return 0


# ---------------------------------------------------------------------- DLQ / replay
def dlq_list(args: argparse.Namespace, s: Settings) -> int:
    from swift_screening.storage.phase3 import Phase3Store

    c = Ctx(s)
    st = None if args.status == "all" else args.status
    _out(Phase3Store(c.db).dlq_list(args.tenant, status=st, limit=args.limit))
    return 0


def dlq_replay(args: argparse.Namespace, s: Settings) -> int:
    from swift_screening.storage.phase3 import Phase3Store

    c = Ctx(s)
    tenant = c.tenant(args.tenant)
    ids = Phase3Store(c.db).dlq_open_ids(tenant.tenant_id) if args.all else [args.dlq_id]
    out = []
    still = 0
    for dlq_id in ids:
        try:
            r = c.service.replay_dead_letter(tenant, dlq_id)
        except (LookupError, ValueError) as exc:
            out.append({"dlq_id": dlq_id, "error": str(exc)})
            still += 1
            continue
        out.append(
            {
                "dlq_id": dlq_id,
                "status": r["dlq"]["status"],
                "decision": r["result"].decision.value,
                "reason_codes": r["result"].reason_codes,
            }
        )
        still += r["dlq"]["status"] != "resolved"
    _out(out)
    return 1 if still else 0


def dlq_purge(args: argparse.Namespace, s: Settings) -> int:
    from datetime import UTC, datetime

    from swift_screening.storage.phase3 import Phase3Store

    c = Ctx(s)
    _out({"purged": Phase3Store(c.db).dlq_purge(args.days, datetime.now(UTC))})
    return 0


def replay(args: argparse.Namespace, s: Settings) -> int:
    c = Ctx(s)
    tenant = c.tenant(args.tenant)
    raw = Path(args.file).read_bytes()
    try:
        r = c.service.replay_result(tenant, args.screening_id, raw, args.format)
    except (LookupError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    r["result"] = r["result"].model_dump(mode="json")
    _out(r)
    return 0 if r["same_decision"] else 1


# ---------------------------------------------------------------------- config
def config_cmd(args: argparse.Namespace, s: Settings) -> int:
    from swift_screening.config.versioning import ApprovalError

    c = Ctx(s)
    if args.config_cmd == "record":
        _out({"recorded": c.manager.record(source="cli")})
        return 0
    if args.config_cmd == "verify":
        res = c.manager.verify()
        _out(res)
        return 0 if res["ok"] else 1
    if args.config_cmd == "diff":
        from swift_screening.config.models import load_config
        from swift_screening.evolution.sensitivity import overall

        new = load_config(args.new)
        out = {}
        for tid, chs in c.manager.diff(new).items():
            t = new.tenant(tid)
            out[tid] = {
                "overall": overall(chs),
                "new_config_version": t.config_version if t else None,
                "approved": bool(t and c.manager.approved(tid, t.config_version)),
                "changes": [x.as_dict() for x in chs],
            }
        _out(out)
        return 0
    try:
        res = c.manager.approve(args.tenant, args.config_version, args.approver, args.reason)
    except ApprovalError as exc:
        print(f"REFUSED: {exc.detail}", file=sys.stderr)
        return 3
    _out(res)
    return 0


# ---------------------------------------------------------------------- models
def models_cmd(args: argparse.Namespace, s: Settings) -> int:
    from swift_screening.evolution import gates
    from swift_screening.evolution.registry import RegistryError, compare_scorers, nightly

    c = Ctx(s)
    reg = c.registry
    cmd = args.models_cmd
    try:
        if cmd == "status":
            reg.ensure_seeded()
            _out({k: reg.state(k) | {"versions": reg.versions(k)} for k in ("scorer", "prompt")})
            return 0
        if cmd == "register":
            reg.ensure_seeded()
            text = Path(args.file).read_text(encoding="utf-8")
            _out(reg.register(args.kind, args.version, text, by=args.by, note=args.note or ""))
            return 0
        if cmd == "challenger":
            _out(reg.set_challenger(args.kind, args.version, by=args.by))
            return 0
        if cmd == "gate-prompt":
            return gate_prompt(args, reg)
        if cmd == "promote":
            _out(
                reg.promote(
                    args.kind,
                    args.version,
                    report_id=args.report,
                    approver_id=args.approver,
                    reason=args.reason,
                )
            )
            return 0
        if cmd == "rollback":
            _out(reg.rollback(args.kind, by=args.by, reason=args.reason))
            return 0
        suite = gates.suite(
            cases_file=Path(args.cases), fixtures=Path(args.fixtures), quick=args.quick
        )
        if cmd == "compare":
            reg.ensure_seeded()
            report_id, report = compare_scorers(reg, args.version, suite=suite)
            _out({"report_id": report_id, **report})
            return 0 if report["eligible_pending_signoff"] else 1
        if cmd == "nightly":
            reg.ensure_seeded()
            res = nightly(reg, suite=suite)
            _out(res)
            return 0 if res["ok"] else 1
    except RegistryError as exc:
        print(f"REFUSED: {exc.detail}", file=sys.stderr)
        return 3
    return 2


def gate_prompt(args: argparse.Namespace, reg: Any) -> int:
    """M.8: a prompt version is promoted like a model: register it, run the regression
    suites against it (the command's exit code), store the report, then `models promote`."""
    import subprocess

    text = Path(args.file).read_text(encoding="utf-8")
    reg.register("prompt", args.version, text, by=args.by)
    proc = subprocess.run(args.command, shell=True, check=False, capture_output=True, text=True)  # noqa: S602 - operator-supplied gate command
    report = {
        "gates": {"regression_suites_pass": proc.returncode == 0},
        "eligible_pending_signoff": proc.returncode == 0,
        "reasons": [] if proc.returncode == 0 else [f"gate command exited {proc.returncode}"],
        "command": args.command,
        "output_tail": proc.stdout[-2000:],
    }
    report_id = reg.save_report("prompt", args.version, report)
    _out({"report_id": report_id, **report})
    return 0 if proc.returncode == 0 else 1


# ---------------------------------------------------------------------- drift / governance
def drift_cmd(args: argparse.Namespace, s: Settings) -> int:
    from swift_screening.evolution.drift import drift_report

    c = Ctx(s)
    rep = drift_report(
        c.db,
        c.tenant(args.tenant),
        window_hours=args.window_hours,
        baseline_hours=args.baseline_hours,
        alerts=c.alerts if args.alerts else None,
    )
    _out(rep)
    return 1 if rep["drifting"] else 0


def governance_cmd(args: argparse.Namespace, s: Settings) -> int:
    from swift_screening.evolution.governance import Governance, GovernanceError, benchmark_effect

    c = Ctx(s)
    g = Governance(
        c.db,
        lambda: c.config,
        effect=None if getattr(args, "no_effect", False) else benchmark_effect(c.service),
        config_path=Path(s.config),
    )
    cmd = args.gov_cmd
    try:
        if cmd == "mine":
            _out(g.run_rule_mining(args.tenant))
        elif cmd == "parser-agent":
            created = g.run_parser_agent(args.tenant, min_cluster=args.min_cluster)
            if args.write:
                for p in created:
                    d = Path(args.write) / p["proposal_id"]
                    d.mkdir(parents=True, exist_ok=True)
                    (d / "README.md").write_text(
                        f"# {p['title']}\n\nSignature: `{p['evidence']['signature']}`\n\n"
                        "Masked samples (letters -> x, digits -> 9):\n\n"
                        + "\n\n".join(f"```\n{x}\n```" for x in p["evidence"]["masked_samples"])
                        + "\n\nOpen a pull request with the parser fix and this test; CI runs "
                        "the full suite. Nothing is applied at runtime.\n",
                        encoding="utf-8",
                    )
                    (d / "test_parser_cluster.py").write_text(
                        p["evidence"]["test_skeleton"], encoding="utf-8"
                    )
            _out(created)
        elif cmd == "list":
            _out(g.store.proposals(args.tenant, status=args.status))
        elif cmd == "review":
            _out(
                g.review(
                    args.tenant,
                    args.proposal_id,
                    reviewer_id=args.reviewer,
                    approve=not args.reject,
                    reason=args.reason,
                )
            )
        elif cmd == "apply":
            res = g.apply(args.tenant, args.proposal_id, applied_by=args.by)
            if args.write and res["patched_config"]:
                Path(args.write).write_text(res["patched_config"], encoding="utf-8")
                res["written_to"] = args.write
            _out(res)
    except GovernanceError as exc:
        print(f"REFUSED: {exc.detail}", file=sys.stderr)
        return 3
    return 0


def ops_alerts(args: argparse.Namespace, s: Settings) -> int:
    c = Ctx(s)
    _out(c.alerts.recent(kind=args.kind, limit=args.limit))
    return 0


# ---------------------------------------------------------------------- parser wiring
def register(sub: Any, lists: Any) -> None:
    """Add the Phase 3 sub-commands to the main parser (``sub``) and ``lists`` group."""
    ra = lists.add_parser("refresh-all", help="refresh every configured source, then check SLAs")
    ra.add_argument("--sources", help="list sources YAML (default SWIFT_SCREENING_LIST_SOURCES)")
    ra.set_defaults(fn=lists_refresh_all)
    lists.add_parser("pending", help="snapshots held back by the shrink guard").set_defaults(
        fn=lists_pending
    )
    for name in ("approve", "reject"):
        lp = lists.add_parser(name, help=f"{name} a held-back snapshot (compliance approver)")
        lp.add_argument("--list-id", required=True)
        lp.add_argument("--approver", required=True)
        lp.add_argument("--reason", required=True)
        lp.set_defaults(fn=lists_decide)

    dlq = sub.add_parser("dlq", help="dead-letter queue").add_subparsers(
        dest="dlq_cmd", required=True
    )
    dl = dlq.add_parser("list")
    dl.add_argument("--tenant", default="demo")
    dl.add_argument("--status", default="open", choices=["open", "resolved", "discarded", "all"])
    dl.add_argument("--limit", type=int, default=100)
    dl.set_defaults(fn=dlq_list)
    dr = dlq.add_parser("replay")
    dr.add_argument("dlq_id", nargs="?")
    dr.add_argument("--all", action="store_true", help="replay every open entry of the tenant")
    dr.add_argument("--tenant", default="demo")
    dr.set_defaults(fn=dlq_replay)
    dp = dlq.add_parser("purge", help="drop bodies older than N days")
    dp.add_argument("--days", type=int, required=True)
    dp.set_defaults(fn=dlq_purge)

    rp = sub.add_parser("replay", help="replay a stored screening with its list versions")
    rp.add_argument("screening_id")
    rp.add_argument("file", help="the original input (same bytes)")
    rp.add_argument("--format", default="MT", choices=["MT", "MX", "ENTITY", "PAIR"])
    rp.add_argument("--tenant", default="demo")
    rp.set_defaults(fn=replay)

    cfg = sub.add_parser("config", help="signed config versions").add_subparsers(
        dest="config_cmd", required=True
    )
    cfg.add_parser("record", help="sign + record the active versions").set_defaults(fn=config_cmd)
    cfg.add_parser("verify", help="re-check every recorded signature").set_defaults(fn=config_cmd)
    cd = cfg.add_parser("diff", help="classify a new config file's changes")
    cd.add_argument("new")
    cd.set_defaults(fn=config_cmd)
    ca = cfg.add_parser("approve", help="compliance approval for a config version")
    ca.add_argument("--tenant", required=True)
    ca.add_argument("--config-version", required=True)
    ca.add_argument("--approver", required=True)
    ca.add_argument("--reason", required=True)
    ca.set_defaults(fn=config_cmd)

    models = sub.add_parser("models", help="model registry (champion/challenger)").add_subparsers(
        dest="models_cmd", required=True
    )
    models.add_parser("status").set_defaults(fn=models_cmd)
    mr = models.add_parser("register")
    mr.add_argument("file")
    mr.add_argument("--kind", default="scorer", choices=["scorer", "prompt"])
    mr.add_argument("--version", required=True)
    mr.add_argument("--by", required=True)
    mr.add_argument("--note")
    mr.set_defaults(fn=models_cmd)
    mc = models.add_parser("challenger", help="set (or clear with --version none) the challenger")
    mc.add_argument("--kind", default="scorer", choices=["scorer", "prompt"])
    mc.add_argument("--version", type=lambda v: None if v == "none" else v, required=True)
    mc.add_argument("--by", required=True)
    mc.set_defaults(fn=models_cmd)
    for name in ("compare", "nightly"):
        mp = models.add_parser(name)
        if name == "compare":
            mp.add_argument("--version", required=True)
        mp.add_argument("--cases", default="tests/regression/cases.yaml")
        mp.add_argument("--fixtures", default="fixtures/lists")
        mp.add_argument("--quick", action="store_true", help="smaller benchmark (demo only)")
        mp.set_defaults(fn=models_cmd, kind="scorer")
    mo = models.add_parser("promote")
    mo.add_argument("--kind", default="scorer", choices=["scorer", "prompt"])
    mo.add_argument("--version", required=True)
    mo.add_argument("--report", required=True)
    mo.add_argument("--approver", required=True)
    mo.add_argument("--reason", required=True)
    mo.set_defaults(fn=models_cmd)
    mb = models.add_parser("rollback")
    mb.add_argument("--kind", default="scorer", choices=["scorer", "prompt"])
    mb.add_argument("--by", required=True)
    mb.add_argument("--reason", required=True)
    mb.set_defaults(fn=models_cmd)
    mg = models.add_parser("gate-prompt", help="M.8: register a prompt version and gate it")
    mg.add_argument("file")
    mg.add_argument("--version", required=True)
    mg.add_argument("--by", required=True)
    mg.add_argument(
        "--command",
        default="uv run pytest tests/regression -q",
        help="gate command; must exit 0 for the prompt to be eligible",
    )
    mg.set_defaults(fn=models_cmd)
    dr2 = sub.add_parser("drift", help="drift report per corridor / message type")
    dr2.add_argument("--tenant", default="demo")
    dr2.add_argument("--window-hours", type=float, default=24.0)
    dr2.add_argument("--baseline-hours", type=float, default=24.0 * 7)
    dr2.add_argument("--alerts", action="store_true", help="raise ops alerts for drift")
    dr2.set_defaults(fn=drift_cmd)

    gov = sub.add_parser("governance", help="rule mining / parser agent / review queue")
    gsub = gov.add_subparsers(dest="gov_cmd", required=True)
    gm = gsub.add_parser("mine")
    gm.add_argument("--tenant", default="demo")
    gm.add_argument("--no-effect", action="store_true", help="skip the benchmark estimate")
    gpa = gsub.add_parser("parser-agent")
    gpa.add_argument("--tenant", default="demo")
    gpa.add_argument("--min-cluster", type=int, default=2)
    gpa.add_argument("--write", help="write a PR bundle per proposal into this directory")
    gl = gsub.add_parser("list")
    gl.add_argument("--tenant", default="demo")
    gl.add_argument("--status")
    gr = gsub.add_parser("review")
    gr.add_argument("proposal_id")
    gr.add_argument("--tenant", default="demo")
    gr.add_argument("--reviewer", required=True)
    gr.add_argument("--reason", required=True)
    gr.add_argument("--reject", action="store_true")
    ga = gsub.add_parser("apply")
    ga.add_argument("proposal_id")
    ga.add_argument("--tenant", default="demo")
    ga.add_argument("--by", required=True)
    ga.add_argument("--write", help="write the patched config file here")
    for p in (gm, gpa, gl, gr, ga):
        p.set_defaults(fn=governance_cmd)

    oa = sub.add_parser("ops", help="operational alerts").add_subparsers(
        dest="ops_cmd", required=True
    )
    al = oa.add_parser("alerts")
    al.add_argument("--kind")
    al.add_argument("--limit", type=int, default=50)
    al.set_defaults(fn=ops_alerts)
