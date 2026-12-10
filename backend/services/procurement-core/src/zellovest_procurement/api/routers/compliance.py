"""AP Audit & Compliance Reconciliation router."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from starlette.concurrency import run_in_threadpool
from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from zellovest_procurement.api.deps import get_db_session, get_optional_user
from zellovest_procurement.schemas.compliance import (
    APAuditKPIsResponse,
    LineItemComparisonItem,
    PurgeOrphansResponse,
    ReconciliationExceptionItem,
    ReconciliationExceptionListResponse,
    ReconcileInvoiceResponse,
    InvoiceTermCandidatesResponse,
    InvoiceTermMappingRequest,
    InvoiceTermMappingResponse,
    UpdateExceptionStatusRequest,
)
from zellovest_shared.db.models import (
    Contract as ContractRow,
    ContractLine as ContractLineRow,
    ContractTermsVersion as ContractTermRow,
    ContractVersion as ContractVersionRow,
    Document as DocumentRow,
    ExceptionRule,
    ExceptionStatus,
    ExtractionArtifact,
    Invoice as InvoiceRow,
    InvoiceLineItem as InvoiceLineRow,
    POLineItem as POLineItemRow,
    PurchaseOrder as PurchaseOrderRow,
    ReconciliationException as ExceptionRow,
    User,
    Vendor as VendorRow,
)
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.pricing import PRICE_TOLERANCE, normalize_text, term_effective_on
from zellovest_procurement.services.ap_reconciliation import (
    current_audit_recovery,
    is_current_exception,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/compliance", tags=["compliance"])

RULE_LABELS: dict[str, str] = {
    "price": "Price Creep",
    "quantity": "Quantity Tier Mismatch",
    "missing_po": "PO Control",
    "po_line": "PO Line Mismatch",
    "discount": "Discount Omission",
    "tax": "Tax Discrepancy",
    "freight": "Freight Surcharge",
    "date": "Date Window Mismatch",
    "payment_term": "Payment Term Mismatch",
    "line_amount": "Line Amount Mismatch",
    "subtotal": "Subtotal Mismatch",
    "invoice_total": "Invoice Total Mismatch",
}

RECOVERABLE_RULES = (
    ExceptionRule.PRICE,
    ExceptionRule.DISCOUNT,
    ExceptionRule.TAX,
    ExceptionRule.FREIGHT,
    ExceptionRule.LINE_AMOUNT,
    ExceptionRule.SUBTOTAL,
    ExceptionRule.INVOICE_TOTAL,
)


def _rule_explanation(
    rule_key: str,
    label: str,
    billed: float | None,
    expected: float | None,
    variance_amount: float | None,
    po_number: str | None = None,
    invoice_line: InvoiceLineRow | None = None,
    po_line: POLineItemRow | None = None,
) -> str:
    """Produce deterministic, rule-specific audit explanations."""
    b_val = billed if billed is not None else 0.0
    e_val = expected if expected is not None else 0.0
    v_val = variance_amount if variance_amount is not None else (b_val - e_val)

    if rule_key == "missing_po":
        if po_number and expected is not None:
            return (
                f"Invoice total of ${b_val:,.2f} exceeds purchase order "
                f"{po_number}'s ${e_val:,.2f} authorized ceiling."
            )
        if po_number:
            return (
                f"Purchase order {po_number} is linked, but it does not belong "
                "to the invoice vendor."
            )
        return (
            f"Invoice total of ${b_val:,.2f} billed without an authorized "
            "Purchase Order (Enterprise PO threshold: $5,000.00)."
        )
    if rule_key == "po_line":
        if invoice_line is None:
            return f"Invoice line does not match an authorized line on PO {po_number or '—'}."
        if po_line is None:
            return (
                f"Invoice line {invoice_line.line_no} ({invoice_line.description}) "
                f"has no matching line on purchase order {po_number or '—'}."
            )
        issues = []
        if float(invoice_line.quantity) > float(po_line.quantity) + float(PRICE_TOLERANCE):
            issues.append(
                f"quantity {float(invoice_line.quantity):g} exceeds PO quantity "
                f"{float(po_line.quantity):g}"
            )
        if float(invoice_line.unit_price) > float(po_line.unit_price) + float(PRICE_TOLERANCE):
            issues.append(
                f"unit price ${float(invoice_line.unit_price):,.2f} exceeds PO price "
                f"${float(po_line.unit_price):,.2f}"
            )
        if float(invoice_line.total) > float(po_line.total) + float(PRICE_TOLERANCE):
            issues.append(
                f"line total ${float(invoice_line.total):,.2f} exceeds PO amount "
                f"${float(po_line.total):,.2f}"
            )
        detail = "; ".join(issues) if issues else "the selected PO line needs review"
        return (
            f"Invoice line {invoice_line.line_no} does not comply with PO "
            f"{po_number or '—'} line {po_line.line_no}: {detail}."
        )
    if rule_key == "freight":
        return f"Freight fee of ${b_val:,.2f} billed on FOB Destination / freight-included contract terms."
    if rule_key == "payment_term":
        return f"Payment term mismatch: invoice demands payment in {int(b_val)} days vs contracted {int(e_val)} days."
    if rule_key == "line_amount":
        return f"Line total of ${b_val:,.2f} differs from quantity × unit price (${e_val:,.2f})."
    if rule_key == "subtotal":
        return f"Invoice subtotal of ${b_val:,.2f} differs from line totals of ${e_val:,.2f}."
    if rule_key == "invoice_total":
        return f"Invoice total of ${b_val:,.2f} differs from subtotal, tax, and recorded adjustments (${e_val:,.2f})."
    if rule_key == "date":
        return "Invoice date falls outside the active contractual term window."
    if rule_key == "tax":
        return f"Tax billed at ${b_val:,.2f} on tax-exempt contracted schedule items."
    if rule_key == "discount":
        return f"Contractual discount omitted: billed at list price ${b_val:,.2f} vs discounted ceiling ${e_val:,.2f}."
    if rule_key == "quantity":
        return f"Billed volume of {b_val:,.0f} units falls outside contracted commitment tier ({e_val:,.0f})."
    if rule_key == "price":
        return f"Billed unit price ${b_val:,.2f} exceeds locked contractual schedule ceiling of ${e_val:,.2f}."
    return f"Variance of ${v_val:,.2f} detected under rule '{label}'."


@router.get("/kpis", response_model=APAuditKPIsResponse)
async def get_compliance_kpis(
    tenant_id: str | None = Query(default=None),
    user: User | None = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> APAuditKPIsResponse:
    """Return aggregated KPIs for the AP Audit & Reconciliation dashboard."""
    active_tenant = (user.tenant_id if user else None) or tenant_id or "default-org"

    # Total invoiced & count across real tenant ledger
    inv_stats = await session.execute(
        select(
            func.coalesce(func.sum(InvoiceRow.total_amount), 0),
            func.count(InvoiceRow.id),
        ).where(InvoiceRow.tenant_id == active_tenant)
    )
    total_invoiced_raw, total_invoices_raw = inv_stats.one()
    total_invoiced = float(total_invoiced_raw or 0)
    total_invoices = int(total_invoices_raw or 0)

    state_counts = await session.execute(
        select(
            func.count(InvoiceRow.id).filter(InvoiceRow.reconciliation_status == "needs_review"),
            func.count(InvoiceRow.id).filter(InvoiceRow.reconciliation_status == "blocked"),
            func.count(InvoiceRow.id).filter(InvoiceRow.reconciliation_status == "failed"),
        ).where(InvoiceRow.tenant_id == active_tenant)
    )
    needs_review_count, blocked_count, failed_count = state_counts.one()

    # Only fully evaluated runs count as audited; blocked and review runs remain open work.
    audited_count_stmt = select(func.count(InvoiceRow.id)).where(
        InvoiceRow.tenant_id == active_tenant,
        InvoiceRow.reconciliation_status == "completed",
    )
    audited_invoices_count = (await session.scalar(audited_count_stmt)) or 0

    # Active discrepancy amount & flagged invoice count
    current_exception = and_(
        InvoiceRow.reconciliation_status.in_(
            ("completed", "needs_review", "blocked")
        ),
        or_(
            ExceptionRow.audit_run_id == InvoiceRow.current_reconciliation_run_id,
            and_(
                InvoiceRow.current_reconciliation_run_id.is_(None),
                ExceptionRow.audit_run_id.is_(None),
            ),
        ),
    )
    exc_stats = await session.execute(
        select(
            func.count(func.distinct(ExceptionRow.invoice_id)),
            func.count(func.distinct(ExceptionRow.invoice_id)).filter(
                InvoiceRow.reconciliation_status == "completed"
            ),
        )
        .join(InvoiceRow, InvoiceRow.id == ExceptionRow.invoice_id)
        .where(
            ExceptionRow.tenant_id == active_tenant,
            ExceptionRow.status.in_([ExceptionStatus.OPEN, ExceptionStatus.ACKNOWLEDGED]),
            InvoiceRow.tenant_id == active_tenant,
            current_exception,
        )
    )
    exception_invoices_count_raw, completed_exception_count_raw = exc_stats.one()
    exception_invoices_count = int(exception_invoices_count_raw or 0)

    # Calculate exposure from the signed amount chain, grouped by invoice.
    # This nets header arithmetic findings against each other before the KPI
    # reports potential cash recovery.
    active_findings = case(
        (
            ExceptionRow.status.in_([ExceptionStatus.OPEN, ExceptionStatus.ACKNOWLEDGED]),
            1,
        ),
        else_=0,
    )
    signed_exposure = case(
        (
            ExceptionRow.rule_type.in_(RECOVERABLE_RULES),
            func.coalesce(ExceptionRow.variance_amount, 0),
        ),
        else_=0,
    )
    exposure_by_invoice = (
        select(
            ExceptionRow.invoice_id.label("invoice_id"),
            func.sum(signed_exposure).label("net_exposure"),
            func.sum(active_findings).label("active_finding_count"),
        )
        .join(InvoiceRow, InvoiceRow.id == ExceptionRow.invoice_id)
        .where(ExceptionRow.tenant_id == active_tenant, current_exception)
        .group_by(ExceptionRow.invoice_id)
        .having(func.sum(active_findings) > 0)
        .subquery()
    )
    discrepancy_amount_raw = await session.scalar(
        select(
            func.coalesce(
                func.sum(
                    case(
                        (exposure_by_invoice.c.net_exposure > 0, exposure_by_invoice.c.net_exposure),
                        else_=0,
                    )
                ),
                0,
            )
        )
    )
    flagged_discrepancy = float(discrepancy_amount_raw or 0)

    # Clean = completed audits with no current open/acknowledged exceptions.
    clean_invoices_count = max(0, audited_invoices_count - int(completed_exception_count_raw or 0))
    unreconciled_invoices_count = max(0, total_invoices - audited_invoices_count)

    clean_rate = (
        round((clean_invoices_count / audited_invoices_count) * 100, 1)
        if audited_invoices_count > 0
        else 0.0
    )

    return APAuditKPIsResponse(
        total_invoiced_amount=total_invoiced,
        flagged_discrepancy_amount=flagged_discrepancy,
        total_invoices_count=total_invoices,
        clean_invoices_count=clean_invoices_count,
        exception_invoices_count=exception_invoices_count,
        audited_invoices_count=audited_invoices_count,
        unreconciled_invoices_count=unreconciled_invoices_count,
        needs_review_invoices_count=int(needs_review_count or 0),
        blocked_invoices_count=int(blocked_count or 0),
        failed_audits_count=int(failed_count or 0),
        clean_rate_pct=clean_rate,
    )


@router.get("/exceptions", response_model=ReconciliationExceptionListResponse)
async def list_reconciliation_exceptions(
    rule_type: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    severity: str | None = Query(default=None),
    search: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    tenant_id: str | None = Query(default=None),
    user: User | None = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> ReconciliationExceptionListResponse:
    """List reconciliation exceptions with filtering and pagination."""
    active_tenant = (user.tenant_id if user else None) or tenant_id or "default-org"
    current_exception = and_(
        InvoiceRow.reconciliation_status.in_(
            ("completed", "needs_review", "blocked")
        ),
        or_(
            ExceptionRow.audit_run_id == InvoiceRow.current_reconciliation_run_id,
            and_(
                InvoiceRow.current_reconciliation_run_id.is_(None),
                ExceptionRow.audit_run_id.is_(None),
            ),
        ),
    )

    query = (
        select(
            ExceptionRow,
            InvoiceRow,
            VendorRow,
            ContractRow,
            PurchaseOrderRow,
        )
        .join(InvoiceRow, InvoiceRow.id == ExceptionRow.invoice_id)
        .join(VendorRow, VendorRow.id == InvoiceRow.vendor_id)
        .outerjoin(ContractRow, ContractRow.id == ExceptionRow.contract_id)
        .outerjoin(
            PurchaseOrderRow,
            PurchaseOrderRow.id == func.coalesce(ExceptionRow.po_id, InvoiceRow.po_id),
        )
        .where(
            ExceptionRow.tenant_id == active_tenant,
            current_exception,
        )
    )

    if rule_type and rule_type.lower() != "all":
        query = query.where(ExceptionRow.rule_type == rule_type)

    if status_filter and status_filter.lower() != "all":
        query = query.where(ExceptionRow.status == status_filter)
    elif not status_filter:
        # Default to active exceptions requiring action
        query = query.where(
            ExceptionRow.status.in_([ExceptionStatus.OPEN, ExceptionStatus.ACKNOWLEDGED])
        )

    if severity and severity.lower() != "all":
        query = query.where(ExceptionRow.severity == severity)

    if search and search.strip():
        search_pattern = f"%{search.strip().lower()}%"
        query = query.where(
            or_(
                func.lower(InvoiceRow.invoice_number).like(search_pattern),
                func.lower(VendorRow.name).like(search_pattern),
                func.lower(ContractRow.contract_number).like(search_pattern),
            )
        )

    # Count total
    count_stmt = select(func.count()).select_from(query.subquery())
    total_count = (await session.execute(count_stmt)).scalar_one()

    # Paginate
    query = query.order_by(ExceptionRow.detected_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    rows = (await session.execute(query)).all()

    invoice_line_ids = {exc.invoice_line_id for exc, *_ in rows if exc.invoice_line_id}
    contract_term_ids = {exc.contract_term_id for exc, *_ in rows if exc.contract_term_id}
    po_line_ids = {exc.po_line_id for exc, *_ in rows if exc.po_line_id}
    invoice_lines_by_id: dict[UUID, InvoiceLineRow] = {}
    if invoice_line_ids:
        invoice_lines_by_id = {
            line.id: line
            for line in (
                await session.scalars(
                    select(InvoiceLineRow).where(
                        InvoiceLineRow.tenant_id == active_tenant,
                        InvoiceLineRow.id.in_(invoice_line_ids),
                    )
                )
            ).all()
        }
    contract_terms_by_id: dict[UUID, ContractTermRow] = {}
    if contract_term_ids:
        contract_terms_by_id = {
            term.id: term
            for term in (
                await session.scalars(
                    select(ContractTermRow).where(
                        ContractTermRow.tenant_id == active_tenant,
                        ContractTermRow.id.in_(contract_term_ids),
                    )
                )
            ).all()
        }
    po_lines_by_id: dict[UUID, POLineItemRow] = {}
    if po_line_ids:
        po_lines_by_id = {
            po_line.id: po_line
            for po_line in (
                await session.scalars(
                    select(POLineItemRow).where(
                        POLineItemRow.tenant_id == active_tenant,
                        POLineItemRow.id.in_(po_line_ids),
                    )
                )
            ).all()
        }

    items: list[ReconciliationExceptionItem] = []
    for exc, inv, vendor, contract, po in rows:
        rule_key = exc.rule_type.value if hasattr(exc.rule_type, "value") else str(exc.rule_type)
        label = RULE_LABELS.get(rule_key, rule_key.replace("_", " ").title())

        # Load linked or fallback comparison line items
        line_items_comparison: list[LineItemComparisonItem] = []
        inv_line = invoice_lines_by_id.get(exc.invoice_line_id)
        contract_term = contract_terms_by_id.get(exc.contract_term_id)
        po_line = po_lines_by_id.get(exc.po_line_id)

        reason = _rule_explanation(
            rule_key=rule_key,
            label=label,
            billed=exc.billed_value,
            expected=exc.expected_value,
            variance_amount=exc.variance_amount,
            po_number=po.po_number if po else None,
            invoice_line=inv_line,
            po_line=po_line,
        )

        if inv_line:
            # Concrete billed line item exists
            if rule_key in {"quantity", "payment_term"}:
                contracted_price = float(exc.expected_value or 0.0)
                billed_price = float(exc.billed_value or 0.0)
            elif rule_key in {"line_amount", "tax", "freight", "po_line"}:
                contracted_price = float(exc.expected_value or 0.0)
                billed_price = float(exc.billed_value or 0.0)
            elif rule_key == "date":
                billed_price = float(inv_line.unit_price)
                contracted_price = float(contract_term.unit_price if contract_term else inv_line.unit_price)
            else:
                contracted_price = (
                    float(exc.expected_value)
                    if exc.expected_value is not None
                    else float(contract_term.unit_price if contract_term else 0.0)
                )
                billed_price = (
                    float(exc.billed_value)
                    if exc.billed_value is not None
                    else float(inv_line.unit_price)
                )
            unit_variance = (
                0.0 if rule_key == "date" else round(billed_price - contracted_price, 2)
            )
            if rule_key == "po_line" and exc.variance_amount is not None:
                unit_variance = float(exc.variance_amount)
            extended_var = (
                float(exc.variance_amount)
                if rule_key == "po_line" and exc.variance_amount is not None
                else float(exc.measurement_variance)
                if exc.measurement_variance is not None
                else float(exc.variance_amount)
                if exc.variance_amount is not None
                else round(unit_variance * float(inv_line.quantity), 2)
            )

            line_items_comparison.append(
                LineItemComparisonItem(
                    id=str(inv_line.id),
                    line_number=inv_line.line_no,
                    product_code=(
                        inv_line.product_code
                        or (contract_term.product_code if contract_term else None)
                        or (po_line.product_code if po_line else None)
                    ),
                    description=(
                        inv_line.description
                        or (contract_term.description if contract_term else None)
                        or (po_line.description if po_line else "Line item discrepancy")
                    ),
                    billed_unit_price=billed_price,
                    contracted_unit_price=contracted_price,
                    billed_quantity=float(inv_line.quantity),
                    tier_min_quantity=float(contract_term.qty_min) if (contract_term and contract_term.qty_min) else None,
                    tier_max_quantity=(
                        float(po_line.quantity)
                        if rule_key == "po_line" and po_line is not None
                        else float(contract_term.qty_max)
                        if contract_term and contract_term.qty_max
                        else None
                    ),
                    variance_amount=unit_variance,
                    extended_variance_amount=extended_var,
                    measurement_variance=(
                        float(exc.measurement_variance)
                        if exc.measurement_variance is not None
                        else None
                    ),
                    variance_unit=exc.variance_unit,
                    variance_pct=exc.variance_pct,
                    rule=rule_key,
                    explanation=reason,
                )
            )
        else:
            # Header-level discrepancy: synthesize row from exception totals
            billed_val = float(exc.billed_value or 0.0)
            expected_val = float(exc.expected_value or 0.0)
            extended_var = float(exc.variance_amount or 0.0)

            line_items_comparison.append(
                LineItemComparisonItem(
                    id=f"syn-{exc.id}",
                    line_number=1,
                    product_code=contract_term.product_code if contract_term else f"{rule_key.upper()}-RULE",
                    description=contract_term.description if contract_term else f"{label} (Invoice Header)",
                    billed_unit_price=billed_val,
                    contracted_unit_price=expected_val,
                    billed_quantity=1.0,
                    tier_min_quantity=float(contract_term.qty_min) if (contract_term and contract_term.qty_min) else None,
                    tier_max_quantity=float(contract_term.qty_max) if (contract_term and contract_term.qty_max) else None,
                    variance_amount=round(billed_val - expected_val, 2),
                    extended_variance_amount=extended_var,
                    measurement_variance=(
                        float(exc.measurement_variance)
                        if exc.measurement_variance is not None
                        else None
                    ),
                    variance_unit=exc.variance_unit,
                    variance_pct=exc.variance_pct,
                    rule=rule_key,
                    explanation=reason,
                )
            )

        items.append(
            ReconciliationExceptionItem(
                id=exc.id,
                invoice_id=inv.id,
                invoice_number=inv.invoice_number,
                vendor_id=vendor.id,
                vendor_name=vendor.name,
                invoice_date=inv.invoice_date.date().isoformat(),
                due_date=inv.due_date.date().isoformat() if inv.due_date else None,
                total_amount=float(inv.total_amount),
                currency=inv.currency,
                discrepancy_amount=(
                    float(exc.variance_amount) if exc.variance_amount is not None else None
                ),
                measurement_variance=(
                    float(exc.measurement_variance)
                    if exc.measurement_variance is not None
                    else None
                ),
                variance_unit=exc.variance_unit,
                primary_rule=rule_key,
                rule_label=label,
                severity=exc.severity,
                status=exc.status.value if hasattr(exc.status, "value") else str(exc.status),
                contract_id=contract.id if contract else None,
                contract_number=contract.contract_number if contract else None,
                contract_title=contract.title if contract else None,
                po_number=po.po_number if po else None,
                detected_at=exc.detected_at,
                investigation_reason=reason,
                line_items_comparison=line_items_comparison,
            )
        )

    return ReconciliationExceptionListResponse(
        items=items,
        total=total_count,
        page=page,
        page_size=page_size,
    )


@router.patch("/exceptions/{exception_id}/status", response_model=dict)
async def update_exception_status(
    exception_id: UUID,
    body: UpdateExceptionStatusRequest,
    user: User | None = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Update exception status (e.g. acknowledged, resolved, or dismissed)."""
    active_tenant = user.tenant_id if user else "default-org"
    exc = await session.execute(
        select(ExceptionRow)
        .where(
            ExceptionRow.id == exception_id,
            ExceptionRow.tenant_id == active_tenant,
        )
        .with_for_update()
    )
    exception_record = exc.scalar_one_or_none()
    if exception_record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Exception not found.")

    invoice_record = await session.scalar(
        select(InvoiceRow).where(
            InvoiceRow.id == exception_record.invoice_id,
            InvoiceRow.tenant_id == active_tenant,
        )
    )
    if invoice_record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found.")
    if not is_current_exception(invoice_record, exception_record):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This finding belongs to a superseded audit run and is preserved as history.",
        )

    valid_statuses = {"open", "acknowledged", "resolved", "dismissed"}
    if body.status not in valid_statuses:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid status '{body.status}'. Expected one of: {sorted(valid_statuses)}.",
        )

    exception_record.status = ExceptionStatus(body.status)
    if body.status in {"resolved", "dismissed"}:
        exception_record.resolved_at = datetime.now(UTC)
    else:
        exception_record.resolved_at = None

    # Payment approval remains controlled by the invoice workflow, not by audit triage.

    # Sync linked decision packet and auto-stage potential recovery on resolution
    from zellovest_shared.db.intelligence import (
        DecisionPacket,
        SavingsKind,
        SavingsLedgerEntry,
        SavingsStatus,
    )
    from zellovest_shared.decision_packets import ENTITY_EXCEPTION, STATUS_ACTIONED, STATUS_DISMISSED, STATUS_PENDING_REVIEW

    packet = await session.scalar(
        select(DecisionPacket).where(
            DecisionPacket.tenant_id == active_tenant,
            DecisionPacket.entity_type == ENTITY_EXCEPTION,
            DecisionPacket.entity_id == exception_record.id,
        )
    )
    if packet is not None:
        packet.status = (
            STATUS_DISMISSED
            if body.status == "dismissed"
            else STATUS_ACTIONED
            if body.status in {"acknowledged", "resolved"}
            else STATUS_PENDING_REVIEW
        )
        packet.actioned_by_user_id = user.id if user else None
        packet.actioned_at = datetime.now(UTC) if body.status != "open" else None

    if body.status == "resolved":
        recovery = await current_audit_recovery(
            session,
            tenant_id=active_tenant,
            invoice=invoice_record,
            trigger_exception=exception_record,
        )
        if recovery is not None:
            source_id, exposure = recovery
            existing_saving = await session.scalar(
                select(SavingsLedgerEntry).where(
                    SavingsLedgerEntry.tenant_id == active_tenant,
                    SavingsLedgerEntry.source_type == "overbill_audit",
                    SavingsLedgerEntry.source_id == source_id,
                )
            )
            if existing_saving is None:
                session.add(
                    SavingsLedgerEntry(
                        tenant_id=active_tenant,
                        vendor_id=invoice_record.vendor_id,
                        source_type="overbill_audit",
                        source_id=source_id,
                        amount=exposure,
                        currency=invoice_record.currency,
                        kind=SavingsKind.HARD_CASH,
                        status=SavingsStatus.POTENTIAL,
                        notes="Net supported exposure from the resolved AP audit run.",
                    )
                )

    await session.commit()
    logger.info("exception_status_updated", exception_id=str(exception_id), new_status=body.status)
    return {"status": "ok", "exception_id": str(exception_id), "new_status": body.status}


