"""Stage 4–7 — Extraction verification, escalation, vendor resolution, upsert.

Stage 4 — Extraction Verification (Jev AI — Noul battery, per field)
    One Jev Decisions API call, all fields in parallel.
    Questions: hallucinated, off_target, incomplete, format_violation, absence_wrong
    Output: P(wrong) per field (noul probability).

Stage 5 — Escalation Gate (deterministic code)
    If any field P(wrong) > threshold (default 0.7) → re-extract with a
    stronger model/higher effort. Else → accept extraction.

Stage 6 — Vendor Resolution (deterministic code)
    Match extracted vendor name → vendors table (by name or domain).
    Insert new vendor if not found (tenant-scoped).

Stage 7 — Postgres Mapping & Upsert (deterministic code)
    Map validated fields → DB columns per doc type.
    Idempotent by document_id / gcs_key / upload_id.
    Insert header + line items.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from zellovest_shared.db.models import Contract as ContractRow
from zellovest_shared.db.models import ContractChangeType
from zellovest_shared.db.models import ContractLine as ContractLineRow
from zellovest_shared.db.models import ContractTermsVersion as TermsRow
from zellovest_shared.db.models import ContractVersion as ContractVersionRow
from zellovest_shared.db.models import Document as DocumentRow
from zellovest_shared.db.models import ExtractionArtifact
from zellovest_shared.db.models import ExtractionProvenance as ProvRow
from zellovest_shared.db.models import Invoice as InvoiceRow
from zellovest_shared.db.models import InvoiceLineItem as InvoiceLineItemRow
from zellovest_shared.db.models import POLineItem as POLineItemRow
from zellovest_shared.db.models import PurchaseOrder as PORow
from zellovest_shared.db.models import Upload as UploadRow
from zellovest_shared.db.models import UploadStatus
from zellovest_shared.db.models import Vendor
from zellovest_shared.contract_versioning import (
    AmbiguousContractLineError,
    match_contract_line,
    normalize_contract_number,
)
from zellovest_shared.db.session import get_sync_engine
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.purchase_orders import normalize_purchase_order_number
from zellovest_workers.celery_app import QUEUE_DOCUMENTS, celery_app
from zellovest_workers.tasks.document_lifecycle import get_active_upload
from zellovest_workers.tasks.document_review import mark_review_needed

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Jev Decisions API (Stage 4)
# ---------------------------------------------------------------------------

_JEV_API_URL = "https://openrouter.ai/api/alpha/decisions"
_JEV_MODEL = "typesafe/jev-1.14"
_JEV_TIMEOUT_SECONDS = 30.0

# Escalation threshold (Stage 5): if any field P(wrong) exceeds this,
# re-extract before requiring human review.
_ESCALATION_THRESHOLD = 0.7

# Fields verified per document type (Stage 4).
_VERIFICATION_FIELDS: dict[str, tuple[str, ...]] = {
    "invoice": ("vendor_name", "invoice_number", "total_amount", "invoice_date"),
    "purchase_order": ("vendor_name", "po_number", "total_amount", "order_date"),
    "contract": (
        "vendor_name", "contract_number", "start_date", "end_date",
        "renewal_date", "notice_period_days", "auto_renew", "terms",
    ),
    "amendment": (
        "vendor_name", "contract_number", "start_date", "end_date",
        "renewal_date", "notice_period_days", "auto_renew", "terms",
    ),
}

_HUMAN_REVIEW_CONFIDENCE_THRESHOLD = 0.80

# Per-field Jev noul question template.
# Each noul question asks "is this specific field wrong?" with yes/no criteria.
_NOUl_QUESTION_TEMPLATE: dict[str, str] = {
    "true": "Yes, this field value is wrong, hallucinated, incomplete, or in the wrong format.",
    "false": "No, this field value looks correct and matches the source text.",
}


class JevVerifyError(Exception):
    """Raised when Jev verification cannot be honored."""


class ContractReviewRequired(ValueError):
    """Raised when an amendment needs a human to resolve its lineage or lines."""

    def __init__(self, message: str, *, parent_required: bool = False) -> None:
        """Store the reviewer-facing reason and whether a parent is required."""
        super().__init__(message)
        self.parent_required = parent_required


@dataclass
class VerificationResult:
    """Outcome of Stage 4 verification.

    Attributes:
        field_wrong_prob: Mapping of field name → P(wrong) in [0, 1].
        any_wrong: True if any field exceeds the escalation threshold.
        max_wrong_prob: Highest P(wrong) across all fields.
        raw_response: Full Jev response text (audit).
    """

    field_wrong_prob: dict[str, float]
    any_wrong: bool
    max_wrong_prob: float
    raw_response: str = ""


def _build_noul_questions(
    document_type: str, extracted_data: dict[str, Any]
) -> dict[str, Any]:
    """Build Jev noul questions for the fields to verify.

    Args:
        document_type: invoice / purchase_order / contract / amendment.
        extracted_data: Raw LLM-extracted fields.

    Returns:
        Jev ``questions`` dict keyed by question id.
    """
    fields = _VERIFICATION_FIELDS.get(document_type, ())
    questions: dict[str, Any] = {}
    for field in fields:
        value = extracted_data.get(field)
        value_str = str(value) if value is not None else "(not present)"
        questions[f"verify_{field}"] = {
            "type": "noul",
            "instructions": (
                f"Given the document text, is the extracted '{field}' field "
                f"(value: {value_str}) wrong — hallucinated, incomplete, "
                f"in the wrong format, or absent when it should be present?"
            ),
            "criteria": _NOUl_QUESTION_TEMPLATE,
        }
    return questions


def _call_jev_verify(
    document_type: str, extracted_data: dict[str, Any]
) -> VerificationResult:
    """Run Stage 4: Jev Noul battery verification.

    One Decisions API call, all fields in parallel, returns P(wrong) per field.

    Args:
        document_type: invoice / purchase_order / contract / amendment.
        extracted_data: Raw LLM-extracted fields.

    Returns:
        VerificationResult with per-field P(wrong).

    Raises:
        JevVerifyError: On HTTP/auth errors or unparseable response.
    """
    try:
        from zellovest_shared.config import get_settings

        settings = get_settings()
    except Exception as exc:  # pragma: no cover
        raise JevVerifyError(f"settings unavailable: {exc}") from exc

    api_key = settings.jev_api_key
    if not api_key:
        raise JevVerifyError("OPENROUTER_API_KEY is not configured")

    # Flatten extracted data into Jev state as top-level string fields.
    # Jev expects each state field to be a string, not a nested JSON blob.
    state: dict[str, str] = {}
    for key, value in extracted_data.items():
        if isinstance(value, (list, dict)):
            state[key] = json.dumps(value, default=str)
        elif value is None:
            state[key] = ""
        else:
            state[key] = str(value)
    questions = _build_noul_questions(document_type, extracted_data)

    payload = {
        "model": settings.jev_model,
        "state": state,
        "questions": questions,
    }
    logger.info(
        "jev_verify_request",
        document_type=document_type,
        state_keys=list(state.keys()),
        question_keys=list(questions.keys()),
    )
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-Title": "Zellovest",
    }

    try:
        response = httpx.post(
            settings.jev_api_url,
            json=payload,
            headers=headers,
            timeout=settings.jev_timeout_seconds,
        )
    except httpx.TimeoutException as exc:
        raise JevVerifyError(f"Jev verify timed out: {exc}") from exc
    except httpx.HTTPError as exc:
        raise JevVerifyError(f"Jev verify request failed: {exc}") from exc

    if response.status_code != 200:
        raise JevVerifyError(
            f"Jev verify HTTP {response.status_code}: {response.text[:300]}"
        )

    try:
        body = response.json()
        answers = body["answers"]
    except (ValueError, KeyError, TypeError) as exc:
        raise JevVerifyError(f"unexpected Jev response shape: {exc}") from exc

    if not isinstance(answers, dict):
        raise JevVerifyError("Jev answers must be an object")
    field_wrong_prob: dict[str, float] = {}
    max_prob = 0.0

    for field in _VERIFICATION_FIELDS.get(document_type, ()):
        answer = answers.get(f"verify_{field}")
        if not isinstance(answer, dict) or answer.get("type") != "noul":
            raise JevVerifyError(f"Jev answer missing or invalid for {field}")
        try:
            prob = float(answer["noul"])
        except (KeyError, TypeError, ValueError) as exc:
            raise JevVerifyError(f"Jev probability invalid for {field}") from exc
        if not math.isfinite(prob) or not 0 <= prob <= 1:
            raise JevVerifyError(f"Jev probability out of range for {field}")
        prob = round(prob, 4)
        field_wrong_prob[field] = prob
        max_prob = max(max_prob, prob)

    any_wrong = max_prob > _ESCALATION_THRESHOLD

    return VerificationResult(
        field_wrong_prob=field_wrong_prob,
        any_wrong=any_wrong,
        max_wrong_prob=max_prob,
        raw_response=response.text[:500],
    )


# ---------------------------------------------------------------------------
# Stage 5 — Escalation gate (deterministic)
# ---------------------------------------------------------------------------


def _should_escalate(result: VerificationResult) -> bool:
    """Return True if any field P(wrong) exceeds the escalation threshold."""
    return result.any_wrong


def _persist_contract_review(
    *,
    tenant_id: str,
    document_id: uuid.UUID,
    document_type: str,
    extracted_data: dict[str, Any],
    verification: VerificationResult,
    overall_confidence: float | None,
    low_confidence_fields: dict[str, float],
    review_reason: str | None = None,
    parent_contract_required: bool = False,
) -> dict[str, Any] | None:
    """Persist uncertain contract terms for a human to review and commit.

    A committed review is never replaced: once a reviewer has verified the
    commercial terms, pipeline retries or re-extraction must not reopen the
    exception or lose the human-verified ledger values.

    Args:
        tenant_id: Owning tenant.
        document_id: Structured document row id.
        document_type: Contract or amendment.
        extracted_data: Uncommitted structured extraction.
        verification: Per-field Jev probability of extraction error.
        overall_confidence: OCR/extraction confidence for the whole document.
        low_confidence_fields: Fields below the human-review threshold mapped
            to their confidence in ``[0, 1]``.

    Returns:
        Review metadata persisted on the upload's extraction artifact.
    """
    fields = _VERIFICATION_FIELDS[document_type]
    field_confidence = {
        field: round(1.0 - verification.field_wrong_prob[field], 4)
        if field in verification.field_wrong_prob
        else 0.0
        for field in fields
    }

    reason_parts: list[str] = []
    if overall_confidence is None:
        reason_parts.append("Overall extraction confidence is unavailable.")
    elif overall_confidence < _HUMAN_REVIEW_CONFIDENCE_THRESHOLD:
        reason_parts.append(
            f"Overall extraction confidence is {overall_confidence:.0%}."
        )
    if low_confidence_fields:
        names = ", ".join(
            f"{field.replace('_', ' ')} ({confidence:.0%})"
            for field, confidence in sorted(
                low_confidence_fields.items(), key=lambda item: item[1]
            )
        )
        reason_parts.append(
            f"Fields below the {int(_HUMAN_REVIEW_CONFIDENCE_THRESHOLD * 100)}% "
            f"threshold: {names}."
        )
    if review_reason:
        reason_parts.append(review_reason)

    review_data = {
        "status": "pending",
        "document_type": document_type,
        "confidence_threshold": _HUMAN_REVIEW_CONFIDENCE_THRESHOLD,
        "overall_confidence": overall_confidence,
        "field_confidence": field_confidence,
        "low_confidence_fields": low_confidence_fields,
        "data": extracted_data,
        "reason": " ".join(reason_parts) or "Commercial terms require human verification.",
        "parent_contract_required": parent_contract_required,
        "created_at": datetime.now(UTC).isoformat(),
    }

    engine = get_sync_engine()
    with Session(engine) as session:
        document = session.get(DocumentRow, document_id)
        if document is None:
            raise ValueError(f"document {document_id} no longer exists")
        if document.upload_id is not None:
            upload = get_active_upload(
                session,
                tenant_id=tenant_id,
                upload_id=document.upload_id,
                lock=True,
            )
            if upload is None:
                logger.info(
                    "contract_review_skip_deleted_upload",
                    tenant_id=tenant_id,
                    document_id=str(document_id),
                )
                return None
            document = session.get(DocumentRow, document_id, populate_existing=True)
            if document is None:
                return None
        if document.upload_id is None:
            raise ValueError(
                f"document {document_id} has no upload id for its review record"
            )
        artifact = session.execute(
            select(ExtractionArtifact).where(
                ExtractionArtifact.upload_id == document.upload_id
            )
        ).scalar_one_or_none()
        if artifact is not None and artifact.review_status == "committed":
            logger.info(
                "contract_review_already_committed",
                tenant_id=tenant_id,
                document_id=str(document_id),
            )
            return artifact.review_data or {}
        if artifact is None:
            artifact = ExtractionArtifact(
                tenant_id=tenant_id,
                upload_id=document.upload_id,
                source_gcs_key=document.gcs_key,
                text_chars=0,
                extraction_method="llm_structured",
                text_snippet="",
            )
            session.add(artifact)
        if artifact is not None:
            artifact.review_status = "pending"
            artifact.review_data = review_data
        document.status = "review_needed"
        session.commit()

    logger.info(
        "contract_review_required",
        tenant_id=tenant_id,
        document_id=str(document_id),
        document_type=document_type,
        field_confidence=field_confidence,
    )
    return review_data


# ---------------------------------------------------------------------------
# Stage 6 — Vendor resolution (deterministic)
# ---------------------------------------------------------------------------


def _resolve_vendor(
    session: Session, tenant_id: str, vendor_name: str | None
) -> uuid.UUID | None:
    """Resolve or create a vendor (tenant-scoped).

    Exact name match → ILIKE substring match → insert new vendor.

    Args:
        session: Open DB session.
        tenant_id: Owning tenant.
        vendor_name: Vendor name extracted from the document.

    Returns:
        Vendor id, or None when no name was provided.
    """
    if not vendor_name:
        return None

    row = session.execute(
        select(Vendor).where(
            Vendor.tenant_id == tenant_id, Vendor.name == vendor_name
        )
    ).scalar_one_or_none()
    if row is not None:
        return row.id

    row = session.execute(
        select(Vendor).where(
            Vendor.tenant_id == tenant_id,
            Vendor.name.ilike(f"%{vendor_name}%"),
        )
    ).scalar_one_or_none()
    if row is not None:
        return row.id

    # Insert new vendor (tenant-scoped).
    new_vendor = Vendor(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name=vendor_name,
        status="active",
        is_active=True,
    )
    session.add(new_vendor)
    session.flush()
    logger.info(
        "vendor_created",
        tenant_id=tenant_id,
        vendor_id=str(new_vendor.id),
        vendor_name=vendor_name,
    )
    return new_vendor.id


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_date(value: Any) -> datetime | None:
    """Parse an ISO-like document date without inventing a fallback date."""
    if value is None or value == "":
        return None
    text = str(value)
    try:
        if "T" in text:
            return datetime.fromisoformat(text)
        return datetime.fromisoformat(text + "T00:00:00+00:00")
    except ValueError:
        return None


def _invalidate_vendor_invoice_audits(
    session: Session, *, tenant_id: str, vendor_id: uuid.UUID
) -> int:
    """Mark vendor invoices stale in the same transaction as a term change."""
    result = session.execute(
        update(InvoiceRow)
        .where(InvoiceRow.tenant_id == tenant_id, InvoiceRow.vendor_id == vendor_id)
        .values(reconciliation_status="pending")
        .execution_options(synchronize_session=False)
    )
    affected = max(0, result.rowcount or 0)
    logger.info(
        "contract_change_invalidated_invoice_audits",
        tenant_id=tenant_id,
        vendor_id=str(vendor_id),
        affected_invoice_count=affected,
    )
    return affected


def _now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 form."""
    return datetime.now(UTC).isoformat()


