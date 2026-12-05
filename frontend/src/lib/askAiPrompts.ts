/** Suggested procurement questions for Ask AI. */

export interface PromptPresetItem {
  id: string;
  category: 'Spend' | 'Contracts' | 'Invoices' | 'Licenses' | 'Maverick' | 'Vendor 360' | 'Cross-Domain';
  prompt: string;
  label: string;
  description: string;
}

export const PRD_PROMPT_PRESETS: PromptPresetItem[] = [
  // Spend
  {
    id: 'spend-quarter',
    category: 'Spend',
    prompt: 'How much did we spend on SaaS last quarter?',
    label: 'Last Quarter Spend',
    description: 'Deterministic total across approved AP ledger and card transactions',
  },
  {
    id: 'spend-top',
    category: 'Spend',
    prompt: 'What are our top vendors by spend?',
    label: 'Top Vendors by Spend',
    description: 'Ranked annual and quarterly spend breakdown by vendor',
  },
  {
    id: 'spend-increase',
    category: 'Spend',
    prompt: 'Which vendors increased their spend by more than 20%?',
    label: 'Spend Increases > 20%',
    description: 'YoY spend growth anomalies and price jump detection',
  },
  {
    id: 'spend-unmanaged',
    category: 'Spend',
    prompt: 'Which employees have recurring unmanaged SaaS subscriptions?',
    label: 'Recurring Card Subscriptions',
    description: 'Corporate card transactions flagged for recurring shadow software',
  },

  // Contracts
  {
    id: 'contracts-renewals-90d',
    category: 'Contracts',
    prompt: 'Which contracts renew in the next 90 days?',
    label: 'Renewals Next 90 Days',
    description: 'Contract terms, notice deadlines, and auto-renew status',
  },
  {
    id: 'contracts-auto-renew',
    category: 'Contracts',
    prompt: 'Which vendors have automatic renewal?',
    label: 'Auto-Renewal Clauses',
    description: 'Clauses with automatic evergreen rollover and notice windows',
  },
  {
    id: 'contracts-escalation',
    category: 'Contracts',
    prompt: 'What are the price escalation clauses?',
    label: 'Price Escalation Caps',
    description: 'Extracted contractual price increase caps vs actual billed amounts',
  },
  {
    id: 'contracts-notice',
    category: 'Contracts',
    prompt: 'What is the termination notice period for Datadog?',
    label: 'Datadog Termination Notice',
    description: 'Notice deadlines, required written notice period, and cancellation terms',
  },

  // Invoices & Exceptions
  {
    id: 'invoices-exceptions',
    category: 'Invoices',
    prompt: 'Which invoices have reconciliation exceptions?',
    label: 'Reconciliation Exceptions',
    description: 'Deterministic 3-way match failures against contracted rate cards',
  },
  {
    id: 'invoices-why-flagged',
    category: 'Invoices',
    prompt: 'Why was this invoice flagged?',
    label: 'Invoice Flag Deep-Dive',
    description: 'Line item unit price variance, uncontracted SKUs, and rate card drift',
  },
  {
    id: 'invoices-discrepancies-total',
    category: 'Invoices',
    prompt: 'What is the total value of invoice discrepancies this quarter?',
    label: 'Discrepancies Total',
    description: 'Total variance amount identified and recoverable savings',
  },

  // Licenses & Forecast
  {
    id: 'licenses-unused',
    category: 'Licenses',
    prompt: 'How many unused Salesforce licenses do we have?',
    label: 'Unused Salesforce Licenses',
    description: 'Active contracted tier vs Okta 30/60/90-day login activity',
  },
  {
    id: 'licenses-commit-forecast',
    category: 'Licenses',
    prompt: 'How many seats should we commit to at renewal?',
    label: 'Seat Commitment Forecast',
    description: 'ML churn projection and optimal seat commitment recommendation',
  },
  {
    id: 'licenses-low-utilization',
    category: 'Licenses',
    prompt: 'Which SaaS applications have the lowest utilization?',
    label: 'Lowest Utilization Apps',
    description: 'Zombie licenses and underutilized enterprise SaaS portfolios',
  },

  // Maverick & Overlap
  {
    id: 'maverick-detected',
    category: 'Maverick',
    prompt: 'Which unmanaged SaaS tools were detected this month?',
    label: 'Unmanaged SaaS Detected',
    description: 'Ramp corporate card ingestion and shadow software discovery',
  },
  {
    id: 'maverick-overlap',
    category: 'Maverick',
    prompt: 'Which unapproved tools appear to overlap with existing enterprise software?',
    label: 'Semantic Software Overlap',
    description: 'Embedding similarity between unmanaged tools and enterprise contracts',
  },
  {
    id: 'maverick-dept-spend',
    category: 'Maverick',
    prompt: 'Which departments have the highest unmanaged SaaS spend?',
    label: 'Maverick Spend by Dept',
    description: 'Engineering, Marketing, and Sales unmanaged card breakdown',
  },

  // Vendor 360
  {
    id: 'vendor-360-adobe',
    category: 'Vendor 360',
    prompt: 'Give me a complete overview of Adobe.',
    label: 'Adobe 360 Overview',
    description: 'Commercial terms, spend, unused licenses, and pre-renewal checklist',
  },
  {
    id: 'vendor-360-datadog',
    category: 'Vendor 360',
    prompt: 'What should procurement investigate before renewal?',
    label: 'Pre-Renewal Checklist',
    description: 'Flagged invoice variances, consumption spikes, and leverage points',
  },

  // Cross-Domain Reasoning
  {
    id: 'cross-domain-why-up',
    category: 'Cross-Domain',
    prompt: 'Why did our SaaS spend increase this quarter?',
    label: 'Why Did Spend Increase?',
    description: 'Cross-domain synthesis: SQL + Card Ingestion + Maverick + Okta + Contracts',
  },
  {
    id: 'cross-domain-renewals-underutilized',
    category: 'Cross-Domain',
    prompt: 'Which upcoming renewals have low Okta license utilization?',
    label: 'Renewals vs Inactive Seats',
    description: 'Correlate 90-day renewal deadlines with inactive seat telemetry to downscope licenses',
  },
  {
    id: 'cross-domain-shadow-saas-audit',
    category: 'Cross-Domain',
    prompt: 'Identify unmanaged corporate card spend that duplicates existing enterprise contracts.',
    label: 'Shadow SaaS vs Rate Cards',
    description: 'Cross-correlate Ramp employee card expenses against existing enterprise MSA discounts',
  },
];
