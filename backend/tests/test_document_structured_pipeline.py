"""Regression tests for structured extraction and verification outcomes."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from zellovest_workers.tasks import document_structured_extract as extraction
from zellovest_workers.tasks import document_verify as verification
from zellovest_workers.tasks.document_review import mark_review_needed


def test_artifact_full_text_is_parsed_and_prompt_is_not_truncated() -> None:
    """Text after both former limits reaches the LLM prompt."""
    full_text = "a" * 9000 + " LATE-INVOICE-FIELD"
    reader = MagicMock()
    reader.download_bytes.return_value = json.dumps(
        {"extraction": {"full_text": full_text}}
    ).encode()
    with (
        patch.object(extraction, "GcsStorageReader", return_value=reader),
        patch("zellovest_shared.config.get_settings") as settings,
    ):
        settings.return_value.gcs_raw_bucket = "raw"
        text = extraction._download_full_text("artifacts/tenant/id/extraction.json")
    assert "LATE-INVOICE-FIELD" in extraction._invoice_prompt(text, "invoice.pdf")
    reader.download_bytes.assert_called_once_with(
        bucket="raw", key="artifacts/tenant/id/extraction.json"
    )


def test_bad_artifact_fails_clearly() -> None:
    """A binary source object must never be treated as extracted text."""
    reader = MagicMock()
    reader.download_bytes.return_value = b"%PDF binary"
    with (
        patch.object(extraction, "GcsStorageReader", return_value=reader),
        patch("zellovest_shared.config.get_settings") as settings,
    ):
        settings.return_value.gcs_raw_bucket = "raw"
        with pytest.raises(extraction.StructuredExtractError):
            extraction._download_full_text("source.pdf")


def test_review_updates_artifact_and_preserves_fields() -> None:
    """Review is visible to the explorer and carries extracted fields."""
    artifact = SimpleNamespace(review_status=None, review_data=None)
    doc = SimpleNamespace(id=uuid.uuid4(), tenant_id="tenant", upload_id=uuid.uuid4(),
                          document_type="invoice", status="staged")
    session = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = artifact
    mark_review_needed(session, doc, "Verification failed", data={"invoice_number": "123"})
    assert doc.status == "review_needed"
    assert artifact.review_status == "pending"
    assert artifact.review_data["data"]["invoice_number"] == "123"


def _verify_session() -> tuple[MagicMock, uuid.UUID]:
    """Create a session double for initial verification reads."""
    document_id = uuid.uuid4()
    doc = SimpleNamespace(id=document_id, tenant_id="tenant", upload_id=None)
    session = MagicMock()
    session.get.return_value = doc
    session.execute.return_value.scalar_one_or_none.return_value = None
    return session, document_id


def test_jev_failure_routes_to_review_without_upsert() -> None:
    """Jev outages cannot be mistaken for successful verification."""
    session, document_id = _verify_session()
    with (
        patch.object(verification, "get_sync_engine"),
        patch.object(verification, "Session") as sessions,
        patch.object(verification, "_call_jev_verify", side_effect=verification.JevVerifyError("offline")),
        patch.object(verification, "_route_to_review", return_value={"status": "review_needed"}) as review,
        patch.object(verification, "_upsert_invoice") as upsert,
    ):
        sessions.return_value.__enter__.return_value = session
        result = verification.verify_and_upsert("tenant", str(document_id), "invoice", {"invoice_number": "123"})
    assert result["status"] == "review_needed"
    assert "offline" in review.call_args.args[2]
    upsert.assert_not_called()


def test_reextract_attempt_is_bounded_and_propagated() -> None:
    """Repeated low-confidence verification eventually requires review."""
    session, document_id = _verify_session()
    result = verification.VerificationResult(field_wrong_prob={}, any_wrong=True,
                                              max_wrong_prob=0.9)
    with (
        patch.object(verification, "get_sync_engine"),
        patch.object(verification, "Session") as sessions,
        patch.object(verification, "_call_jev_verify", return_value=result),
        patch.object(extraction.extract_structured, "delay") as delay,
        patch.object(verification, "_route_to_review", return_value={"status": "review_needed"}),
    ):
        sessions.return_value.__enter__.return_value = session
        first = verification.verify_and_upsert("tenant", str(document_id), "invoice", {}, reextract_attempt=1)
        assert first["status"] == "escalated_for_reextract"
        assert delay.call_args.kwargs["reextract_attempt"] == 2
        last = verification.verify_and_upsert("tenant", str(document_id), "invoice", {}, reextract_attempt=2)
        assert last["status"] == "review_needed"
        assert delay.call_count == 1


def test_invoice_extract_uses_artifact_and_queues_verification() -> None:
    """A classified invoice reads full artifact text and triggers verification."""
    document_id = uuid.uuid4()
    doc = SimpleNamespace(id=document_id, tenant_id="tenant", upload_id=uuid.uuid4(),
                          filename="invoice.pdf", gcs_key="source.pdf",
                          document_type="invoice", status="staged")
    artifact = SimpleNamespace(artifact_gcs_key="artifact.json", text_snippet="short",
                               text_chars=9000)
    session = MagicMock()
    session.get.return_value = doc
    session.execute.return_value.scalar_one_or_none.return_value = artifact
    fields = {"invoice_number": "1", "invoice_date": "2026-01-01", "total_amount": 12}
    with (
        patch.object(extraction, "get_sync_engine"),
        patch.object(extraction, "Session") as sessions,
        patch.object(extraction, "get_active_upload", return_value=SimpleNamespace(status="completed")),
        patch.object(extraction, "_download_full_text", return_value="x" * 9000 + " LATE") as download,
        patch.object(extraction, "_call_llm", return_value=fields) as llm,
        patch.object(verification.verify_and_upsert, "delay") as delay,
    ):
        sessions.return_value.__enter__.return_value = session
        result = extraction.extract_structured("tenant", str(document_id), "invoice",
                                               reextract_attempt=1)
    download.assert_called_once_with("artifact.json")
    assert "LATE" in llm.call_args.args[0]
    assert delay.call_args.kwargs["reextract_attempt"] == 1
    assert result["status"] == "extracted_raw"


def test_incomplete_invoice_routes_to_review() -> None:
    """Partial LLM results cannot become a successful ledger write."""
    document_id = uuid.uuid4()
    doc = SimpleNamespace(id=document_id, tenant_id="tenant", upload_id=uuid.uuid4(),
                          filename="invoice.pdf", gcs_key="source.pdf",
                          document_type="invoice", status="staged")
    artifact = SimpleNamespace(artifact_gcs_key="artifact.json", text_snippet="invoice",
                               text_chars=7, review_status=None, review_data=None)
    session = MagicMock()
    session.get.return_value = doc
    session.execute.return_value.scalar_one_or_none.return_value = artifact
    with (
        patch.object(extraction, "get_sync_engine"),
        patch.object(extraction, "Session") as sessions,
        patch.object(extraction, "get_active_upload", return_value=SimpleNamespace(status="completed")),
        patch.object(extraction, "_download_full_text", return_value="invoice"),
        patch.object(extraction, "_call_llm", return_value={"vendor_name": "Acme"}),
        patch.object(verification.verify_and_upsert, "delay") as delay,
    ):
        sessions.return_value.__enter__.return_value = session
        result = extraction.extract_structured("tenant", str(document_id), "invoice")
    assert result["status"] == "review_needed"
    assert artifact.review_status == "pending"
    delay.assert_not_called()


@pytest.mark.parametrize("document_type,queued", [("invoice", True), ("policy", False)])
def test_promotion_routes_structured_outcome(document_type: str, queued: bool) -> None:
    """Promotion queues invoices and visibly flags types without a schema."""
    from zellovest_workers.tasks import document_index, document_promote

    upload_id = uuid.uuid4()
    doc = SimpleNamespace(id=uuid.uuid4(), upload_id=upload_id, tenant_id="tenant",
                          gcs_key="source.pdf", filename="doc.pdf", status="staged",
                          document_type=document_type)
    artifact = SimpleNamespace(review_status=None, review_data=None)
    session = MagicMock()
    session.execute.side_effect = [
        MagicMock(**{"scalar_one_or_none.return_value": doc}),
        MagicMock(**{"scalar_one_or_none.return_value": artifact}),
    ]
    upload = SimpleNamespace(status="completed")
    with (
        patch.object(document_promote, "get_sync_engine"),
        patch.object(document_promote, "Session") as sessions,
        patch.object(document_promote, "get_active_upload", return_value=upload),
        patch.object(document_index.index_document_task, "delay") as index,
        patch.object(extraction.extract_structured, "delay") as extract,
    ):
        sessions.return_value.__enter__.return_value = session
        result = document_promote.promote_document("tenant", str(upload_id), document_type)
    index.assert_called_once()
    assert extract.called is queued
    assert (result["extraction_task_id"] is not None) is queued
    assert artifact.review_status == "pending"
    if not queued:
        assert doc.status == "review_needed"
        assert "No structured extraction schema" in artifact.review_data["reason"]


def test_classification_database_errors_propagate() -> None:
    """Database outages trigger Celery retries instead of skipped success."""
    from zellovest_workers.tasks import document_classify

    with (
        patch.object(document_classify, "get_sync_engine"),
        patch.object(document_classify, "Session") as sessions,
    ):
        session = sessions.return_value.__enter__.return_value
        session.get.side_effect = RuntimeError("database unavailable")
        with pytest.raises(RuntimeError, match="database unavailable"):
            document_classify._load_inputs(str(uuid.uuid4()))


def test_successful_invoice_upsert_clears_pending_review() -> None:
    """A verified ledger write replaces the provisional review state."""
    from zellovest_workers.tasks import ap_audit, document_index

    document_id = uuid.uuid4()
    invoice_id = uuid.uuid4()
    doc = SimpleNamespace(id=document_id, tenant_id="tenant", upload_id=uuid.uuid4(),
                          status="staged")
    artifact = SimpleNamespace(review_status="pending", review_data={"reason": "pending"},
                               extraction_confidence=1.0)
    session = MagicMock()
    session.get.return_value = doc
    session.execute.return_value.scalar_one_or_none.return_value = artifact
    verdict = verification.VerificationResult({}, False, 0.0)
    with (
        patch.object(verification, "get_sync_engine"),
        patch.object(verification, "Session") as sessions,
        patch.object(verification, "get_active_upload", return_value=object()),
        patch.object(verification, "_call_jev_verify", return_value=verdict),
        patch.object(verification, "_resolve_vendor", return_value=None),
        patch.object(verification, "_upsert_invoice", return_value=invoice_id),
        patch.object(verification, "_link_document_vendor"),
        patch.object(ap_audit.reconcile_invoice, "delay"),
        patch.object(document_index.index_document_task, "delay"),
    ):
        sessions.return_value.__enter__.return_value = session
        result = verification.verify_and_upsert(
            "tenant", str(document_id), "invoice", {"invoice_number": "123"}
        )
    assert result["status"] == "extracted"
    assert result["entity_id"] == str(invoice_id)
    assert doc.status == "extracted"
    assert artifact.review_status is None
    assert artifact.review_data is None
    session.commit.assert_called()
