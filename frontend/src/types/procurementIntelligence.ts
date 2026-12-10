// ---------------------------------------------------------------------------
// Procurement Intelligence & Negotiation Types
// ---------------------------------------------------------------------------

// Urgency countdown badge for renewal timelines
export type RenewalBadgeUrgency = '30d' | '60d' | '90d' | '120d' | 'future';

// 1. AP Audit & Continuous Pre-Payment Reconciliation
export interface APAuditKPIs {
  totalInvoicedAmount: number;
  flaggedDiscrepancyAmount: number;
  totalInvoicesCount: number;
  cleanInvoicesCount: number;
  exceptionInvoicesCount: number;
  auditedInvoicesCount?: number;
  unreconciledInvoicesCount: number;
  needsReviewInvoicesCount?: number;
  blockedInvoicesCount?: number;
  failedAuditsCount?: number;
  cleanRatePct: number;
}

export type ExceptionRuleType =
  | 'price'
  | 'quantity'
  | 'date'
  | 'discount'
  | 'tax'
  | 'freight'
  | 'payment_term'
  | 'missing_po'
  | 'po_line'
  | 'line_amount'
  | 'subtotal'
  | 'invoice_total';

export type AuditExceptionStatus = 'open' | 'acknowledged' | 'resolved' | 'dismissed';

export type ExceptionType =
  | 'RATE_VARIANCE'
  | 'DUPLICATE_INVOICE'
  | 'MISSING_CONTRACT'
  | 'UNAUTHORIZED_SPEND'
  | 'QUANTITY_MISMATCH'
  | 'PAYMENT_TERMS_DISCREPANCY';

export type ExceptionSeverity = 'LOW' | 'MEDIUM' | 'HIGH' | 'CRITICAL';

export interface ReconciliationLineItem {
  id: string;
  lineNumber: number;
  productCode?: string | null;
  description: string;
  billedUnitPrice: number;
  contractedUnitPrice: number;
  billedQuantity: number;
  tierMinQuantity?: number | null;
  tierMaxQuantity?: number | null;
  varianceAmount: number;
  extendedVarianceAmount?: number;
  measurementVariance?: number | null;
  varianceUnit?: string | null;
  variancePct?: number | null;
  rule: ExceptionRuleType;
  explanation: string;
}

export interface ReconciliationItem {
  id: string;
  invoiceId: string;
  invoiceNumber: string;
  vendorId: string;
  vendorName: string;
  invoiceDate: string;
  dueDate?: string | null;
  totalAmount: number;
  currency: string;
  discrepancyAmount: number;
  measurementVariance?: number | null;
  varianceUnit?: string | null;
  primaryRule: ExceptionRuleType;
  ruleLabel: string;
  severity: string;
  status: AuditExceptionStatus;
  contractId?: string | null;
  contractNumber?: string | null;
  contractTitle?: string | null;
  poNumber?: string | null;
  poId?: string | null;
  detectedAt: string;
  resolvedAt?: string | null;
  investigationReason: string;
  lineItemsComparison: ReconciliationLineItem[];
}

// 2. Off-Contract & Maverick Spend Intelligence
export interface MaverickSpendKPIs {
  maverick_spend_total: number;
  maverick_transaction_count: number;
  active_card_purchases_count: number;
  shadow_it_vendors_count: number;
}

export interface MaverickAlertItem {
  id: string;
  card_transaction_id: string;
  vendor_id?: string | null;
  merchant_name: string;
  category: string;
  amount: number;
  transaction_date: string;
  cardholder_name: string;
  department: string;
  is_shadow_it: boolean;
  has_contract: boolean;
  risk_score: number;
  potential_savings_amount: number;
  status: 'FLAGGED' | 'RESOLVED' | 'APPROVED';
}