def _prov_entry(
    *,
    document_id: uuid.UUID,
    tenant_id: str,
    entity_type: str,
    entity_id: uuid.UUID,
    field_name: str,
    field_value: str,
    confidence: float | None,
    page: int | None,
    bbox: list[float] | None,
    method: str,
) -> dict[str, Any]:
    """Build a structured provenance entry for a reviewer correction."""
    return {
        "document_id": str(document_id),
        "tenant_id": tenant_id,
        "entity_type": entity_type,
        "entity_id": str(entity_id),
        "field_name": field_name,
        "field_value_text": field_value,
        "confidence": round(confidence, 4) if confidence is not None else None,
        "page": page,
        "bbox_json": bbox,
        "extraction_method": method,
        "extracted_at": _now_iso(),
    }


# ---------------------------------------------------------------------------
# Stage 7 — Idempotent upsert writers
# ---------------------------------------------------------------------------


def _upsert_invoice(
    session: Session,
    *,
    tenant_id: str,
    document_id: uuid.UUID,
    data: dict[str, Any],
    vendor_id: uuid.UUID | None,
    provenance: list[dict[str, Any]],
) -> uuid.UUID | None:
    """Idempotent upsert for invoice header + line items."""
    existing = session.execute(
        select(InvoiceRow).where(
            InvoiceRow.document_id == document_id,
            InvoiceRow.invoice_number == data["invoice_number"],
        )
    ).scalar_one_or_none()
    if existing is not None:
        po_number = str(data.get("po_number") or "").strip()
        if po_number and vendor_id is not None:
            _link_invoice_to_purchase_order(
                session,
                invoice=existing,
                vendor_id=vendor_id,
                po_number=po_number,
            )
        logger.info(
            "invoice_upsert_idempotent",
            tenant_id=tenant_id,
            document_id=str(document_id),
            invoice_id=str(existing.id),
        )
        return existing.id

    invoice_date = _parse_date(data.get("invoice_date"))
    if invoice_date is None:
        document = session.get(DocumentRow, document_id)
        artifact = (
            session.execute(
                select(ExtractionArtifact).where(
                    ExtractionArtifact.upload_id == document.upload_id
                )
            ).scalar_one_or_none()
            if document is not None and document.upload_id is not None
            else None
        )
        reason = "Invoice date is missing or could not be parsed; confirm it before reconciliation."
        if document is not None:
            document.status = "review_needed"
        if artifact is not None:
            review_data = dict(artifact.review_data or {})
            review_data.update(
                {
                    "status": "pending",
                    "document_type": "invoice",
                    "reason": reason,
                    "missing_fields": ["invoice_date"],
                    "commercial_match_required": True,
                }
            )
            artifact.review_status = "pending"
            artifact.review_data = review_data
        logger.warning(
            "invoice_date_review_required",
            tenant_id=tenant_id,
            document_id=str(document_id),
        )
        return None

    invoice_id = uuid.uuid4()
    now = datetime.now(UTC)

    po_number = str(data.get("po_number") or "").strip()
    invoice = InvoiceRow(
        id=invoice_id,
        tenant_id=tenant_id,
        vendor_id=vendor_id,
        document_id=document_id,
        invoice_number=data["invoice_number"],
        invoice_date=invoice_date,
        due_date=_parse_date(data.get("due_date")),
        currency=data.get("currency", "USD"),
        subtotal=float(data.get("subtotal", 0) or 0),
        tax_amount=float(data.get("tax_amount", 0) or 0),
        total_amount=float(data.get("total_amount", 0) or 0),
        status="pending",
        extra={"po_number": po_number} if po_number else None,
    )
    session.add(invoice)
    session.flush()

    if po_number and vendor_id is not None:
        _link_invoice_to_purchase_order(
            session,
            invoice=invoice,
            vendor_id=vendor_id,
            po_number=po_number,
        )

    header_prov = [
        ("invoice_number", data.get("invoice_number", "")),
        ("po_number", data.get("po_number", "")),
        ("invoice_date", str(data.get("invoice_date", ""))),
        ("due_date", str(data.get("due_date", ""))),
        ("currency", data.get("currency", "")),
        ("subtotal", str(data.get("subtotal", ""))),
        ("tax_amount", str(data.get("tax_amount", ""))),
        ("total_amount", str(data.get("total_amount", ""))),
    ]
    for field_name, value in header_prov:
        session.add(
            ProvRow(
                id=uuid.uuid4(),
                document_id=document_id,
                tenant_id=tenant_id,
                entity_type="invoice",
                entity_id=invoice_id,
                field_name=field_name,
                field_value_text=str(value),
                confidence=0.85,
                page=None,
                bbox_json=None,
                extraction_method="llm_structured_verified",
                extracted_at=datetime.now(UTC),
            )
        )

    for idx, item in enumerate(data.get("line_items", []), start=1):
        line_id = uuid.uuid4()
        line = InvoiceLineItemRow(
            id=line_id,
            tenant_id=tenant_id,
            invoice_id=invoice_id,
            line_no=idx,
            description=item.get("description", ""),
            product_code=item.get("product_code"),
            quantity=float(item.get("quantity", 1) or 1),
            unit_price=float(item.get("unit_price", 0) or 0),
            total=float(item.get("total", 0) or 0),
        )
        session.add(line)
        session.add(
            ProvRow(
                id=uuid.uuid4(),
                document_id=document_id,
                tenant_id=tenant_id,
                entity_type="invoice_line_item",
                entity_id=line_id,
                field_name=f"line_{idx}_description",
                field_value_text=item.get("description", ""),
                confidence=0.8,
                page=None,
                bbox_json=None,
                extraction_method="llm_structured_verified",
                extracted_at=datetime.now(UTC),
            )
        )
        session.add(
            ProvRow(
                id=uuid.uuid4(),
                document_id=document_id,
                tenant_id=tenant_id,
                entity_type="invoice_line_item",
                entity_id=line_id,
                field_name=f"line_{idx}_total",
                field_value_text=str(line.total),
                confidence=0.8,
                page=None,
                bbox_json=None,
                extraction_method="llm_structured_verified",
                extracted_at=datetime.now(UTC),
            )
        )

    return invoice_id


