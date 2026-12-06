"""Helpers for current AP audit findings and cash recovery attribution."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from zellovest_shared.db.intelligence import ReconciliationException
from zellovest_shared.db.transact import Invoice
from zellovest_shared.pricing import (
    RECOVERABLE_RULE_VALUES,
    monetary_recoverable_exposure,
)


def is_current_exception(invoice: Invoice, exception: ReconciliationException) -> bool:
    """Return whether an exception belongs to the invoice's displayed audit."""
    if invoice.current_reconciliation_run_id is None:
        return exception.audit_run_id is None
    return exception.audit_run_id == invoice.current_reconciliation_run_id


async def current_audit_recovery(
    session: AsyncSession,
    *,
    tenant_id: str,
    invoice: Invoice,
    trigger_exception: ReconciliationException,
) -> tuple[UUID, Decimal] | None:
    """Return one net positive recovery amount for the current audit run.

    The triggering finding must be a positive supported monetary finding.
    Exposure is then netted over all supported findings in the same run so
    subtotal and invoice-total checks cannot stage the same cash twice.
    """
    rule_value = getattr(trigger_exception.rule_type, "value", trigger_exception.rule_type)
    if (
        rule_value not in RECOVERABLE_RULE_VALUES
        or trigger_exception.variance_amount is None
        or Decimal(str(trigger_exception.variance_amount)) <= 0
        or not is_current_exception(invoice, trigger_exception)
    ):
        return None

    query = select(ReconciliationException).where(
        ReconciliationException.tenant_id == tenant_id,
        ReconciliationException.invoice_id == invoice.id,
    )
    if invoice.current_reconciliation_run_id is None:
        query = query.where(ReconciliationException.audit_run_id.is_(None))
        source_id = invoice.id
    else:
        query = query.where(
            ReconciliationException.audit_run_id == invoice.current_reconciliation_run_id
        )
        source_id = invoice.current_reconciliation_run_id

    findings = (await session.scalars(query)).all()
    exposure = monetary_recoverable_exposure(
        (finding.rule_type, finding.variance_amount) for finding in findings
    )
    return (source_id, exposure) if exposure > Decimal("0") else None