// 3. SaaS Utilization & Predictive Seat Forecasting
export interface PersistedSeatForecast {
  id: string;
  vendor_id: string;
  vendor_name: string;
  department: string | null;
  forecast_date: string;
  created_at: string;
  current_seats: number;
  recommended_seats: number;
  confidence: number | string | null;
  shelfware_amount: number | string | null;
  trueup_risk_amount: number | string | null;
  savings_estimate: number | string | null;
  model_version: string | null;
  data_quality: string;
  method: string;
  forecast_confidence_tier: string;
  retention_curve: {
    horizon_days?: number;
    expected_demand?: number;
    expected_shelfware_seats?: number;
    expected_trueup_seats?: number;
    okta_login_coverage?: number | null;
    missing_feeds?: string[];
    fallback_reason?: string;
    departments?: Array<{ department: string; survival_probability: number; expected_retained_seats: number; confidence_intervals: Array<{ level: number; lower_seats: number; upper_seats: number }> }>;
  } | null;
}
export interface SaaSSeatForecast {
  month: string;
  actual_active_seats: number | null;
  predicted_active_seats: number;
  lower_bound: number;
  upper_bound: number;
  allocated_seats: number;
  contracted_min_commitment: number;
}

export interface SaaSUtilizationItem {
  vendor_id: string;
  vendor_name: string;
  app_name: string;
  icon_url?: string;
  purchased_seats: number;
  active_seats_30d: number;
  inactive_seats_30d: number;
  inactive_seats_60d: number;
  inactive_seats_90d: number;
  utilizationRatePct: number;
  seat_cost_monthly: number;
  annual_waste_spend: number;
  license_tier: string;
  forecast: SaaSSeatForecast[];
  recommended_downsize_seats: number;
  recommended_renewal_seats: number;
}

// 4. Commercial Renewal Intelligence & Negotiation Agent
export interface UpcomingRenewal {
  id: string;
  contractId: string;
  contractNumber: string;
  vendorId: string;
  vendorName: string;
  productName: string;
  annualSpend: number | null;
  spendYoYPct: number | null;
  renewalDate: string;
  daysUntilRenewal: number;
  badge: RenewalBadgeUrgency;
  autoRenew: boolean;
  noticePeriodDays: number | null;
  noticeDeadlineDate: string | null;
  daysUntilNoticeDeadline: number | null;
  isNoticeWindowActive: boolean;
  utilizationPct?: number | null;
  assignedOwner: string;
  status: 'unreviewed' | 'investigating' | 'agent_preparing' | 'negotiation_ready' | 'renewed';
  keyLeveragePoints: string[];
}

export interface RawUpcomingRenewalResponse {
  id: string;
  contract_id: string;
  contract_number: string;
  vendor_id: string;
  vendor_name: string;
  product_name: string;
  annual_spend: number | null;
  spend_yoy_pct: number | null;
  renewal_date: string;
  days_until_renewal: number;
  badge: RenewalBadgeUrgency;
  auto_renew: boolean;
  notice_period_days: number | null;
  notice_deadline_date: string | null;
  days_until_notice_deadline: number | null;
  is_notice_window_active: boolean;
  utilization_pct: number;
  assigned_owner: string;
  status: 'unreviewed' | 'investigating' | 'agent_preparing' | 'negotiation_ready' | 'renewed';
  key_leverage_points: string[];
}

export interface ClauseCitation {
  clause_type: string;
  summary: string;
  document_id?: string | null;
  filename?: string | null;
  page?: number | null;
  section?: string | null;
  verbatim_excerpt?: string | null;
}

export interface NegotiationBriefResponse {
  vendor_id: string;
  vendor_name: string;
  current_spend: number;
  contract_terms: Record<string, unknown>;
  utilization_data: Record<string, unknown>;
  leverage_points: string[];
  recommended_actions: string[];
  talking_points: string[];
  risk_factors: string[];
  contractual_clauses: ClauseCitation[];
  executive_summary?: string;
  clause_citations?: ClauseCitation[];
  generated_at: string;
  cacheable?: boolean;
}

/**
 * Commercial indicators assembled by the Renewal Agent before a negotiation.
 * The API intentionally keeps this distinct from the narrative brief so the UI
 * can display the structured indicators alongside the narrative brief.
 */