@router.get(
    "/invoices/{invoice_id}/term-candidates",
    response_model=InvoiceTermCandidatesResponse,
)
async def get_invoice_term_candidates(
    invoice_id: UUID,
    user: User | None = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> InvoiceTermCandidatesResponse:
    """Return effective commercial terms for reviewer resolution of invoice lines."""
    active_tenant = user.tenant_id if user else "default-org"
    invoice = await session.scalar(
        select(InvoiceRow).where(
            InvoiceRow.id == invoice_id,
            InvoiceRow.tenant_id == active_tenant,
        )
    )
    if invoice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found.")
    invoice_date = invoice.invoice_date.date()
    lines = (
        await session.scalars(
            select(InvoiceLineRow)
            .where(
                InvoiceLineRow.tenant_id == active_tenant,
                InvoiceLineRow.invoice_id == invoice.id,
            )
            .order_by(InvoiceLineRow.line_no)
        )
    ).all()
    contract_query = select(ContractRow).where(
        ContractRow.tenant_id == active_tenant,
        ContractRow.vendor_id == invoice.vendor_id,
    )
    invoice_metadata = dict(invoice.extra or {})
    contracts = (await session.scalars(contract_query.order_by(ContractRow.contract_number))).all()
    terms_by_contract: dict[UUID, list[ContractTermRow]] = {}
    if contracts:
        contracts_by_id = {contract.id: contract for contract in contracts}
        term_rows = (
            await session.execute(
                select(ContractTermRow, ContractVersionRow)
                .join(
                    ContractVersionRow,
                    ContractVersionRow.id == ContractTermRow.contract_version_id,
                )
                .where(
                    ContractTermRow.tenant_id == active_tenant,
                    ContractTermRow.contract_id.in_(list(contracts_by_id)),
                )
                .order_by(
                    ContractTermRow.contract_id,
                    ContractTermRow.line_no,
                    ContractTermRow.effective_from,
                )
            )
        ).all()
        for term, version in term_rows:
            term_contract = contracts_by_id[term.contract_id]
            if term_effective_on(term, invoice_date, version=version, contract=term_contract):
                terms_by_contract.setdefault(term.contract_id, []).append(term)
    result_contracts = []
    for contract in contracts:
        terms = terms_by_contract.get(contract.id, [])
        result_contracts.append(
            {
                "contract_id": contract.id,
                "contract_number": contract.contract_number,
                "title": contract.title,
                "terms": [
                    {
                        "term_id": term.id,
                        "line_no": term.line_no,
                        "product_code": term.product_code,
                        "description": term.description,
                        "unit_price": float(term.unit_price),
                        "currency": term.currency,
                        "qty_min": float(term.qty_min) if term.qty_min is not None else None,
                        "qty_max": float(term.qty_max) if term.qty_max is not None else None,
                        "discount_pct": float(term.discount_pct)
                        if term.discount_pct is not None
                        else None,
                        "effective_from": term.effective_from.isoformat(),
                        "effective_to": term.effective_to.isoformat()
                        if term.effective_to
                        else None,
                    }
                    for term in terms
                ],
            }
        )
    purchase_orders = (
        await session.scalars(
            select(PurchaseOrderRow).where(
                PurchaseOrderRow.tenant_id == active_tenant,
                PurchaseOrderRow.vendor_id == invoice.vendor_id,
            ).order_by(PurchaseOrderRow.po_number)
        )
    ).all()
    po_lines_by_id: dict[UUID, list[POLineItemRow]] = {
        purchase_order.id: [] for purchase_order in purchase_orders
    }
    if po_lines_by_id:
        po_line_rows = (
            await session.scalars(
                select(POLineItemRow)
                .where(
                    POLineItemRow.tenant_id == active_tenant,
                    POLineItemRow.po_id.in_(list(po_lines_by_id)),
                )
                .order_by(POLineItemRow.po_id, POLineItemRow.line_no)
            )
        ).all()
        for po_line in po_line_rows:
            po_lines_by_id[po_line.po_id].append(po_line)
    stored_po_line_mappings = invoice_metadata.get("purchase_order_line_mappings") or {}
    current_po_line_ids = {
        str(po_line.id) for po_line in po_lines_by_id.get(invoice.po_id, [])
    }
    po_line_mappings = (
        {
            str(invoice_line_id): str(po_line_id)
            for invoice_line_id, po_line_id in stored_po_line_mappings.items()
            if str(po_line_id) in current_po_line_ids
        }
        if isinstance(stored_po_line_mappings, dict)
        else {}
    )
    return InvoiceTermCandidatesResponse(
        invoice_id=invoice.id,
        invoice_date=invoice_date.isoformat(),
        purchase_orders=[
            {
                "id": po.id,
                "po_number": po.po_number,
                "contract_id": po.contract_id,
                "currency": po.currency,
                "total_amount": float(po.total_amount),
                "line_items": [
                    {
                        "id": line.id,
                        "line_no": line.line_no,
                        "product_code": line.product_code,
                        "description": line.description,
                        "quantity": float(line.quantity),
                        "unit_price": float(line.unit_price),
                        "total": float(line.total),
                    }
                    for line in po_lines_by_id[po.id]
                ],
            }
            for po in purchase_orders
        ],
        selected_po_id=invoice.po_id,
        selected_contract_id=invoice.contract_id,
        selected_mappings=invoice_metadata.get("commercial_term_mappings") or {},
        selected_po_line_mappings=(
            po_line_mappings if isinstance(po_line_mappings, dict) else {}
        ),
        lines=[
            {
                "invoice_line_id": line.id,
                "line_no": line.line_no,
                "product_code": line.product_code,
                "description": line.description,
                "quantity": float(line.quantity),
                "unit_price": float(line.unit_price),
                "total": float(line.total),
            }
            for line in lines
        ],
        contracts=result_contracts,
    )


@router.post(
    "/invoices/{invoice_id}/term-mapping",
    response_model=InvoiceTermMappingResponse,
)
async def map_invoice_terms(
    invoice_id: UUID,
    body: InvoiceTermMappingRequest,
    user: User | None = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> InvoiceTermMappingResponse:
    """Record reviewer-selected terms, supersede the current result, and queue a new run."""
    active_tenant = user.tenant_id if user else "default-org"
    invoice = await session.scalar(
        select(InvoiceRow)
        .where(InvoiceRow.id == invoice_id, InvoiceRow.tenant_id == active_tenant)
        .with_for_update()
    )
    if invoice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found.")
    contract = await session.scalar(
        select(ContractRow).where(
            ContractRow.id == body.contract_id,
            ContractRow.tenant_id == active_tenant,
            ContractRow.vendor_id == invoice.vendor_id,
        )
    )
    if contract is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Selected agreement does not belong to this invoice vendor.",
        )
    metadata = dict(invoice.extra or {})
    po_selection_provided = "po_id" in body.model_fields_set
    chosen_po_id = body.po_id if po_selection_provided else invoice.po_id
    if chosen_po_id is not None:
        po = await session.scalar(
            select(PurchaseOrderRow).where(
                PurchaseOrderRow.id == chosen_po_id,
                PurchaseOrderRow.tenant_id == active_tenant,
                PurchaseOrderRow.vendor_id == invoice.vendor_id,
            )
        )
        if po is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Selected purchase order does not belong to this invoice vendor.",
            )
        if po is not None and po.contract_id is not None and po.contract_id != contract.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The selected agreement differs from the agreement linked to the purchase order.",
            )

    po_line_mapping_provided = any(
        "po_line_id" in mapping.model_fields_set for mapping in body.line_mappings
    )
    selected_po_line_ids = list({
        mapping.po_line_id
        for mapping in body.line_mappings
        if mapping.po_line_id is not None
    })
    if selected_po_line_ids and chosen_po_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Select a purchase order before mapping its line items.",
        )
    if selected_po_line_ids:
        selected_po_lines = (
            await session.scalars(
                select(POLineItemRow).where(
                    POLineItemRow.tenant_id == active_tenant,
                    POLineItemRow.po_id == chosen_po_id,
                    POLineItemRow.id.in_(selected_po_line_ids),
                )
            )
        ).all()
        if len(selected_po_lines) != len(set(selected_po_line_ids)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Every selected PO line must belong to the selected purchase order.",
            )

    line_ids = [mapping.invoice_line_id for mapping in body.line_mappings]
    invoice_lines = (
        await session.scalars(
            select(InvoiceLineRow).where(
                InvoiceLineRow.tenant_id == active_tenant,
                InvoiceLineRow.invoice_id == invoice.id,
                InvoiceLineRow.id.in_(line_ids),
            )
        )
    ).all()
    if len(invoice_lines) != len(line_ids):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="One or more selected invoice lines do not belong to this invoice.",
        )
    term_ids = [mapping.contract_term_id for mapping in body.line_mappings]
    rows = (
        await session.execute(
            select(ContractTermRow, ContractVersionRow)
            .join(
                ContractVersionRow,
                ContractVersionRow.id == ContractTermRow.contract_version_id,
            )
            .where(
                ContractTermRow.tenant_id == active_tenant,
                ContractTermRow.contract_id == contract.id,
                ContractTermRow.id.in_(term_ids),
            )
        )
    ).all()
    terms_by_id = {term.id: (term, version) for term, version in rows}
    invoice_date = invoice.invoice_date.date()
    for mapping in body.line_mappings:
        row = terms_by_id.get(mapping.contract_term_id)
        if row is None or not term_effective_on(row[0], invoice_date, version=row[1], contract=contract):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Every selected contract term must be effective on the invoice date.",
            )

    line_mappings = dict(metadata.get("commercial_term_mappings") or {})
    for mapping in body.line_mappings:
        line_mappings[str(mapping.invoice_line_id)] = str(mapping.contract_term_id)
    po_line_mappings = {
        str(mapping.invoice_line_id): str(mapping.po_line_id)
        for mapping in body.line_mappings
        if mapping.po_line_id is not None
    }
    reviewer_id = str(user.id) if user else None
    reviewed_at = datetime.now(UTC)
    previous_po_id = invoice.po_id
    metadata["commercial_term_mappings"] = line_mappings
    if po_selection_provided:
        invoice.po_id = body.po_id
        metadata["po_link_source"] = "reviewer"
        metadata.pop("po_contract_link_source", None)
    if po_line_mapping_provided or (
        po_selection_provided and chosen_po_id != previous_po_id
    ):
        metadata["purchase_order_line_mappings"] = po_line_mappings
    metadata["contract_link_source"] = "reviewer"
    metadata["commercial_mapping_review"] = {
        "contract_id": str(contract.id),
        "reviewer_id": reviewer_id,
        "reviewed_at": reviewed_at.isoformat(),
        "line_mappings": [
            {
                "invoice_line_id": str(mapping.invoice_line_id),
                "contract_term_id": str(mapping.contract_term_id),
                "po_line_id": (
                    str(mapping.po_line_id) if mapping.po_line_id is not None else None
                ),
            }
            for mapping in body.line_mappings
        ],
    }
    metadata.pop("commercial_review_reason", None)
    invoice.extra = metadata
    invoice.contract_id = contract.id
    invoice.reconciliation_status = "pending"
    if invoice.document_id is not None:
        document = await session.get(DocumentRow, invoice.document_id)
        if document is not None and document.upload_id is not None:
            artifact = await session.scalar(
                select(ExtractionArtifact).where(
                    ExtractionArtifact.upload_id == document.upload_id,
                    ExtractionArtifact.tenant_id == active_tenant,
                )
            )
            if artifact is not None:
                review_data = dict(artifact.review_data or {})
                review_data.update(
                    {
                        "status": "committed",
                        "commercial_match_required": True,
                        "reason": "Reviewer mapping saved; reconciliation is in progress.",
                        "commercial_mapping_reviewed_at": reviewed_at.isoformat(),
                        "commercial_mapping_reviewer_id": reviewer_id,
                    }
                )
                artifact.review_data = review_data
    await session.commit()

    task_id: str | None = None
    try:
        from zellovest_workers.tasks.ap_audit import reconcile_invoice

        result = await run_in_threadpool(
            reconcile_invoice, active_tenant, str(invoice.id), force=True
        )
        reconciliation_status = result.get(
            "reconciliation_status", result.get("status", "failed")
        )
    except Exception as reconciliation_error:
        logger.exception(
            "invoice_term_mapping_audit_failed",
            tenant_id=active_tenant,
            invoice_id=str(invoice.id),
            error_class=type(reconciliation_error).__name__,
        )
        if invoice.document_id is not None:
            document = await session.get(DocumentRow, invoice.document_id)
            if document is not None and document.upload_id is not None:
                artifact = await session.scalar(
                    select(ExtractionArtifact).where(
                        ExtractionArtifact.upload_id == document.upload_id,
                        ExtractionArtifact.tenant_id == active_tenant,
                    )
                )
                if artifact is not None:
                    review_data = dict(artifact.review_data or {})
                    review_data["reason"] = "Mapping saved, but the audit failed. Retry the audit."
                    artifact.review_data = review_data
                    await session.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Mapping was saved, but the audit failed. Retry or contact support.",
        ) from reconciliation_error
    logger.info(
        "invoice_term_mapping_saved",
        tenant_id=active_tenant,
        invoice_id=str(invoice.id),
        contract_id=str(contract.id),
        reviewer_id=reviewer_id,
        mapping_count=len(body.line_mappings),
        po_line_mapping_count=len(po_line_mappings),
        task_id=task_id,
        reconciliation_status=reconciliation_status,
    )
    return InvoiceTermMappingResponse(
        invoice_id=invoice.id,
        contract_id=contract.id,
        reconciliation_status=reconciliation_status,
        task_id=task_id,
    )


