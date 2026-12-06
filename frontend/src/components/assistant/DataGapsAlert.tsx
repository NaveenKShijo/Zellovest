'use client';

import React from 'react';
import { DataGap } from '@/types/askAi';

interface DataGapsAlertProps {
  dataGaps?: DataGap[];
  confirmedZeros?: string[];
}

/**
 * DataGapsAlert: Rigorously distinguishes Unavailable Data from Confirmed Zero
 * per PRD 25.8 & Module M8 evidence-first principles.
 *
 * In commercial procurement, "no unmanaged spend detected" (verified zero)
 * is fundamentally different from "Ramp API connector is offline" (unavailable data).
 */
export const DataGapsAlert: React.FC<DataGapsAlertProps> = ({ dataGaps = [], confirmedZeros = [] }) => {
  if (dataGaps.length === 0 && confirmedZeros.length === 0) return null;

  return (
    <div style={{ marginTop: '12px', display: 'flex', flexDirection: 'column', gap: '8px' }}>
      {/* 1. Confirmed Zero Notices (Verified absence of anomalies) */}
      {confirmedZeros.map((msg, idx) => (
        <div
          key={`zero-${idx}`}
          style={{
            display: 'flex',
            alignItems: 'flex-start',
            gap: '9px',
            padding: '8px 12px',
            borderRadius: '8px',
            backgroundColor: '#f1f8f3',
            border: '1px solid #cce5d4',
            color: '#1b5e20',
            fontSize: '12px',
          }}
        >
          <span style={{ fontSize: '14px', flexShrink: 0 }}>✓</span>
          <div>
                <span style={{ fontWeight: 700, marginRight: '4px' }}>Confirmed:</span>
            <span>{msg}</span>
          </div>
        </div>
      ))}

      {/* 2. Unavailable Data Gaps (Explicitly flagged missing integrations/data) */}
      {dataGaps.map((gap, idx) => {
        const isTransient = gap.retryable ||
          ['timeout', 'unavailable', 'integration_unavailable', 'circuit_open'].includes(gap.code);
        let title = 'Some details are unavailable';
        if (gap.code === 'index_pending') title = 'Documents being prepared';
        else if (gap.code === 'partial_results') title = 'Some details are missing';
        else if (isTransient) title = 'Source Temporarily Unavailable';
        else if (gap.code === 'no_matches') title = 'No supporting passages found';
        const toolLabel = getToolLabel(gap.tool);
        const message = getGapMessage(gap);
        return (
          <div
            key={`gap-${idx}`}
            style={{
              display: 'flex',
              alignItems: 'flex-start',
              gap: '10px',
              padding: '10px 13px',
              borderRadius: '8px',
              backgroundColor: '#fff8e6',
              border: '1px solid #fedc96',
              color: '#8c5800',
              fontSize: '12px',
            }}
          >
            <span style={{ fontSize: '15px', flexShrink: 0, marginTop: '-1px' }}>⚠</span>
            <div style={{ flex: 1 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '3px' }}>
                <span
                  style={{
                    fontWeight: 750,
                    fontSize: '11px',
                    textTransform: 'uppercase',
                    letterSpacing: '0.04em',
                    color: '#9e5200',
                  }}
                >
                  {title}
                </span>
                {toolLabel && (
                  <span
                    style={{
                      fontSize: '10.5px',
                      backgroundColor: '#faebd0',
                      padding: '1px 5px',
                      borderRadius: '4px',
                    }}
                  >
                    {toolLabel}
                  </span>
                )}
              </div>
              <p style={{ margin: 0, lineHeight: 1.5, color: '#68450c' }}>{message}</p>
            </div>
          </div>
        );
      })}
    </div>
  );
};

/** Map internal retrieval tools to labels procurement users understand. */
function getToolLabel(tool?: string | null): string | null {
  if (!tool) return null;
  const labels: Record<string, string> = {
    calculate_spend: 'Spend analysis',
    find_renewals: 'Renewal records',
    get_license_usage: 'License usage',
    get_vendor: 'Vendor profile',
    get_vendor_spend: 'Vendor spend',
    search_contracts: 'Contract search',
    search_documents: 'Document search',
    search_invoices: 'Invoice search',
  };
  return labels[tool] || tool.replace(/_/g, ' ');
}

/** Keep older persisted infrastructure messages readable after deployments. */
function getGapMessage(gap: DataGap): string {
  if (gap.code === 'index_pending') return gap.message;
  const isTransient = gap.retryable ||
    ['timeout', 'unavailable', 'integration_unavailable', 'circuit_open'].includes(gap.code);
  if (isTransient && gap.tool === 'search_documents') {
    return "Procurement document search is temporarily unavailable, so I couldn't verify the requested details. Please retry shortly.";
  }
  if (isTransient && gap.tool === 'search_contracts') {
    return "Contract search is temporarily unavailable, so I couldn't verify the requested terms. Please retry shortly.";
  }
  if (gap.message.toLowerCase().includes('document index is temporarily unavailable')) {
    return "Procurement document search is temporarily unavailable, so I couldn't verify the requested details. Please retry shortly.";
  }
  return gap.message;
}
