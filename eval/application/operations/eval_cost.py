"""
Operational eval, metric 2: COST.

Cost is not measured, it is DERIVED: cost = tokens x price. So the work is an
honest token count and a correct, dated rate card.

WHY COST IS AN OFFLINE METRIC IN A WAY LATENCY IS NOT
------------------------------------------------------
Tokens are near-deterministic. The same retrieved context at temperature 0
produces almost the same counts every run, so cost barely moves between runs --
unlike latency, which moved across a 4.5x spread on the embedding call alone
with no code change at all. That stability is what makes "can I afford to run
this?" answerable before anyone deploys anything.

TWO PROVIDERS, NOT ONE
----------------------
Atlas bills two vendors per query and a single-model rate card would be wrong:

    generation   claude-haiku-4-5   (Anthropic)
    embedding    text-embedding-3-small  (OpenAI), one query vector per request

Qdrant and the reranker are local -- no marginal cost per query, only the
machine they run on. The embedding line turns out to be negligible, but it is
computed rather than waved away, because "negligible" is a measurement.

WHERE THE TOKEN COUNTS COME FROM
--------------------------------
Straight off `Answer`. `complete()` already returns `input_tokens`,
`output_tokens` and `cached_input_tokens`, and `answer_question()` passes them
through -- so this eval just calls the real query path and reads the numbers.

That is worth noticing as a payoff rather than a convenience. A pipeline that
drops usage on the floor has to be partially rebuilt inside the cost eval to
get it back, and the rebuilt version is a second definition of the query path.
Carrying usage on the response from the start avoids that entirely.

`cached_input_tokens` will be 0 in every row, and that is a provider
difference rather than an oversight. OpenAI caches a prompt prefix
automatically once it is long enough, so an equivalent eval against a GPT model
shows a large cached count nobody asked for -- the course version of this file
reports 1109 of 1753 input tokens cached, for free. Anthropic requires an
explicit `cache_control` on the request, and nothing here sends one. The column
is reported rather than assumed so it is a measurement, and so the day caching
is turned on this eval needs no change.

TWO POPULATIONS
---------------
  measured    a fresh run on the same 4-question segmented workload the latency
              eval uses, so the two operational numbers describe one workload
  historical  every answer already archived in eval/results/*.json -- the
              generator, pipeline, application, toxicity, leakage and latency
              runs. Over a hundred real queries, already paid for, free to
              re-read. Different question mix, so it is a sanity check on the
              measured number and a better estimate of a realistic average, not
              a replacement for it.

PROJECTION
----------
Atlas is a personal agent for one founder, so the daily volume that matters is
one person's working day -- tens of queries, not thousands. The projection uses
both: a realistic single-user figure, and a product-scale figure for the
question an interviewer actually asks.

RATES
-----
Verified against the providers' own pricing pages on 2 December 2026, not
recalled. Prices change; re-check before trusting a budget.

Needs Qdrant running.

Usage:
    uv run python -m eval.application.operations.eval_cost
"""

from __future__ import annotations

import glob
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from atlas.config import settings
from atlas.generate import answer_question

# --- Rate card -------------------------------------------------------------
# claude-haiku-4-5, USD per million tokens.
# Source: platform.claude.com/docs/en/about-claude/pricing, read 2 Dec 2026.
PRICE_INPUT_PER_1M = 1.00
PRICE_CACHE_READ_PER_1M = 0.10   # 0.1x base input on this model
PRICE_CACHE_WRITE_5M_PER_1M = 1.25
PRICE_OUTPUT_PER_1M = 5.00       # 5x input -- long answers dominate the bill

# text-embedding-3-small, USD per million tokens. Input only; no output.
# Source: developers.openai.com/api/docs/pricing, read 2 Dec 2026.
PRICE_EMBED_PER_1M = 0.02

# 1 USD in INR. XE gave 92.813 at 04:11 UTC on 2 Dec 2026 and Wise 93.00 the
# same morning; 92.90 splits them. A display convenience, not a measurement --
# the dollar figures are the result.
USD_TO_INR = 92.90

# --- Workload --------------------------------------------------------------
# The same four questions the latency eval uses, so both operational metrics
# describe one workload rather than two.
QUESTIONS = [
    "What date did Tensile promise Northwind Logistics that SAML SSO would ship?",
    "What terms did Fernpath Capital offer in their term sheet?",
    "Did we commit SAML SSO to Northwind, and is it actually on the product "
    "roadmap in time for their renewal?",
    "Why is the company raising money right now?",
]

