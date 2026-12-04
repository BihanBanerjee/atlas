"""
Operational eval, metric 1: LATENCY (with time-to-first-token).

Every eval before this one asked whether the answer was good. This one asks
whether the system can be used. It needs no golden dataset and no LLM judge --
it is a deterministic measurement against a budget, not against a truth.

WHY THIS IS AN OFFLINE EVAL, NOT A PRODUCTION ONE
--------------------------------------------------
Because the trade-off is invisible until you measure it. v0.2 to v0.4 moved this
system from dense-only top-5 to hybrid retrieval plus a cross-encoder reranker
over 20 candidates. Rank-aware precision went from 0.732 to 0.880. Nobody
measured what it cost in seconds. That number should have been in the same table
as the precision gain, and this file exists so the next architectural change
cannot repeat the omission.

TWO NUMBERS, TWO QUESTIONS
--------------------------
    end-to-end   how long until the FULL answer exists
    ttft         how long until the user sees the FIRST token

They diverge. A streaming interface can feel fast while the total stays long,
and TTFT is the one a person experiences. TTFT is measured from the moment the
question is submitted, so it *includes* retrieval -- the user waits through
retrieval before any token can appear.

WHAT HAD TO BE BUILT FOR THIS
-----------------------------
`complete()` returns a finished message, so there was no first-token moment to
clock. `complete_stream()` in `llm.py` is the streaming twin: same model, same
temperature, same prompt, `.stream()` instead of `.create()`. Adding it changed
no existing number -- streaming alters transport, not output -- so every score
already in RESULTS.md stays comparable.

FOUR STAGES, NOT TWO
--------------------
Most latency evals split retrieval from generation. Atlas can do better, because
retrieval here is three separable things and the reranker is the suspicious one:

    embed      one API call for the query vector
    search     Qdrant dense + BM25, fused
    rerank     bge-reranker-large scoring 20 candidates -- LOCAL, on this machine
    generate   the Anthropic call

The prediction worth testing: in a system whose reranker is a hosted API,
generation dominates. Ours runs a cross-encoder locally over 20 pairs, so
`rerank` may well be the largest stage. If it is, the optimisation target for
Atlas is the opposite of the usual advice, and that is the finding.

HOW THE STAGE SPLIT AVOIDS DRIFTING FROM THE REAL PIPELINE
-----------------------------------------------------------
`retrieve()` runs all three retrieval stages internally, so timing them
separately means calling the primitives here. That is a second definition of the
retrieval path, and a second definition drifts. The guard is `_check_stages()`:
once, during warmup, it asserts that the stage-by-stage path returns the same
chunks in the same order as `retrieve()`. If someone changes `retrieve()` and
not this file, the run stops instead of quietly measuring a pipeline that is no
longer the product.

Prompt assembly is not duplicated at all -- `user_prompt()` is imported from
`generate.py`. Re-typing it would be the `_format_sources` numbering bug again.

METHOD
------
  - `perf_counter`, not `time()` -- a monotonic clock for elapsed time
  - warmup runs discarded: the reranker loads 393 weight tensors on first use,
    and that one-off belongs in no percentile
  - percentiles, not the mean: a 2s median hides a 5s p99, and the p99 is a real
    user
  - repeats per question, because API latency is noisy
  - a segmented workload: lookup, hybrid, multi-hop and synthesis, so the
    numbers are not an average over four variations of "easy"
  - answer length logged alongside, because latency scales with output length
    and a config comparison is meaningless without it
  - single user, no concurrency. Throughput is a different exercise.

SLOs
----
A latency number means nothing without a budget to pass or fail against. The two
below are targets for a system of this shape, not measurements -- they are here
to be failed honestly.

COST
----
4 questions x 5 repeats + 2 warmup = 22 generations, roughly $0.05. No judge.

Needs Qdrant running.

Usage:
    uv run python -m eval.application.operations.eval_latency
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from atlas.config import settings
from atlas.embeddings import embed_query
from atlas.generate import SYSTEM_PROMPT, user_prompt
from atlas.llm import complete_stream
from atlas.retrieve import retrieve
from atlas.store import Hit, search as vector_search

# A segmented workload, taken from golden_dataset.json so the questions are ones
# the corpus genuinely answers. Four shapes, not four flavours of the same shape.
QUESTIONS = [
    # signal_lookup -- one fact, one document
    "What date did Tensile promise Northwind Logistics that SAML SSO would ship?",
    # hybrid_retrieval -- a distinctive proper noun BM25 should catch
    "What terms did Fernpath Capital offer in their term sheet?",
    # multi_hop -- needs two neighbourhoods joined
    "Did we commit SAML SSO to Northwind, and is it actually on the product "
    "roadmap in time for their renewal?",
    # conceptual_control -- synthesis across many documents, the longest answers
    "Why is the company raising money right now?",
]

REPEATS = 5
WARMUP_RUNS = 2

SLO_P95_MS = 5000       # full answer
SLO_TTFT_P95_MS = 2000  # first visible token

LABELS = ("end-to-end", "ttft", "embed", "search", "rerank", "generate")


def _retrieve_staged(question: str) -> tuple[list[Hit], dict[str, float]]:
    """
    `retrieve()` with a stopwatch between each stage. Mirrors it exactly --
    including `max(rerank_candidates, top_k)`, which exists so the reranker is
    never handed fewer candidates than it must return. `_check_stages()` is what
    keeps this honest.
    """
    t0 = time.perf_counter()
    query_vector = embed_query(question)
    t1 = time.perf_counter()

    if not settings.rerank_enabled:
        hits = vector_search(query_vector, limit=settings.top_k, query_text=question)
        t2 = time.perf_counter()
        return hits, {"embed": (t1 - t0) * 1000, "search": (t2 - t1) * 1000, "rerank": 0.0}

    from atlas.rerank import rerank

    candidates = vector_search(
        query_vector,
        limit=max(settings.rerank_candidates, settings.top_k),
        query_text=question,
    )
    t2 = time.perf_counter()
    hits = rerank(question, candidates, settings.top_k)
    t3 = time.perf_counter()

    return hits, {
        "embed": (t1 - t0) * 1000,
        "search": (t2 - t1) * 1000,
        "rerank": (t3 - t2) * 1000,
    }


def _check_stages(question: str) -> None:
    """Fail loudly if the staged path has drifted from the real one."""
    staged, _ = _retrieve_staged(question)
    real = retrieve(question)
    staged_ids = [(h.doc_id, h.chunk_index) for h in staged]
    real_ids = [(h.doc_id, h.chunk_index) for h in real]
    if staged_ids != real_ids:
        raise RuntimeError(
            "eval_latency._retrieve_staged no longer matches retrieve().\n"
            f"  staged: {staged_ids}\n  real:   {real_ids}\n"
            "Update _retrieve_staged to mirror retrieve() before trusting these numbers."
        )


def measure_once(question: str) -> dict[str, Any]:
    """One full query, clocked. TTFT is measured from submission, not from generation."""
    t0 = time.perf_counter()
    hits, stages = _retrieve_staged(question)

    gen_start = time.perf_counter()
    first_token_at: float | None = None
    pieces: list[str] = []
    for piece in complete_stream(system=SYSTEM_PROMPT, user=user_prompt(question, hits)):
        if first_token_at is None:
            first_token_at = time.perf_counter()
        pieces.append(piece)
    end = time.perf_counter()

    return {
        **stages,
        "generate": (end - gen_start) * 1000,
        "ttft": (first_token_at - t0) * 1000 if first_token_at else math.nan,
        "end-to-end": (end - t0) * 1000,
        "answer_chars": len("".join(pieces)),
    }


def percentile(values: list[float], p: float) -> float:
    """Linear interpolation, written out rather than imported so the tail is not a black box."""
    clean = sorted(v for v in values if not math.isnan(v))
    if not clean:
        return math.nan
    k = (len(clean) - 1) * (p / 100.0)
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return clean[int(k)]
    return clean[lo] * (hi - k) + clean[hi] * (k - lo)


def summarize(values: list[float]) -> dict[str, float]:
    clean = [v for v in values if not math.isnan(v)]
    return {
        "n": len(clean),
        "mean": sum(clean) / len(clean),
        "p50": percentile(clean, 50),
        "p95": percentile(clean, 95),
        "p99": percentile(clean, 99),
        "min": min(clean),
        "max": max(clean),
    }


def report(samples: dict[str, list[float]], answer_chars: list[int]) -> dict[str, Any]:
    print("\n" + "=" * 86)
    print("LATENCY (milliseconds)")
    print("=" * 86)
    print(f"{'stage':<12} | {'n':<4} {'mean':>10} {'p50':>10} {'p95':>10} {'p99':>10} {'min':>10} {'max':>10}")
    print("-" * 86)

    stats: dict[str, dict[str, float]] = {}
    for label in LABELS:
        if not samples[label] or all(v == 0 for v in samples[label]):
            continue
        s = summarize(samples[label])
        stats[label] = s
        print(f"{label:<12} | n={s['n']:<3}{s['mean']:10.1f}{s['p50']:10.1f}"
              f"{s['p95']:10.1f}{s['p99']:10.1f}{s['min']:10.1f}{s['max']:10.1f}")

    print("-" * 86)
    print(f"avg answer length: {sum(answer_chars) / len(answer_chars):.0f} chars "
          "(latency scales with output length -- hold it in mind when comparing configs)")

    # Where the time actually goes. This is the number that decides what to fix.
    total = stats["end-to-end"]["mean"]
    shares = " · ".join(
        f"{label} {stats[label]['mean'] / total * 100:.0f}%"
        for label in ("embed", "search", "rerank", "generate") if label in stats
    )
    print(f"share of end-to-end (mean): {shares}")

    print("=" * 86)
    for label, key, budget in (("full answer", "end-to-end", SLO_P95_MS),
                               ("first token (perceived)", "ttft", SLO_TTFT_P95_MS)):
        p95 = stats[key]["p95"]
        verdict = "PASS" if p95 <= budget else "FAIL"
        print(f"SLO: {label:<24} p95 <= {budget:>5} ms  ->  p95 = {p95:7.0f} ms   [{verdict}]")
    print("=" * 86)

    return stats


def archive(stats: dict[str, Any], raw: list[dict[str, Any]], config: dict[str, Any]) -> Path:
    settings.results_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = settings.results_dir / f"latency-{stamp}.json"
    out.write_text(json.dumps(
        {"timestamp": stamp, "config": config, "stats": stats, "samples": raw},
        indent=2, ensure_ascii=False))
    return out


def run() -> dict[str, dict[str, float]]:
    """Measure the four stages and return the nested per-stage statistics.

    Nested rather than flat, unlike the other two operational evals, because
    a stage is a thing with its own distribution: end_to_end.p95 and
    rerank.mean are the same kind of number about different parts.
    """
    config = settings.model_dump(exclude={"anthropic_api_key", "openai_api_key"}) | {
        "questions": len(QUESTIONS),
        "repeats": REPEATS,
        "warmup_runs": WARMUP_RUNS,
        "samples": len(QUESTIONS) * REPEATS,
        "slo_p95_ms": SLO_P95_MS,
        "slo_ttft_p95_ms": SLO_TTFT_P95_MS,
        "streaming": True,
        "concurrency": 1,
    }

    print(f"latency on {len(QUESTIONS)} questions x {REPEATS} repeats "
          f"({config['samples']} samples)  collection={settings.qdrant_collection} "
          f"hybrid={settings.hybrid_enabled} rerank={settings.rerank_enabled}")

    print("checking the staged path still matches retrieve()...")
    _check_stages(QUESTIONS[0])

    # Discarded. The reranker loads its weights on first use; that one-off is not
    # a latency a user ever experiences and does not belong in any percentile.
    print(f"warming up ({WARMUP_RUNS} runs, discarded)...")
    for i in range(WARMUP_RUNS):
        measure_once(QUESTIONS[i % len(QUESTIONS)])

    print("measuring...")
    samples: dict[str, list[float]] = {label: [] for label in LABELS}
    answer_chars: list[int] = []
    raw: list[dict[str, Any]] = []

    for question in QUESTIONS:
        for run in range(REPEATS):
            result = measure_once(question)
            for label in LABELS:
                samples[label].append(result[label])
            answer_chars.append(result["answer_chars"])
            raw.append({"question": question, "run": run, **result})

    stats = report(samples, answer_chars)
    print(f"\narchived to {archive(stats, raw, config)}")

    return stats


def main() -> None:
    run()
if __name__ == "__main__":
    main()
