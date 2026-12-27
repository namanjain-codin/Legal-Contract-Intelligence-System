"""
Evaluation harness for DeepRead AI's legal risk detection pipeline.

Hybrid evaluation: one reference-based metric computed in code, plus two
LLM-as-a-judge metrics. Every metric is scored per risk category, then
macro-averaged across categories.

  1. Context Recall@k   (reference-based, code)
     Fraction of the benchmark's ground-truth clauses that appear in the k
     chunks retrieved for that category. Matching uses 5-word shingle overlap,
     so PDF line breaks and punctuation differences don't matter.

  2. Faithfulness       (LLM-as-a-judge)
     The judge sees the full retrieved context. For each flagged clause it
     checks (a) the quoted clause text really appears in the context and
     (b) every factual statement the explanation makes about the contract.
     Opinions and recommendations are not graded.
     Score = supported statements / total statements.

  3. Category Precision (LLM-as-a-judge)
     Yes/no per flagged clause: does it primarily belong to the risk category
     it was reported under? Score = in-category clauses / judged clauses.

Usage (from the repository root):
    python -m evals.evaluate
    python -m evals.evaluate --reuse-outputs              # re-grade the last pipeline run
    python -m evals.evaluate --judge-model <nim-model-id>
"""

import argparse
import asyncio
import csv
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from openai import AsyncOpenAI

from worker import (
    NVIDIA_BASE_URL,
    RAG_CONFIG,
    RISK_CATEGORY_KEYS,
    _analyze_clauses_with_llm,
    generate_document_id,
    get_final_contexts_for_queries,
    initialize_services,
    load_environment_config,
    parse_risk_json,
    process_and_index_docx,
    process_and_index_pdf,
)

# ── Configuration ──────────────────────────────────────────────────────────────
EVALS_DIR = Path(__file__).resolve().parent
BENCHMARK_FILE = EVALS_DIR / "benchmark.json"
RESULTS_DIR = EVALS_DIR / "results"
PIPELINE_OUTPUTS_FILE = RESULTS_DIR / "pipeline_outputs.json"
REPORT_CSV_FILE = RESULTS_DIR / "eval_report.csv"
DETAILS_FILE = RESULTS_DIR / "eval_details.json"

# The judge should be stronger than the model being graded (worker.GENERATION_MODEL).
DEFAULT_JUDGE_MODEL = os.getenv("EVAL_JUDGE_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")

SHINGLE_SIZE = 5            # words per shingle for clause matching
RECALL_MATCH_THRESHOLD = 0.6  # a GT clause counts as retrieved if ≥60% of its shingles are found
JUDGE_CONCURRENCY = 3
JUDGE_MAX_TOKENS = 16384      # the judge reasons before answering; leave room for both
MAX_RETRIES = 4
RETRY_BASE_SLEEP = 5.0

INDEXERS = {".pdf": process_and_index_pdf, ".docx": process_and_index_docx}


# ── Metric 1: Context Recall@k (reference-based) ──────────────────────────────
def _normalize(text: str) -> List[str]:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).split()


def _shingles(words: List[str], n: int = SHINGLE_SIZE) -> Set[Tuple[str, ...]]:
    if len(words) < n:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def clause_coverage(gt_clause: str, context_shingles: Set[Tuple[str, ...]]) -> float:
    """Fraction of a ground-truth clause's shingles present in the retrieved context.
    Ground-truth clauses may elide text with '...', so each segment is shingled separately."""
    target: Set[Tuple[str, ...]] = set()
    for segment in re.split(r"\.\.\.|…", gt_clause):
        target |= _shingles(_normalize(segment))
    if not target:
        return 0.0
    return len(target & context_shingles) / len(target)


def context_recall(gt_clauses: List[str], contexts: List[str]) -> Tuple[Optional[float], List[float]]:
    context_shingles: Set[Tuple[str, ...]] = set()
    for chunk in contexts:
        context_shingles |= _shingles(_normalize(chunk))
    coverages = [clause_coverage(clause, context_shingles) for clause in gt_clauses]
    if not coverages:
        return None, []
    hits = sum(1 for c in coverages if c >= RECALL_MATCH_THRESHOLD)
    return hits / len(coverages), coverages


