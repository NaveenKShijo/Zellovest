"""Index the synthetic RAG fixture into an explicitly isolated Qdrant collection."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import httpx

from zellovest_shared.config import get_settings
from zellovest_shared.rag import index_document


def main() -> None:
    """Validate the target and index artificial documents; this uses paid embeddings."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--collection", required=True)
    args = parser.parse_args()
    if args.tenant != "synthetic-rag-test":
        parser.error("the fixture requires tenant synthetic-rag-test")
    if not args.collection.startswith("synthetic_rag_"):
        parser.error("collection must start with synthetic_rag_")
    settings = get_settings()
    headers = {"api-key": settings.qdrant_api_key} if settings.qdrant_api_key else {}
    response = httpx.get(f"{settings.qdrant_url.rstrip('/')}/aliases", headers=headers, timeout=20)
    response.raise_for_status()
    aliases = {item["alias_name"]: item["collection_name"]
               for item in (response.json().get("result") or {}).get("aliases", [])}
    active = aliases.get(settings.qdrant_collection, settings.qdrant_collection)
    if args.collection in aliases or args.collection == active:
        parser.error("collection must be a physical, inactive collection")
    response = httpx.post(
        f"{settings.qdrant_url.rstrip('/')}/collections/{args.collection}/points/scroll",
        headers=headers,
        json={"filter": {"must_not": [{"key": "tenant_id", "match": {"value": args.tenant}}]},
              "limit": 1, "with_payload": False, "with_vector": False},
        timeout=20,
    )
    if response.status_code != 404:
        response.raise_for_status()
        if (response.json().get("result") or {}).get("points"):
            parser.error("the fixture collection contains another tenant's data")
    path = Path(__file__).parent / "tests/fixtures/rag/corpus.json"
    documents = json.loads(path.read_text(encoding="utf-8"))
    for document in documents:
        index_document(tenant_id=args.tenant, document_id=document["document_id"],
                       vendor_id=None, vendor_name=document["vendor_name"],
                       document_type=document["document_type"], filename=document["filename"],
                       artifact=document["artifact"], collection=args.collection)
    print(f"Indexed {len(documents)} synthetic documents.")


if __name__ == "__main__":
    main()