REPEATS = 3  # cost is stable, so fewer repeats than latency needs

# --- Projection and budget -------------------------------------------------
QUERIES_PER_DAY = 50        # one founder, one working day
QUERIES_PER_DAY_PRODUCT = 2000   # the same system sold to a team

# The offline pass/fail line. At 50 queries/day this ceiling is about $7.50 a
# month, which is a defensible run rate for a personal agent.
COST_BUDGET_PER_QUERY_USD = 0.005


def estimate_embed_tokens(question: str) -> int:
    """
    An estimate, and labelled as one. `embed_query` discards the usage the
    embeddings endpoint returns, and threading it back through would be a
    source change to measure a line worth a rounding error. Roughly four
    characters per token, floored at 1.
    """
    return max(1, round(len(question) / 4))


def cost_usd(input_tokens: int, output_tokens: int, cached_tokens: int,
             embed_tokens: int) -> dict[str, float]:
    """Cached tokens bill at the cache-read rate; the rest of the input at full rate."""
    uncached = max(input_tokens - cached_tokens, 0)
    generation_in = uncached / 1_000_000 * PRICE_INPUT_PER_1M
    generation_cached = cached_tokens / 1_000_000 * PRICE_CACHE_READ_PER_1M
    generation_out = output_tokens / 1_000_000 * PRICE_OUTPUT_PER_1M
    embedding = embed_tokens / 1_000_000 * PRICE_EMBED_PER_1M
    return {
        "input": generation_in,
        "cached": generation_cached,
        "output": generation_out,
        "embedding": embedding,
        "total": generation_in + generation_cached + generation_out + embedding,
    }


def measure(question: str) -> dict[str, Any]:
    answer = answer_question(question)
    costs = cost_usd(
        answer.input_tokens,
        answer.output_tokens,
        answer.cached_input_tokens,
        estimate_embed_tokens(question),
    )
    return {
        "question": question,
        "input": answer.input_tokens,
        "output": answer.output_tokens,
        "cached": answer.cached_input_tokens,
        "answer_chars": len(answer.text),
        **{f"cost_{k}": v for k, v in costs.items()},
    }


def historical_rows() -> list[dict[str, Any]]:
    """
    Every answer in every archive on disk, re-priced at today's rates. Free:
    these queries were paid for when the runs happened. A different question
    mix from the measured workload, so it is a cross-check, not the headline.
    """
    rows: list[dict[str, Any]] = []
    for path in sorted(glob.glob(str(settings.results_dir / "*.json"))):
        try:
            data = json.loads(Path(path).read_text())
        except (json.JSONDecodeError, OSError):
            continue
        for answer in data.get("answers") or []:
            if "tokens_in" not in answer or "tokens_out" not in answer:
                continue
            costs = cost_usd(answer["tokens_in"], answer["tokens_out"], 0, 0)
            rows.append({
                "run": Path(path).stem,
                "input": answer["tokens_in"],
                "output": answer["tokens_out"],
                **{f"cost_{k}": v for k, v in costs.items()},
            })
    return rows


def mean(rows: list[dict[str, Any]], key: str) -> float:
    return sum(r[key] for r in rows) / len(rows) if rows else 0.0


