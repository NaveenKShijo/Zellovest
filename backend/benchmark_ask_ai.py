"""Run reviewed cases through the real Ask AI API (not the RAG evaluation endpoint).

Provide a JSON array with ``id``, ``question``, optional ``context``,
``expected_products`` and ``allowed_document_ids``. Set ASK_AI_BENCHMARK_TOKEN
in the environment and pass the authenticated API URL. The automated checks
are indicators, not a substitute for human correctness or citation review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import time
from pathlib import Path
from typing import Any

import httpx


def percentile(values: list[float], percent: float) -> float | None:
    """Return the nearest-rank percentile, or None for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int((len(ordered) - 1) * percent + 0.999999)))
    return round(ordered[index], 1)


def assess(case: dict[str, Any], response: dict[str, Any]) -> dict[str, Any]:
    """Assess only mechanically checkable properties of one completed response."""
    answer = str(response.get("answer") or "").casefold()
    products = case.get("expected_products")
    evidence = response.get("evidence") or []
    citations = response.get("citations") or []
    allowed = case.get("allowed_document_ids")
    evidence_by_id = {item.get("evidence_id"): item for item in evidence if isinstance(item, dict)}
    cited = [evidence_by_id.get(item.get("evidence_id")) for item in citations
             if isinstance(item, dict)]
    result: dict[str, Any] = {
        "has_answer": bool(answer.strip()),
        "citations_resolve": bool(citations) and all(item is not None for item in cited),
        "citation_navigation_available": any(
            item and item.get("upload_id") for item in cited
        ),
    }
    if isinstance(products, list):
        result["product_list_recall"] = (
            sum(str(name).casefold() in answer for name in products) / len(products)
            if products else None
        )
    if isinstance(case.get("expected_answer"), str) and case["expected_answer"].strip():
        result["expected_answer_text_present"] = case["expected_answer"].casefold() in answer
    if isinstance(allowed, list):
        actual = {str(item["document_id"]) for item in evidence
                  if isinstance(item, dict) and item.get("document_id")}
        result["vendor_isolation"] = actual.issubset({str(item) for item in allowed})
    if case.get("expected_gap_codes") is not None:
        actual = {str(item.get("code")) for item in response.get("data_gaps", [])
                  if isinstance(item, dict)}
        result["expected_gap_observed"] = bool(actual.intersection(case["expected_gap_codes"]))
    return result


def main() -> None:
    """Execute each reviewed case and print aggregate timings and check results."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--url", required=True,
                        help="Full URL of the non-streaming Ask AI endpoint")
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--review-output", type=Path,
                        help="Create a private JSON file with answers for human review")
    args = parser.parse_args()
    token = os.environ.get("ASK_AI_BENCHMARK_TOKEN")
    if not token or args.repeats < 1:
        parser.error("ASK_AI_BENCHMARK_TOKEN and a positive repeat count are required")
    raw = args.cases.read_bytes()
    cases = json.loads(raw)
    if not isinstance(cases, list) or not cases:
        parser.error("cases must be a nonempty JSON array")
    results: list[dict[str, Any]] = []
    review_data: list[dict[str, Any]] = []
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=120) as client:
        for case in cases:
            for run in range(args.repeats):
                started = time.perf_counter()
                try:
                    response = client.post(args.url, json={"question": case["question"],
                                                          "context": case.get("context") or {},
                                                          "stream": False})
                    response.raise_for_status()
                    body = response.json()
                    checks = assess(case, body)
                    if args.review_output and run == 0:
                        review_data.append({"id": case["id"], "question": case["question"],
                                            "expected_answer": case.get("expected_answer"),
                                            "response": body})
                    error = None
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    checks, error = {}, type(exc).__name__
                results.append({"id": case["id"], "run": run + 1,
                                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                                "checks": checks, "error": error})
    if args.review_output:
        descriptor = os.open(args.review_output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(review_data, output, ensure_ascii=False, indent=2)
    first = [item["elapsed_ms"] for item in results if item["run"] == 1 and not item["error"]]
    repeat = [item["elapsed_ms"] for item in results if item["run"] > 1 and not item["error"]]
    print(json.dumps({
        "dataset_sha256": hashlib.sha256(raw).hexdigest(),
        "latency_ms": {"first_pass_p50": statistics.median(first) if first else None,
                       "first_pass_p95": percentile(first, .95),
                       "repeat_p50": statistics.median(repeat) if repeat else None,
                       "repeat_p95": percentile(repeat, .95)},
        "results": results,
        "note": "First pass is not necessarily cold; correctness and citations require review.",
    }, indent=2))


if __name__ == "__main__":
    main()
