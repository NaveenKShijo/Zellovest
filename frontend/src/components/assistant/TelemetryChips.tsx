'use client';

import React from 'react';
import { DataGap, ToolCall } from '@/types/askAi';

interface TelemetryChipsProps {
  intent?: string | null;
  toolCalls?: ToolCall[];
  dataGaps?: DataGap[];
  isStreaming?: boolean;
  streamingStage?: string | null;
  processingTimeMs?: number;
}

/**
 * TelemetryChips: Visualizes live MCP execution pipeline & server boundaries
 *
 * Exposes MCP Server 1 (Procurement Intel), MCP Server 2 (Document Knowledge),
 * and MCP Server 3 (External Actions) activity per PRD #25 architecture.
 */
export const TelemetryChips: React.FC<TelemetryChipsProps> = ({
  intent,
  toolCalls = [],
  dataGaps = [],
  isStreaming,
  streamingStage,
  processingTimeMs,
}) => {
  if (!intent && toolCalls.length === 0 && !isStreaming) return null;

  const hasFailures = toolCalls.some((call) => !call.success);
  const hasSuccessfulCalls = toolCalls.some((call) => call.success);
  const isUnavailable = dataGaps.some((gap) => {
    const transientCodes = ['timeout', 'unavailable', 'integration_unavailable', 'circuit_open'];
    return gap.retryable || transientCodes.includes(gap.code);
  });
  let statusLabel = 'Completed';
  if (hasFailures || isUnavailable) {
    if (hasSuccessfulCalls) statusLabel = 'Partial result';
    else if (isUnavailable) statusLabel = 'Source unavailable';
    else statusLabel = 'Could not verify';
  }
  const statusColor = statusLabel === 'Completed' ? '#2e7d32' : '#8c5800';
  const statusBackground = statusLabel === 'Completed' ? '#e8f5e9' : '#fff8e6';

  return (
    <div
      style={{
        display: 'flex',
        alignItems: 'center',
        flexWrap: 'wrap',
        gap: '6px',
        margin: '8px 0 12px',
        padding: '6px 10px',
        borderRadius: '8px',
        backgroundColor: '#faf7fa',
        border: '1px solid #eee7f0',
        fontSize: '11px',
      }}
    >
      {/* Live Stage or Completed Badge */}
      {isStreaming ? (
        <span
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: '5px',
            padding: '2px 7px',
            borderRadius: '999px',
            backgroundColor: '#f3e8ef',
            color: 'var(--color-brand, #8a526f)',
            fontWeight: 750,
          }}
        >
          <span
            style={{
              width: '6px',
              height: '6px',
              borderRadius: '50%',
              backgroundColor: 'var(--color-brand, #8a526f)',
              animation: 'pulse 1s infinite',
            }}
          />
          <span>{streamingStage === 'synthesizing' ? 'Preparing your answer…' : 'Reviewing records…'}</span>
        </span>
      ) : (
        <span
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: '4px',
            padding: '2px 7px',
            borderRadius: '999px',
            backgroundColor: statusBackground,
            color: statusColor,
            fontWeight: 750,
          }}
        >
          <span>{statusLabel === 'Completed' ? '✓' : '⚠'}</span>
          <span>{statusLabel}</span>
        </span>
      )}

      {/* Latency */}
      {processingTimeMs !== undefined && (
        <span style={{ color: '#8d8794', marginLeft: 'auto', fontSize: '10.5px' }}>
          {(processingTimeMs / 1000).toFixed(2)}s elapsed
        </span>
      )}

    </div>
  );
};