def _upsert_po(
    session: Session,
    *,
    tenant_id: str,
    document_id: uuid.UUID,
    data: dict[str, Any],
    vendor_id: uuid.UUID | None,
) -> uuid.UUID:
    """Idempotent upsert for purchase-order header + line items."""
    existing = session.execute(
        select(PORow).where(
            PORow.source_document_id == document_id,
            PORow.po_number == data["po_number"],
        )
    ).scalar_one_or_none()
    if existing is not None:
        _link_invoices_to_purchase_order(session, existing)
        logger.info(
            "po_upsert_idempotent",
            tenant_id=tenant_id,
            document_id=str(document_id),
            po_id=str(existing.id),
        )
        return existing.id

    po_id = uuid.uuid4()
    now = datetime.now(UTC)

    po = PORow(
        id=po_id,
        tenant_id=tenant_id,
        vendor_id=vendor_id,
        source_document_id=document_id,
        po_number=data["po_number"],
        order_date=_parse_date(data.get("order_date")) or now,
        expected_date=_parse_date(data.get("expected_date")),
        currency=data.get("currency", "USD"),
        subtotal=float(data.get("subtotal", 0) or 0),
        tax_amount=float(data.get("tax_amount", 0) or 0),
        total_amount=float(data.get("total_amount", 0) or 0),
        status="draft",
    )
    session.add(po)
    session.flush()
    _link_invoices_to_purchase_order(session, po)

    header_prov = [
        ("po_number", data.get("po_number", "")),
        ("order_date", str(data.get("order_date", ""))),
        ("expected_date", str(data.get("expected_date", ""))),
        ("currency", data.get("currency", "")),
        ("subtotal", str(data.get("subtotal", ""))),
        ("tax_amount", str(data.get("tax_amount", ""))),
        ("total_amount", str(data.get("total_amount", ""))),
    ]
    for field_name, value in header_prov:
        session.add(
            ProvRow(
                id=uuid.uuid4(),
                document_id=document_id,
                tenant_id=tenant_id,
                entity_type="purchase_order",
                entity_id=po_id,
                field_name=field_name,
                field_value_text=str(value),
                confidence=0.85,
                page=None,
                bbox_json=None,
                extraction_method="llm_structured_verified",
                extracted_at=datetime.now(UTC),
            )
        )

    for idx, item in enumerate(data.get("line_items", []), start=1):
        line_id = uuid.uuid4()
        line = POLineItemRow(
            id=line_id,
            tenant_id=tenant_id,
            po_id=po_id,
            line_no=idx,
            description=item.get("description", ""),
            product_code=item.get("product_code"),
            quantity=float(item.get("quantity", 1) or 1),
            unit_price=float(item.get("unit_price", 0) or 0),
            total=float(item.get("total", 0) or 0),
        )
        session.add(line)
        session.add(
            ProvRow(
                id=uuid.uuid4(),
                document_id=document_id,
                tenant_id=tenant_id,
                entity_type="po_line_item",
                entity_id=line_id,
                field_name=f"line_{idx}_description",
                field_value_text=item.get("description", ""),
                confidence=0.8,
                page=None,
                bbox_json=None,
                extraction_method="llm_structured_verified",
                extracted_at=datetime.now(UTC),
            )
        )
        session.add(
            ProvRow(
                id=uuid.uuid4(),
                document_id=document_id,
                tenant_id=tenant_id,
                entity_type="po_line_item",
                entity_id=line_id,
                field_name=f"line_{idx}_total",
                field_value_text=str(line.total),
                confidence=0.8,
                page=None,
                bbox_json=None,
                extraction_method="llm_structured_verified",
                extracted_at=datetime.now(UTC),
            )
        )

    return po_id


