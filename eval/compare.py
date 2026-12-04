"""
The decision function. Two snapshots in, one verdict out.

    PASS    no gate blocked, no guardrail regressed. Safe to promote.
    REVIEW  a guardrail regressed past tolerance. I decide.
    FAIL    a gate regressed. Blocked.

The exit code is what makes this a gate rather than a report: PASS=0, FAIL=1,
REVIEW=2. A build step that runs this and checks the status is the whole
mechanism; everything else in the suite exists to make these two numbers worth
trusting.

    uv run python -m eval.compare
    uv run python -m eval.compare --baseline a.json --candidate b.json --all

WHAT THIS FILE DOES NOT DECIDE
-------------------------------
No thresholds, no metric names. Direction, kind and tolerance all come from
metric_registry.py, so changing what counts as a regression means editing the
registry -- where the reasoning is written down -- instead of the comparison
logic, where it would be invisible. If this file ever grows an
`if metric_id ==` branch, that branch belongs in the registry.

AN IMPROVEMENT IS NEVER PENALISED
----------------------------------
A metric moving in its good direction is `improved` and stops there, however
far it moved. That asymmetry is deliberate: this is a safety net, not a change
detector. A suspiciously large improvement is still worth my attention, which
is what the printed delta is for, but it must never block -- a gate that fires
on good news gets disabled.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from eval.metric_registry import rule_for

BASELINES = Path(__file__).parent / "baselines"
BASELINE_PATH = BASELINES / "baseline.json"
CANDIDATE_PATH = BASELINES / "candidate.json"

EXIT_CODE = {"PASS": 0, "FAIL": 1, "REVIEW": 2}


def load(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


def _is_number(value: Any) -> bool:
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and not (isinstance(value, float) and math.isnan(value)))


def _as_verdict(value: Any) -> bool:
    """Normalise an SLO/budget verdict to a boolean.

    The operational evals report these as the strings "PASS" and "FAIL",
    because that is what reads well in their own output. Using Python's
    truthiness instead would make both of them True -- every non-empty string
    is -- so a budget going from FAIL to PASS would score as a regression and
    PASS to FAIL as an improvement. Exactly backwards, on the metrics whose
    only job is to say whether a limit was met.
    """
    if isinstance(value, str):
        return value.strip().upper() in {"PASS", "OK", "TRUE", "YES"}
    return bool(value)


def classify(mid: str, before: Any, after: Any, rule: dict[str, Any]) -> dict[str, Any]:
    """One metric, one status."""
    row: dict[str, Any] = {
        "id": mid, "baseline": before, "candidate": after,
        "kind": rule["kind"], "direction": rule["direction"],
        "delta": None, "status": None,
    }

    # Present on one side only. A structural change rather than a numeric one,
    # and worth surfacing loudly: a metric that silently stopped being measured
    # looks exactly like a metric that is passing.
    if before is None:
        row["status"] = "new"
        return row
    if after is None:
        row["status"] = "dropped"
        return row

    if rule["kind"] == "info":
        if _is_number(before) and _is_number(after):
            row["delta"] = after - before
        row["status"] = "info"
        return row

    # SLO/budget verdicts: met -> not met is the regression. Booleans and the
    # "PASS"/"FAIL" strings the operational evals emit both land here.
    if rule.get("bool") or isinstance(before, bool) or isinstance(after, bool):
        was, now = _as_verdict(before), _as_verdict(after)
        if was == now:
            row["status"] = "flat"
        elif now:
            row["status"] = "improved"
        else:
            row["status"] = "blocked" if rule["kind"] == "gate" else "regressed"
        return row

    if not (_is_number(before) and _is_number(after)):
        # Strings and dicts -- the reliability failure categories, the budget
        # verdict text -- are recorded, never judged.
        row["status"] = "info"
        return row

    delta = after - before
    row["delta"] = delta

    improved = (delta > 0) if rule["direction"] == "higher" else (delta < 0)
    if improved:
        row["status"] = "improved"
        return row

    tolerance = max(rule["tol"], rule["rel_tol"] * abs(before))
    row["tolerance"] = tolerance
    if abs(delta) <= tolerance:
        row["status"] = "flat"
    else:
        row["status"] = "blocked" if rule["kind"] == "gate" else "regressed"
    return row


def compare(baseline: dict[str, Any], candidate: dict[str, Any]) -> tuple[str, list[dict]]:
    before = baseline.get("metrics", {})
    after = candidate.get("metrics", {})

    rows = [classify(mid, before.get(mid), after.get(mid), rule_for(mid))
            for mid in sorted(set(before) | set(after))]

    if any(row["status"] == "blocked" for row in rows):
        verdict = "FAIL"
    elif any(row["status"] == "regressed" for row in rows):
        verdict = "REVIEW"
    else:
        verdict = "PASS"
    return verdict, rows


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return "nan" if math.isnan(value) else f"{value:.4g}"
    if isinstance(value, dict):
        return "{...}" if value else "{}"
    return str(value)


def print_report(verdict: str, rows: list[dict], show_all: bool = False) -> None:
    order = {"blocked": 0, "regressed": 1, "dropped": 2, "new": 3,
             "improved": 4, "flat": 5, "info": 6}
    shown = [row for row in rows if show_all or row["kind"] != "info"]
    shown.sort(key=lambda row: (order.get(row["status"], 9), row["id"]))

    print("=" * 104)
    print(f"{'metric':<54} {'baseline':>10} {'candidate':>10} {'delta':>10}  status")
    print("-" * 104)
    for row in shown:
        delta = row["delta"]
        delta_str = (f"{delta:+.4g}"
                     if isinstance(delta, (int, float)) and not isinstance(delta, bool)
                     else "")
        marker = "  <<<" if row["status"] in ("blocked", "regressed") else ""
        print(f"{row['id']:<54} {_fmt(row['baseline']):>10} {_fmt(row['candidate']):>10} "
              f"{delta_str:>10}  {row['status']}{marker}")

    counts = Counter(row["status"] for row in rows)
    print("-" * 104)
    print("  ".join(f"{status}={counts[status]}" for status in
                    ["blocked", "regressed", "improved", "flat", "new", "dropped", "info"]
                    if counts[status]))
    if not show_all and counts["info"]:
        print(f"({counts['info']} info metrics hidden; pass --all to show them)")
    print("=" * 104)
    print("VERDICT: " + {
        "PASS": "PASS   -- no gate blocked, no guardrail regressed. Safe to promote.",
        "REVIEW": "REVIEW -- a guardrail regressed past tolerance. I decide.",
        "FAIL": "FAIL   -- a gate regressed. Blocked.",
    }[verdict])
    print("=" * 104)


def _describe(label: str, snapshot: dict[str, Any], fallback: str) -> str:
    meta = snapshot.get("metadata", {})
    dirty = "  DIRTY" if meta.get("git_dirty") else ""
    return (f"{label:<10}: {meta.get('label') or fallback}   "
            f"({meta.get('git_sha', '?')}, prompt {meta.get('prompt_hash', '?')}{dirty})")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare two eval snapshots and return a verdict.")
    parser.add_argument("--baseline", default=str(BASELINE_PATH))
    parser.add_argument("--candidate", default=str(CANDIDATE_PATH))
    parser.add_argument("--all", action="store_true", help="also show info metrics")
    args = parser.parse_args()

    baseline, candidate = load(args.baseline), load(args.candidate)

    print(_describe("baseline", baseline, args.baseline))
    print(_describe("candidate", candidate, args.candidate))

    # A partial snapshot has fewer metrics by design, and every missing one
    # would read as `dropped`. Say so rather than print forty false alarms.
    if baseline.get("metadata", {}).get("partial") or candidate.get("metadata", {}).get("partial"):
        print("\nWARNING: one of these snapshots is partial (--only). Metrics absent "
              "from it will show as dropped/new and the verdict is not meaningful.\n")

    if baseline.get("metadata", {}).get("prompt_hash") != \
            candidate.get("metadata", {}).get("prompt_hash"):
        print("note: the system prompt differs between these runs.\n")

    verdict, rows = compare(baseline, candidate)
    print_report(verdict, rows, show_all=args.all)
    sys.exit(EXIT_CODE[verdict])


if __name__ == "__main__":
    main()