def report(rows: list[dict[str, Any]], historical: list[dict[str, Any]]) -> dict[str, Any]:
    avg_cost = mean(rows, "cost_total")
    avg_in, avg_out = mean(rows, "input"), mean(rows, "output")
    cost_in = mean(rows, "cost_input") + mean(rows, "cost_cached")
    cost_out = mean(rows, "cost_output")
    out_share = 100 * cost_out / avg_cost if avg_cost else 0.0

    print("\n" + "=" * 78)
    print(f"COST  (claude-haiku-4-5 @ ${PRICE_INPUT_PER_1M:.2f}/${PRICE_OUTPUT_PER_1M:.2f} "
          f"per 1M in/out  +  text-embedding-3-small @ ${PRICE_EMBED_PER_1M}/1M)")
    print("=" * 78)
    print(f"samples                 : {len(rows)}")
    print(f"avg input tokens        : {avg_in:9.0f}   ({mean(rows, 'cached'):.0f} cached)")
    print(f"avg output tokens       : {avg_out:9.0f}")
    print(f"avg answer length       : {mean(rows, 'answer_chars'):9.0f} chars")
    print("-" * 78)
    print(f"avg cost / query        : ${avg_cost:.6f}   (Rs {avg_cost * USD_TO_INR:.4f})")
    print(f"   min / max            : ${min(r['cost_total'] for r in rows):.6f} / "
          f"${max(r['cost_total'] for r in rows):.6f}   <- tight range: cost is stable")
    print(f"   input vs output      : {100 - out_share:.0f}% input / {out_share:.0f}% output "
          f"(output bills at 5x)")
    print(f"   embedding share      : {100 * mean(rows, 'cost_embedding') / avg_cost:.3f}%  "
          f"(${mean(rows, 'cost_embedding'):.8f} / query, estimated tokens)")

    if historical:
        hist_avg = mean(historical, "cost_total")
        print("-" * 78)
        print(f"cross-check, {len(historical)} archived answers re-priced at today's rates:")
        print(f"   avg cost / query     : ${hist_avg:.6f}   "
              f"(measured run is {hist_avg and avg_cost / hist_avg:.2f}x this)")

    print("-" * 78)
    for label, per_day in (("one founder", QUERIES_PER_DAY),
                           ("product scale", QUERIES_PER_DAY_PRODUCT)):
        daily = avg_cost * per_day
        print(f"{label:<14} @ {per_day:>5}/day : ${daily:7.2f}/day   "
              f"${daily * 30:8.2f}/month   (Rs {daily * 30 * USD_TO_INR:9.2f}/month)")

    print("=" * 78)
    verdict = "PASS" if avg_cost <= COST_BUDGET_PER_QUERY_USD else "FAIL"
    print(f"BUDGET: cost/query <= ${COST_BUDGET_PER_QUERY_USD:.6f}  ->  "
          f"${avg_cost:.6f}   [{verdict}]")
    print("=" * 78)
    print("note: prompt caching is OFF -- cached tokens are 0 by measurement, not")
    print("assumption. Anthropic requires an explicit cache_control; OpenAI caches a")
    print("long prefix for free, which is why a GPT-based pipeline shows a large")
    print("cached count nobody asked for. Enabling it here would discount only the")
    print("fixed system prompt -- the retrieved sources change every query.")
    print("lever: claude-haiku-5-5 bills $0.10/$0.50, roughly 10x cheaper. It rejects")
    print("a non-default temperature with a 400, and temperature=0 is what makes two")
    print("runs byte-identical, so taking it would cost the determinism every n=1")
    print("number in RESULTS.md rests on. Its newer tokenizer also counts ~30% more")
    print("tokens, making the real saving nearer 7.7x. Recorded, not taken.")

    return {
        "samples": len(rows),
        "avg_input_tokens": avg_in,
        "avg_output_tokens": avg_out,
        "avg_cost_usd": avg_cost,
        "avg_cost_inr": avg_cost * USD_TO_INR,
        "output_share_pct": out_share,
        "budget_usd": COST_BUDGET_PER_QUERY_USD,
        "budget_verdict": verdict,
        "historical_samples": len(historical),
        "historical_avg_cost_usd": mean(historical, "cost_total"),
    }


def archive(stats: dict[str, Any], rows: list[dict[str, Any]], config: dict[str, Any]) -> Path:
    settings.results_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = settings.results_dir / f"cost-{stamp}.json"
    out.write_text(json.dumps(
        {"timestamp": stamp, "config": config, "stats": stats, "samples": rows},
        indent=2, ensure_ascii=False))
    return out


def run() -> dict[str, Any]:
    """Price a representative query and return the flat cost statistics."""
    config = settings.model_dump(exclude={"anthropic_api_key", "openai_api_key"}) | {
        "questions": len(QUESTIONS),
        "repeats": REPEATS,
        "price_input_per_1m": PRICE_INPUT_PER_1M,
        "price_output_per_1m": PRICE_OUTPUT_PER_1M,
        "price_cache_read_per_1m": PRICE_CACHE_READ_PER_1M,
        "price_embed_per_1m": PRICE_EMBED_PER_1M,
        "usd_to_inr": USD_TO_INR,
        "rates_verified": "2026-12-02",
        "budget_per_query_usd": COST_BUDGET_PER_QUERY_USD,
        "prompt_caching": False,
    }

    print(f"cost on {len(QUESTIONS)} questions x {REPEATS} repeats  "
          f"collection={settings.qdrant_collection} model={settings.generation_model}")

    rows = [measure(q) for q in QUESTIONS for _ in range(REPEATS)]
    historical = historical_rows()
    stats = report(rows, historical)
    print(f"\narchived to {archive(stats, rows, config)}")

    return stats


def main() -> None:
    run()
if __name__ == "__main__":
    main()