def _link_invoice_to_purchase_order(
    session: Session,
    *,
    invoice: InvoiceRow,
    vendor_id: uuid.UUID,
    po_number: str,
) -> bool:
    """Attach an invoice to a unique same-vendor PO with the referenced number."""
    normalized_number = normalize_purchase_order_number(po_number)
    if not normalized_number:
        return False
    metadata = dict(invoice.extra or {})
    if metadata.get("po_link_source") == "reviewer":
        metadata["po_number"] = po_number
        invoice.extra = metadata
        logger.info(
            "invoice_po_link_reviewer_override_preserved",
            tenant_id=invoice.tenant_id,
            invoice_id=str(invoice.id),
            po_id=str(invoice.po_id) if invoice.po_id else None,
            po_number=po_number,
        )
        return invoice.po_id is not None
    previous_number = str(metadata.get("po_number") or "").strip()
    previously_auto_linked = metadata.get("po_link_source") == "invoice_po_number"
    if (
        previously_auto_linked
        and normalize_purchase_order_number(previous_number) != normalized_number
    ):
        previous_po = session.get(PORow, invoice.po_id) if invoice.po_id else None
        if (
            metadata.get("po_contract_link_source") == "invoice_po_number"
            and previous_po is not None
            and invoice.contract_id == previous_po.contract_id
        ):
            invoice.contract_id = None
        invoice.po_id = None
        invoice.reconciliation_status = "pending"
        metadata.pop("po_link_source", None)
        metadata.pop("po_contract_link_source", None)
    metadata["po_number"] = po_number
    candidates = session.execute(
        select(PORow).where(
            PORow.tenant_id == invoice.tenant_id,
            PORow.vendor_id == vendor_id,
        )
    ).scalars().all()
    matches = [
        purchase_order
        for purchase_order in candidates
        if normalize_purchase_order_number(purchase_order.po_number) == normalized_number
    ]
    if len(matches) != 1:
        if len(matches) > 1:
            logger.warning(
                "invoice_po_reference_ambiguous",
                tenant_id=invoice.tenant_id,
                invoice_id=str(invoice.id),
                po_number=po_number,
                match_count=len(matches),
            )
        if metadata.get("po_link_source") == "invoice_po_number":
            previous_po = session.get(PORow, invoice.po_id) if invoice.po_id else None
            if (
                metadata.get("po_contract_link_source") == "invoice_po_number"
                and previous_po is not None
                and invoice.contract_id == previous_po.contract_id
            ):
                invoice.contract_id = None
            invoice.po_id = None
            invoice.reconciliation_status = "pending"
            metadata.pop("po_link_source", None)
            metadata.pop("po_contract_link_source", None)
        invoice.extra = metadata
        return False

    purchase_order = matches[0]
    if invoice.po_id != purchase_order.id:
        invoice.reconciliation_status = "pending"
    invoice.po_id = purchase_order.id
    metadata["po_link_source"] = "invoice_po_number"
    if invoice.contract_id is None and purchase_order.contract_id is not None:
        invoice.contract_id = purchase_order.contract_id
        metadata["po_contract_link_source"] = "invoice_po_number"
    invoice.extra = metadata
    logger.info(
        "invoice_purchase_order_linked",
        tenant_id=invoice.tenant_id,
        invoice_id=str(invoice.id),
        po_id=str(purchase_order.id),
        po_number=purchase_order.po_number,
    )
    return True


def _link_invoices_to_purchase_order(
    session: Session,
    purchase_order: PORow,
) -> int:
    """Link unmatched invoices whose PO references resolve uniquely for vendor."""
    purchase_orders = session.execute(
        select(PORow).where(
            PORow.tenant_id == purchase_order.tenant_id,
            PORow.vendor_id == purchase_order.vendor_id,
        )
    ).scalars().all()
    orders_by_reference: dict[str, list[PORow]] = {}
    for candidate in purchase_orders:
        normalized_number = normalize_purchase_order_number(candidate.po_number)
        if normalized_number:
            orders_by_reference.setdefault(normalized_number, []).append(candidate)

    invoices = session.execute(
        select(InvoiceRow).where(
            InvoiceRow.tenant_id == purchase_order.tenant_id,
            InvoiceRow.vendor_id == purchase_order.vendor_id,
            InvoiceRow.po_id.is_(None),
        )
    ).scalars().all()
    linked_count = 0
    for invoice in invoices:
        metadata = dict(invoice.extra or {})
        if metadata.get("po_link_source") == "reviewer":
            continue
        po_number = str(metadata.get("po_number") or "").strip()
        normalized_number = normalize_purchase_order_number(po_number)
        matches = orders_by_reference.get(normalized_number, [])
        if len(matches) != 1 or matches[0].id != purchase_order.id:
            continue
        invoice.po_id = purchase_order.id
        if invoice.contract_id is None and purchase_order.contract_id is not None:
            invoice.contract_id = purchase_order.contract_id
            metadata["po_contract_link_source"] = "invoice_po_number"
        metadata["po_link_source"] = "invoice_po_number"
        invoice.extra = metadata
        invoice.reconciliation_status = "pending"
        linked_count += 1

    if linked_count:
        logger.info(
            "purchase_order_invoice_links_created",
            tenant_id=purchase_order.tenant_id,
            po_id=str(purchase_order.id),
            po_number=purchase_order.po_number,
            invoice_count=linked_count,
        )
    return linked_count


