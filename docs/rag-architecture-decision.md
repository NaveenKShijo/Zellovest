# RAG architecture decision

## Decision

Use the existing retrieval core and MCP orchestration (option B). The PRD
requires source provenance, tenant-scoped retrieval, and controlled MCP access;
a framework migration alone would not verify answer correctness. LangChain and
LangGraph remain candidates if a concrete orchestration or interoperability
requirement emerges. No quality or framework claim substitutes for evaluation.

## Changes and tradeoffs

Hybrid search retains the original dense and sparse queries and adds a bounded,
deterministic sparse query using procurement vocabulary. All branches share the
same tenant and document filters. This adds local encoding work and gives the
expanded sparse branch a vote in RRF; it may improve or hurt a given query and
must be compared against `--no-query-expansion` using labeled data. The original
query remains the reranking input. There is no LLM-generated rewrite.

The default reranker is Voyage `rerank-3-lite`, which adds a provider call,
latency and usage charges. An explicitly empty `RAG_RERANK_MODEL` disables it.
A failed reranker or encoder marks search degraded; the benchmark refuses to
score that run as the requested technique. Voyage's current [model catalog](https://docs.voyageai.com/docs/choose-a-model)
lists this model as active.

Newly indexed contract and amendment passages use 900-character children with
120-character overlap. Parent and source-page boundaries are preserved. Existing
index generations retain their previous chunking until reindexed. Follow the
staged rebuild, evaluation and rollback procedure in `rag-operations.md` before
changing an existing collection. Bigger chunks have not yet been shown to
improve recall on a representative tenant corpus.

## Evidence and outstanding acceptance checks

The checked-in fixture is artificial, not a substitute for independent labels on
real contract and invoice documents. `rag-benchmark.md` explains the retrieval
and human-reviewed Ask AI evaluation workflows. No production recall@5, answer
correctness, citation support, latency, or improvement is asserted by this change.
Evaluate a representative authorized corpus and verify the requested 80% recall
and 85% answer correctness before calling the business outcome complete. Include
amendments, calculations, ambiguous vendors, unavailable evidence, and negative
and cross-tenant cases. Track quality, p95 latency and provider cost across the
same questions and index versions; roll back changes that regress the results.
