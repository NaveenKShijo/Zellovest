"""Deterministic, versioned invoice-to-contract reconciliation worker."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from zellovest_shared.db.models import (
    Contract as ContractRow,
    ContractTermsVersion as ContractTermRow,
    ContractVersion as ContractVersionRow,
    Document as DocumentRow,
    ExceptionRule,
    ExceptionStatus,
    ExtractionArtifact,
    Invoice as InvoiceRow,
    InvoiceLineItem as InvoiceLineRow,
    POLineItem as POLineRow,
    PurchaseOrder as PurchaseOrderRow,
    ReconciliationAuditRun,
    ReconciliationException,
)
from zellovest_shared.db.session import get_sync_engine
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.pricing import (
    PRICE_TOLERANCE,
    compare_unit_price,
    evaluate_freight_terms,
    evaluate_invoice_line,
    invoice_amount_reconciliation,
    invoice_adjustments_from_metadata,
    is_freight_line,
    monetary_recoverable_exposure,
    normalize_text,
    payment_term_days,
    severity_for_variance,
    tax_rate,
    term_effective_on,
    to_decimal,
    within_quantity,
)
from zellovest_workers.celery_app import QUEUE_ANALYTICS, celery_app

logger = get_logger(__name__)
_RULE_VERSION = "ap-reconcile-v4"
_RULES = (
    "date",
    "purchase_order",
    "po_line",
    "freight",
    "quantity",
    "price",
    "discount",
    "line_amount",
    "subtotal",
    "invoice_total",
    "tax",
    "payment_term",
)


def compare_line_item(contract_price: Decimal, invoice_price: Decimal) -> dict[str, Any]:
    """Return deterministic unit-price variance values for one invoice line."""
    return compare_unit_price(contract_price, invoice_price)


def _decimal(value: Any) -> Decimal:
    """Convert a database or wire number to Decimal without float arithmetic."""
    return to_decimal(value)


def _text(value: str | None) -> str:
    """Normalize product identifiers and descriptions for exact comparisons."""
    return normalize_text(value)


def _same_product(invoice_line: InvoiceLineRow, term: ContractTermRow) -> bool:
    """Match an invoice line to a contract line by product code or description."""
    invoice_code = _text(invoice_line.product_code)
    term_code = _text(term.product_code)
    if invoice_code and term_code:
        return invoice_code == term_code
    return bool(_text(invoice_line.description)) and _text(invoice_line.description) == _text(
        term.description
    )


def _same_po_product(invoice_line: InvoiceLineRow, po_line: POLineRow) -> bool:
    """Match an invoice line to a PO line by product code or description."""
    invoice_code = _text(invoice_line.product_code)
    po_code = _text(po_line.product_code)
    if invoice_code and po_code:
        return invoice_code == po_code
    return bool(_text(invoice_line.description)) and _text(invoice_line.description) == _text(
        po_line.description
    )


def _reviewer_selected_po_line(
    po_lines: list[POLineRow],
    mapping_id: str | None,
) -> POLineRow | None:
    """Resolve a reviewer PO-line mapping only against the selected PO."""
    return next(
        (line for line in po_lines if str(line.id) == str(mapping_id)), None
    ) if mapping_id else None


def _reviewer_selected_term(
    active_rows: list[tuple[ContractTermRow, ContractVersionRow, ContractRow]],
    mapping_id: str | None,
) -> tuple[ContractTermRow, ContractVersionRow, ContractRow] | None:
    """Resolve a reviewer mapping only among effective terms in the selected agreement."""
    return next(
        (row for row in active_rows if str(row[0].id) == str(mapping_id)), None
    ) if mapping_id else None


def _within_quantity(term: ContractTermRow, quantity: Decimal) -> bool:
    """Check the term's optional minimum and maximum quantity limits."""
    return within_quantity(term.qty_min, term.qty_max, quantity)


def _payment_days(value: str | None) -> int | None:
    """Extract a simple Net N payment period from contract text."""
    return payment_term_days(value)


def _tax_rate(value: str | None) -> Decimal | None:
    """Parse an explicit tax percentage or recognized exempt rule."""
    return tax_rate(value)


def _compute_escalated_price(
    base_price: Decimal,
    escalation_pct: Decimal | None,
    start_date: date,
    invoice_date: date,
) -> Decimal:
    """Return the shared calendar-anniversary escalation ceiling."""
    from zellovest_shared.pricing import compute_escalated_price

    return compute_escalated_price(base_price, escalation_pct, start_date, invoice_date)


def _is_freight_line(line: InvoiceLineRow) -> bool:
    """Detect an invoice line that describes freight or delivery."""
    return is_freight_line(line.description, line.product_code)


def _make_exception(
    *,
    invoice: InvoiceRow,
    invoice_line: InvoiceLineRow | None,
    contract: ContractRow | None,
    version: ContractVersionRow | None,
    term: ContractTermRow | None,
    rule: ExceptionRule,
    expected: Decimal | None,
    billed: Decimal | None,
    variance_amount: Decimal | None = None,
    variance_pct: float | None = None,
    measurement_variance: Decimal | None = None,
    variance_unit: str | None = None,
    po_id: UUID | None = None,
    po_line_id: UUID | None = None,
    severity_override: str | None = None,
) -> ReconciliationException:
    """Build an immutable finding, keeping monetary and measured variance apart."""
    severity = severity_override or severity_for_variance(variance_pct)
    if severity_override is None and measurement_variance is not None:
        severity = "high" if abs(measurement_variance) >= 10 else "medium"
    return ReconciliationException(
        tenant_id=invoice.tenant_id,
        invoice_id=invoice.id,
        invoice_line_id=invoice_line.id if invoice_line else None,
        contract_id=contract.id if contract else None,
        contract_version_id=version.id if version else None,
        contract_term_id=term.id if term else None,
        po_id=po_id or invoice.po_id,
        rule_type=rule,
        expected_value=float(expected) if expected is not None else None,
        billed_value=float(billed) if billed is not None else None,
        variance_amount=float(variance_amount) if variance_amount is not None else None,
        measurement_variance=(
            float(measurement_variance) if measurement_variance is not None else None
        ),
        variance_unit=variance_unit,
        po_line_id=po_line_id,
        variance_pct=variance_pct,
        severity=severity,
        status=ExceptionStatus.OPEN,
    )


def _initial_rule_results() -> dict[str, dict[str, Any]]:
    """Create explicit evaluation states for every advertised audit rule."""
    return {rule: {"status": "pending", "details": []} for rule in _RULES}