def _insert_backdated_contract_version(
    session: Session,
    *,
    tenant_id: str,
    document_id: uuid.UUID,
    contract: ContractRow,
    latest: ContractVersionRow,
    normalized_terms: list[dict[str, Any]],
    data: dict[str, Any],
    change_type: ContractChangeType,
) -> uuid.UUID:
    """Insert an older effective amendment by splitting affected term periods."""
    all_terms = session.execute(
        select(TermsRow)
        .where(TermsRow.tenant_id == tenant_id, TermsRow.contract_id == contract.id)
        .order_by(TermsRow.effective_from, TermsRow.version_no)
        .with_for_update()
    ).scalars().all()
    version_start = min(term["effective_from"] for term in normalized_terms)
    representatives: dict[uuid.UUID, TermsRow] = {}
    for term in all_terms:
        current = representatives.get(term.contract_line_id)
        if current is None or (term.effective_from <= version_start, term.version_no) > (
            current.effective_from <= version_start,
            current.version_no,
        ):
            representatives[term.contract_line_id] = term

    assignments: list[tuple[dict[str, Any], TermsRow | None, uuid.UUID]] = []
    seen_line_ids: set[uuid.UUID] = set()
    next_line_no = max((term.line_no for term in all_terms), default=0) + 1
    for incoming in normalized_terms:
        try:
            previous = match_contract_line(incoming, list(representatives.values()))
        except AmbiguousContractLineError as exc:
            raise ContractReviewRequired(str(exc)) from exc
        if previous is not None:
            line_id = previous.contract_line_id
            if line_id in seen_line_ids:
                raise ContractReviewRequired(
                    "Multiple amendment rows map to one product line; map each pricing tier separately."
                )
            seen_line_ids.add(line_id)
        else:
            line = ContractLineRow(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                contract_id=contract.id,
                initial_document_id=document_id,
            )
            session.add(line)
            session.flush()
            line_id = line.id
        assignments.append((incoming, previous, line_id))

    future_versions = session.execute(
        select(ContractVersionRow)
        .where(
            ContractVersionRow.tenant_id == tenant_id,
            ContractVersionRow.contract_id == contract.id,
            ContractVersionRow.effective_from > version_start,
        )
        .order_by(ContractVersionRow.effective_from, ContractVersionRow.version_no)
    ).scalars().all()
    version_end = future_versions[0].effective_from - timedelta(days=1) if future_versions else None
    if version_end is not None and any(
        term["effective_from"] > version_end for term in normalized_terms
    ):
        raise ContractReviewRequired(
            "The imported terms span an existing future amendment; reconstruct each effective period separately."
        )
    version_no = latest.version_no + 1
    start_value = _parse_date(data.get("start_date"))
    end_value = _parse_date(data.get("end_date"))
    version = ContractVersionRow(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        contract_id=contract.id,
        version_no=version_no,
        source_document_id=document_id,
        parent_version_id=latest.id,
        change_type=change_type,
        effective_from=version_start,
        effective_to=version_end,
        title=data.get("title") or contract.title,
        contract_start_date=start_value.date() if start_value else contract.start_date,
        contract_end_date=end_value.date() if end_value else None,
        renewal_date=(
            _parse_date(data.get("renewal_date")).date()
            if _parse_date(data.get("renewal_date"))
            else None
        ),
        notice_period_days=(
            int(data["notice_period_days"]) if data.get("notice_period_days") is not None else None
        ),
        auto_renew=bool(data.get("auto_renew", contract.auto_renew)),
        termination_clause=data.get("termination_clause") or contract.termination_clause,
    )
    session.add(version)
    session.flush()

    term_rows: list[TermsRow] = []
    for incoming, previous, line_id in assignments:
        history = [term for term in all_terms if term.contract_line_id == line_id]
        active = next(
            (
                term
                for term in history
                if term.effective_from <= incoming["effective_from"]
                and (term.effective_to is None or term.effective_to >= incoming["effective_from"])
            ),
            None,
        )
        if active is not None and incoming["effective_from"] <= active.effective_from:
            raise ContractReviewRequired(
                "The amendment date matches an existing term boundary; confirm the timeline mapping before saving."
            )
        future_term_dates = [
            term.effective_from
            for term in history
            if term.effective_from > incoming["effective_from"]
        ]
        end_candidates = [
            term.effective_to
            for term in (active,)
            if term is not None and term.effective_to is not None
        ]
        if future_term_dates:
            end_candidates.append(min(future_term_dates) - timedelta(days=1))
        natural_end = min(end_candidates) if end_candidates else None
        requested_end = incoming.get("effective_to")
        effective_to = min(requested_end, natural_end) if requested_end and natural_end else (
            requested_end or natural_end
        )
        if active is not None:
            active.effective_to = incoming["effective_from"] - timedelta(days=1)
        if effective_to is not None and effective_to < incoming["effective_from"]:
            raise ContractReviewRequired("The historical term would have an empty effective period.")
        line_no = previous.line_no if previous is not None else next_line_no
        if previous is None:
            next_line_no += 1
        term_id = uuid.uuid4()
        row = TermsRow(
            id=term_id,
            tenant_id=tenant_id,
            contract_id=contract.id,
            contract_version_id=version.id,
            contract_line_id=line_id,
            version_no=version_no,
            line_no=line_no,
            product_code=incoming.get("product_code"),
            description=incoming.get("description"),
            unit_price=float(incoming.get("unit_price", 0) or 0),
            currency=str(incoming.get("currency") or "USD").upper(),
            uom=incoming.get("uom"),
            qty_min=float(incoming["qty_min"]) if incoming.get("qty_min") is not None else None,
            qty_max=float(incoming["qty_max"]) if incoming.get("qty_max") is not None else None,
            discount_pct=(
                float(incoming["discount_pct"]) if incoming.get("discount_pct") is not None else None
            ),
            tax_rule=incoming.get("tax_rule"),
            payment_terms=incoming.get("payment_terms"),
            freight_terms=incoming.get("freight_terms"),
            escalation_pct=(
                float(incoming["escalation_pct"])
                if incoming.get("escalation_pct") is not None
                else None
            ),
            escalation_mode=str(incoming.get("escalation_mode") or "cap"),
            effective_from=incoming["effective_from"],
            effective_to=effective_to,
            amendment_document_id=document_id,
        )
        term_rows.append(row)
        session.add(row)
        session.add(
            ProvRow(
                id=uuid.uuid4(),
                document_id=document_id,
                tenant_id=tenant_id,
                entity_type="contract_term",
                entity_id=term_id,
                field_name=f"term_{incoming.get('product_code') or 'unknown'}_unit_price",
                field_value_text=str(row.unit_price),
                confidence=0.85,
                extraction_method="human_verified_backdated_timeline",
                extracted_at=datetime.now(UTC),
            )
        )
    session.flush()
    logger.info(
        "contract_timeline_reconstructed",
        tenant_id=tenant_id,
        contract_id=str(contract.id),
        version_id=str(version.id),
        version_no=version_no,
        effective_from=version_start.isoformat(),
        term_count=len(term_rows),
    )
    _invalidate_vendor_invoice_audits(
        session, tenant_id=tenant_id, vendor_id=contract.vendor_id
    )
    return contract.id


