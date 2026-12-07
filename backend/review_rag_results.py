"""Summarize independent human review of Ask AI benchmark answers."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def summarize(cases: list[dict], reviews: list[dict]) -> dict:
    """Require one explicit correctness and citation judgment for every labeled case."""
    ids = [case.get("id") for case in cases]
    review_ids = [review.get("id") for review in reviews]
    if (not ids or any(not isinstance(item, str) or not item for item in ids)
            or len(ids) != len(set(ids)) or len(review_ids) != len(set(review_ids))
            or set(ids) != set(review_ids)):
        raise ValueError("reviews must cover each uniquely identified case exactly once")
    for review in reviews:
        if any(type(review.get(field)) is not bool for field in
               ("correct", "citations_present", "citations_supported")):
            raise ValueError("each review requires three boolean judgments")
        if review["citations_supported"] and not review["citations_present"]:
            raise ValueError("a missing citation cannot be supported")
    return {"cases": len(reviews), **{
        field + "_rate": sum(item[field] for item in reviews) / len(reviews)
        for field in ("correct", "citations_present", "citations_supported")
    }}


def main() -> None:
    """Read labeled cases and reviewer judgments without printing private answers."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("reviews", type=Path)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    reviews = json.loads(args.reviews.read_text(encoding="utf-8"))
    print(json.dumps(summarize(cases, reviews), indent=2))


if __name__ == "__main__":
    main()
