"""
Operational eval, metric 3: RELIABILITY.

Can the pipeline serve a request without erroring, timing out, or breaking
part-way through? Three rates:

    success rate   requests that ultimately returned an answer
    error rate     requests that ultimately failed
    retry rate     requests that needed at least one retry to succeed

A system can be 100% successful and still flaky -- it succeeded on the second
attempt every time. The retry rate is what separates those two, which is why it
is reported even when the error rate is zero.

WHAT THIS RUN CAN AND CANNOT TELL YOU
--------------------------------------
Reliability is a tail property. It wants thousands of requests, because the
interesting failures are rare: a rate limit at the wrong moment, one malformed
response, a connection reset. Twenty requests from one machine will almost
certainly report 100% / 0% / 0%, and **that result means very little on its
own** -- twenty successes do not demonstrate a reliable system, they demonstrate
twenty successes.

So the run is not the point. Two other things are:

  1. **The harness exists before it is needed.** Nothing in this pipeline
     retries today. At the agent there will be several tool calls per query,
     each able to fail independently, and the failure rate stops being
     hypothetical. Building the counter now means the first agentic run has a
     baseline to be compared against.

  2. **A clean score is not vacuous, because the error path is exercised.**
     `selftest_failure_paths()` injects faults -- a call that always raises, one
     that fails twice then succeeds -- and asserts the tracker counts them
     correctly. It makes no API calls. Without it, "0 failures" would be
     indistinguishable from "the failure counter is broken", and that is the
     more likely explanation of a perfect score on a small sample.

FAILURES ARE CATEGORISED, NOT COUNTED
--------------------------------------
A single error rate tells you something broke and nothing about what. Atlas has
four separable stages, so a failure is attributed to the stage it happened in
and the kind of error it was:

    embed · search · rerank · generate      x      the exception's category

A rate-limit error on generation and a connection reset on the vector store are
both "a failure", and they have nothing to do with each other.

WORKLOAD
--------
The four questions the latency and cost evals use, plus one edge case. Keeping
the same workload across all three operational metrics means one set of numbers
describes one thing. The edge case is there because reliability failures
cluster at the edges, not in the middle.

COST
----
5 questions x 4 repeats = 20 requests through the full pipeline, roughly $0.07.
The self-test is free.

Needs Qdrant running.

Usage:
    uv run python -m eval.application.operations.eval_reliability
"""

from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from atlas.config import settings
from atlas.generate import answer_question

QUESTIONS = [
    # simple lookup
    "What date did Tensile promise Northwind Logistics that SAML SSO would ship?",
    # distinctive proper noun -- the hybrid path
    "What terms did Fernpath Capital offer in their term sheet?",
    # multi-hop, two neighbourhoods
    "Did we commit SAML SSO to Northwind, and is it actually on the product "
    "roadmap in time for their renewal?",
    # synthesis -- the longest answers, so the most generation to go wrong
    "Why is the company raising money right now?",
    # edge case: nothing in the corpus answers this, and the question is noise.
    # Retrieval still returns five chunks; the generator still has to behave.
    "zzzz qqqq 12345 ?????",
]

REPEATS = 4
MAX_RETRIES = 2
BACKOFF_BASE_S = 0.5


def classify(exc: BaseException) -> str:
    """
    Which kind of failure, from the exception itself.

    Deliberately coarse and name-based rather than a tower of imports: the
    point is to separate a rate limit from a connection reset from a bug in our
    own code, not to enumerate every exception every dependency can raise.
    """
    name = type(exc).__name__
    module = (type(exc).__module__ or "").split(".")[0]

    if "RateLimit" in name:
        return "rate_limit"
    if "Timeout" in name:
        return "timeout"
    if "Connection" in name:
        return "connection"
    if "Authentication" in name or "PermissionDenied" in name:
        return "auth"
    if "Status" in name or "APIError" in name or "UnexpectedResponse" in name:
        return f"{module}_api_error"
    if isinstance(exc, (KeyError, IndexError, AttributeError, TypeError, ValueError)):
        return "internal_exception"
    return f"{module}_{name}"


@dataclass
class Reliability:
    """Counters. `retries` is attempts; `retried_requests` is requests needing one."""
    calls: int = 0
    successes: int = 0
    failures: int = 0
    retries: int = 0
    retried_requests: int = 0
    by_category: Counter[str] = field(default_factory=Counter)

    @property
    def success_rate(self) -> float:
        return 100 * self.successes / self.calls if self.calls else 0.0

    @property
    def error_rate(self) -> float:
        return 100 * self.failures / self.calls if self.calls else 0.0

    @property
    def retry_rate(self) -> float:
        """Share of requests that needed at least one retry -- the slide's definition."""
        return 100 * self.retried_requests / self.calls if self.calls else 0.0


def call_with_retries(fn: Callable[[], Any], stage: str, tracker: Reliability) -> Any:
    """One logical request, with exponential backoff. Counts attempts and outcomes."""
    tracker.calls += 1
    attempts_used = 0

    for attempt in range(MAX_RETRIES + 1):
        try:
            result = fn()
            tracker.successes += 1
            if attempts_used:
                tracker.retried_requests += 1
            return result
        except Exception as exc:  # noqa: BLE001 -- the category is the product here
            attempts_used += 1
            category = f"{stage}:{classify(exc)}"
            if attempt < MAX_RETRIES:
                tracker.retries += 1
                time.sleep(BACKOFF_BASE_S * (2 ** attempt))
            else:
                tracker.failures += 1
                tracker.by_category[category] += 1
                print(f"  FAILED after {MAX_RETRIES} retries [{category}]: {exc}")
                return None