def _upsert_contract(
    session: Session,
    *,
    tenant_id: str,
    document_id: uuid.UUID,
    document_type: str,
    data: dict[str, Any],
    vendor_id: uuid.UUID | None,
) -> uuid.UUID:
    """Append a source-backed contract version without duplicating its header."""
    contract_number = str(data.get("contract_number") or "").strip()
    normalized_number = normalize_contract_number(contract_number)
    if not normalized_number:
        raise ContractReviewRequired("A contract number is required before ledger commit.")
    if vendor_id is None:
        raise ContractReviewRequired("A canonical vendor must be resolved before ledger commit.")

    raw_change_type = str(data.get("change_type") or "").casefold()
    if not raw_change_type:
        raw_change_type = "amendment" if document_type == "amendment" else "original"
    try:
        change_type = ContractChangeType(raw_change_type)
    except ValueError as exc:
        raise ContractReviewRequired(
            "Select whether this document is an original, amendment, renewal, or price revision."
        ) from exc
    if document_type == "amendment" and change_type == ContractChangeType.ORIGINAL:
        raise ContractReviewRequired(
            "This document is classified as an amendment and needs a parent contract.",
            parent_required=True,
        )
    header_start_date = _parse_date(data.get("start_date"))
    if change_type == ContractChangeType.ORIGINAL and header_start_date is None:
        raise ContractReviewRequired("A verified contract start date is required before ledger commit.")

    already_committed = session.execute(
        select(ContractVersionRow).where(
            ContractVersionRow.tenant_id == tenant_id,
            ContractVersionRow.source_document_id == document_id,
        )
    ).scalar_one_or_none()
    if already_committed is not None:
        return already_committed.contract_id

    vendor_contracts = session.execute(
        select(ContractRow)
        .where(
            ContractRow.tenant_id == tenant_id,
            ContractRow.vendor_id == vendor_id,
        )
        .with_for_update()
    ).scalars().all()
    exact_matches = [
        contract
        for contract in vendor_contracts
        if normalize_contract_number(contract.contract_number) == normalized_number
    ]

    if change_type == ContractChangeType.ORIGINAL:
        if exact_matches:
            existing = next(
                (contract for contract in exact_matches if contract.document_id == document_id),
                None,
            )
            if existing is not None:
                return existing.id
            raise ContractReviewRequired(
                "A contract with this vendor and number already exists. Confirm whether this document amends or renews it.",
                parent_required=True,
            )
        contract = ContractRow(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            vendor_id=vendor_id,
            document_id=document_id,
            contract_number=contract_number,
            title=data.get("title"),
            start_date=header_start_date.date(),
            end_date=(
                _parse_date(data.get("end_date")).date()
                if _parse_date(data.get("end_date"))
                else None
            ),
            renewal_date=(
                _parse_date(data.get("renewal_date")).date()
                if _parse_date(data.get("renewal_date"))
                else None
            ),
            notice_period_days=int(data["notice_period_days"])
            if data.get("notice_period_days") is not None
            else None,
            auto_renew=bool(data.get("auto_renew", False)),
            termination_clause=data.get("termination_clause"),
            status="active",
        )
        session.add(contract)
        session.flush()
    else:
        if len(exact_matches) != 1:
            raise ContractReviewRequired(
                "Select the parent contract before this amendment can be committed.",
                parent_required=True,
            )
        contract = exact_matches[0]

    normalized_terms: list[dict[str, Any]] = []
    for incoming in data.get("terms") or []:
        effective_from_value = _parse_date(incoming.get("effective_from"))
        if effective_from_value is None:
            effective_from_value = header_start_date
        if effective_from_value is None:
            raise ContractReviewRequired(
                "A verified effective date is required for every commercial term."
            )
        effective_to_value = _parse_date(incoming.get("effective_to"))
        normalized_terms.append(
            {
                **incoming,
                "effective_from": effective_from_value.date(),
                "effective_to": effective_to_value.date() if effective_to_value else None,
            }
        )
    if not normalized_terms:
        raise ContractReviewRequired("At least one commercial pricing line is required.")
    if any(
        term["effective_to"] is not None
        and term["effective_to"] < term["effective_from"]
        for term in normalized_terms
    ):
        raise ContractReviewRequired("A pricing line expires before its effective date.")

    version_start = min(term["effective_from"] for term in normalized_terms)
    latest = session.execute(
        select(ContractVersionRow)
        .where(
            ContractVersionRow.tenant_id == tenant_id,
            ContractVersionRow.contract_id == contract.id,
        )
        .order_by(ContractVersionRow.version_no.desc())
        .limit(1)
        .with_for_update()
    ).scalar_one_or_none()
    if latest is not None and version_start <= latest.effective_from:
        return _insert_backdated_contract_version(
            session,
            tenant_id=tenant_id,
            document_id=document_id,
            contract=contract,
            latest=latest,
            normalized_terms=normalized_terms,
            data=data,
            change_type=change_type,
        )

    parent_terms = (
        session.execute(
            select(TermsRow)
            .where(
                TermsRow.tenant_id == tenant_id,
                TermsRow.contract_version_id == latest.id,
            )
            .order_by(TermsRow.line_no)
            .with_for_update()
        ).scalars().all()
        if latest is not None
        else []
    )
    assignments: list[tuple[dict[str, Any], TermsRow | None, uuid.UUID]] = []
    matched: dict[str, dict[str, Any]] = {}
    next_line_no = max((term.line_no for term in parent_terms), default=0) + 1
    for term in normalized_terms:
        try:
            old = match_contract_line(term, parent_terms)
        except AmbiguousContractLineError as exc:
            raise ContractReviewRequired(str(exc)) from exc
        if old is not None:
            line_id = old.contract_line_id
            if str(line_id) in matched:
                raise ContractReviewRequired(
                    "Multiple amendment rows map to one existing product line; map them separately."
                )
            matched[str(line_id)] = term
        else:
            line = ContractLineRow(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                contract_id=contract.id,
                initial_document_id=document_id,
            )
            session.add(line)
            session.flush()
            line_id = line.id
        assignments.append((term, old, line_id))

    version_no = (latest.version_no if latest else 0) + 1
    version = ContractVersionRow(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        contract_id=contract.id,
        version_no=version_no,
        source_document_id=document_id,
        parent_version_id=latest.id if latest else None,
        change_type=change_type,
        effective_from=version_start,
        title=data.get("title") or contract.title,
        contract_start_date=(
            (_parse_date(data.get("start_date")) or datetime.combine(version_start, datetime.min.time())).date()
        ),
        contract_end_date=(
            _parse_date(data.get("end_date")).date()
            if _parse_date(data.get("end_date"))
            else None
        ),
        renewal_date=(
            _parse_date(data.get("renewal_date")).date()
            if _parse_date(data.get("renewal_date"))
            else None
        ),
        notice_period_days=int(data["notice_period_days"])
        if data.get("notice_period_days") is not None
        else None,
        auto_renew=bool(data.get("auto_renew", contract.auto_renew)),
        termination_clause=data.get("termination_clause") or contract.termination_clause,
    )
    session.add(version)
    session.flush()
    if latest is not None:
        latest.effective_to = version_start - timedelta(days=1)

    carried_terms: list[TermsRow] = []
    for old in parent_terms:
        if old.effective_to is not None and old.effective_to < version_start:
            continue
        if old.effective_from > version_start:
            future_change = matched.get(str(old.contract_line_id))
            if future_change is not None:
                changed_from = future_change["effective_from"]
                if changed_from < old.effective_from:
                    raise ContractReviewRequired(
                        "A changed product line cannot take effect before its scheduled start."
                    )
                close_date = changed_from - timedelta(days=1)
                old.effective_to = min(old.effective_to or close_date, close_date)
            continue
        old_line_id = str(old.contract_line_id)
        changed = matched.get(old_line_id)
        old_end = old.effective_to
        if changed is None:
            old.effective_to = min(old_end or version_start - timedelta(days=1), version_start - timedelta(days=1))
            carried_terms.append(
                TermsRow(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    contract_id=contract.id,
                    contract_version_id=version.id,
                    contract_line_id=old.contract_line_id,
                    version_no=version_no,
                    line_no=old.line_no,
                    product_code=old.product_code,
                    description=old.description,
                    unit_price=old.unit_price,
                    currency=old.currency,
                    uom=old.uom,
                    qty_min=old.qty_min,
                    qty_max=old.qty_max,
                    discount_pct=old.discount_pct,
                    tax_rule=old.tax_rule,
                    payment_terms=old.payment_terms,
                    freight_terms=old.freight_terms,
                    escalation_pct=old.escalation_pct,
                    escalation_mode=old.escalation_mode,
                    effective_from=version_start,
                    effective_to=old_end,
                    amendment_document_id=document_id,
                )
            )
            continue

        changed_from = changed["effective_from"]
        if changed_from <= old.effective_from:
            raise ContractReviewRequired(
                "A changed product line cannot take effect before its current line."
            )
        if changed_from > version_start:
            old.effective_to = min(old_end or version_start - timedelta(days=1), version_start - timedelta(days=1))
            carry_end = min(old_end or changed_from - timedelta(days=1), changed_from - timedelta(days=1))
            if old.effective_from <= carry_end:
                carried_terms.append(
                    TermsRow(
                        id=uuid.uuid4(),
                        tenant_id=tenant_id,
                        contract_id=contract.id,
                        contract_version_id=version.id,
                        contract_line_id=old.contract_line_id,
                        version_no=version_no,
                        line_no=next_line_no,
                        product_code=old.product_code,
                        description=old.description,
                        unit_price=old.unit_price,
                        currency=old.currency,
                        uom=old.uom,
                        qty_min=old.qty_min,
                        qty_max=old.qty_max,
                        discount_pct=old.discount_pct,
                        tax_rule=old.tax_rule,
                        payment_terms=old.payment_terms,
                        freight_terms=old.freight_terms,
                        escalation_pct=old.escalation_pct,
                        escalation_mode=old.escalation_mode,
                        effective_from=version_start,
                        effective_to=carry_end,
                        amendment_document_id=document_id,
                    )
                )
                next_line_no += 1
        else:
            old.effective_to = min(old_end or changed_from - timedelta(days=1), changed_from - timedelta(days=1))

    # Flush updated parent term effective_to dates before inserting new rows
    session.flush()

    for carry_row in carried_terms:
        session.add(carry_row)

    for term, old, line_id in assignments:
        term_id = uuid.uuid4()
        line_no = old.line_no if old is not None else next_line_no
        if old is None:
            next_line_no += 1
        terms_row = TermsRow(
            id=term_id,
            tenant_id=tenant_id,
            contract_id=contract.id,
            contract_version_id=version.id,
            contract_line_id=line_id,
            version_no=version_no,
            line_no=line_no,
            product_code=term.get("product_code"),
            description=term.get("description"),
            unit_price=float(term.get("unit_price", 0) or 0),
            currency=str(term.get("currency") or "USD").upper(),
            uom=term.get("uom"),
            qty_min=float(term["qty_min"]) if term.get("qty_min") is not None else None,
            qty_max=float(term["qty_max"]) if term.get("qty_max") is not None else None,
            discount_pct=(float(term["discount_pct"]) if term.get("discount_pct") is not None else None),
            tax_rule=term.get("tax_rule"),
            payment_terms=term.get("payment_terms"),
            freight_terms=term.get("freight_terms"),
            escalation_pct=(float(term["escalation_pct"]) if term.get("escalation_pct") is not None else None),
            escalation_mode=str(term.get("escalation_mode") or "cap"),
            effective_from=term["effective_from"],
            effective_to=term["effective_to"],
            amendment_document_id=document_id,
        )
        session.add(terms_row)
        session.add(
            ProvRow(
                id=uuid.uuid4(),
                document_id=document_id,
                tenant_id=tenant_id,
                entity_type="contract_term",
                entity_id=term_id,
                field_name=f"term_{term.get('product_code') or 'unknown'}_unit_price",
                field_value_text=str(terms_row.unit_price),
                confidence=0.85,
                extraction_method="llm_structured_verified",
                extracted_at=datetime.now(UTC),
            )
        )

    for field_name, value in (
        ("contract_number", contract_number),
        ("title", data.get("title", "")),
        ("start_date", data.get("start_date", "")),
    ):
        session.add(
            ProvRow(
                id=uuid.uuid4(),
                document_id=document_id,
                tenant_id=tenant_id,
                entity_type="contract",
                entity_id=contract.id,
                field_name=field_name,
                field_value_text=str(value),
                confidence=0.85,
                extraction_method="llm_structured_verified",
                extracted_at=datetime.now(UTC),
            )
        )
    _invalidate_vendor_invoice_audits(
        session, tenant_id=tenant_id, vendor_id=contract.vendor_id
    )
    return contract.id


def _link_document_vendor(
    session: Session,
    *,
    document: DocumentRow,
    vendor_id: uuid.UUID | None,
) -> None:
    """Copy a resolved vendor to the document and its upload index rows.

    Args:
        session: Open database session used to load the upload row.
        document: Document whose typed ledger row was just persisted.
        vendor_id: Resolved canonical vendor ID, if resolution succeeded.

    Notes:
        A ``None`` vendor ID is intentionally a no-op. This prevents an
        extraction without a vendor from clearing a reviewed or previously
        resolved vendor link.
    """
    if vendor_id is None:
        return

    document.vendor_id = vendor_id
    if document.upload_id is None:
        return

    upload = session.get(UploadRow, document.upload_id)
    if upload is not None:
        upload.vendor_id = str(vendor_id)