@router.post("/invoices/{invoice_id}/reconcile", response_model=ReconcileInvoiceResponse)
async def trigger_invoice_reconcile(
    invoice_id: UUID,
    force: bool = Query(default=True),
    user: User | None = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> ReconcileInvoiceResponse:
    """Manually trigger or re-run deterministic AP audit on an invoice."""
    inv = await session.get(InvoiceRow, invoice_id)
    active_tenant = (user.tenant_id if user else None) or (inv.tenant_id if inv else "default-org")
    if inv is None or inv.tenant_id != active_tenant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found.")

    try:
        from zellovest_workers.tasks.ap_audit import reconcile_invoice

        res = reconcile_invoice(active_tenant, str(invoice_id), force=force)
        return ReconcileInvoiceResponse(
            tenant_id=active_tenant,
            invoice_id=str(invoice_id),
            status=res.get("status", "completed"),
            contract_id=res.get("contract_id"),
            exception_count=res.get("exception_count", 0),
            total_discrepancy_amount=res.get("total_discrepancy_amount", 0.0),
        )
    except Exception as exc:
        logger.error(
            "reconcile_invocation_failed",
            invoice_id=str(invoice_id),
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Reconciliation failed: {exc}",
        ) from exc


@router.post("/purge-orphans", response_model=PurgeOrphansResponse)
async def purge_orphans(
    tenant_id: str | None = Query(default=None),
    user: User | None = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> PurgeOrphansResponse:
    """Purge orphaned invoices, purchase orders, contracts, and exceptions not bound to an active document."""
    active_tenant = (user.tenant_id if user else None) or tenant_id or "default-org"

    valid_doc_ids_query = select(DocumentRow.id).where(DocumentRow.tenant_id == active_tenant)

    # 1. Find orphaned invoices
    orphan_invoices_stmt = select(InvoiceRow.id).where(
        InvoiceRow.tenant_id == active_tenant,
        or_(
            InvoiceRow.document_id.is_(None),
            InvoiceRow.document_id.not_in(valid_doc_ids_query),
        ),
    )
    orphan_invoice_ids = list((await session.execute(orphan_invoices_stmt)).scalars().all())

    # 2. Find orphaned POs
    orphan_pos_stmt = select(PurchaseOrderRow.id).where(
        PurchaseOrderRow.tenant_id == active_tenant,
        or_(
            PurchaseOrderRow.source_document_id.is_(None),
            PurchaseOrderRow.source_document_id.not_in(valid_doc_ids_query),
        ),
    )
    orphan_po_ids = list((await session.execute(orphan_pos_stmt)).scalars().all())

    # 3. Find orphaned contract versions
    orphan_versions_stmt = select(ContractVersionRow.id).where(
        ContractVersionRow.tenant_id == active_tenant,
        or_(
            ContractVersionRow.source_document_id.is_(None),
            ContractVersionRow.source_document_id.not_in(valid_doc_ids_query),
        ),
    )
    orphan_version_ids = list((await session.execute(orphan_versions_stmt)).scalars().all())

    # 4. Find surviving versions
    surviving_versions_query = select(ContractVersionRow.contract_id).where(
        ContractVersionRow.tenant_id == active_tenant,
        ContractVersionRow.source_document_id.in_(valid_doc_ids_query),
    )

    # 5. Find orphaned contracts
    orphan_contracts_stmt = select(ContractRow.id).where(
        ContractRow.tenant_id == active_tenant,
        or_(
            ContractRow.document_id.is_(None),
            ContractRow.document_id.not_in(valid_doc_ids_query),
        ),
        ContractRow.id.not_in(surviving_versions_query),
    )
    orphan_contract_ids = list((await session.execute(orphan_contracts_stmt)).scalars().all())

    purged_counts: dict[str, int] = {}

    # Delete exceptions referencing orphan invoices, contracts, or missing parents
    exc_del_conditions = []
    if orphan_invoice_ids:
        exc_del_conditions.append(ExceptionRow.invoice_id.in_(orphan_invoice_ids))
    if orphan_contract_ids:
        exc_del_conditions.append(ExceptionRow.contract_id.in_(orphan_contract_ids))
    if orphan_po_ids:
        exc_del_conditions.append(ExceptionRow.po_id.in_(orphan_po_ids))

    all_invs_query = select(InvoiceRow.id).where(InvoiceRow.tenant_id == active_tenant)
    all_cnts_query = select(ContractRow.id).where(ContractRow.tenant_id == active_tenant)
    exc_del_conditions.append(ExceptionRow.invoice_id.not_in(all_invs_query))
    exc_del_conditions.append(ExceptionRow.contract_id.not_in(all_cnts_query))

    del_exc_res = await session.execute(
        delete(ExceptionRow).where(
            ExceptionRow.tenant_id == active_tenant,
            or_(*exc_del_conditions),
        )
    )
    purged_counts["reconciliation_exceptions"] = del_exc_res.rowcount or 0

    # Delete invoice line items & invoices
    if orphan_invoice_ids:
        del_lines_res = await session.execute(
            delete(InvoiceLineRow).where(
                InvoiceLineRow.tenant_id == active_tenant,
                InvoiceLineRow.invoice_id.in_(orphan_invoice_ids),
            )
        )
        purged_counts["invoice_line_items"] = del_lines_res.rowcount or 0
        del_inv_res = await session.execute(
            delete(InvoiceRow).where(
                InvoiceRow.tenant_id == active_tenant,
                InvoiceRow.id.in_(orphan_invoice_ids),
            )
        )
        purged_counts["invoices"] = del_inv_res.rowcount or 0
    else:
        purged_counts["invoice_line_items"] = 0
        purged_counts["invoices"] = 0

    # Delete PO line items & POs
    if orphan_po_ids:
        del_po_lines_res = await session.execute(
            delete(POLineItemRow).where(
                POLineItemRow.tenant_id == active_tenant,
                POLineItemRow.po_id.in_(orphan_po_ids),
            )
        )
        purged_counts["po_line_items"] = del_po_lines_res.rowcount or 0
        del_po_res = await session.execute(
            delete(PurchaseOrderRow).where(
                PurchaseOrderRow.tenant_id == active_tenant,
                PurchaseOrderRow.id.in_(orphan_po_ids),
            )
        )
        purged_counts["purchase_orders"] = del_po_res.rowcount or 0
    else:
        purged_counts["po_line_items"] = 0
        purged_counts["purchase_orders"] = 0

    # Delete contract terms & versions
    if orphan_version_ids:
        del_terms_res = await session.execute(
            delete(ContractTermRow).where(
                ContractTermRow.tenant_id == active_tenant,
                ContractTermRow.contract_version_id.in_(orphan_version_ids),
            )
        )
        purged_counts["contract_terms"] = del_terms_res.rowcount or 0
        del_vers_res = await session.execute(
            delete(ContractVersionRow).where(
                ContractVersionRow.tenant_id == active_tenant,
                ContractVersionRow.id.in_(orphan_version_ids),
            )
        )
        purged_counts["contract_versions"] = del_vers_res.rowcount or 0
    else:
        purged_counts["contract_terms"] = 0
        purged_counts["contract_versions"] = 0

    # Delete orphan contracts & contract lines
    if orphan_contract_ids:
        del_clines_res = await session.execute(
            delete(ContractLineRow).where(
                ContractLineRow.tenant_id == active_tenant,
                ContractLineRow.contract_id.in_(orphan_contract_ids),
            )
        )
        purged_counts["contract_lines"] = del_clines_res.rowcount or 0
        del_cnt_res = await session.execute(
            delete(ContractRow).where(
                ContractRow.tenant_id == active_tenant,
                ContractRow.id.in_(orphan_contract_ids),
            )
        )
        purged_counts["contracts"] = del_cnt_res.rowcount or 0
    else:
        purged_counts["contract_lines"] = 0
        purged_counts["contracts"] = 0

    await session.commit()
    logger.info("orphan_records_purged", tenant_id=active_tenant, purged=purged_counts)
    return PurgeOrphansResponse(status="ok", tenant_id=active_tenant, purged=purged_counts)
