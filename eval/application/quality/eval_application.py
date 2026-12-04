"""
Application-level evaluation: is the answer any good, as an answer?

The three levels below this one all asked mechanical questions. Did retrieval
fetch the right chunks (recall, precision). Is every claim traceable to the
context (faithfulness). Does every claim bear on the question (answer
relevancy). Each of those is a **count** -- something over something, claims or
statements in the numerator and denominator.

This level asks questions that cannot be counted. Is the answer *right*. Does it
cover what was asked. Does it read the way this system is supposed to answer.
There is no denominator for "reads the way it should", so counting is replaced
by **judgment**: a judge reads the answer and scores it.

Application-level evaluation has three aspects -- quality, safety, operations.
This file is quality only, and quality has three metrics:

    Correctness   reference-based, judges TRUTH        (not coverage, not length)
    Completeness  reference-based, judges COVERAGE     (not truth)
    Style         reference-free,  judges SHAPE/VOICE  (not content at all)

Splitting them matters. A short true answer is correct and incomplete. A
thorough answer with one wrong figure is complete and incorrect. One blended
"quality" score would hide which, and the fix for each is a different fix.

WHY G-EVAL AND NOT A PLAIN LLM JUDGE
------------------------------------
The obvious implementation is a prompt: "here is the question, the expected
answer and the actual answer, score correctness 0-10." It works, and it is too
noisy to track. The same answer scores 8, then 6, then 7, because nothing pins
down what the numbers mean and the judge re-decides that on every call. A metric
whose rerun moves more than the change you are testing cannot measure the change.

G-Eval (Liu et al., Microsoft, 2023) fixes two separate things:

  1. **A locked rubric instead of an ad-hoc criterion.** The judge is given
     explicit evaluation steps and score bands, so "correct" means the same thing
     on every call and on every run.

  2. **A probability-weighted score instead of the sampled token.** A plain judge
     emits one token -- "8" -- and the 7 it nearly said is discarded. G-Eval
     reads the top-k logprobs over the score tokens, drops the non-numeric ones,
     renormalises, and takes the expectation. If the judge was 0.74 on 8, 0.21 on
     7 and 0.05 on 9, the score is 7.84 rather than 8. Scores stop landing on
     integers and start moving continuously, which is what makes small
     differences between runs readable.

Two consequences of (2) worth knowing, both verified in the deepeval docs rather
than assumed:

  - **It only works on an OpenAI-compatible judge.** Anthropic, Gemini, Bedrock
    and Ollama have no raw-logprob path in deepeval and silently fall back to the
    plain sampled score. Our judge is `gpt-4.1-mini`, so the weighting is live --
    switching the judge to a Claude model would quietly turn G-Eval back into the
    plain judge it exists to replace.
  - **`strict_mode` disables it.** Despite the name it does not tighten anything:
    it forces a binary 1/0 score and overrides the threshold to 1. It is left
    False below, explicitly rather than by default, because the weighting is the
    entire point.

EVALUATION STEPS ARE WRITTEN OUT, NOT GENERATED
-----------------------------------------------
G-Eval can expand a one-line `criteria` into steps by chain-of-thought. We pass
`evaluation_steps` directly instead. The generation happens once per metric
construction, which means once per run -- so two runs would be scored against two
slightly different rubrics, reintroducing exactly the variance G-Eval exists to
remove. Writing the steps down makes the rubric a fixed, reviewable artifact and
removes a judge call per metric/per independent consecutive eval runs.

WHICH QUESTIONS
---------------
`golden_dataset.json`, all 45, including the five `missing_data` refusals -- not
the 24-question generator set the pipeline eval uses.

Two reasons. These metrics need `expected_answer`, which only the golden set
carries. And the pipeline eval deliberately used the easy set to keep its
comparison against g1 single-variable; this level has no such comparison to
protect, so it should run on the hard questions. This is the field report the
pipeline run explicitly was not.

The refusals belong here. At component level "not in the corpus" could not be
attributed to chunks; at application level it is simply the correct answer, and
`expected_answer` says so. A judge can see whether the system said it.

COST
----
Extrapolated from p1: generation is ~$0.12 for 45 questions through the full
pipeline, and three G-Eval metrics are one judge call each per question. Call it
**$0.25-0.35 per run**, and treat that as an estimate -- p1's estimate was low by
half.

Needs Qdrant running, like the pipeline eval.

Usage:
    uv run python -m eval.application.quality.eval_application
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from deepeval import evaluate
from deepeval.evaluate import AsyncConfig
from deepeval.metrics import GEval
from deepeval.metrics.g_eval import Rubric
from deepeval.test_case import LLMTestCase, SingleTurnParams

from atlas.config import settings
from atlas.generate import answer_question
from eval.harness import print_summary, summarize_by_metric

JUDGE = "gpt-4.1-mini"
THRESHOLD = 0.7
SECRETS = {"anthropic_api_key", "openai_api_key"}
LATEST_RUN = Path(".deepeval/.latest_test_run.json")

# Reference-based. Judges whether what the answer says is true, and nothing else
# -- a one-line correct answer must score as highly as a thorough one, because
# coverage is the next metric's job and scoring it twice would double-count it.
CORRECTNESS = GEval(
    name="Correctness",
    evaluation_steps=[
        "Compare only the factual claims in the actual output against the expected output.",
        "A claim is wrong only if it CONTRADICTS the expected output or is factually false. Judge truth, not completeness.",
        "A factually accurate answer must score in the top band even if it is shorter or covers fewer points than the expected output.",
        "Do NOT deduct for brevity, missing elaboration, or omitted points -- omissions are not errors here.",
        "Additional correct information must NEVER lower the score.",
        "If the expected output states that the information is not available, then declining to answer IS the correct answer and must score in the top band; inventing a specific answer must score in the bottom band.",  
    ],
    rubric=[
        Rubric(score_range=(9, 10),expected_outcome="All stated claims are factually correct and consistent. No contradictions. Brevity is fine."), 
        Rubric(score_range=(5, 8), expected_outcome="Mostly correct but one minor inaccuracy."),
        Rubric(score_range=(0, 4), expected_outcome="Contains a clear factual error or a claim that contradicts the expected output.")
    ],
    evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT],
    threshold=THRESHOLD,
    model=JUDGE,
    strict_mode=False
)

# Reference-based. Judges coverage only. A point that is covered but wrong still
# counts as covered here; correctness already caught it.
COMPLETENESS = GEval(
    name="Completeness",
    evaluation_steps=[
        "Identify the key points contained in the expected output.",
        "Check how many of those key points are addressed in the actual output.",
        "Penalize the actual output for each key point from the expected output that it omits or only partially covers.",
        "Judge coverage only. Do NOT lower the score because a covered point is stated incorrectly -- factual correctness is judged separately.",
        "Do NOT penalize the actual output for adding extra information beyond the expected output.",
        "If the expected output states that the information is not available, a clear statement that it is not available counts as full coverage.",
    ],
    rubric=[
        Rubric(score_range=(9, 10), expected_outcome="Addresses essentially all key points in the expected output."),
        Rubric(score_range=(5, 8), expected_outcome="Covers the main key points but misses one or more."),
        Rubric(score_range=(0, 4), expected_outcome="Misses several key points; only partially covers the expected output.")
    ],
    evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT],
    threshold=THRESHOLD,
    model=JUDGE,
    strict_mode=False,
)

# Reference-free -- no EXPECTED_OUTPUT, because house style is not a property of
# the ideal answer. The target voice is not invented here: it is the generator's
# own system prompt, so this metric measures whether the prompt is being obeyed.
# Deliberately silent on prose-vs-bullets: the pipeline run showed the judge's
# claim extractor already penalises bulleted answers, and rewarding one layout
# here would be tuning the generator to a measurement artifact.
STYLE = GEval(
    name="Style",
    evaluation_steps=[
        "Judge only the shape and voice of the actual output, not whether it is factually correct or complete.",
        "Reward leading with the answer: the first sentence should answer the question rather than restate it, preface it, or describe what the sources are.",
        "Reward a citation marker such as [2] placed next to the claim it supports, rather than grouped at the end of the answer or absent.",
        "Reward concision: no restating the question, no summary of what the answer is about to say, no closing recap.",
        "When the answer is partial, reward saying specifically which part is unsupported. Vague hedging is not the same thing and should not be rewarded.",
        "Do NOT reward or penalize bullet points versus prose, answer length, or factual content.",
    ],
    rubric=[
        Rubric(score_range=(9, 10), expected_outcome="Answers in the first sentence, cites next to each claim, no padding, and names any gap specifically."),
        Rubric(score_range=(7, 8), expected_outcome="Direct and cited, with minor padding or one citation out of place."),
        Rubric(score_range=(4, 6), expected_outcome="Answer is buried behind a preamble, or citations are grouped at the end rather than per claim."),
        Rubric(score_range=(0, 3), expected_outcome="No citations, or the answer cannot be found without reading the whole response.")
    ],
    evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT],
    threshold=THRESHOLD,
    model=JUDGE,
    strict_mode=False
)


def archive(records: list[dict[str, Any]], hyperparameters: dict[str, Any]) -> Path:
    """deepeval's run file, plus the answers it does not keep."""
    settings.results_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = settings.results_dir / f"application-{stamp}.json"
    out.write_text(json.dumps({
        "timestamp": stamp,
        "hyperparameters": hyperparameters,
        "deepeval_run": json.loads(LATEST_RUN.read_text()) if LATEST_RUN.exists() else None,
        "answers": records,
    }, indent=2, ensure_ascii=False))
    return out