# ── LLM judge plumbing ─────────────────────────────────────────────────────────
def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    cleaned = re.sub(r"```(?:json)?", "", text).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


async def call_judge(
    client: AsyncOpenAI, model: str, prompt: str, label: str, semaphore: asyncio.Semaphore
) -> Optional[Dict[str, Any]]:
    """Calls the judge and returns its parsed JSON object, retrying on errors or bad JSON."""
    sleep_time = RETRY_BASE_SLEEP
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            async with semaphore:
                response = await client.chat.completions.create(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.0,
                    max_tokens=JUDGE_MAX_TOKENS,
                    timeout=300,
                )
            raw = response.choices[0].message.content or ""
            parsed = _extract_json_object(raw)
            if parsed is not None:
                return parsed
            finish = response.choices[0].finish_reason
            print(f"    ⚠️  [{label}] attempt {attempt}: unparseable judge output "
                  f"(finish_reason={finish}): {raw[:100]!r}")
        except Exception as e:
            print(f"    ⚠️  [{label}] attempt {attempt} failed: {type(e).__name__}: {e}")
        if attempt < MAX_RETRIES:
            await asyncio.sleep(sleep_time)
            sleep_time = min(sleep_time * 2, 60)
    print(f"    ❌ [{label}] judge failed after {MAX_RETRIES} attempts")
    return None


def _format_contexts(contexts: List[str]) -> str:
    return "\n\n".join(f"[Excerpt {i}]\n{chunk}" for i, chunk in enumerate(contexts, 1))


# ── Metric 2: Faithfulness (LLM-as-a-judge) ───────────────────────────────────
def faithfulness_prompt(contexts: List[str], clauses: List[Dict[str, Any]]) -> str:
    flagged = "\n\n".join(
        f"[{i}] Quoted clause: \"{c.get('clause_text', '')}\"\n    Explanation: \"{c.get('explanation', '')}\""
        for i, c in enumerate(clauses, 1)
    )
    return f"""You are auditing a contract risk analysis for faithfulness to the contract text.

CONTRACT EXCERPTS (the only evidence you may use):
<<<
{_format_contexts(contexts)}
>>>

FLAGGED CLAUSES TO VERIFY:
{flagged}

For EACH flagged clause:
a. "quote_supported": true if the quoted clause text appears in the excerpts. Ignore differences in whitespace, line breaks, punctuation or minor truncation; paraphrased or invented wording is false.
b. "claims": list every factual statement the explanation makes about what the contract says or does not say (e.g. "there is no cure period", "the sponsor may terminate on 30 days' notice"). Do NOT list opinions, risk judgements or advice (e.g. "this is one-sided", "the sponsor should negotiate a cap").
c. For each claim, "supported": true only if the excerpts back it up. A claim that the contract lacks something is supported only if no such provision appears in the excerpts.

Respond with ONLY this JSON, one entry per flagged clause, in order:
{{"clauses": [{{"id": 1, "quote_supported": true, "claims": [{{"claim": "...", "supported": true}}]}}]}}"""


def score_faithfulness(
    verdict: Optional[Dict[str, Any]], n_clauses: int
) -> Tuple[Optional[float], int, int]:
    """Returns (score, supported, total). Each clause contributes its quote plus its claims."""
    if verdict is None or n_clauses == 0:
        return None, 0, 0
    supported = total = 0
    for entry in verdict.get("clauses", [])[:n_clauses]:
        if not isinstance(entry, dict):
            continue
        total += 1
        supported += bool(entry.get("quote_supported"))
        for claim in entry.get("claims", []) or []:
            if isinstance(claim, dict):
                total += 1
                supported += bool(claim.get("supported"))
    return (supported / total if total else None), supported, total


