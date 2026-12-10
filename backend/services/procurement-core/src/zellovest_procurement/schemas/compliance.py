"""AP Audit & Compliance Reconciliation Schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class APAuditKPIsResponse(BaseModel):
    """Aggregate KPIs for AP Audit & Reconciliation dashboard."""

    total_invoiced_amount: float = Field(..., description="Total billed across all scanned invoices")
    flagged_discrepancy_amount: float = Field(..., description="Total discrepancy amount queued for review")
    total_invoices_count: int = Field(..., description="Total number of invoices evaluated")
    clean_invoices_count: int = Field(..., description="Number of compliant invoices with 0 exceptions")
    exception_invoices_count: int = Field(..., description="Number of invoices flagged with discrepancies")
    audited_invoices_count: int = Field(default=0, description="Invoices with a completed audit run")
    unreconciled_invoices_count: int = Field(default=0, description="Number of invoices not yet reconciled against contracts")
    needs_review_invoices_count: int = Field(default=0, description="Audits waiting for reviewer mapping or interpretation")
    blocked_invoices_count: int = Field(default=0, description="Audits blocked by missing source data or terms")
    failed_audits_count: int = Field(default=0, description="Audits that failed and need retry or investigation")
    clean_rate_pct: float = Field(..., description="Percentage of compliant invoices among audited")


class LineItemComparisonItem(BaseModel):
    """Line-by-line rate comparison between billed invoice and contracted schedule."""

    id: str
    line_number: int
    product_code: str | None = None
    description: str
    billed_unit_price: float
    contracted_unit_price: float
    billed_quantity: float
    tier_min_quantity: float | None = None
    tier_max_quantity: float | None = None
    variance_amount: float
    extended_variance_amount: float | None = None
    measurement_variance: float | None = None
    variance_unit: str | None = None
    variance_pct: float | None = None
    rule: str
    explanation: str


class ReconciliationExceptionItem(BaseModel):
    """Reconciliation exception record for dashboard presentation."""

    id: UUID
    invoice_id: UUID
    invoice_number: str
    vendor_id: UUID
    vendor_name: str
    invoice_date: str
    due_date: str | None = None
    total_amount: float
    currency: str = "USD"
    discrepancy_amount: float | None = None
    measurement_variance: float | None = None
    variance_unit: str | None = None
    primary_rule: str
    rule_label: str
    severity: str
    status: str
    contract_id: UUID | None = None
    contract_number: str | None = None
    contract_title: str | None = None
    po_number: str | None = None
    detected_at: datetime
    investigation_reason: str
    line_items_comparison: list[LineItemComparisonItem] = Field(default_factory=list)


class ReconciliationExceptionListResponse(BaseModel):
    """Paginated list of reconciliation exceptions."""

    items: list[ReconciliationExceptionItem]
    total: int
    page: int
    page_size: int


class UpdateExceptionStatusRequest(BaseModel):
    """Request payload to transition reconciliation exception status."""

    status: str = Field(..., description="New status: open, acknowledged, resolved, or dismissed")


class ReconcileInvoiceResponse(BaseModel):
    """Response returned upon triggering deterministic reconciliation."""

    tenant_id: str
    invoice_id: str
    status: str
    contract_id: str | None = None
    exception_count: int = 0
    total_discrepancy_amount: float = 0.0
    review_reason: str | None = None


class InvoiceTermMappingItem(BaseModel):
    """Reviewer-selected contract term and optional PO line for one invoice line."""

    invoice_line_id: UUID
    contract_term_id: UUID
    po_line_id: UUID | None = None


class InvoiceTermMappingRequest(BaseModel):
    """Explicit, auditable invoice-to-contract line mapping."""

    contract_id: UUID
    po_id: UUID | None = None
    line_mappings: list[InvoiceTermMappingItem] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_invoice_lines(self) -> "InvoiceTermMappingRequest":
        """Reject multiple term selections for one invoice line."""
        line_ids = [mapping.invoice_line_id for mapping in self.line_mappings]
        if len(line_ids) != len(set(line_ids)):
            raise ValueError("Each invoice line may have only one selected contract term.")
        return self


class InvoiceTermCandidate(BaseModel):
    """Effective contract term offered in a reviewer mapping flow."""

    term_id: UUID
    line_no: int
    product_code: str | None = None
    description: str | None = None
    unit_price: float
    currency: str
    qty_min: float | None = None
    qty_max: float | None = None
    discount_pct: float | None = None
    effective_from: str
    effective_to: str | None = None


class InvoicePOLineCandidate(BaseModel):
    """Purchase-order line offered as a three-way match candidate."""

    id: UUID
    line_no: int
    product_code: str | None = None
    description: str
    quantity: float
    unit_price: float
    total: float


class InvoicePOCandidate(BaseModel):
    """Purchase order and its line items offered for invoice mapping."""

    id: UUID
    po_number: str
    contract_id: UUID | None = None
    currency: str
    total_amount: float
    line_items: list[InvoicePOLineCandidate] = Field(default_factory=list)


class InvoiceContractCandidate(BaseModel):
    """Contract and effective terms that can govern an invoice."""

    contract_id: UUID
    contract_number: str
    title: str | None = None
    terms: list[InvoiceTermCandidate]


class InvoiceTermCandidatesResponse(BaseModel):
    """Candidate contract terms for one point-in-time invoice review."""

    invoice_id: UUID
    invoice_date: str
    lines: list[dict[str, Any]]
    contracts: list[InvoiceContractCandidate]
    purchase_orders: list[InvoicePOCandidate] = Field(default_factory=list)
    selected_po_id: UUID | None = None
    selected_contract_id: UUID | None = None
    selected_mappings: dict[str, str] = Field(default_factory=dict)
    selected_po_line_mappings: dict[str, str] = Field(default_factory=dict)


class InvoiceTermMappingResponse(BaseModel):
    """Result of recording a reviewer mapping and queuing a new audit."""

    invoice_id: UUID
    contract_id: UUID
    reconciliation_status: str
    task_id: str | None = None


class PurgeOrphansResponse(BaseModel):
    """Response returned upon purging orphaned ledger records."""

    status: str
    tenant_id: str
    purged: dict[str, int]