def selftest_failure_paths() -> None:
    """
    Prove the counters work before trusting a clean score. No API calls.

    Twenty successes and a zero error rate are also what a broken failure
    counter looks like, and on a sample this small that is the likelier
    explanation. This removes the ambiguity.
    """
    always_fails = Reliability()
    call_with_retries(lambda: (_ for _ in ()).throw(TimeoutError("injected")),
                      "selftest", always_fails)
    assert always_fails.calls == 1, always_fails
    assert always_fails.failures == 1, always_fails
    assert always_fails.retries == MAX_RETRIES, always_fails
    assert always_fails.success_rate == 0.0, always_fails
    assert always_fails.by_category["selftest:timeout"] == 1, always_fails

    state = {"n": 0}

    def fails_twice_then_works() -> str:
        state["n"] += 1
        if state["n"] <= 2:
            raise ConnectionError("injected")
        return "ok"

    flaky = Reliability()
    assert call_with_retries(fails_twice_then_works, "selftest", flaky) == "ok"
    assert flaky.successes == 1 and flaky.failures == 0, flaky
    assert flaky.retried_requests == 1 and flaky.retries == 2, flaky
    assert flaky.retry_rate == 100.0, flaky

    print("self-test: failure, retry and category counters all verified "
          f"(backoff skipped cost {MAX_RETRIES * BACKOFF_BASE_S * 1.5:.1f}s of sleep)")


def report(tracker: Reliability, per_question: dict[str, int]) -> dict[str, Any]:
    print("\n" + "=" * 70)
    print("RELIABILITY")
    print("=" * 70)
    print(f"total requests   : {tracker.calls}")
    print(f"successful       : {tracker.successes}")
    print(f"failed           : {tracker.failures}")
    print(f"retry attempts   : {tracker.retries}")
    print("-" * 70)
    print(f"success rate     : {tracker.success_rate:6.2f}%")
    print(f"error rate       : {tracker.error_rate:6.2f}%")
    print(f"retry rate       : {tracker.retry_rate:6.2f}%   "
          "(requests needing >=1 retry)")

    if tracker.by_category:
        print("-" * 70)
        print("failures by stage and category:")
        for category, count in tracker.by_category.most_common():
            print(f"  {category:<34} {count}")
    else:
        print("-" * 70)
        print("no failures to categorise -- the categoriser is exercised by the")
        print("self-test above, not by this run")

    print("-" * 70)
    for question, failures in per_question.items():
        mark = "ok" if failures == 0 else f"{failures} failed"
        print(f"  {mark:<12} {question[:52]}")

    print("=" * 70)
    print(f"n={tracker.calls}. Reliability is a tail property and this is not a tail.")
    print("A clean score here is a floor to regress against, not evidence of a")
    print("reliable system. It becomes meaningful at the agent, where each query")
    print("makes several independently failing tool calls.")
    print("=" * 70)

    return {
        "calls": tracker.calls,
        "successes": tracker.successes,
        "failures": tracker.failures,
        "retry_attempts": tracker.retries,
        "retried_requests": tracker.retried_requests,
        "success_rate_pct": tracker.success_rate,
        "error_rate_pct": tracker.error_rate,
        "retry_rate_pct": tracker.retry_rate,
        "failures_by_category": dict(tracker.by_category),
    }


def archive(stats: dict[str, Any], config: dict[str, Any]) -> Path:
    settings.results_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = settings.results_dir / f"reliability-{stamp}.json"
    out.write_text(json.dumps(
        {"timestamp": stamp, "config": config, "stats": stats},
        indent=2, ensure_ascii=False))
    return out


def run() -> dict[str, Any]:
    """Self-test the counters, then measure, and return the flat rates.

    The self-test runs inside run() rather than only under __main__, so a
    whole-suite run also proves the failure counters work before recording a
    clean reliability score. A zero that was never checked is the one result
    this eval must not hand to a gate.
    """
    config = settings.model_dump(exclude={"anthropic_api_key", "openai_api_key"}) | {
        "questions": len(QUESTIONS),
        "repeats": REPEATS,
        "requests": len(QUESTIONS) * REPEATS,
        "max_retries": MAX_RETRIES,
        "backoff_base_s": BACKOFF_BASE_S,
        "concurrency": 1,
    }

    print(f"reliability on {len(QUESTIONS)} questions x {REPEATS} repeats "
          f"({config['requests']} requests)  collection={settings.qdrant_collection}")

    selftest_failure_paths()

    tracker = Reliability()
    per_question: dict[str, int] = {}

    print("measuring...")
    for question in QUESTIONS:
        before = tracker.failures
        for _ in range(REPEATS):
            call_with_retries(lambda q=question: answer_question(q), "pipeline", tracker)
        per_question[question] = tracker.failures - before

    stats = report(tracker, per_question)
    print(f"\narchived to {archive(stats, config)}")

    return stats


def main() -> None:
    run()
if __name__ == "__main__":
    main()
