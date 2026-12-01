"""Regression coverage for Document AI text and RAG indexing recovery."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import google.cloud
from zellovest_shared.db.models import Document, UploadStatus
from zellovest_shared.rag import build_passages
from zellovest_workers.tasks import document_extract, document_index
from zellovest_workers.tasks.document_ocr import _pages_payload


def test_document_ai_resolves_page_and_table_text_from_anchors(monkeypatch):
    """Document AI anchors without content yield page text and table headers."""
    text = "RENEWAL\nRenews December 1.\nSeats Price\nTen 100"

    def anchor(start, end):
        """Construct an anchor that refers to document text by offsets."""
        return SimpleNamespace(content="", text_segments=[SimpleNamespace(start_index=start, end_index=end)])

    def layout(start, end):
        """Construct an OCR layout referencing the source text."""
        return SimpleNamespace(text_anchor=anchor(start, end), confidence=0.9, bounding_poly=None)

    header = SimpleNamespace(cells=[SimpleNamespace(layout=layout(27, 32)), SimpleNamespace(layout=layout(33, 38))])
    row = SimpleNamespace(cells=[SimpleNamespace(layout=layout(39, 42)), SimpleNamespace(layout=layout(43, 46))])
    page = SimpleNamespace(
        page_number=1, dimension=SimpleNamespace(width=100, height=100),
        layout=layout(0, len(text)), blocks=[], paragraphs=[],
        tables=[SimpleNamespace(header_rows=[header], body_rows=[row])],
    )
    doc = SimpleNamespace(text=text, pages=[page], entities=[])
    service = SimpleNamespace(
        processor_path=lambda *args: "processor",
        process_document=lambda **kwargs: SimpleNamespace(document=doc),
    )
    api = SimpleNamespace(
        DocumentProcessorServiceClient=lambda **kwargs: service,
        RawDocument=lambda **kwargs: kwargs,
        ProcessRequest=lambda **kwargs: kwargs,
    )
    monkeypatch.setattr(google.cloud, "documentai", api, raising=False)
    client = document_extract.RealDocumentAIClient("project", "us", "processor")
    result = document_extract.extract_ocr(b"file", "png", client=client)
    assert result.pages[0].text == text
    assert result.pages[0].tables[0].data == [["Seats", "Price"], ["Ten", "100"]]
    artifact = {"extraction": {"full_text": result.full_text, "pages": _pages_payload(result.pages)}}
    passages = build_passages(artifact, document_id="document")
    assert any("Renews December 1" in item.content and item.page == 1 for item in passages)
    assert any("Seats | Price" in item.content and "Ten | 100" in item.content for item in passages)


def test_old_empty_page_anchors_fall_back_without_inventing_page_numbers():
    """Previously persisted text remains searchable without a false page citation."""
    artifact = {"extraction": {
        "full_text": "RENEWAL\nThe agreement renews after notice.",
        "pages": [{"page_number": 1, "text": ""}, {"page_number": 2, "text": ""}],
    }}
    passages = build_passages(artifact, document_id="doc")
    assert any("agreement renews" in item.content for item in passages)
    assert all(item.page is None for item in passages)
    assert build_passages({"extraction": {"full_text": "CONTRACT"}}, document_id="doc")


def test_explicit_retry_recovers_only_an_indexing_failure(monkeypatch):
    """Successful reindexing clears a prior index failure without reprocessing OCR."""
    upload = SimpleNamespace(
        id=uuid.uuid4(), tenant_id="tenant", status=UploadStatus.FAILED,
        error="RAG indexing failed (ValueError)",
    )
    document = SimpleNamespace(
        id=uuid.uuid4(), tenant_id="tenant", upload_id=upload.id, vendor_id=None,
        filename="contract.pdf", document_type="contract", created_at=None, updated_at=None,
    )
    artifact = SimpleNamespace(artifact_gcs_key="artifact.json", updated_at=None)
    session = MagicMock()
    session.__enter__.return_value = session
    session.get.side_effect = lambda model, *args, **kwargs: document if model is Document else upload
    session.query.return_value.filter_by.return_value.with_for_update.return_value.one_or_none.return_value = artifact
    reader = MagicMock()
    reader.download_bytes.return_value = json.dumps({"extraction": {"full_text": "Contract"}}).encode()
    monkeypatch.setattr(document_index, "get_sync_engine", lambda: None)
    monkeypatch.setattr(document_index, "Session", lambda *_: session)
    monkeypatch.setattr(document_index, "GcsStorageReader", lambda: reader)
    monkeypatch.setattr(document_index, "index_document", lambda **_: 1)
    monkeypatch.setattr("zellovest_shared.config.get_settings", lambda: SimpleNamespace(gcs_raw_bucket="raw"))
    result = document_index.index_document_task.run("tenant", str(document.id), retry_failed=True)
    assert result["status"] == "indexed"
    assert upload.status == UploadStatus.COMPLETED and upload.error is None
    unrelated = SimpleNamespace(status=UploadStatus.FAILED, error="OCR failed")
    assert not document_index._can_retry_index_failure(unrelated, True)