def _set_rule(
    results: dict[str, dict[str, Any]],
    rule: str,
    result: str,
    detail: str | None = None,
) -> None:
    """Record a rule outcome without allowing later rows to hide failures."""
    item = results[rule]
    current = item["status"]
    priority = {"pending": 0, "not_applicable": 1, "passed": 2, "requires_review": 3, "failed": 4}
    if priority[result] > priority.get(current, 0) or current == "pending":
        item["status"] = result
    if detail:
        item["details"].append(detail)


def _review_artifacts(
    session: Session, invoice: InvoiceRow
) -> tuple[DocumentRow | None, ExtractionArtifact | None]:
    """Load the source document and extraction review state for an invoice."""
    document = session.get(DocumentRow, invoice.document_id) if invoice.document_id else None
    artifact = (
        session.execute(
            select(ExtractionArtifact).where(ExtractionArtifact.upload_id == document.upload_id)
        ).scalar_one_or_none()
        if document is not None and document.upload_id is not None
        else None
    )
    return document, artifact


def _monetary_exposure(exceptions: list[ReconciliationException]) -> Decimal:
    """Return net supported exposure without counting nested amount checks twice."""
    return monetary_recoverable_exposure(
        (exception.rule_type, exception.variance_amount) for exception in exceptions
    )


def _queue_investigations(tenant_id: str, invoice_id: str, exceptions: list[ReconciliationException]) -> None:
    """Queue evidence packets for newly committed findings without failing audit."""
    if not exceptions:
        return
    try:
        from zellovest_workers.tasks.decision_packets import precompute_ap_investigation_packet

        for exception in exceptions:
            precompute_ap_investigation_packet.delay(
                tenant_id=tenant_id,
                exception_id=str(exception.id),
            )
    except Exception as exc:
        logger.warning(
            "ap_investigation_packet_enqueue_failed",
            tenant_id=tenant_id,
            invoice_id=invoice_id,
            error_class=type(exc).__name__,
        )


