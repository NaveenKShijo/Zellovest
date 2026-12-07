# Retrieval benchmark

Use a fixed, human-reviewed set of questions and relevant source documents
from the same tenant. Keep the labels and query set unchanged across index
versions. Never commit customer questions or document identifiers to the repo.

Create a local JSON file in this format:

```json
[
  {
    "query": "What is the renewal notice period?",
    "relevant_document_ids": ["document-uuid"],
    "relevant_pages": [{"document_id": "document-uuid", "page": 3}],
    "vendor_id": "optional-vendor-uuid",
    "document_type": "contract"
  }
]
```

`relevant_pages`, `vendor_id`, and `document_type` are optional. From
`backend`, with the project environment and services configured, run:

```powershell
$env:PYTHONPATH = "shared/src"
python benchmark_rag.py path/to/labels.json --tenant tenant-id --k 10 `
  --collection zellovest_documents --collection zellovest_documents_v2
```

The first collection is the index baseline; dense is the technique baseline.
Collections in a single run must use the configured embedding and sparse
models. If an index uses a different embedding model, run it separately with
its matching query model; comparing mismatched vectors is invalid.
The report includes document Recall@k, MRR@k, nDCG@k, hit rate, mean and p95
wall-clock latency, plus differences against both baselines. Optional page
labels produce page Recall@k and MRR@k over the labeled subset. The output
records the label-file hash and model names without printing question text.
Search diversifies by parent before returning up to k children; the benchmark
deduplicates by document or document/page for the respective score. Label every
relevant document and page, and ensure labels are visible under case filters.
A missing index, malformed labels, reranker error, or retrieval error fails
the run rather than contributing an artificial zero.

Add `--rerank` after configuring `RAG_RERANK_MODEL` to compare the paid
reranker; a reranker failure aborts benchmarking even though normal search
falls back to RRF. Run multiple times under comparable load, and interpret
latency alongside provider billing and cold-cache effects. For release review,
use a representative human-reviewed set, require no tenant or citation
isolation failures, inspect page-level changes, and investigate recall, ranking,
or latency regressions before switching. The benchmark does not measure
answer faithfulness, unsupported claims, or answerability. The existing
`/rag/evaluate` endpoint uses generated questions and an LLM judge; its scores
are diagnostic and are not a substitute for independently labeled evaluation.

Add `answer_spans` as a list of exact source text fragments to report the mean
fraction present in retrieved content from labeled documents. This is a
mechanical proxy: it does not establish entailment, correctness or citation
support. Queries with any degraded encoder, expansion, or reranker abort the
benchmark. Use `--no-query-expansion` to obtain the original-query baseline;
run with and without it against the same index, model, labels and `--k 5`.
Compare chunking changes using two separately built collections and matching
labels. Existing vectors must be rebuilt to apply the new chunking.

The repository includes 21 **synthetic** cases and artificial source documents
in `backend/tests/fixtures/rag/`. These exercise the benchmark; they are not a
representative customer quality evaluation. For an isolated Qdrant instance,
from `backend`, run:

```sh
PYTHONPATH=shared/src python index_synthetic_rag.py --tenant synthetic-rag-test \
  --collection synthetic_rag_test
PYTHONPATH=shared/src python benchmark_rag.py tests/fixtures/rag/cases.json \
  --tenant synthetic-rag-test --collection synthetic_rag_test --k 5 --rerank
```

Indexing and reranking make paid provider requests. The fixture script refuses
aliases, the active collection and names outside its synthetic prefix. It does
not populate the relational document records used by MCP and therefore does
not by itself make the synthetic cases runnable through Ask AI.

For real Ask AI evaluation use independently reviewed cases with `id`,
`question`, `expected_answer` and source/page labels for an authorized tenant.
Pass `--review-output path.json` to `benchmark_ask_ai.py` to create a private
file containing first-run responses for reviewers. It must not already exist;
it contains sensitive question and answer data, so store it securely and do
not commit it. The automatic expected-answer text check is only a signal.
Reviewers should inspect the answer and actual cited source pages, then create
a separate JSON array with one entry per case:

```json
[{"id": "case-1", "correct": true, "citations_present": true,
  "citations_supported": true}]
```

Run `python review_rag_results.py cases.json reviews.json` to calculate the
reviewed rates. Every case needs a judgment; unavailable or failed responses
must not be silently excluded. For deliberately unanswerable cases, define the
expected abstention and whether citations are required in the review protocol.
