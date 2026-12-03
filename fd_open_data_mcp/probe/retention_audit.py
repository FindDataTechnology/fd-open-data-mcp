"""Retention eviction chain probe (fix-retention-eviction-concurrency 3.1).

Chain: retention contract → victim selection → quarantine move → observation
delete → row-count reconciliation commits (does NOT silently roll back).

The chain failed silently for two days: any concurrent crawl appending one
`observation_revisions` row made the old global-count invariant raise, and the
whole eviction rolled back (exit=2). Nothing reported it — this probe is that
reporting.

Exit codes (chain-electrification, four states that never masquerade):
  0 nothing-to-evict   the chain is healthy; no family currently has victims
  1 evicted-or-pending eviction ran and committed, or victims are waiting
  2 failed             the eviction itself failed (the defect this probe exists for)
  3 cannot-judge       DB unreadable / probe could not form a verdict

Evidence is the eviction script's OWN exit code and output — never a constant
written here. A probe that asserted "the script should work" would have passed
throughout the two days it did not.

Read-only by default: it runs the eviction in dry-run mode, so it never moves a
row. The `--apply` path exists for the scheduled reader, which must exercise the
real transaction to be worth anything.

Usage:
    FD_OPEN_DATA_MCP_DATABASE_URL=postgresql+psycopg://... \\
        python -m fd_open_data_mcp.probe.retention_audit

    python -m fd_open_data_mcp.probe.retention_audit --self-test
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

PROBE_LABEL = "chain-probe:fd-open-data-mcp-retention"

#: Verdict classes, keyed off the eviction script's exit code (see its main()).
EVICT_OK = 0        # nothing to evict
EVICT_MOVED = 1     # dry-run found victims, or --apply moved rows
EVICT_FAILED = 2    # the transaction rolled back / any exception

#: `行数对账通过：观测 −N / 隔离 +N` — the reconciliation line the fix must keep
#: producing. Its absence on a successful apply is itself a violation.
RECON_LINE = re.compile(r"行数对账通过：观测 −([\d,]+) / 隔离 \+([\d,]+)")


def classify(rc: int | None, stdout: str, stderr: str) -> tuple[int, str]:
    """Pure four-state verdict over the eviction run's own result."""
    if rc is None:
        return 3, f"cannot-judge: eviction produced no exit code ({stderr.strip()[:200]})"
    if rc == EVICT_FAILED:
        # The invariant that used to fire on concurrent writes lands here.
        return 2, f"failed: eviction exited {rc}: {stderr.strip()[:400]}"
    if rc not in (EVICT_OK, EVICT_MOVED):
        return 3, f"cannot-judge: unexpected eviction exit code {rc}"
    if rc == EVICT_OK:
        return 0, "nothing-to-evict: no family currently has victims"
    m = RECON_LINE.search(stdout)
    if m:
        return 1, f"evicted-or-pending: reconciliation passed (obs −{m.group(1)} / quarantine +{m.group(2)})"
    if "dry-run" in stdout:
        return 1, "evicted-or-pending: victims exist (dry-run; nothing moved)"
    # Exit 1 without either marker means the plan printed but the reconcile line
    # never did — treat as a violation rather than a pass.
    return 2, "failed: eviction exited 1 but produced no reconciliation line"


def _find_script(name: str = "evict_retention_window.py") -> Path | None:
    """Locate the eviction script using the reconciler's established order.

    Relative-to-__file__ only works from a repo checkout. In the scraw image
    the package is installed under site-packages while the scripts are vendored
    at /app/scripts, so a source-relative lookup finds nothing and the probe
    reported cannot-judge instead of running. Same search dirs as
    refresh/reconciler.py::_read_script, so there is one convention, not two.
    """
    import os
    here = Path(__file__).resolve().parents[2] / "scripts" / name
    search = [str(here.parent), "/app/scripts", "/opt/fd-scripts", os.environ.get("FD_SCRIPTS_DIR", "")]
    for base in search:
        if not base:
            continue
        p = Path(base) / name
        if p.is_file():
            return p
    return None


def collect_evidence(*, apply: bool, db_url: str | None, timeout: int = 300) -> dict:
    """Run the eviction script and capture its native result."""
    script = _find_script()
    if script is None:
        return {"ran": False, "stderr": "eviction script not found in repo scripts, /app/scripts, /opt/fd-scripts or FD_SCRIPTS_DIR"}
    cmd = [sys.executable, str(script)]
    if db_url:
        cmd += ["--db-url", db_url]
    if apply:
        cmd += ["--apply"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {"ran": True, "rc": proc.returncode,
                "stdout": proc.stdout, "stderr": proc.stderr}
    except subprocess.TimeoutExpired:
        return {"ran": False, "stderr": f"eviction timed out after {timeout}s"}
    except Exception as exc:  # noqa: BLE001 - probe must report, not crash
        return {"ran": False, "stderr": f"{type(exc).__name__}: {exc}"}


def verify(ev: dict) -> tuple[int, str]:
    if not ev.get("ran"):
        return 3, f"cannot-judge: {ev.get('stderr', 'eviction did not run')}"
    return classify(ev.get("rc"), ev.get("stdout") or "", ev.get("stderr") or "")


def _self_test() -> int:
    """Four states, plus the two that used to be indistinguishable."""
    arms = [
        ("nothing to evict ⇒ 0", (0, "", ""), 0),
        ("dry-run with victims ⇒ 1", (1, "dry-run：未改动任何行", ""), 1),
        ("apply with reconcile line ⇒ 1",
         (1, "行数对账通过：观测 −1,234 / 隔离 +1,234", ""), 1),
        ("the real defect: rollback ⇒ 2",
         (2, "", "RuntimeError: 行数不变式失败：observation_revisions 变化 +11 行"), 2),
        ("exit 1 without reconcile ⇒ 2", (1, "计划打印了但没对账", ""), 2),
        ("no exit code ⇒ 3", (None, "", "timeout"), 3),
        ("unexpected code ⇒ 3", (7, "", ""), 3),
    ]
    bad = [(n, exp, got) for n, args, exp in arms
           for got in [classify(*args)[0]] if got != exp]
    for n, _, exp in arms:
        print(("✓" if not any(b[0] == n for b in bad) else "✗"), n, f"(expect {exp})")
    print(f"\n{len(arms) - len(bad)}/{len(arms)} 通过")
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    if "--self-test" in argv:
        return _self_test()
    apply = "--apply" in argv
    db_url = None
    if "--db-url" in argv:
        db_url = argv[argv.index("--db-url") + 1]
    ev = collect_evidence(apply=apply, db_url=db_url)
    rc, verdict = verify(ev)
    print(json.dumps({"verdict": verdict, "apply": apply,
                      "evidence": {k: v for k, v in ev.items() if k != "stdout"}
                      | {"stdout_tail": (ev.get("stdout") or "")[-2000:]}},
                     ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