def _finalize_run(
    session: Session,
    *,
    invoice: InvoiceRow,
    run: ReconciliationAuditRun,
    exceptions: list[ReconciliationException],
    rule_results: dict[str, dict[str, Any]],
    state: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """Persist the current run and findings while retaining earlier run history."""
    for exception in exceptions:
        exception.audit_run_id = run.id
        session.add(exception)
    session.flush()
    exposure = _monetary_exposure(exceptions)
    now = datetime.now(UTC)
    run.status = state
    run.review_reason = reason
    run.rule_results = rule_results
    run.exception_count = len(exceptions)
    run.total_discrepancy_amount = exposure
    run.completed_at = now
    invoice.current_reconciliation_run_id = run.id
    invoice.reconciliation_status = state
    metadata = dict(invoice.extra or {})
    metadata["commercial_reconciled_at"] = now.isoformat()
    metadata["commercial_exception_count"] = len(exceptions)
    metadata["total_discrepancy_amount"] = float(exposure)
    metadata["commercial_audit_run_id"] = str(run.id)
    metadata["commercial_audit_rule_version"] = run.rule_version
    if reason:
        metadata["commercial_review_reason"] = reason
    else:
        metadata.pop("commercial_review_reason", None)
    invoice.extra = metadata
    if state in {"needs_review", "blocked"}:
        document, artifact = _review_artifacts(session, invoice)
        if document is not None:
            document.status = "review_needed"
        if artifact is not None:
            review_data = dict(artifact.review_data or {})
            review_data.update(
                {
                    "status": "committed" if artifact.review_status == "committed" else "pending",
                    "document_type": "invoice",
                    "reason": reason,
                    "commercial_match_required": True,
                    "audit_run_id": str(run.id),
                }
            )
            artifact.review_data = review_data
            if artifact.review_status != "committed":
                artifact.review_status = "pending"
    else:
        document, artifact = _review_artifacts(session, invoice)
        if artifact is not None and artifact.review_status == "committed":
            review_data = dict(artifact.review_data or {})
            review_data.update(
                {
                    "status": "committed",
                    "commercial_match_required": False,
                    "commercial_reconciled_at": now.isoformat(),
                    "audit_run_id": str(run.id),
                }
            )
            review_data.pop("reason", None)
            artifact.review_data = review_data
            if document is not None and document.status == "review_needed":
                document.status = "extracted"
    session.commit()
    _queue_investigations(invoice.tenant_id, str(invoice.id), exceptions)
    logger.info(
        "reconcile_run_saved",
        tenant_id=invoice.tenant_id,
        invoice_id=str(invoice.id),
        audit_run_id=str(run.id),
        status=state,
        exception_count=len(exceptions),
        monetary_exposure=float(exposure),
    )
    return {
        "tenant_id": invoice.tenant_id,
        "invoice_id": str(invoice.id),
        "audit_run_id": str(run.id),
        "status": state,
        "contract_id": str(invoice.contract_id) if invoice.contract_id else None,
        "exception_count": len(exceptions),
        "total_discrepancy_amount": float(exposure),
        "review_reason": reason,
    }


def _canonical(value: Any) -> Any:
    """Convert ORM values to stable JSON values for run fingerprints."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "value"):
        return value.value
    return value


def _fingerprint(
    invoice: InvoiceRow,
    lines: list[InvoiceLineRow],
    contracts: list[ContractRow],
    joined: list[tuple[ContractTermRow, ContractVersionRow, ContractRow]],
    po: PurchaseOrderRow | None,
    po_lines: list[POLineRow],
) -> str:
    """Hash invoice inputs and only commercial terms that can affect this audit."""
    metadata = dict(invoice.extra or {})
    relevant_rows = [
        row for row in joined if any(_same_product(line, row[0]) for line in lines)
    ]
    linked_contract_id = invoice.contract_id or (po.contract_id if po is not None else None)
    mappings = metadata.get("commercial_term_mappings")
    mapped_term_ids = {
        str(term_id)
        for term_id in (mappings.values() if isinstance(mappings, dict) else [])
    }
    relevant_rows.extend(
        row for row in joined
        if str(row[0].id) in mapped_term_ids and row not in relevant_rows
    )
    relevant_contract_ids = {row[2].id for row in relevant_rows}
    if linked_contract_id is not None:
        relevant_contract_ids.add(linked_contract_id)
    if any(_is_freight_line(line) for line in lines):
        if linked_contract_id is not None:
            freight_contract_id = linked_contract_id
        else:
            matched_contract_ids = {row[2].id for row in relevant_rows}
            freight_contract_id = next(iter(matched_contract_ids)) if len(matched_contract_ids) == 1 else None
        if freight_contract_id is not None:
            relevant_rows.extend(
                row for row in joined if row[2].id == freight_contract_id and row not in relevant_rows
            )
            relevant_contract_ids.add(freight_contract_id)
    relevant_contracts = [
        contract for contract in contracts if contract.id in relevant_contract_ids
    ]
    payload = {
        "rule_version": _RULE_VERSION,
        "vendor_has_terms": bool(joined),
        "vendor_has_contracts": bool(contracts),
        "invoice": {
            key: _canonical(getattr(invoice, key))
            for key in (
                "id",
                "vendor_id",
                "contract_id",
                "po_id",
                "invoice_number",
                "invoice_date",
                "due_date",
                "currency",
                "subtotal",
                "tax_amount",
                "total_amount",
            )
        },
        "adjustments": metadata.get("adjustments"),
        "adjustment_amount": metadata.get("adjustment_amount"),
        "discount_amount": metadata.get("discount_amount"),
        "credit_amount": metadata.get("credit_amount"),
        "term_mappings": metadata.get("commercial_term_mappings"),
        "po_line_mappings": metadata.get("purchase_order_line_mappings"),
        "lines": [
            {
                key: _canonical(getattr(line, key))
                for key in (
                    "id",
                    "line_no",
                    "description",
                    "product_code",
                    "quantity",
                    "unit_price",
                    "total",
                )
            }
            for line in lines
        ],
        "contracts": [
            {
                "id": _canonical(contract.id),
                "start_date": _canonical(contract.start_date),
                "end_date": _canonical(contract.end_date),
                "status": _canonical(contract.status),
            }
            for contract in relevant_contracts
        ],
        "terms": [
            {
                "term": {
                    key: _canonical(getattr(term, key))
                    for key in (
                        "id",
                        "contract_id",
                        "contract_version_id",
                        "contract_line_id",
                        "line_no",
                        "product_code",
                        "description",
                        "unit_price",
                        "currency",
                        "uom",
                        "qty_min",
                        "qty_max",
                        "discount_pct",
                        "tax_rule",
                        "payment_terms",
                        "freight_terms",
                        "escalation_pct",
                        "escalation_mode",
                        "effective_from",
                        "effective_to",
                    )
                },
                "version": {
                    key: _canonical(getattr(version, key))
                    for key in (
                        "effective_from",
                        "effective_to",
                        "contract_start_date",
                        "contract_end_date",
                        "termination_clause",
                    )
                },
            }
            for term, version, _ in relevant_rows
        ],
        "po": (
            {
                key: _canonical(getattr(po, key))
                for key in ("id", "vendor_id", "contract_id", "total_amount", "currency")
            }
            if po is not None
            else None
        ),
        "po_lines": [
            {
                key: _canonical(getattr(po_line, key))
                for key in (
                    "id",
                    "po_id",
                    "line_no",
                    "product_code",
                    "description",
                    "quantity",
                    "unit_price",
                    "total",
                )
            }
            for po_line in po_lines
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _tier_distance(term: ContractTermRow, quantity: Decimal) -> Decimal:
    """Measure how far a quantity sits outside a tier for a review finding."""
    lower = _decimal(term.qty_min) if term.qty_min is not None else None
    upper = _decimal(term.qty_max) if term.qty_max is not None else None
    if lower is not None and quantity < lower:
        return lower - quantity
    if upper is not None and quantity > upper:
        return quantity - upper
    return Decimal("0")


def _date_distance(term: ContractTermRow, invoice_date: date) -> int:
    """Choose the nearest term boundary for a point-in-time date finding."""
    if invoice_date < term.effective_from:
        return (term.effective_from - invoice_date).days
    if term.effective_to is not None and invoice_date > term.effective_to:
        return (invoice_date - term.effective_to).days
    return 0


def _run_reconciliation(tenant_id: str, invoice_id: str, *, force: bool) -> dict[str, Any]:
    """Resolve applicable terms and evaluate independent commercial rules."""
    logger.info("reconcile_started", tenant_id=tenant_id, invoice_id=invoice_id, force=force)
    invoice_uuid = UUID(invoice_id)
    with Session(get_sync_engine()) as session:
        invoice = session.execute(
            select(InvoiceRow)
            .where(InvoiceRow.id == invoice_uuid, InvoiceRow.tenant_id == tenant_id)
            .with_for_update()
        ).scalar_one_or_none()
        if invoice is None:
            logger.warning("reconcile_invoice_not_found", tenant_id=tenant_id, invoice_id=invoice_id)
            return {"tenant_id": tenant_id, "invoice_id": invoice_id, "status": "not_found"}

        lines = session.execute(
            select(InvoiceLineRow)
            .where(InvoiceLineRow.invoice_id == invoice.id, InvoiceLineRow.tenant_id == tenant_id)
            .order_by(InvoiceLineRow.line_no)
        ).scalars().all()
        po = (
            session.execute(
                select(PurchaseOrderRow).where(
                    PurchaseOrderRow.id == invoice.po_id,
                    PurchaseOrderRow.tenant_id == tenant_id,
                )
            ).scalar_one_or_none()
            if invoice.po_id
            else None
        )
        po_lines = (
            session.execute(
                select(POLineRow)
                .where(
                    POLineRow.tenant_id == tenant_id,
                    POLineRow.po_id == po.id,
                )
                .order_by(POLineRow.line_no)
            ).scalars().all()
            if po is not None
            else []
        )
        requested_contract_id = invoice.contract_id or (po.contract_id if po else None)
        if invoice.contract_id and po and po.contract_id and invoice.contract_id != po.contract_id:
            requested_contract_id = invoice.contract_id
        contract_query = select(ContractRow).where(
            ContractRow.tenant_id == tenant_id,
            ContractRow.vendor_id == invoice.vendor_id if invoice.vendor_id else ContractRow.id.is_(None),
        )
        if requested_contract_id is not None:
            contract_query = contract_query.where(ContractRow.id == requested_contract_id)
        contracts = session.execute(contract_query.order_by(ContractRow.id)).scalars().all()
        contract_ids = [contract.id for contract in contracts]
        joined: list[tuple[ContractTermRow, ContractVersionRow, ContractRow]] = []
        if contract_ids:
            joined = list(
                session.execute(
                    select(ContractTermRow, ContractVersionRow, ContractRow)
                    .join(
                        ContractVersionRow,
                        ContractVersionRow.id == ContractTermRow.contract_version_id,
                    )
                    .join(ContractRow, ContractRow.id == ContractTermRow.contract_id)
                    .where(
                        ContractTermRow.tenant_id == tenant_id,
                        ContractTermRow.contract_id.in_(contract_ids),
                    )
                    .order_by(
                        ContractRow.id,
                        ContractTermRow.line_no,
                        ContractTermRow.effective_from,
                        ContractTermRow.version_no,
                    )
                ).all()
            )

        fingerprint = _fingerprint(invoice, lines, contracts, joined, po, po_lines)
        latest_run = session.execute(
            select(ReconciliationAuditRun)
            .where(
                ReconciliationAuditRun.tenant_id == tenant_id,
                ReconciliationAuditRun.invoice_id == invoice.id,
            )
            .order_by(ReconciliationAuditRun.created_at.desc(), ReconciliationAuditRun.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if (
            not force
            and latest_run is not None
            and latest_run.input_fingerprint == fingerprint
            and latest_run.status in {"completed", "needs_review", "blocked"}
        ):
            logger.info(
                "reconcile_invoice_idempotent",
                tenant_id=tenant_id,
                invoice_id=invoice_id,
                audit_run_id=str(latest_run.id),
                status=latest_run.status,
            )
            invoice.current_reconciliation_run_id = latest_run.id
            invoice.reconciliation_status = latest_run.status
            document, artifact = _review_artifacts(session, invoice)
            if artifact is not None and artifact.review_status == "committed":
                review_data = dict(artifact.review_data or {})
                needs_mapping_review = latest_run.status in {"needs_review", "blocked"}
                review_data.update(
                    {
                        "status": "committed",
                        "commercial_match_required": needs_mapping_review,
                        "audit_run_id": str(latest_run.id),
                    }
                )
                if latest_run.review_reason:
                    review_data["reason"] = latest_run.review_reason
                else:
                    review_data.pop("reason", None)
                artifact.review_data = review_data
                if document is not None and document.status == "review_needed" and not needs_mapping_review:
                    document.status = "extracted"
            session.commit()
            return {
                "tenant_id": tenant_id,
                "invoice_id": invoice_id,
                "audit_run_id": str(latest_run.id),
                "status": "already_reconciled",
                "reconciliation_status": latest_run.status,
                "exception_count": latest_run.exception_count,
                "total_discrepancy_amount": float(latest_run.total_discrepancy_amount or 0),
            }

        run = ReconciliationAuditRun(
            tenant_id=tenant_id,
            invoice_id=invoice.id,
            input_fingerprint=fingerprint,
            rule_version=_RULE_VERSION,
            status="running",
        )
        session.add(run)
        session.flush()
        exceptions: list[ReconciliationException] = []
        rule_results = _initial_rule_results()
        review_reason: str | None = None
        state: str | None = None
        metadata = dict(invoice.extra or {})
        invoice_date = invoice.invoice_date.date() if invoice.invoice_date else None

        amount_results = invoice_amount_reconciliation(
            lines=lines,
            subtotal=invoice.subtotal,
            tax_amount=invoice.tax_amount,
            total_amount=invoice.total_amount,
            adjustments=invoice_adjustments_from_metadata(metadata),
        )
        for line in lines:
            calculated = (_decimal(line.quantity) * _decimal(line.unit_price)).quantize(
                Decimal("0.01")
            )
            line_variance = (_decimal(line.total) - calculated).quantize(Decimal("0.01"))
            if abs(line_variance) > PRICE_TOLERANCE:
                pct = float(line_variance / calculated * Decimal("100")) if calculated else 100.0
                exceptions.append(
                    _make_exception(
                        invoice=invoice,
                        invoice_line=line,
                        contract=None,
                        version=None,
                        term=None,
                        rule=ExceptionRule.LINE_AMOUNT,
                        expected=calculated,
                        billed=_decimal(line.total),
                        variance_amount=line_variance,
                        variance_pct=pct,
                    )
                )
                _set_rule(rule_results, "line_amount", "failed", f"Line {line.line_no} total differs from quantity × unit price.")
            else:
                _set_rule(rule_results, "line_amount", "passed")
        if amount_results["subtotal_exception"]:
            variance = _decimal(amount_results["subtotal_variance"])
            exceptions.append(
                _make_exception(
                    invoice=invoice,
                    invoice_line=None,
                    contract=None,
                    version=None,
                    term=None,
                    rule=ExceptionRule.SUBTOTAL,
                    expected=_decimal(amount_results["line_total_sum"]),
                    billed=_decimal(amount_results["billed_subtotal"]),
                    variance_amount=variance,
                    variance_pct=(
                        float(variance / _decimal(amount_results["line_total_sum"]) * 100)
                        if _decimal(amount_results["line_total_sum"])
                        else 100.0
                    ),
                )
            )
            _set_rule(rule_results, "subtotal", "failed", "Subtotal differs from the sum of invoice line totals.")
        else:
            _set_rule(rule_results, "subtotal", "passed")
        if amount_results["invoice_total_exception"]:
            variance = _decimal(amount_results["invoice_total_variance"])
            exceptions.append(
                _make_exception(
                    invoice=invoice,
                    invoice_line=None,
                    contract=None,
                    version=None,
                    term=None,
                    rule=ExceptionRule.INVOICE_TOTAL,
                    expected=_decimal(amount_results["expected_total"]),
                    billed=_decimal(amount_results["billed_total"]),
                    variance_amount=variance,
                    variance_pct=(
                        float(variance / _decimal(amount_results["expected_total"]) * 100)
                        if _decimal(amount_results["expected_total"])
                        else 100.0
                    ),
                )
            )
            _set_rule(rule_results, "invoice_total", "failed", "Invoice total differs from subtotal + tax + recorded adjustments.")
        else:
            _set_rule(rule_results, "invoice_total", "passed")

        if invoice_date is None:
            state = "blocked"
            review_reason = "Invoice date is unavailable; confirm the governing date before audit."
        elif invoice.vendor_id is None:
            state = "blocked"
            review_reason = "A canonical vendor could not be resolved for this invoice."
        elif not lines:
            state = "blocked"
            review_reason = "Invoice has no line items to match against commercial terms."
        elif not contracts or not joined:
            state = "blocked"
            review_reason = "No commercial contract terms are available for this vendor and invoice date."

        if state == "blocked":
            for rule in (
                "date",
                "purchase_order",
                "po_line",
                "freight",
                "quantity",
                "price",
                "discount",
                "tax",
                "payment_term",
            ):
                _set_rule(rule_results, rule, "requires_review", review_reason)
            return _finalize_run(
                session,
                invoice=invoice,
                run=run,
                exceptions=exceptions,
                rule_results=rule_results,
                state="blocked",
                reason=review_reason,
            )

        assert invoice_date is not None
        if invoice.contract_id and po and po.contract_id and invoice.contract_id != po.contract_id:
            review_reason = "Invoice contract and purchase order reference different agreements."
        if po is not None and po.vendor_id != invoice.vendor_id:
            anchor = joined[0] if joined else (None, None, None)
            exceptions.append(
                _make_exception(
                    invoice=invoice,
                    invoice_line=None,
                    contract=anchor[2],
                    version=anchor[1],
                    term=anchor[0],
                    rule=ExceptionRule.MISSING_PO,
                    expected=None,
                    billed=_decimal(invoice.total_amount),
                    variance_pct=100.0,
                    po_id=po.id,
                    severity_override="high",
                )
            )
            _set_rule(rule_results, "purchase_order", "failed", "Purchase order belongs to a different vendor.")
        elif po is not None and po.currency.upper() != invoice.currency.upper():
            review_reason = review_reason or (
                f"Invoice currency {invoice.currency} differs from purchase order "
                f"currency {po.currency}; PO amount checks need review."
            )
            _set_rule(
                rule_results,
                "purchase_order",
                "requires_review",
                "Invoice and purchase order currencies differ.",
            )
        elif po is not None and _decimal(invoice.total_amount) > _decimal(po.total_amount) + PRICE_TOLERANCE:
            anchor = next((row for row in joined if row[2].id == (invoice.contract_id or po.contract_id)), joined[0])
            overage = _decimal(invoice.total_amount) - _decimal(po.total_amount)
            pct = float(overage / _decimal(po.total_amount) * 100) if _decimal(po.total_amount) else 100.0
            exceptions.append(
                _make_exception(
                    invoice=invoice,
                    invoice_line=None,
                    contract=anchor[2],
                    version=anchor[1],
                    term=anchor[0],
                    rule=ExceptionRule.MISSING_PO,
                    expected=_decimal(po.total_amount),
                    billed=_decimal(invoice.total_amount),
                    variance_pct=pct,
                    po_id=po.id,
                    severity_override="high" if pct >= 10 else "medium",
                )
            )
            _set_rule(rule_results, "purchase_order", "failed", "Invoice total exceeds the purchase order ceiling.")
        elif po is None and _decimal(invoice.total_amount) >= Decimal("5000.00"):
            exceptions.append(
                _make_exception(
                    invoice=invoice,
                    invoice_line=None,
                    contract=None,
                    version=None,
                    term=None,
                    rule=ExceptionRule.MISSING_PO,
                    expected=Decimal("5000.00"),
                    billed=_decimal(invoice.total_amount),
                    variance_pct=100.0,
                    severity_override="high" if _decimal(invoice.total_amount) >= 25000 else "medium",
                )
            )
            _set_rule(rule_results, "purchase_order", "failed", "Invoice exceeds the PO-required threshold without an authorized PO.")
        else:
            _set_rule(rule_results, "purchase_order", "passed" if po else "not_applicable")

        mappings = metadata.get("commercial_term_mappings")
        mappings = mappings if isinstance(mappings, dict) else {}
        po_line_mappings = metadata.get("purchase_order_line_mappings")
        po_line_mappings = po_line_mappings if isinstance(po_line_mappings, dict) else {}
        active_rows = [
            (term, version, contract)
            for term, version, contract in joined
            if term_effective_on(term, invoice_date, version=version, contract=contract)
        ]
        for term, version, contract in active_rows:
            contract_status = getattr(contract.status, "value", contract.status)
            explicit_end = (
                term.effective_to
                or version.effective_to
                or version.contract_end_date
                or contract.end_date
            )
            if contract_status in {"expired", "terminated"} and explicit_end is None:
                review_reason = review_reason or (
                    f"Agreement {contract.contract_number} is {contract_status}, but no effective end date is recorded."
                )
                _set_rule(
                    rule_results,
                    "date",
                    "requires_review",
                    f"Agreement {contract.contract_number} has no dated expiration or termination boundary.",
                )
        mapped_lines: dict[UUID, tuple[ContractTermRow, ContractVersionRow, ContractRow]] = {}
        matched_contract_ids: set[UUID] = set()
        matched_terms: list[tuple[InvoiceLineRow, ContractTermRow, ContractVersionRow, ContractRow]] = []
        quantity_failed = False
        price_failed = False
        discount_failed = False
        date_failed = False
        any_freight = False
        freight_failed = False

        for line in lines:
            quantity = _decimal(line.quantity)
            if po is None:
                _set_rule(rule_results, "po_line", "not_applicable")
            elif po.vendor_id != invoice.vendor_id:
                _set_rule(
                    rule_results,
                    "po_line",
                    "requires_review",
                    "PO line matching is unavailable because the selected PO vendor differs from the invoice vendor.",
                )
            elif po.currency.upper() != invoice.currency.upper():
                _set_rule(
                    rule_results,
                    "po_line",
                    "requires_review",
                    "PO line amounts cannot be compared across different currencies.",
                )
            elif not po_lines:
                review_reason = review_reason or (
                    f"Purchase order {po.po_number} has no extracted line items; "
                    "confirm its product schedule before completing the three-way match."
                )
                _set_rule(
                    rule_results,
                    "po_line",
                    "requires_review",
                    "The selected purchase order has no line items.",
                )
            else:
                po_mapping_id = po_line_mappings.get(str(line.id))
                selected_po_line = _reviewer_selected_po_line(po_lines, po_mapping_id)
                if po_mapping_id and selected_po_line is None:
                    review_reason = review_reason or (
                        f"The selected PO line for invoice line {line.line_no} is no longer "
                        "on the selected purchase order; map it again."
                    )
                    _set_rule(
                        rule_results,
                        "po_line",
                        "requires_review",
                        f"The PO line mapping for invoice line {line.line_no} is stale.",
                    )
                else:
                    matching_po_lines = [
                        po_line for po_line in po_lines if _same_po_product(line, po_line)
                    ]
                    if selected_po_line is None and len(matching_po_lines) == 1:
                        selected_po_line = matching_po_lines[0]
                    elif selected_po_line is None and len(matching_po_lines) > 1:
                        review_reason = review_reason or (
                            f"Invoice line {line.line_no} matches multiple PO lines; "
                            "select the authorized line."
                        )
                        _set_rule(
                            rule_results,
                            "po_line",
                            "requires_review",
                            f"Invoice line {line.line_no} matches multiple PO lines.",
                        )
                    elif selected_po_line is None:
                        exceptions.append(
                            _make_exception(
                                invoice=invoice,
                                invoice_line=line,
                                contract=None,
                                version=None,
                                term=None,
                                rule=ExceptionRule.PO_LINE,
                                expected=None,
                                billed=_decimal(line.unit_price),
                                # An unmatched line is a control finding. Its full
                                # billed amount is not itself a proven overcharge.
                                variance_amount=None,
                                variance_pct=None,
                                po_id=po.id,
                                severity_override="high",
                            )
                        )
                        _set_rule(
                            rule_results,
                            "po_line",
                            "failed",
                            f"Invoice line {line.line_no} has no matching line on PO {po.po_number}.",
                        )
                    else:
                        po_quantity = _decimal(selected_po_line.quantity)
                        po_unit_price = _decimal(selected_po_line.unit_price)
                        po_total = _decimal(selected_po_line.total)
                        quantity_over = quantity > po_quantity + PRICE_TOLERANCE
                        price_over = _decimal(line.unit_price) > po_unit_price + PRICE_TOLERANCE
                        total_over = _decimal(line.total) > po_total + PRICE_TOLERANCE
                        if quantity_over or price_over or total_over:
                            monetary_variances = [
                                _decimal(line.total) - po_total if total_over else Decimal("0"),
                                (_decimal(line.unit_price) - po_unit_price) * quantity
                                if price_over
                                else Decimal("0"),
                            ]
                            variance_amount = max(monetary_variances)
                            if total_over and po_total:
                                variance_pct = float(variance_amount / po_total * 100)
                            elif price_over and po_unit_price:
                                variance_pct = float(
                                    (_decimal(line.unit_price) - po_unit_price)
                                    / po_unit_price
                                    * 100
                                )
                            elif quantity_over and po_quantity:
                                variance_pct = float(
                                    (quantity - po_quantity) / po_quantity * 100
                                )
                            else:
                                variance_pct = 100.0
                            exceptions.append(
                                _make_exception(
                                    invoice=invoice,
                                    invoice_line=line,
                                    contract=None,
                                    version=None,
                                    term=None,
                                    rule=ExceptionRule.PO_LINE,
                                    expected=po_unit_price,
                                    billed=_decimal(line.unit_price),
                                    variance_amount=(
                                        variance_amount if variance_amount > 0 else None
                                    ),
                                    variance_pct=variance_pct,
                                    measurement_variance=(quantity - po_quantity)
                                    if quantity_over
                                    else None,
                                    variance_unit="units" if quantity_over else None,
                                    po_id=po.id,
                                    po_line_id=selected_po_line.id,
                                )
                            )
                            _set_rule(
                                rule_results,
                                "po_line",
                                "failed",
                                f"Invoice line {line.line_no} exceeds PO line {selected_po_line.line_no} quantity, price, or amount limits.",
                            )
                        else:
                            _set_rule(rule_results, "po_line", "passed")

            product_rows = [row for row in joined if _same_product(line, row[0])]
            effective_rows = [row for row in active_rows if _same_product(line, row[0])]
            mapping_id = mappings.get(str(line.id)) or mappings.get(str(line.line_no))
            candidate_contract_ids = {row[2].id for row in effective_rows}
            if (
                requested_contract_id is None
                and len(candidate_contract_ids) > 1
                and not mapping_id
            ):
                review_reason = review_reason or (
                    f"Invoice line {line.line_no} matches multiple agreements; select the governing contract and term."
                )
                _set_rule(rule_results, "price", "requires_review", f"Line {line.line_no} spans multiple agreements.")
                _set_rule(rule_results, "quantity", "requires_review", f"Line {line.line_no} spans multiple agreements.")
                continue
            selected = _reviewer_selected_term(active_rows, mapping_id)
            if mapping_id and selected is None:
                review_reason = review_reason or (
                    f"The selected term for invoice line {line.line_no} is no longer "
                    "effective or belongs to another agreement; select a new term."
                )
                _set_rule(rule_results, "price", "requires_review", review_reason)
                _set_rule(rule_results, "quantity", "requires_review", review_reason)
                continue
            in_range = [row for row in effective_rows if _within_quantity(row[0], quantity)]
            if selected is None and len(in_range) == 1:
                selected = in_range[0]
            elif selected is None and not in_range and len(effective_rows) == 1:
                selected = effective_rows[0]
            elif selected is None and not in_range and len(effective_rows) > 1:
                closest = min(effective_rows, key=lambda row: _tier_distance(row[0], quantity))
                term, version, contract = closest
                expected_quantity = (
                    _decimal(term.qty_min)
                    if term.qty_min is not None and quantity < _decimal(term.qty_min)
                    else _decimal(term.qty_max)
                    if term.qty_max is not None and quantity > _decimal(term.qty_max)
                    else None
                )
                exceptions.append(
                    _make_exception(
                        invoice=invoice,
                        invoice_line=line,
                        contract=contract,
                        version=version,
                        term=term,
                        rule=ExceptionRule.QUANTITY,
                        expected=expected_quantity,
                        billed=quantity,
                        measurement_variance=(quantity - expected_quantity) if expected_quantity is not None else None,
                        variance_unit="units",
                        severity_override="high",
                    )
                )
                quantity_failed = True
                review_reason = review_reason or (
                    f"Invoice line {line.line_no} is outside every available quantity tier; map the governing term to check price."
                )
                _set_rule(rule_results, "quantity", "failed", f"Line {line.line_no} is outside all quantity tiers.")
                _set_rule(rule_results, "price", "requires_review", f"Line {line.line_no} has no unique price tier.")
                continue

            if selected is None:
                if product_rows:
                    term, version, contract = min(
                        product_rows, key=lambda row: _date_distance(row[0], invoice_date)
                    )
                    exceptions.append(
                        _make_exception(
                            invoice=invoice,
                            invoice_line=line,
                            contract=contract,
                            version=version,
                            term=term,
                            rule=ExceptionRule.DATE,
                            expected=Decimal("0.00"),
                            billed=_decimal(line.total),
                            variance_pct=100.0,
                            severity_override="high",
                        )
                    )
                    date_failed = True
                    _set_rule(rule_results, "date", "failed", f"Line {line.line_no} has no term in force on {invoice_date.isoformat()}.")
                else:
                    review_reason = review_reason or (
                        f"No product term matches invoice line {line.line_no}; map the line to a contract term."
                    )
                    _set_rule(rule_results, "price", "requires_review", f"Line {line.line_no} has no matching term.")
                    _set_rule(rule_results, "quantity", "requires_review", f"Line {line.line_no} has no matching term.")
                continue

            term, version, contract = selected
            mapped_lines[line.id] = selected
            matched_contract_ids.add(contract.id)
            matched_terms.append((line, term, version, contract))
            if not _within_quantity(term, quantity):
                expected_quantity = (
                    _decimal(term.qty_min)
                    if term.qty_min is not None and quantity < _decimal(term.qty_min)
                    else _decimal(term.qty_max)
                    if term.qty_max is not None and quantity > _decimal(term.qty_max)
                    else None
                )
                exceptions.append(
                    _make_exception(
                        invoice=invoice,
                        invoice_line=line,
                        contract=contract,
                        version=version,
                        term=term,
                        rule=ExceptionRule.QUANTITY,
                        expected=expected_quantity,
                        billed=quantity,
                        measurement_variance=(quantity - expected_quantity) if expected_quantity is not None else None,
                        variance_unit="units",
                        severity_override="high",
                    )
                )
                quantity_failed = True
                _set_rule(rule_results, "quantity", "failed", f"Line {line.line_no} quantity is outside the selected bracket.")
            else:
                _set_rule(rule_results, "quantity", "passed")

            if term.currency.upper() != invoice.currency.upper():
                review_reason = review_reason or (
                    f"Invoice currency {invoice.currency} differs from contract currency {term.currency} on line {line.line_no}."
                )
                _set_rule(rule_results, "price", "requires_review", f"Currency mismatch on line {line.line_no}.")
                continue

            contract_start = version.contract_start_date or contract.start_date or term.effective_from
            evaluated = evaluate_invoice_line(
                quantity=line.quantity,
                billed_unit_price=line.unit_price,
                billed_line_total=line.total,
                term=term,
                invoice_date=invoice_date,
                contract_start_date=contract_start,
            )
            if evaluated["price_exception"]:
                rule = ExceptionRule.DISCOUNT if evaluated["discount_omitted"] else ExceptionRule.PRICE
                variance = _decimal(evaluated["variance_amount"])
                exceptions.append(
                    _make_exception(
                        invoice=invoice,
                        invoice_line=line,
                        contract=contract,
                        version=version,
                        term=term,
                        rule=rule,
                        expected=_decimal(evaluated["authorized_unit_price"]),
                        billed=_decimal(line.unit_price),
                        variance_amount=variance,
                        variance_pct=evaluated["variance_pct"],
                    )
                )
                price_failed = price_failed or rule == ExceptionRule.PRICE
                discount_failed = discount_failed or rule == ExceptionRule.DISCOUNT
                _set_rule_results = "discount" if rule == ExceptionRule.DISCOUNT else "price"
                _set_rule(rule_results, _set_rule_results, "failed", f"Line {line.line_no} exceeds its authorized unit price.")
            else:
                _set_rule(rule_results, "price", "passed")
                _set_rule(
                    rule_results,
                    "discount",
                    "passed" if _decimal(term.discount_pct) > 0 else "not_applicable",
                )

        if not date_failed:
            _set_rule(rule_results, "date", "passed")
        if not quantity_failed and rule_results["quantity"]["status"] == "pending":
            _set_rule(rule_results, "quantity", "not_applicable" if not lines else "passed")
        if not price_failed and rule_results["price"]["status"] == "pending":
            _set_rule(rule_results, "price", "passed")
        if not discount_failed and rule_results["discount"]["status"] == "pending":
            has_discount = any(_decimal(term.discount_pct) > 0 for _, term, _, _ in matched_terms)
            _set_rule(rule_results, "discount", "passed" if has_discount else "not_applicable")

        # Freight uses only terms that apply to this invoice date and selected agreement.
        line_contract = next(iter(matched_contract_ids)) if len(matched_contract_ids) == 1 else None
        if line_contract is None and requested_contract_id is not None:
            line_contract = requested_contract_id
        for line in lines:
            if not _is_freight_line(line):
                continue
            any_freight = True
            applicable_freight_terms = [
                row
                for row in active_rows
                if row[2].id == line_contract
            ] if line_contract is not None else []
            if line_contract is None:
                review_reason = review_reason or "Select the agreement governing freight terms."
                _set_rule(rule_results, "freight", "requires_review", "Select the agreement governing freight terms.")
                continue
            freight_texts = [
                row[0].freight_terms
                for row in applicable_freight_terms
                if (row[0].freight_terms or "").strip()
            ]
            freight_result = evaluate_freight_terms(freight_texts, line.total)
            if freight_result["status"] == "requires_review":
                review_reason = review_reason or "The effective agreement does not specify who pays freight."
                _set_rule(rule_results, "freight", "requires_review", "Freight responsibility is missing from effective terms.")
                continue
            if freight_result["status"] == "failed":
                freight_row = next(
                    row for row in applicable_freight_terms
                    if (row[0].freight_terms or "").strip()
                )
                term, version, contract = freight_row
                exceptions.append(
                    _make_exception(
                        invoice=invoice,
                        invoice_line=line,
                        contract=contract,
                        version=version,
                        term=term,
                        rule=ExceptionRule.FREIGHT,
                        expected=_decimal(freight_result["expected_amount"]),
                        billed=_decimal(line.total),
                        variance_amount=_decimal(freight_result["variance_amount"]),
                        variance_pct=100.0,
                        severity_override="medium",
                    )
                )
                freight_failed = True
                _set_rule(rule_results, "freight", "failed", f"Line {line.line_no} bills freight despite the effective included-freight term.")
            elif freight_result["status"] == "passed":
                _set_rule(rule_results, "freight", "passed")
            else:
                review_reason = review_reason or "Freight language needs reviewer interpretation."
                _set_rule(rule_results, "freight", "requires_review", "Freight responsibility could not be determined.")
        if not any_freight and rule_results["freight"]["status"] == "pending":
            _set_rule(rule_results, "freight", "not_applicable")

        # Payment checks report days as measurement, never as monetary exposure.
        if invoice.due_date is None:
            _set_rule(rule_results, "payment_term", "not_applicable")
        else:
            payment_terms = [term.payment_terms for _, term, _, _ in matched_terms]
            if not payment_terms:
                _set_rule(rule_results, "payment_term", "requires_review", "No matched term provides a payment rule.")
                review_reason = review_reason or "Payment terms could not be evaluated because no commercial line was matched."
            else:
                parsed_periods = [_payment_days(value) for value in payment_terms]
                if any(value is None for value in parsed_periods):
                    _set_rule(rule_results, "payment_term", "requires_review", "A payment rule is not a recognized Net N period.")
                    review_reason = review_reason or "Contract payment language needs review before due-date compliance can be confirmed."
                elif len(set(parsed_periods)) > 1:
                    _set_rule(rule_results, "payment_term", "requires_review", "Matched terms specify different payment periods.")
                    review_reason = review_reason or "Matched contract lines specify different payment periods."
                else:
                    expected_days = int(parsed_periods[0])
                    billed_days = (invoice.due_date.date() - invoice_date).days
                    if billed_days != expected_days:
                        line, term, version, contract = matched_terms[0]
                        exceptions.append(
                            _make_exception(
                                invoice=invoice,
                                invoice_line=line,
                                contract=contract,
                                version=version,
                                term=term,
                                rule=ExceptionRule.PAYMENT_TERM,
                                expected=Decimal(expected_days),
                                billed=Decimal(billed_days),
                                measurement_variance=Decimal(billed_days - expected_days),
                                variance_unit="days",
                            )
                        )
                        _set_rule(rule_results, "payment_term", "failed", f"Due date is {billed_days} days after invoice date; terms allow {expected_days} days.")
                    else:
                        _set_rule(rule_results, "payment_term", "passed")

        # Unparseable contractual tax language is visible as requiring review.
        if not matched_terms:
            _set_rule(rule_results, "tax", "requires_review", "No matched terms are available for tax evaluation.")
            review_reason = review_reason or "Tax terms could not be evaluated because no commercial line was matched."
        else:
            tax_rules = [term.tax_rule for _, term, _, _ in matched_terms]
            parsed_rates = [tax_rate(value) for value in tax_rules]
            if (
                all(rate is None for rate in parsed_rates)
                and all(not (value or "").strip() for value in tax_rules)
                and _decimal(invoice.tax_amount) == 0
            ):
                _set_rule(rule_results, "tax", "not_applicable")
            elif any(rate is None for rate in parsed_rates):
                _set_rule(rule_results, "tax", "requires_review", "One or more tax rules could not be parsed consistently.")
                review_reason = review_reason or "Tax rule language needs review before tax compliance can be confirmed."
            else:
                expected_tax = sum(
                    (
                        _decimal(line.total) * rate
                        for (line, _, _, _), rate in zip(matched_terms, parsed_rates, strict=True)
                        if rate is not None
                    ),
                    Decimal("0"),
                ).quantize(Decimal("0.01"))
                billed_tax = _decimal(invoice.tax_amount).quantize(Decimal("0.01"))
                tax_variance = billed_tax - expected_tax
                if abs(tax_variance) > PRICE_TOLERANCE:
                    line, term, version, contract = matched_terms[0]
                    pct = float(tax_variance / expected_tax * 100) if expected_tax else 100.0
                    exceptions.append(
                        _make_exception(
                            invoice=invoice,
                            invoice_line=line,
                            contract=contract,
                            version=version,
                            term=term,
                            rule=ExceptionRule.TAX,
                            expected=expected_tax,
                            billed=billed_tax,
                            variance_amount=tax_variance,
                            variance_pct=pct,
                        )
                    )
                    _set_rule(rule_results, "tax", "failed", "Billed tax differs from the tax calculation using matched commercial terms.")
                else:
                    _set_rule(rule_results, "tax", "passed")

        if (
            len(matched_contract_ids) == 1
            and invoice.contract_id is None
            and review_reason is None
            and len(mapped_lines) == len(lines)
        ):
            invoice.contract_id = next(iter(matched_contract_ids))
            metadata["contract_link_source"] = "audit_inferred"
            invoice.extra = metadata
        for rule, result in rule_results.items():
            if result["status"] == "pending":
                _set_rule(rule_results, rule, "not_applicable")
        state = "needs_review" if review_reason else "completed"
        return _finalize_run(
            session,
            invoice=invoice,
            run=run,
            exceptions=exceptions,
            rule_results=rule_results,
            state=state,
            reason=review_reason,
        )


def _record_failed_run(tenant_id: str, invoice_id: str, error_class: str) -> None:
    """Persist a failed run after rolling back an unexpected audit error."""
    try:
        invoice_uuid = UUID(invoice_id)
        with Session(get_sync_engine()) as session:
            invoice = session.execute(
                select(InvoiceRow).where(
                    InvoiceRow.id == invoice_uuid,
                    InvoiceRow.tenant_id == tenant_id,
                )
            ).scalar_one_or_none()
            if invoice is None:
                return
            lines = session.execute(
                select(InvoiceLineRow).where(
                    InvoiceLineRow.invoice_id == invoice.id,
                    InvoiceLineRow.tenant_id == tenant_id,
                )
            ).scalars().all()
            fingerprint = _fingerprint(invoice, lines, [], [], None, [])
            run = ReconciliationAuditRun(
                tenant_id=tenant_id,
                invoice_id=invoice.id,
                input_fingerprint=fingerprint,
                rule_version=_RULE_VERSION,
                status="failed",
                review_reason=f"Audit worker failed ({error_class}).",
                rule_results={rule: {"status": "requires_review", "details": []} for rule in _RULES},
                completed_at=datetime.now(UTC),
            )
            session.add(run)
            session.flush()
            invoice.current_reconciliation_run_id = run.id
            invoice.reconciliation_status = "failed"
            session.commit()
    except Exception as exc:
        logger.error(
            "reconcile_failed_state_write_failed",
            tenant_id=tenant_id,
            invoice_id=invoice_id,
            error_class=type(exc).__name__,
        )


@celery_app.task(
    name="zellovest.workers.tasks.ap_audit.reconcile_invoice",
    queue=QUEUE_ANALYTICS,
    max_retries=3,
)
def reconcile_invoice(tenant_id: str, invoice_id: str, force: bool = False) -> dict[str, Any]:
    """Run or safely skip a point-in-time invoice reconciliation."""
    try:
        return _run_reconciliation(tenant_id, invoice_id, force=force)
    except Exception as exc:
        logger.exception(
            "reconcile_failed",
            tenant_id=tenant_id,
            invoice_id=invoice_id,
            error_class=type(exc).__name__,
        )
        _record_failed_run(tenant_id, invoice_id, type(exc).__name__)
        raise


@celery_app.task(name="zellovest.workers.tasks.ap_audit.reconcile_vendor", queue=QUEUE_ANALYTICS)
def reconcile_vendor(tenant_id: str, vendor_id: str) -> dict[str, Any]:
    """Recheck all vendor invoices; input fingerprints skip unchanged results."""
    logger.info("reconcile_vendor_started", tenant_id=tenant_id, vendor_id=vendor_id)
    engine = get_sync_engine()
    with Session(engine) as session:
        invalidated = session.execute(
            update(InvoiceRow)
            .where(
                InvoiceRow.tenant_id == tenant_id,
                InvoiceRow.vendor_id == UUID(vendor_id),
            )
            .values(
                reconciliation_status="pending",
                current_reconciliation_run_id=None,
            )
            .execution_options(synchronize_session=False)
        )
        invoice_ids = session.execute(
            select(InvoiceRow.id).where(
                InvoiceRow.tenant_id == tenant_id,
                InvoiceRow.vendor_id == UUID(vendor_id),
            )
        ).scalars().all()
        session.commit()
        logger.info(
            "reconcile_vendor_audits_invalidated",
            tenant_id=tenant_id,
            vendor_id=vendor_id,
            affected_invoice_count=max(0, invalidated.rowcount or 0),
        )
    queued = 0
    for current_invoice_id in invoice_ids:
        reconcile_invoice.delay(tenant_id, str(current_invoice_id))
        queued += 1
    return {
        "tenant_id": tenant_id,
        "vendor_id": vendor_id,
        "status": "queued",
        "invoice_count": queued,
    }