# ── Metric 3: Category Precision (LLM-as-a-judge) ─────────────────────────────
def category_precision_prompt(category: str, description: str, clauses: List[Dict[str, Any]]) -> str:
    flagged = "\n\n".join(f"[{i}] \"{c.get('clause_text', '')}\"" for i, c in enumerate(clauses, 1))
    return f"""You are a contract lawyer checking how risky clauses were categorised.

RISK CATEGORY: "{category}"
CATEGORY SCOPE: {description}

The clauses below were reported under this category:
{flagged}

For EACH clause, set "in_category" to true if the clause PRIMARILY concerns this risk category, or false if it mainly belongs to a different category (for example a payment clause reported under "termination").

Respond with ONLY this JSON, one entry per clause, in order:
{{"verdicts": [{{"id": 1, "in_category": true, "reason": "<short reason>"}}]}}"""


def score_category_precision(
    verdict: Optional[Dict[str, Any]], n_clauses: int
) -> Tuple[Optional[float], int, int]:
    """Returns (score, in_category, judged)."""
    if verdict is None or n_clauses == 0:
        return None, 0, 0
    entries = [v for v in verdict.get("verdicts", [])[:n_clauses] if isinstance(v, dict)]
    if not entries:
        return None, 0, 0
    in_category = sum(bool(v.get("in_category")) for v in entries)
    return in_category / len(entries), in_category, len(entries)


# ── Pipeline under test ────────────────────────────────────────────────────────
async def ensure_documents_indexed(benchmark: List[Dict[str, Any]], services: Dict[str, Any]):
    """Indexes each benchmark document (no-op if Redis already marks it processed)."""
    seen = set()
    for tc in benchmark:
        path = (EVALS_DIR / tc["document_path"]).resolve()
        if path in seen:
            continue
        seen.add(path)
        expected_id = generate_document_id(str(path))
        if expected_id != tc["document_id"]:
            raise ValueError(
                f"{tc['id']}: document_id '{tc['document_id']}' does not match "
                f"'{expected_id}' generated from {path.name}"
            )
        indexer = INDEXERS.get(path.suffix.lower())
        if indexer is None:
            raise ValueError(f"{tc['id']}: unsupported benchmark document type '{path.suffix}'")
        await indexer(str(path), tc["document_id"], services)