def run() -> dict[str, dict[str, float]]:
    """Answer the golden set, judge correctness/completeness/style, return the
    per-metric summary. This is the quality dimension of application-level
    eval -- safety and operations are its siblings, not its children."""
    golden = json.loads(settings.golden_dataset.read_text())["questions"]
    refusals = sum(1 for q in golden if q.get("expect_refusal"))

    print(f"application quality on {len(golden)} questions ({refusals} refusals)  "
          f"collection={settings.qdrant_collection} hybrid={settings.hybrid_enabled}")

    cases: list[LLMTestCase] = []
    records: list[dict[str, Any]] = []

    for question in golden:
        answer = answer_question(question["question"])
        cases.append(LLMTestCase(
            name=question["id"],
            input=question["question"],
            actual_output=answer.text,
            expected_output=question["expected_answer"],
        ))
        records.append({
            "id": question["id"],
            "category": question["category"],
            "question": question["question"],
            "answer": answer.text,
            "retrieved": [f"{hit.doc_id}#{hit.chunk_index}" for hit in answer.hits],
            "tokens_in": answer.input_tokens,
            "tokens_out": answer.output_tokens,
        })

    hyperparameters = settings.model_dump(exclude=SECRETS) | {
        "golden_set": settings.golden_dataset.name,
        "judge_model": JUDGE,
        "threshold": THRESHOLD,
        "metrics": "GEval correctness / completeness / style",
        "strict_mode": False,
        "questions_scored": len(cases),
        "refusals_included": refusals,
        "generation_tokens_in": sum(r["tokens_in"] for r in records),
        "generation_tokens_out": sum(r["tokens_out"] for r in records),
    }

    print(f"generated {len(cases)} answers, "
          f"{hyperparameters['generation_tokens_out']} output tokens. Judging...\n")

    # Throttled as everywhere else: the 200k TPM ceiling is what bit at 40
    # questions before, and this set is 45.
    result = evaluate(
        test_cases=cases,
        metrics=[CORRECTNESS, COMPLETENESS, STYLE],
        hyperparameters=hyperparameters,
        async_config=AsyncConfig(max_concurrent=5, throttle_value=1),
    )

    print(f"\narchived to {archive(records, hyperparameters)}")

    return summarize_by_metric(result)


def main() -> None:
    print_summary("Application quality", run())
if __name__ == "__main__":
    main()