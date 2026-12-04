"""
The shared shape every eval reports in.

I have nine eval files now, written over several weeks, each printing a table
laid out for whatever question I was asking at the time. That was fine while I
read them one at a time. Comparing a run against last week's run means reading
all nine at once, and for that they have to agree on what a result *is*.

This module is that agreement and nothing else. No metrics, no thresholds, no
opinion about what counts as good -- those stay in the eval files and in
metric_registry.py. Three things:

    summarize_by_metric(result)   a deepeval EvaluationResult -> per-metric stats
    flatten_nested(ns, summary)   those stats -> flat dotted metric ids
    prefix_flat(ns, flat)         an already-flat dict -> the same id space

PER METRIC, NOT PER RUN
-----------------------
Most of my eval files run several metrics over the same cases: the triad runs
three, the application eval runs correctness + completeness + style, leakage
runs two G-Evals. Averaging those into one number per file would let a real
drop in one metric hide behind two that held steady, which is the exact thing
I am building this to catch. So the summary is keyed by metric name, always,
even for a file that runs a single one.

THE ID SPACE
------------
Every number ends up as a string:

    <namespace>.<source>.<stat>          retriever.contextual_recall.avg_score
                                         safety.leakage.prompt_leakage.avg_score
                                         ops.latency.end_to_end.p95

The namespaces mirror the folders: component, pipeline, then the three
dimensions of the application level, which are siblings rather than one
containing the others.

These strings are the only contract between the evals, the registry and
compare.py. Renaming a metric renames its id, and that shows up in a comparison
as one `dropped` plus one `new` instead of a silent hole -- which is what I
want, because a metric that quietly stops being measured looks identical to a
metric that is passing.

ERRORS ARE NOT FAILURES
-----------------------
deepeval puts a per-metric `error` string on a judge call that failed and
leaves `score` as None. The obvious extractor counts that as a failed test,
which turns a rate-limited judge into a reported quality drop -- a wrong number
that looks exactly like a right one. I hit the rate limit twice while building
the earlier evals, so this is not hypothetical. Errors get their own count,
stay out of the score statistics, and show up in the printed summary.

JUDGE COST
----------
MetricData carries `evaluation_cost`, which is what the judge cost -- separate
from what the pipeline cost, which eval_cost.py measures. One is what I spend
running Atlas, the other what I spend grading it. Summing it means a full run
reports its own price.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

# The eval package root, for data files shared across levels.
#
# This exists because of something the restructure taught me: every file that
# found its data with Path(__file__).parent broke the moment it moved into a
# subfolder, while the two that went through settings.golden_dataset -- anchored
# to the repo root in config.py -- moved without being touched. Writing
# .parent.parent from inside a subfolder would put the same fragility back, one
# level deeper. Name the anchor once instead.
EVAL_ROOT = Path(__file__).parent


def load_goldens(path: str | Path) -> Any:
    """Read a golden/probe JSON file."""
    return json.loads(Path(path).read_text())


def slug(name: str) -> str:
    """
    'Contextual Recall' -> 'contextual_recall'. Metric names are written for
    people; ids have to survive being a dict key and a CLI argument.

    The bracket strip is for deepeval's own naming. A G-Eval calls itself
    "Corpus Leakage [GEval]", which slugged to `corpus_leakage_[geval]` -- the
    smoke run put square brackets inside every id the leakage eval produced. I
    drop any trailing bracketed tag rather than `[GEval]` specifically, so a
    future suffix does not bring it back.

    What this costs: the snapshot id no longer matches the name deepeval
    prints in its own table. Worth it, because metric ids become permanent as
    soon as a baseline is blessed -- renaming one after that shows up in a
    comparison as a `dropped` plus a `new`, which is the exact noise the
    report is meant to avoid.
    """
    name = re.sub(r"\s*\[[^\]]*\]", "", name)
    return name.strip().lower().replace(" ", "_").replace("-", "_")


def summarize_by_metric(result: Any) -> dict[str, dict[str, float]]:
    """
    A deepeval EvaluationResult -> {metric_name: {n, pass_rate, avg_score, ...}}.

    Checked against deepeval 4.2.6: result.test_results is a list of TestResult
    dataclasses, each with metrics_data, a list of MetricData carrying name,
    success, score, error and evaluation_cost. The getattr chain guards the two
    field names most likely to move in a version bump, because an extractor
    that silently returns an empty summary would read downstream as every
    metric disappearing at once.
    """
    test_results = getattr(result, "test_results", None)
    if test_results is None:
        test_results = result if isinstance(result, list) else []

    buckets: dict[str, dict[str, Any]] = {}
    for test in test_results:
        metrics = getattr(test, "metrics_data", None) or getattr(test, "metrics", None) or []
        for metric in metrics:
            name = getattr(metric, "name", "unknown")
            bucket = buckets.setdefault(
                name, {"scores": [], "passed": 0, "total": 0, "errors": 0, "cost": 0.0}
            )
            bucket["total"] += 1

            if getattr(metric, "error", None):
                # The judge failed. Not a quality signal in either direction.
                bucket["errors"] += 1
                continue

            score = getattr(metric, "score", None)
            if score is not None:
                bucket["scores"].append(score)
            if getattr(metric, "success", False):
                bucket["passed"] += 1
            bucket["cost"] += getattr(metric, "evaluation_cost", None) or 0.0

    summary: dict[str, dict[str, float]] = {}
    for name, bucket in buckets.items():
        scores = bucket["scores"]
        # Scored = attempted minus errored. Dividing by total would quietly
        # report a lower pass rate on a run where the judge fell over.
        scored = bucket["total"] - bucket["errors"]
        summary[name] = {
            "n": bucket["total"],
            "errors": bucket["errors"],
            "pass_rate": (100 * bucket["passed"] / scored) if scored else 0.0,
            "avg_score": (sum(scores) / len(scores)) if scores else math.nan,
            "min_score": min(scores) if scores else math.nan,
            "max_score": max(scores) if scores else math.nan,
            "judge_cost_usd": round(bucket["cost"], 6),
        }
    return summary


def flatten_nested(namespace: str, summary: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """{metric: {stat: value}} -> {'namespace.metric_slug.stat': value}."""
    return {
        f"{namespace}.{slug(metric)}.{stat}": value
        for metric, stats in summary.items()
        for stat, value in stats.items()
    }


def prefix_flat(namespace: str, flat: dict[str, Any]) -> dict[str, Any]:
    """{'source.stat': value} -> {'namespace.source.stat': value}.

    The cost and reliability evals already return flat dicts from their own
    report() functions -- they were never judge-scored, so they never had a
    per-metric shape to summarize. They only need the namespace.
    """
    return {f"{namespace}.{key}": value for key, value in flat.items()}


def print_summary(title: str, summary: dict[str, dict[str, Any]]) -> None:
    """Per-metric recap, printed under deepeval's own report when a file is run
    on its own. The suite prints the whole snapshot instead, so this is for me
    running one eval, not for the orchestrator."""
    print("\n" + "=" * 72)
    print(f"{title}  (per-metric summary)")
    print("=" * 72)
    for name, stats in summary.items():
        # Not every entry is a judge metric. The leakage eval contributes a
        # `Propagation` row carrying deterministic counts and no score at all,
        # so every field here is optional -- an earlier version assumed
        # avg_score and died with a KeyError after the judging was paid for.
        parts = [f"  {name:<24}"]
        if "avg_score" in stats:
            avg = stats["avg_score"]
            # nan != nan is the cheapest nan test and needs no import here.
            parts.append(f"avg={avg:.3f}" if avg == avg else "avg=  nan")
        if "pass_rate" in stats:
            parts.append(f"pass_rate={stats['pass_rate']:5.1f}%")
        if "passed" in stats:
            parts.append(f"passed={stats['passed']}/{stats['n']}")
        elif "n" in stats:
            parts.append(f"n={stats['n']}")
        if stats.get("judge_cost_usd"):
            parts.append(f"judge=${stats['judge_cost_usd']:.4f}")
        if stats.get("errors"):
            parts.append(f"ERRORS={stats['errors']}")
        print("  ".join(parts))
    print("=" * 72)