async def run_pipeline(benchmark: List[Dict[str, Any]], services: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Runs retrieval + risk analysis exactly as worker.analyze_legal_risks does, but keeps
    each category's retrieved contexts so they can be graded."""
    await ensure_documents_indexed(benchmark, services)

    print(f"\n🔎 Retrieving contexts for {len(benchmark)} categories...")
    t0 = time.perf_counter()
    all_contexts = await get_final_contexts_for_queries(
        queries=[(tc["query"], tc["document_id"]) for tc in benchmark],
        services=services,
        semantic_weight=RAG_CONFIG["semantic_weight"],
        keyword_weight=RAG_CONFIG["keyword_weight"],
        k_semantic=RAG_CONFIG["k_semantic"],
        k_keyword=RAG_CONFIG["k_keyword"],
        k_rerank=RAG_CONFIG["k_rerank"],
    )
    print(f"✅ Retrieval done in {time.perf_counter() - t0:.1f}s")

    print("🤖 Running risk analysis LLM for each category...")
    t1 = time.perf_counter()
    raw_outputs = await asyncio.gather(*[
        _analyze_clauses_with_llm(contexts, services, tc["query"])
        for tc, contexts in zip(benchmark, all_contexts)
    ])
    print(f"✅ Analysis done in {time.perf_counter() - t1:.1f}s")

    rows = []
    for tc, contexts, raw in zip(benchmark, all_contexts, raw_outputs):
        if raw is None:
            # model call failed after retries (e.g. rate limit); graded as unparsed, not as "no risks"
            print(f"⚠️ {tc['category']}: analysis call failed after retries; the case will show json_parsed=False")
            raw = ""
        try:
            parsed = parse_risk_json(raw)
            clauses = [c for c in parsed if isinstance(c, dict) and c.get("clause_text")] if isinstance(parsed, list) else []
            json_ok = isinstance(parsed, list)
        except (json.JSONDecodeError, TypeError):
            clauses, json_ok = [], False
        rows.append({
            "id": tc["id"],
            "category": tc["category"],
            "query": tc["query"],
            "ground_truth_contexts": tc["ground_truth_contexts"],
            "contexts": contexts,
            "raw_output": raw,
            "json_parsed": json_ok,
            "clauses": clauses,
        })
    return rows


# ── Grading ────────────────────────────────────────────────────────────────────
async def grade_row(
    row: Dict[str, Any], client: AsyncOpenAI, judge_model: str, semaphore: asyncio.Semaphore
) -> Dict[str, Any]:
    category, clauses, contexts = row["category"], row["clauses"], row["contexts"]
    recall, coverages = context_recall(row["ground_truth_contexts"], contexts)

    faith_verdict = precision_verdict = None
    if clauses:
        description = RISK_CATEGORY_KEYS.get(category, row["query"])
        faith_verdict, precision_verdict = await asyncio.gather(
            call_judge(client, judge_model, faithfulness_prompt(contexts, clauses),
                       f"faithfulness/{category}", semaphore),
            call_judge(client, judge_model, category_precision_prompt(category, description, clauses),
                       f"category_precision/{category}", semaphore),
        )
    faithfulness, claims_supported, claims_total = score_faithfulness(faith_verdict, len(clauses))
    precision, in_category, judged = score_category_precision(precision_verdict, len(clauses))

    print(f"  • {category:<16} recall={_fmt(recall)}  faithfulness={_fmt(faithfulness)}  "
          f"category_precision={_fmt(precision)}  ({len(clauses)} clauses flagged)")
    return {
        "id": row["id"],
        "category": category,
        "gt_clauses": len(coverages),
        "gt_retrieved": sum(1 for c in coverages if c >= RECALL_MATCH_THRESHOLD),
        "context_recall": recall,
        "gt_clause_coverage": [round(c, 3) for c in coverages],
        "json_parsed": row["json_parsed"],
        "flagged_clauses": len(clauses),
        "claims_supported": claims_supported,
        "claims_total": claims_total,
        "faithfulness": faithfulness,
        "in_category": in_category,
        "judged_clauses": judged,
        "category_precision": precision,
        "faithfulness_verdict": faith_verdict,
        "category_precision_verdict": precision_verdict,
    }


# ── Reporting ──────────────────────────────────────────────────────────────────
def _fmt(value: Optional[float]) -> str:
    return "  N/A " if value is None or (isinstance(value, float) and math.isnan(value)) else f"{value:.3f}"


def _macro_mean(values: List[Optional[float]]) -> Optional[float]:
    present = [v for v in values if v is not None]
    return sum(present) / len(present) if present else None


CSV_FIELDS = [
    "category", "gt_clauses", "gt_retrieved", "context_recall",
    "flagged_clauses", "json_parsed", "claims_supported", "claims_total", "faithfulness",
    "in_category", "judged_clauses", "category_precision",
]


def write_reports(results: List[Dict[str, Any]], summary: Dict[str, Any]):
    with open(REPORT_CSV_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for r in results:
            writer.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in CSV_FIELDS})
        writer.writerow({
            "category": "MACRO AVERAGE",
            "context_recall": _fmt(summary["context_recall"]).strip(),
            "faithfulness": _fmt(summary["faithfulness"]).strip(),
            "category_precision": _fmt(summary["category_precision"]).strip(),
        })
    with open(DETAILS_FILE, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "per_category": results}, f, indent=2, ensure_ascii=False)