# ---------------------------------------------------------------------------
# Stages 4–7 combined task
# ---------------------------------------------------------------------------


def _route_to_review(
    tenant_id: str, document_id: uuid.UUID, reason: str,
    extracted_data: dict[str, Any],
) -> dict[str, Any]:
    """Persist a review outcome or raise if the outcome cannot be recorded."""
    with Session(get_sync_engine()) as session:
        doc = session.get(DocumentRow, document_id)
        if doc is None or doc.tenant_id != tenant_id:
            return {"tenant_id": tenant_id, "document_id": str(document_id),
                    "status": "skipped", "reason": "document not found"}
        if doc.upload_id is not None:
            upload = get_active_upload(
                session, tenant_id=tenant_id, upload_id=doc.upload_id, lock=True,
            )
            if upload is None:
                return {"tenant_id": tenant_id, "document_id": str(document_id),
                        "status": "skipped", "reason": "upload was deleted"}
            doc = session.get(DocumentRow, document_id, populate_existing=True)
            if doc is None:
                return {"tenant_id": tenant_id, "document_id": str(document_id),
                        "status": "skipped", "reason": "document was deleted"}
        mark_review_needed(session, doc, reason, data=extracted_data)
        session.commit()
    return {"tenant_id": tenant_id, "document_id": str(document_id),
            "status": "review_needed", "reason": reason}