export interface RenewalPreparationResponse {
  vendor_id: string;
  vendor_name: string;
  current_annual_spend: number;
  renewal_date: string;
  notice_period_days: number;
  auto_renewal: boolean;
  utilization_rate: number;
  unused_licenses: number;
  potential_savings: number;
  contract_constraints: string[];
  negotiation_levers: string[];
  generated_at: string;
}

export interface RenewalReminderRequest {
  contract_id: string;
  vendor_id: string;
  remind_days_before_notice?: number;
  notes?: string;
}

export interface RenewalReminderResponse {
  reminder_id: string;
  contract_id: string;
  vendor_name: string;
  notice_deadline_date: string;
  remind_date: string;
  days_until_notice: number;
  status: string;
  message: string;
}

export interface RenewalReminderItem {
  id: string;
  contract_id: string;
  contract_number: string;
  vendor_name: string;
  remind_date: string;
  notice_deadline_date: string;
  days_until_notice: number;
  status: string;
  urgency: string;
}

// 5. Unified Pre-Computed Decision Packets & In-App Workflows
export type DecisionPacketType = 'ap_investigation' | 'renewal_dossier' | 'maverick_review';
export type DecisionPacketStatus = 'pending_review' | 'actioned' | 'dismissed';

export interface DecisionPacketCitation {
  tool?: string;
  source_id?: string | null;
  document_id?: string | null;
  page?: number | null;
  section?: string | null;
  excerpt?: string | null;
}

export interface DecisionPacketFinding {
  statement: string;
  citations?: DecisionPacketCitation[];
}

export interface DecisionPacketItem {
  id: string;
  tenant_id: string;
  packet_type: DecisionPacketType | string;
  entity_type: string;
  entity_id: string;
  vendor_id?: string | null;
  title: string;
  summary: string;
  recommended_action?: string | null;
  financial_impact?: number | null;
  currency: string;
  urgency_date?: string | null;
  source_hash: string;
  payload: {
    summary?: string;
    confirmed_facts?: DecisionPacketFinding[];
    calculated_values?: DecisionPacketFinding[];
    possible_explanations?: DecisionPacketFinding[];
    needs_human_review?: DecisionPacketFinding[];
    citations?: DecisionPacketCitation[];
    vendor_name?: string;
    contract_number?: string;
    invoice_number?: string;
    rule_type?: string;
    severity?: string;
    days_until_notice_deadline?: number;
    merchant_name?: string;
    monthly_amount?: number;
    annual_run_rate?: number;
    employee_name?: string;
    department?: string;
    overlap_score?: number;
    approved_alternative?: string | null;
    approved_vendor_name?: string | null;
    prep?: RenewalPreparationResponse;
    brief?: NegotiationBriefResponse;
    [key: string]: unknown;
  };
  status: DecisionPacketStatus | string;
  actioned_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface DecisionFeedSummary {
  pending_count: number;
  total_financial_impact: number;
  ap_count: number;
  renewal_count: number;
  maverick_count: number;
  documents_review_needed: number;
  unreconciled_invoices_count: number;
  active_workflows_count: number;
  potential_savings_total: number;
  last_sync_at?: string | null;
}

export interface DecisionFeedResponse {
  items: DecisionPacketItem[];
  summary: DecisionFeedSummary;
}

export interface DecisionPacketActionResponse {
  packet: DecisionPacketItem;
  workflow_id?: string | null;
  savings_entry_id?: string | null;
  message: string;
}

export interface DecisionFeedRefreshResponse {
  tenant_id: string;
  ap_investigation: number;
  renewal_dossier: number;
  maverick_review: number;
}

export interface WorkflowItem {
  id: string;
  tenant_id: string;
  workflow_type: string;
  title: string;
  description?: string | null;
  status: string;
  reference_id?: string | null;
  reference_type?: string | null;
  assignee_id?: string | null;
  current_step: number;
  total_steps: number;
  metadata?: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
  completed_at?: string | null;
}