def print_scorecard(results: List[Dict[str, Any]], summary: Dict[str, Any]):
    line = "-" * 72
    print("\n" + "=" * 72)
    print("  EVALUATION SCORECARD")
    print(f"  Judge: {summary['judge_model']}   Context Recall@{summary['k']}")
    print("=" * 72)
    print(f"  {'Category':<18}{'Recall@k':>12}{'Faithfulness':>15}{'Cat.Precision':>15}{'Flagged':>10}")
    print(line)
    for r in results:
        print(f"  {r['category']:<18}{_fmt(r['context_recall']):>12}{_fmt(r['faithfulness']):>15}"
              f"{_fmt(r['category_precision']):>15}{r['flagged_clauses']:>10}")
    print(line)
    print(f"  {'MACRO AVERAGE':<18}{_fmt(summary['context_recall']):>12}{_fmt(summary['faithfulness']):>15}"
          f"{_fmt(summary['category_precision']):>15}")
    print("=" * 72)
    if summary["json_parse_failures"]:
        print(f"  ⚠️  {summary['json_parse_failures']} categories returned unparseable JSON (scored as 0 clauses).")
    print(f"  Reports: {REPORT_CSV_FILE.relative_to(EVALS_DIR.parent)}, {DETAILS_FILE.relative_to(EVALS_DIR.parent)}\n")


# ── Main ──────────────────────────────────────────────────────────────────────
async def main():
    parser = argparse.ArgumentParser(description="Evaluate the legal risk detection pipeline.")
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL,
                        help=f"NVIDIA NIM model used as judge (default: {DEFAULT_JUDGE_MODEL})")
    parser.add_argument("--reuse-outputs", action="store_true",
                        help=f"Grade the saved {PIPELINE_OUTPUTS_FILE.name} instead of re-running the pipeline")
    args = parser.parse_args()

    RESULTS_DIR.mkdir(exist_ok=True)
    config = load_environment_config()
    benchmark = json.loads(BENCHMARK_FILE.read_text(encoding="utf-8"))
    print(f"📋 Loaded {len(benchmark)} benchmark cases from {BENCHMARK_FILE.name}")
    # The benchmark must grade the same queries the API runs.
    for tc in benchmark:
        if RISK_CATEGORY_KEYS.get(tc["category"]) != tc["query"]:
            raise SystemExit(f"{tc['id']}: query does not match worker.RISK_CATEGORY_KEYS['{tc['category']}']")
    missing = set(RISK_CATEGORY_KEYS) - {tc["category"] for tc in benchmark}
    if missing:
        print(f"⚠️  No benchmark case for categories: {', '.join(sorted(missing))}")

    if args.reuse_outputs:
        if not PIPELINE_OUTPUTS_FILE.exists():
            raise SystemExit(f"{PIPELINE_OUTPUTS_FILE} not found — run without --reuse-outputs first.")
        rows = json.loads(PIPELINE_OUTPUTS_FILE.read_text(encoding="utf-8"))
        print(f"♻️  Reusing pipeline outputs from {PIPELINE_OUTPUTS_FILE.name}")
    else:
        services = initialize_services(config)
        rows = await run_pipeline(benchmark, services)
        PIPELINE_OUTPUTS_FILE.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"💾 Pipeline outputs saved to {PIPELINE_OUTPUTS_FILE.name}")

    judge_client = AsyncOpenAI(api_key=config["nvidia_api_key"], base_url=NVIDIA_BASE_URL)
    semaphore = asyncio.Semaphore(JUDGE_CONCURRENCY)
    print(f"\n🧑‍⚖️  Grading with judge '{args.judge_model}'...")
    results = await asyncio.gather(*[grade_row(r, judge_client, args.judge_model, semaphore) for r in rows])

    summary = {
        "judge_model": args.judge_model,
        "k": RAG_CONFIG["k_rerank"],
        "recall_match_threshold": RECALL_MATCH_THRESHOLD,
        "context_recall": _macro_mean([r["context_recall"] for r in results]),
        "faithfulness": _macro_mean([r["faithfulness"] for r in results]),
        "category_precision": _macro_mean([r["category_precision"] for r in results]),
        "json_parse_failures": sum(1 for r in results if not r["json_parsed"]),
    }
    write_reports(results, summary)
    print_scorecard(results, summary)


if __name__ == "__main__":
    asyncio.run(main())
