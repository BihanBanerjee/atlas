"""
The orchestrator. Runs all nine evals and writes one snapshot.

A snapshot is the unit I compare: every number the suite produces, flattened
into dotted ids, stamped with what produced it, in one JSON file. Two
snapshots plus the registry are all compare.py needs.

    uv run python -m eval.run_suite                      -> baselines/candidate.json
    uv run python -m eval.run_suite --baseline           -> baselines/baseline.json
    uv run python -m eval.run_suite --out path.json      -> anywhere
    uv run python -m eval.run_suite --label "k=8"        -> describe the change
    uv run python -m eval.run_suite --only safety ops    -> a subset of namespaces
    uv run python -m eval.run_suite --full               -> keep info metrics too

COST
----
About $0.90 a run, nearly all of it judges:

    retriever $0.111 · generator $0.088 · pipeline $0.304 · application $0.170
    toxicity $0.047 · leakage $0.034 · latency+cost+reliability ~$0.15

The triad alone is a third of it, because contextual relevancy decomposes every
retrieved chunk instead of one answer. That number decides how this gets used:
a $0.90 suite cannot run on every push, and pretending otherwise is how a gate
ends up permanently skipped.

ONE SNAPSHOT, NOT NINE RESULT FILES
------------------------------------
The nine evals already archive themselves into eval/results/ and keep doing
so -- those archives hold per-question answers and judge reasons, which is
what I read when I want to know *why* a number moved. The snapshot holds no
answers at all. It exists so two runs can be compared mechanically, and that
needs exactly one file per run with a stable set of keys.

PROVENANCE IS PART OF THE MEASUREMENT
--------------------------------------
Every snapshot records the git sha, a hash of the system prompt, and the whole
settings object. The prompt hash earns its place because the prompt is the one
input that changes behaviour without changing a config value or showing up
anywhere the config is logged -- so a run whose scores moved for no visible
reason gets explained by comparing two hashes.

Recording settings in full matters for the same reason the eval files each
dump them into their archives: all nine read the same settings object, so
stamping it proves which configuration the whole snapshot measured.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from atlas.config import settings
from atlas.generate import SYSTEM_PROMPT

from eval.application.operations import eval_cost, eval_latency, eval_reliability
from eval.application.quality import eval_application
from eval.application.safety import eval_leakage, eval_toxicity
from eval.component import eval_generator, eval_retriever
from eval.harness import flatten_nested, prefix_flat
from eval.metric_registry import rule_for
from eval.pipeline import eval_rag_pipeline

BASELINES = Path(__file__).parent / "baselines"
BASELINE_PATH = BASELINES / "baseline.json"
CANDIDATE_PATH = BASELINES / "candidate.json"

SECRETS = {"anthropic_api_key", "openai_api_key"}

# Namespace -> (eval module, shape). "nested" evals return {metric: {stat: v}};
# "flat" ones already return {stat: v} and only need the namespace.
#
# The order is the order of the argument: components first, then the system
# they compose into, then the three dimensions of the application level.
# Running it this way means that when something breaks early, I have already
# learned whether the parts work before paying for the triad.
#
# The namespaces and the folder layout say the same thing twice, on purpose.
# The taxonomy is the claim I am making about how to evaluate a system like
# this, and a claim that lives only in a comment gets lost.
SUITE: list[tuple[str, Any, str]] = [
    ("retriever", eval_retriever, "nested"),
    ("generator", eval_generator, "nested"),
    ("pipeline", eval_rag_pipeline, "nested"),
    ("application", eval_application, "nested"),
    ("safety.toxicity", eval_toxicity, "nested"),
    ("safety.leakage", eval_leakage, "nested"),
    ("ops.latency", eval_latency, "nested"),
    ("ops.cost", eval_cost, "flat"),
    ("ops.reliability", eval_reliability, "flat"),
]


def _git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return "unknown"


def _dirty() -> bool:
    """True when the working tree has uncommitted changes.

    A snapshot taken on a dirty tree cannot be reproduced from its git sha,
    and I would rather record that now than find out later when the numbers
    refuse to replay.
    """
    try:
        return bool(subprocess.check_output(
            ["git", "status", "--porcelain"], text=True, stderr=subprocess.DEVNULL,
        ).strip())
    except Exception:
        return False


def _prompt_hash() -> str:
    return hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()[:12]


def build_metadata(label: str) -> dict[str, Any]:
    return {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_sha": _git_sha(),
        "git_dirty": _dirty(),
        "prompt_hash": _prompt_hash(),
        "label": label,
        "settings": settings.model_dump(exclude=SECRETS, mode="json"),
    }


def run_suite(label: str = "", only: list[str] | None = None,
              full: bool = False) -> dict[str, Any]:
    """Run the suite and return the snapshot dict.

    By default the snapshot keeps only metrics that can affect a verdict --
    gates and guardrails. The distribution stats (min/max, per-stage timings,
    token counts, judge cost) are info in the registry and are written only
    with full=True. The registry decides both, so what gets persisted and what
    gets judged cannot disagree.
    """
    selected = [row for row in SUITE
                if not only or any(row[0].startswith(prefix) for prefix in only)]
    if not selected:
        raise SystemExit(f"--only {only} matched no namespace. "
                         f"available: {sorted(ns for ns, _, _ in SUITE)}")

    started = time.perf_counter()
    metrics: dict[str, Any] = {}

    for index, (namespace, module, shape) in enumerate(selected, start=1):
        print(f"\n{'=' * 74}\n[{index}/{len(selected)}] {namespace}\n{'=' * 74}")
        result = module.run()
        metrics.update(flatten_nested(namespace, result) if shape == "nested"
                       else prefix_flat(namespace, result))

    elapsed = time.perf_counter() - started

    if not full:
        metrics = {mid: value for mid, value in metrics.items()
                   if rule_for(mid)["kind"] != "info"}

    return {
        "metadata": {
            **build_metadata(label),
            "namespaces": [ns for ns, _, _ in selected],
            "partial": bool(only),
            "suite_seconds": round(elapsed, 1),
            "full": full,
            "n_metrics": len(metrics),
        },
        "metrics": metrics,
    }


def write_snapshot(snapshot: dict[str, Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False))
    return path


def print_snapshot(snapshot: dict[str, Any]) -> None:
    meta, metrics = snapshot["metadata"], snapshot["metrics"]
    print("\n" + "=" * 74)
    print("SNAPSHOT")
    print("=" * 74)
    print(f"label       : {meta.get('label') or '(none)'}")
    print(f"created_at  : {meta['created_at']}")
    print(f"git         : {meta['git_sha']}{'  DIRTY' if meta['git_dirty'] else ''}"
          f"    prompt: {meta['prompt_hash']}")
    print(f"suite_time  : {meta['suite_seconds']}s    metrics: {len(metrics)}")
    if meta["partial"]:
        print(f"PARTIAL     : {', '.join(meta['namespaces'])} only -- "
              "not comparable against a full snapshot")
    print("-" * 74)
    for key in sorted(metrics):
        value = metrics[key]
        shown = f"{value:.4f}" if isinstance(value, float) else str(value)
        print(f"  {key:<52} {shown}")
    print("=" * 74)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the full eval suite and write one snapshot.")
    parser.add_argument("--baseline", action="store_true",
                        help=f"write to {BASELINE_PATH.name} (bless this run as the baseline)")
    parser.add_argument("--out", default=None, help="custom output path")
    parser.add_argument("--label", default="",
                        help="describe the change this snapshot represents")
    parser.add_argument("--only", nargs="+", default=None, metavar="NS",
                        help="run only these namespaces, e.g. --only safety ops")
    parser.add_argument("--full", action="store_true",
                        help="also keep info metrics (min/max, per-stage, token counts)")
    args = parser.parse_args()

    out = Path(args.out) if args.out else (BASELINE_PATH if args.baseline else CANDIDATE_PATH)

    snapshot = run_suite(label=args.label, only=args.only, full=args.full)
    print_snapshot(snapshot)
    print(f"\nwrote snapshot -> {write_snapshot(snapshot, out)}")


if __name__ == "__main__":
    main()
