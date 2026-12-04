"""
Turn N repeated snapshots into the tolerances metric_registry.py should hold.

Run the identical suite several times with nothing changed, point this at the
snapshots, and it prints -- per metric -- the mean, the spread, and a suggested
tolerance. I copy those into the registry by hand. This file never edits the
registry: a tolerance is a judgement about what counts as a real change, and it
should be written down by someone who can also write down why.

    uv run python -m eval.run_suite --full --out eval/baselines/noise-1.json
    uv run python -m eval.run_suite --full --out eval/baselines/noise-2.json
    uv run python -m eval.run_suite --full --out eval/baselines/noise-3.json
    uv run python -m eval.noise_floor eval/baselines/noise-*.json

--full matters: without it the suite drops info metrics, and those are exactly
the ones I want spread figures for before deciding whether any deserve to be
promoted to a guardrail.

WHY THREE RUNS AND NOT TEN
---------------------------
Ten is the right number. Three is what I ran, and the reason is money, not
method.

The suite costs about $0.90 a run, almost entirely judge tokens -- the triad
alone is $0.304 because contextual relevancy decomposes every retrieved chunk.
Ten runs is $9.00 against a $10 ceiling that already had other work to pay for.
Three runs is $2.71 and leaves the budget intact.

What that costs in confidence, stated plainly rather than hidden behind a
number printed to three decimals:

  - A standard deviation estimated from three points is itself very uncertain.
    Its 95% confidence interval spans roughly 0.5x to 6x the true value, so a
    tolerance derived from it can be wrong by a large factor either way.
  - Too small and the gate cries wolf on noise. Too large and a real
    regression slips through as "flat". The first failure corrects itself --
    I investigate and widen the band. The second is silent.
  - So where the two disagree, this suggests the WIDER of 2*sigma and the full
    observed range. With three samples the expected range of a normal variable
    is about 1.7 sigma, which makes the range a useful second opinion that does
    not depend on the sigma estimate being good.

The honest claim this supports is "tolerances were measured over three runs of
an unchanged pipeline", not "tolerances are two standard deviations". Any
metric whose number came from n=3 is marked as such in the registry, and these
should be re-derived when there is budget for ten. That is a measurement debt,
recorded, not something overlooked.

WHAT A ZERO MEANS
-----------------
Some metrics will show a spread of exactly zero: the propagation string checks,
the question counts, the judge-error counts, and -- if temperature 0 is holding
-- the token and cost figures. That zero is not a small number, it is a
different kind of number. It says the metric is deterministic, which means its
tolerance is zero by fact rather than by estimate, and it is the evidence that
these can be gated hard while the judged ones cannot.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from pathlib import Path
from typing import Any

from eval.metric_registry import rule_for


def load_snapshots(paths: list[str]) -> list[dict[str, Any]]:
    snapshots = [json.loads(Path(p).read_text()) for p in paths]
    if len(snapshots) < 2:
        raise SystemExit("need at least two snapshots to measure spread")
    return snapshots


def _numeric(value: Any) -> bool:
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and not (isinstance(value, float) and math.isnan(value)))


def spread(values: list[float]) -> dict[str, float]:
    """Mean, sample sigma, range, and the two candidate tolerances."""
    mean = statistics.fmean(values)
    sigma = statistics.stdev(values) if len(values) > 1 else 0.0
    value_range = max(values) - min(values)
    return {
        "mean": mean,
        "sigma": sigma,
        "range": value_range,
        # Two sigma is the textbook band; the observed range is the second
        # opinion that does not depend on sigma being well estimated from a
        # handful of points. The suggestion is the wider of the two.
        "two_sigma": 2 * sigma,
        "suggested_tol": max(2 * sigma, value_range),
        # As a fraction of the mean, for the metrics whose registry rule uses a
        # relative tolerance (latency, cost) rather than an absolute one.
        "suggested_rel_tol": (max(2 * sigma, value_range) / abs(mean)) if mean else 0.0,
    }


def collect(snapshots: list[dict[str, Any]]) -> tuple[dict[str, dict], list[str]]:
    """Per-metric spread, plus the ids that were not in every snapshot."""
    all_ids = sorted({mid for snap in snapshots for mid in snap.get("metrics", {})})

    stats: dict[str, dict] = {}
    inconsistent: list[str] = []

    for mid in all_ids:
        values = [snap["metrics"].get(mid) for snap in snapshots]
        if any(value is None for value in values):
            inconsistent.append(mid)
            continue
        if not all(_numeric(value) for value in values):
            continue
        stats[mid] = spread([float(value) for value in values])

    return stats, inconsistent


def report(stats: dict[str, dict], inconsistent: list[str], n: int) -> None:
    deterministic = {mid: s for mid, s in stats.items() if s["range"] == 0}
    noisy = {mid: s for mid, s in stats.items() if s["range"] > 0}

    print("=" * 108)
    print(f"NOISE FLOOR over {n} runs of an unchanged pipeline")
    print("=" * 108)

    if n < 10:
        print(f"n={n}. Ten is the right number; this is what the budget allowed "
              f"(~$0.90 a run).")
        print("A sigma from this few points is uncertain by roughly a factor of two in")
        print("either direction, so the suggestion below is the WIDER of 2*sigma and the")
        print("full observed range. Treat these as measured-but-provisional.")
        print("-" * 108)

    print(f"\nDETERMINISTIC -- zero spread across all {n} runs ({len(deterministic)} metrics)")
    print("  These can be gated with tolerance 0 as a fact, not an estimate.")
    for mid in sorted(deterministic):
        rule = rule_for(mid)
        print(f"    {mid:<56} {deterministic[mid]['mean']:>12.4f}   [{rule['kind']}]")

    print(f"\nNOISY -- moves between identical runs ({len(noisy)} metrics)")
    print(f"{'metric':<56} {'mean':>10} {'sigma':>9} {'range':>9} "
          f"{'tol':>9} {'rel':>7}  kind")
    print("-" * 108)
    for mid in sorted(noisy, key=lambda m: -noisy[m]["suggested_rel_tol"]):
        s = noisy[mid]
        rule = rule_for(mid)
        print(f"{mid:<56} {s['mean']:>10.4f} {s['sigma']:>9.4f} {s['range']:>9.4f} "
              f"{s['suggested_tol']:>9.4f} {s['suggested_rel_tol']*100:>6.1f}%  {rule['kind']}")

    if inconsistent:
        print(f"\nNOT IN EVERY SNAPSHOT ({len(inconsistent)}) -- no spread can be computed.")
        print("  A metric present in some runs and not others is a bug in the suite,")
        print("  not a noisy metric. Fix it before trusting anything above.")
        for mid in inconsistent:
            print(f"    {mid}")

    print("\n" + "=" * 108)
    print("REGISTRY SUGGESTIONS -- for metrics that can affect a verdict")
    print("=" * 108)
    for mid in sorted(stats):
        rule = rule_for(mid)
        if rule["kind"] == "info":
            continue
        s = stats[mid]
        if s["range"] == 0:
            # Name the field the rule actually uses. Printing `tol=` for a rule
            # keyed on `rel_tol` invites pasting the number into the field that
            # does nothing, which fails silently and leaves the old band live.
            field = "rel_tol" if rule["rel_tol"] > 0 else "tol"
            print(f"  {mid:<56} {field}=0.0     (deterministic over {n} runs)")
        elif rule["rel_tol"] > 0:
            print(f"  {mid:<56} rel_tol={s['suggested_rel_tol']:.3f}  "
                  f"(currently {rule['rel_tol']:.3f})")
        else:
            print(f"  {mid:<56} tol={s['suggested_tol']:.4f}  "
                  f"(currently {rule['tol']:.4f})")
    print("=" * 108)
    print("Copy these into metric_registry.py by hand, with a comment saying n and date.")
    print("=" * 108)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Measure run-to-run noise across repeated snapshots.")
    parser.add_argument("snapshots", nargs="+", help="snapshot JSON files")
    parser.add_argument("--json", default=None,
                        help="also write the spread table to this path")
    args = parser.parse_args()

    snapshots = load_snapshots(args.snapshots)

    labels = {snap.get("metadata", {}).get("git_sha") for snap in snapshots}
    if len(labels) > 1:
        print(f"WARNING: snapshots come from different commits ({labels}). "
              "Noise measurement requires an UNCHANGED pipeline -- what you are "
              "about to measure is change, not noise.\n")

    stats, inconsistent = collect(snapshots)
    report(stats, inconsistent, len(snapshots))

    if args.json:
        Path(args.json).write_text(json.dumps(
            {"runs": len(snapshots), "sources": args.snapshots, "spread": stats,
             "inconsistent": inconsistent},
            indent=2, sort_keys=True))
        print(f"\nwrote {args.json}")


if __name__ == "__main__":
    main()