@celery_app.task(
    name="zellovest.workers.tasks.document_verify.verify_and_upsert",
    queue=QUEUE_DOCUMENTS,
    max_retries=3,
)
def verify_and_upsert(
    tenant_id: str,
    document_id: str,
    document_type: str,
    extracted_data: dict[str, Any],
    gcs_key: str = "",
    filename: str = "",
    reextract_attempt: int = 0,
    **kwargs: Any,
) -> dict[str, Any]:
    """Stages 4–7: verify → escalation gate → vendor resolution → idempotent upsert.

    Args:
        tenant_id: Owning tenant.
        document_id: Documents row id (string).
        document_type: invoice / purchase_order / contract / amendment.
        extracted_data: Raw LLM-extracted fields from Stage 3b.
        gcs_key: GCS object key.
        filename: Original filename.
        reextract_attempt: Current re-extraction attempt count (0 = first).
        **kwargs: Ignored extras.

    Returns:
        Dict with entity_id, status, verification results, and provenance count.
    """
    engine = get_sync_engine()
    extraction_confidence: float | None = None
    review_status: str | None = None
    with Session(engine) as session:
        try:
            doc_key = uuid.UUID(document_id)
        except ValueError:
            logger.warning("verify_bad_id", document_id=document_id)
            return {"document_id": document_id, "status": "failed", "error": "bad id"}

        doc = session.get(DocumentRow, doc_key)
        if doc is None:
            logger.warning("verify_not_found", document_id=document_id)
            return {"document_id": document_id, "status": "failed", "error": "not found"}
        if doc.tenant_id != tenant_id:
            return {
                "tenant_id": tenant_id,
                "document_id": document_id,
                "status": "skipped",
                "reason": "tenant mismatch",
            }
        if doc.upload_id is not None and get_active_upload(
            session,
            tenant_id=tenant_id,
            upload_id=doc.upload_id,
        ) is None:
            logger.info("verify_skip_deleted_upload", tenant_id=tenant_id, document_id=document_id)
            return {
                "tenant_id": tenant_id,
                "document_id": document_id,
                "status": "skipped",
                "reason": "upload was deleted",
            }

        artifact = session.execute(
            select(ExtractionArtifact).where(
                ExtractionArtifact.upload_id == doc.upload_id
            )
        ).scalar_one_or_none()
        if artifact is not None:
            review_status = artifact.review_status
            if artifact.extraction_confidence is not None:
                extraction_confidence = float(artifact.extraction_confidence)

    # A human has already verified this document's commercial terms. Never
    # re-run automated verification or overwrite the committed ledger values.
    if review_status == "committed":
        logger.info(
            "verify_skipped_committed_review",
            tenant_id=tenant_id,
            document_id=document_id,
            document_type=document_type,
        )
        return {
            "tenant_id": tenant_id,
            "document_id": document_id,
            "document_type": document_type,
            "status": "already_committed",
        }

    # ------------------------------------------------------------------
    # Stage 4 — Jev Noul battery verification
    # ------------------------------------------------------------------
    try:
        verification = _call_jev_verify(document_type, extracted_data)
    except Exception as exc:
        logger.warning(
            "verify_jev_failed", tenant_id=tenant_id, document_id=document_id,
            error_class=type(exc).__name__, error=str(exc),
        )
        return _route_to_review(
            tenant_id, doc_key, f"Verification failed: {exc}", extracted_data,
        )

    logger.info(
        "document_verified",
        tenant_id=tenant_id,
        document_id=document_id,
        document_type=document_type,
        field_wrong_prob=verification.field_wrong_prob,
        any_wrong=verification.any_wrong,
        max_wrong_prob=verification.max_wrong_prob,
    )

    # Commercial terms remain provisional until a human confirms every
    # contract field meets the review confidence threshold. A low-quality
    # overall extraction is also escalated, even when Jev is confident.
    contract_low_confidence_fields: dict[str, float] = {}
    if document_type in {"contract", "amendment"}:
        field_confidence = {
            field: round(1.0 - verification.field_wrong_prob[field], 4)
            if field in verification.field_wrong_prob
            else 0.0
            for field in _VERIFICATION_FIELDS[document_type]
        }
        contract_low_confidence_fields = {
            field: confidence
            for field, confidence in field_confidence.items()
            if confidence < _HUMAN_REVIEW_CONFIDENCE_THRESHOLD
        }
        overall_is_low = (
            extraction_confidence is None
            or extraction_confidence < _HUMAN_REVIEW_CONFIDENCE_THRESHOLD
        )
        if contract_low_confidence_fields or overall_is_low:
            review_data = _persist_contract_review(
                tenant_id=tenant_id,
                document_id=doc_key,
                document_type=document_type,
                extracted_data=extracted_data,
                verification=verification,
                overall_confidence=extraction_confidence,
                low_confidence_fields=contract_low_confidence_fields,
            )
            if review_data is None:
                return {
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "status": "skipped",
                    "reason": "upload was deleted during verification",
                }
            return {
                "tenant_id": tenant_id,
                "document_id": document_id,
                "document_type": document_type,
                "status": "review_needed",
                "review": review_data,
            }

    # ------------------------------------------------------------------
    # Stage 5 — Escalation gate
    # ------------------------------------------------------------------
    if verification.any_wrong and reextract_attempt < 2:
        logger.info(
            "verify_escalating",
            tenant_id=tenant_id,
            document_id=document_id,
            max_wrong_prob=verification.max_wrong_prob,
            attempt=reextract_attempt + 1,
        )
        # Re-extract via Stage 3b, then re-verify.
        from zellovest_workers.tasks.document_structured_extract import (
            extract_structured,
        )

        reextract_result = extract_structured.delay(
            tenant_id=tenant_id,
            document_id=document_id,
            document_type=document_type,
            gcs_key=gcs_key,
            filename=filename,
            reextract_attempt=reextract_attempt + 1,
        )
        return {
            "tenant_id": tenant_id,
            "document_id": document_id,
            "document_type": document_type,
            "status": "escalated_for_reextract",
            "reason": f"max P(wrong) {verification.max_wrong_prob} exceeds threshold",
            "reextract_task_id": str(reextract_result.id),
        }

    if verification.any_wrong:
        return _route_to_review(
            tenant_id, doc_key, "Verification failed after re-extraction attempts.",
            extracted_data,
        )

    # Stage 6 and 7 share a short transaction guarded by the upload lease.
    # Cancellation either waits for this transaction and removes its output,
    # or this task observes the deletion marker and writes nothing.
    vendor_name = extracted_data.get("vendor_name")
    vendor_id: uuid.UUID | None = None
    try:
        engine = get_sync_engine()
        with Session(engine) as session:
            active_document = session.get(DocumentRow, doc_key)
            if active_document is None or active_document.tenant_id != tenant_id:
                return {
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "status": "skipped",
                    "reason": "document was deleted before persistence",
                }
            upload_id = active_document.upload_id
            if upload_id is not None:
                upload = get_active_upload(
                    session,
                    tenant_id=tenant_id,
                    upload_id=upload_id,
                    lock=True,
                )
                if upload is None:
                    return {
                        "tenant_id": tenant_id,
                        "document_id": document_id,
                        "status": "skipped",
                        "reason": "upload was deleted before persistence",
                    }
            doc = session.get(DocumentRow, doc_key, populate_existing=True)
            if doc is None or doc.tenant_id != tenant_id:
                return {
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "status": "skipped",
                    "reason": "document was deleted before persistence",
                }
            if doc.upload_id is not None:
                current_artifact = session.execute(
                    select(ExtractionArtifact).where(
                        ExtractionArtifact.upload_id == doc.upload_id,
                        ExtractionArtifact.tenant_id == tenant_id,
                    )
                ).scalar_one_or_none()
                if current_artifact is not None and current_artifact.review_status == "committed":
                    return {
                        "tenant_id": tenant_id,
                        "document_id": document_id,
                        "status": "already_committed",
                    }
            vendor_id = _resolve_vendor(session, tenant_id, vendor_name)
            if document_type == "invoice":
                entity_id = _upsert_invoice(
                    session,
                    tenant_id=tenant_id,
                    document_id=doc_key,
                    data=extracted_data,
                    vendor_id=vendor_id,
                    provenance=[],  # provenance written inside _upsert_invoice
                )
            elif document_type == "purchase_order":
                entity_id = _upsert_po(
                    session,
                    tenant_id=tenant_id,
                    document_id=doc_key,
                    data=extracted_data,
                    vendor_id=vendor_id,
                )
            else:  # contract / amendment
                entity_id = _upsert_contract(
                    session,
                    tenant_id=tenant_id,
                    document_id=doc_key,
                    document_type=document_type,
                    data=extracted_data,
                    vendor_id=vendor_id,
                )

            # Update document status.
            doc = session.get(DocumentRow, doc_key, populate_existing=True)
            if doc is not None and entity_id is not None:
                doc.status = "extracted"
                if doc.upload_id is not None:
                    artifact = session.execute(
                        select(ExtractionArtifact).where(
                            ExtractionArtifact.upload_id == doc.upload_id,
                            ExtractionArtifact.tenant_id == tenant_id,
                        )
                    ).scalar_one_or_none()
                    if artifact is not None and artifact.review_status == "pending":
                        artifact.review_status = None
                        artifact.review_data = None

                # Documents Explorer reads the canonical vendor link from the
                # document/upload rows. Keep those links in sync with the
                # typed ledger row written above. A missing resolution must
                # not clear a vendor that was set by a reviewer or an earlier
                # successful extraction.
                _link_document_vendor(
                    session,
                    document=doc,
                    vendor_id=vendor_id,
                )
            session.commit()

        if entity_id is None:
            return {
                "tenant_id": tenant_id,
                "document_id": document_id,
                "document_type": document_type,
                "status": "review_needed",
                "reason": "Invoice date is missing or could not be parsed.",
            }

        if document_type == "invoice":
            try:
                from zellovest_workers.tasks.ap_audit import reconcile_invoice

                task_result = reconcile_invoice.delay(
                    tenant_id=tenant_id,
                    invoice_id=str(entity_id),
                )
                logger.info(
                    "invoice_reconciliation_enqueued",
                    tenant_id=tenant_id,
                    invoice_id=str(entity_id),
                    task_id=str(task_result.id),
                )
            except Exception as enqueue_error:
                logger.warning(
                    "invoice_reconciliation_enqueue_failed_running_synchronously",
                    tenant_id=tenant_id,
                    invoice_id=str(entity_id),
                    error_class=type(enqueue_error).__name__,
                )
                try:
                    reconcile_invoice(tenant_id, str(entity_id))
                except Exception as sync_exc:
                    logger.error("invoice_sync_reconciliation_failed", error=str(sync_exc))
        elif document_type in ("contract", "amendment"):
            try:
                from zellovest_workers.tasks.maverick_spend import (
                    sync_contract_products_to_qdrant,
                )

                sync_contract_products_to_qdrant.delay(tenant_id=tenant_id)
            except Exception as exc:
                logger.warning(
                    "contract_product_sync_enqueue_failed",
                    tenant_id=tenant_id,
                    error_class=type(exc).__name__,
                )
            if vendor_id is not None:
                try:
                    from zellovest_workers.tasks.ap_audit import reconcile_vendor

                    reconcile_vendor.delay(tenant_id=tenant_id, vendor_id=str(vendor_id))
                except Exception as exc:
                    logger.warning(
                        "contract_vendor_reconcile_enqueue_failed",
                        tenant_id=tenant_id,
                        vendor_id=str(vendor_id),
                        error_class=type(exc).__name__,
                    )
        elif document_type == "purchase_order" and vendor_id is not None:
            try:
                from zellovest_workers.tasks.ap_audit import reconcile_vendor

                task_result = reconcile_vendor.delay(
                    tenant_id=tenant_id,
                    vendor_id=str(vendor_id),
                )
                logger.info(
                    "purchase_order_vendor_reconciliation_enqueued",
                    tenant_id=tenant_id,
                    vendor_id=str(vendor_id),
                    po_id=str(entity_id),
                    task_id=str(task_result.id),
                )
            except Exception as enqueue_error:
                logger.warning(
                    "purchase_order_vendor_reconciliation_enqueue_failed_"
                    "running_synchronously",
                    tenant_id=tenant_id,
                    vendor_id=str(vendor_id),
                    po_id=str(entity_id),
                    error_class=type(enqueue_error).__name__,
                )
                try:
                    from zellovest_workers.tasks.ap_audit import reconcile_invoice

                    with Session(engine) as session:
                        invoice_ids = session.execute(
                            select(InvoiceRow.id).where(
                                InvoiceRow.tenant_id == tenant_id,
                                InvoiceRow.vendor_id == vendor_id,
                            )
                        ).scalars().all()
                    for current_invoice_id in invoice_ids:
                        reconcile_invoice(
                            tenant_id,
                            str(current_invoice_id),
                            force=True,
                        )
                except Exception as sync_error:
                    logger.error(
                        "purchase_order_invoice_reconciliation_failed",
                        tenant_id=tenant_id,
                        vendor_id=str(vendor_id),
                        po_id=str(entity_id),
                        error_class=type(sync_error).__name__,
                    )

        logger.info(
            "document_upserted",
            tenant_id=tenant_id,
            document_id=document_id,
            document_type=document_type,
            entity_id=str(entity_id),
            vendor_id=str(vendor_id) if vendor_id else None,
        )
        try:
            from zellovest_workers.tasks.document_index import index_document_task

            index_result = index_document_task.delay(
                tenant_id=tenant_id, document_id=document_id
            )
            logger.info(
                "rag_index_enqueued",
                tenant_id=tenant_id,
                document_id=document_id,
                document_type=document_type,
                reason="refresh_after_vendor_resolution",
                task_id=str(index_result.id),
            )
        except Exception as enqueue_error:
            logger.error(
                "rag_index_enqueue_failed",
                tenant_id=tenant_id,
                document_id=document_id,
                error_class=type(enqueue_error).__name__,
            )
        return {
            "tenant_id": tenant_id,
            "document_id": document_id,
            "document_type": document_type,
            "entity_id": str(entity_id),
            "vendor_id": str(vendor_id) if vendor_id else None,
            "vendor_name": vendor_name,
            "status": "extracted",
            "verification": {
                "field_wrong_prob": verification.field_wrong_prob,
                "max_wrong_prob": verification.max_wrong_prob,
                "any_wrong": verification.any_wrong,
            },
        }
    except ContractReviewRequired as exc:
        review_data = _persist_contract_review(
            tenant_id=tenant_id,
            document_id=doc_key,
            document_type=document_type,
            extracted_data=extracted_data,
            verification=verification,
            overall_confidence=extraction_confidence,
            low_confidence_fields=contract_low_confidence_fields,
            review_reason=str(exc),
            parent_contract_required=exc.parent_required,
        )
        if review_data is None:
            return {
                "tenant_id": tenant_id,
                "document_id": document_id,
                "document_type": document_type,
                "status": "skipped",
                "reason": "upload was deleted during verification",
            }
        logger.info(
            "contract_lineage_review_required",
            tenant_id=tenant_id,
            document_id=document_id,
            parent_contract_required=exc.parent_required,
        )
        return {
            "tenant_id": tenant_id,
            "document_id": document_id,
            "document_type": document_type,
            "status": "review_needed",
            "review": review_data,
        }
    except Exception as exc:
        logger.exception(
            "verify_upsert_failed", tenant_id=tenant_id, document_id=document_id,
            error_class=type(exc).__name__,
        )
        return _route_to_review(
            tenant_id, doc_key, f"Structured data persistence failed: {exc}",
            extracted_data,
        )
