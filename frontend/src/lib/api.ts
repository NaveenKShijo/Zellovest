'use client';

import { useCallback, useMemo } from 'react';
import { useAuth } from '@/contexts/AuthContext';
import {
  Vendor,
  VendorListParams,
  VendorListResponse,
  Contract,
  ContractCandidatesResponse,
  ContractHistory,
  VendorContractLine,
  Invoice,
  CardTransaction,
  Document,
  DocumentListParams,
  DocumentListResponse,
  DocumentRecord,
  DocumentDetail,
  DocumentFileResponse,
  ContractReviewCommitRequest,
  ContractReviewCommitResponse,
  InvoiceReviewCommitRequest,
  InvoiceReviewCommitResponse,
  InvoiceTermCandidatesResponse,
  InvoiceTermMappingRequest,
  InvoiceTermMappingResponse,
  AskAIResponse,
  AskAIStreamEvent,
  ConversationListResponse,
  ConversationHistory,
  ActionPreviewResponse,
  ActionConfirmResponse,
  RAGSearchResponse,
  APAuditKPIs,
  ReconciliationItem,
  UpcomingRenewal,
  RawUpcomingRenewalResponse,
  NegotiationBriefResponse,
  PersistedSeatForecast,
  RenewalPreparationResponse,
  RenewalReminderRequest,
  RenewalReminderResponse,
  RenewalReminderItem,
  MaverickAlertItem,
  MaverickSpendKPIs,
  DecisionFeedResponse,
  DecisionPacketItem,
  DecisionPacketActionResponse,
  DecisionFeedRefreshResponse,
  WorkflowItem,
} from '@/types';

const API_BASE = process.env.NEXT_PUBLIC_API_BASE || '/api';

export interface SyntheticForecastLine {
  contract_id: string;
  contract_number: string;
  contract_line_id: string;
  vendor_name: string;
  product_name: string;
  renewal_date: string;
  days_until_renewal: number;
  forecast: { current_seats: number; recommended_seats: number; forecast_date: string; model_version: string; horizon_days: number } | null;
}

/**
 * Extract a human-readable message from a failed API response.
 *
 * FastAPI returns `detail` as a string for domain errors and as a list of
 * validation issues for 422s, so both shapes are flattened into one line.
 * Non-JSON bodies fall back to a generic message with the HTTP status.
 */
async function parseError(response: Response): Promise<string> {
  const requestId = response.headers.get('x-request-id');
  const includeRequestId = (message: string) =>
    response.status >= 500 && requestId
      ? `${message} (request ID: ${requestId})`
      : message;
  try {
    const error = (await response.json()) as { detail?: unknown; message?: unknown };
    if (Array.isArray(error.detail)) {
      const issues = error.detail
        .map((issue: { msg?: unknown }) => issue?.msg)
        .filter((msg): msg is string => typeof msg === 'string' && msg.length > 0);
      if (issues.length > 0) return includeRequestId(issues.join('; '));
    } else if (typeof error.detail === 'string' && error.detail) {
      return includeRequestId(error.detail);
    }
    if (typeof error.message === 'string' && error.message) {
      return includeRequestId(error.message);
    }
  } catch {
    // Non-JSON error body: fall through to the generic message.
  }
  return includeRequestId(`Request failed (HTTP ${response.status})`);
}

async function handleResponse<T>(response: Response): Promise<T> {
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return response.json() as Promise<T>;
}

export function useApi() {
  const { getValidAccessToken } = useAuth();

  /**
   * Fetch with automatic access-token refresh on 401.
   *
   * 1. Resolve a valid access token (refreshing silently if near expiry).
   * 2. Make the request.
   * 3. On 401, perform one refresh and retry exactly once — this covers
   *    the race where the token expired between the validity check and
   *    the request.
   */
  const request = useCallback(
    async <T>(endpoint: string, options: RequestInit = {}): Promise<T> => {
      const attempt = async (token: string | null): Promise<Response> => {
        const headers: HeadersInit = {
          'Content-Type': 'application/json',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
          ...options.headers,
        };
        return fetch(`${API_BASE}${endpoint}`, { ...options, headers });
      };

      const token = await getValidAccessToken();
      let response = await attempt(token);

      if (response.status === 401) {
        // Token expired mid-flight: refresh once and retry.
        const refreshed = await getValidAccessToken(true);
        if (refreshed && refreshed !== token) {
          response = await attempt(refreshed);
        }
      }

      return handleResponse<T>(response);
    },
    [getValidAccessToken]
  );

  const upload = useCallback(
    async <T>(
      endpoint: string,
      formData: FormData,
      onProgress?: (progress: number) => void
    ): Promise<T> => {
      return new Promise((resolve, reject) => {
        (async () => {
          const token = await getValidAccessToken();
          const xhr = new XMLHttpRequest();
          xhr.open('POST', `${API_BASE}${endpoint}`);
          if (token) {
            xhr.setRequestHeader('Authorization', `Bearer ${token}`);
          }
          xhr.upload.onprogress = (event) => {
            if (event.lengthComputable && onProgress) {
              onProgress(Math.round((event.loaded / event.total) * 100));
            }
          };
          xhr.onload = () => {
            if (xhr.status >= 200 && xhr.status < 300) {
              try {
                resolve(JSON.parse(xhr.responseText));
              } catch {
                resolve(undefined as T);
              }
            } else {
              try {
                const error = JSON.parse(xhr.responseText);
                reject(new Error(error.message || `Upload failed: ${xhr.status}`));
              } catch {
                reject(new Error(`Upload failed: ${xhr.status}`));
              }
            }
          };
          xhr.onerror = () => reject(new Error('Network error'));
          xhr.send(formData);
        })().catch(reject);
      });
    },
    [getValidAccessToken]
  );

  return useMemo(
    () => ({
    askAi: {
      ask: async (
        question: string,
        vendorId?: string,
        options?: { conversationId?: string; autoExecuteActions?: boolean }
      ): Promise<AskAIResponse> => request<AskAIResponse>('/agentic/ask-ai', {
        method: 'POST',
        body: JSON.stringify({
          question,
          context: { vendor_id: vendorId || null },
          conversation_id: options?.conversationId,
          auto_execute_actions: options?.autoExecuteActions ?? false,
        }),
      }),

      stream: async (
        question: string,
        options?: {
          vendorId?: string;
          vendorName?: string;
          contractId?: string;
          exceptionId?: string;
          agentAction?: string;
          conversationId?: string;
          autoExecuteActions?: boolean;
          resetSubject?: boolean;
        },
        onEvent?: (event: AskAIStreamEvent) => void,
        signal?: AbortSignal
      ): Promise<AskAIResponse> => {
        const send = (token: string | null) => fetch(`${API_BASE}/agentic/ask-ai/stream`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'text/event-stream',
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
          },
          body: JSON.stringify({
            question,
            context: {
              vendor_id: options?.vendorId || null,
              vendor_name: options?.vendorId ? options?.vendorName || null : null,
              ...(options?.contractId ? { contract_id: options.contractId } : {}),
              ...(options?.exceptionId ? { exception_id: options.exceptionId } : {}),
              ...(options?.agentAction ? { agent_action: options.agentAction } : {}),
              ...(options?.resetSubject ? { reset_subject: true } : {}),
            },
            conversation_id: options?.conversationId,
            auto_execute_actions: options?.autoExecuteActions ?? false,
          }),
          signal,
        });
        const token = await getValidAccessToken();
        let response = await send(token);
        if (response.status === 401) {
          const refreshed = await getValidAccessToken(true);
          if (refreshed && refreshed !== token) response = await send(refreshed);
        }
        if (!response.ok) throw new Error(await parseError(response));
        if (!response.body) throw new Error('The response stream is unavailable.');

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let finalResponse: AskAIResponse | null = null;
        const handleFrame = (frame: string) => {
          const data = frame.split(/\r?\n/)
            .filter((line) => line.startsWith('data:'))
            .map((line) => line.slice(5).trimStart()).join('\n');
          if (!data) return;
          let event: AskAIStreamEvent;
          try {
            event = JSON.parse(data) as AskAIStreamEvent;
          } catch {
            throw new Error('The response stream contained an invalid event.');
          }
          if (event.type === 'error') throw new Error(event.message);
          onEvent?.(event);
          if (event.type === 'complete') finalResponse = event;
        };
        try {
          while (true) {
            const { done, value } = await reader.read();
            buffer += decoder.decode(value, { stream: !done });
            const frames = buffer.split(/\r?\n\r?\n/);
            buffer = frames.pop() ?? '';
            frames.forEach(handleFrame);
            if (done) break;
          }
          if (buffer.trim()) handleFrame(buffer);
        } finally {
          reader.releaseLock();
        }
        if (!finalResponse) throw new Error('The response was interrupted before it completed.');
        return finalResponse;
      },

      listConversations: (page = 1, pageSize = 20): Promise<ConversationListResponse> =>
        request<ConversationListResponse>(
          `/agentic/ask-ai/conversations?page=${page}&page_size=${pageSize}`
        ),

      getConversation: (conversationId: string, offset = 0): Promise<ConversationHistory> =>
        request<ConversationHistory>(
          `/agentic/ask-ai/conversations/${encodeURIComponent(conversationId)}?offset=${offset}`
        ),

      previewAction: (toolName: string, arguments_: Record<string, unknown>): Promise<ActionPreviewResponse> =>
        request<ActionPreviewResponse>('/agentic/ask-ai/actions/preview', {
          method: 'POST', body: JSON.stringify({ tool_name: toolName, arguments: arguments_ }),
        }),

      confirmAction: (
        toolName: string,
        arguments_: Record<string, unknown>,
        options?: { idempotencyKey?: string; conversationId?: string; note?: string }
      ): Promise<ActionConfirmResponse> => request<ActionConfirmResponse>('/agentic/ask-ai/actions/confirm', {
        method: 'POST',
        body: JSON.stringify({
          tool_name: toolName, arguments: arguments_,
          idempotency_key: options?.idempotencyKey,
          conversation_id: options?.conversationId,
          confirmation_note: options?.note,
        }),
      }),
    },
    rag: {
      search: (params: {
        query: string;
        vendor_id?: string;
        document_type?: string;
        limit?: number;
      }) =>
        request<RAGSearchResponse>('/agentic/rag/search', {
          method: 'POST',
          body: JSON.stringify(params),
        }),
    },
    negotiation: {
      syntheticForecasts: (contractId?: string) => request<SyntheticForecastLine[]>(`/agentic/negotiation/synthetic-seat-forecasts${contractId ? `?contract_id=${encodeURIComponent(contractId)}` : ''}`),
      startSyntheticForecasts: (contractId?: string) => request<{ task_id: string; status: string }>(`/agentic/negotiation/synthetic-seat-forecasts${contractId ? `?contract_id=${encodeURIComponent(contractId)}` : ''}`, { method: 'POST' }),
      seatForecasts: () => request<PersistedSeatForecast[]>('/agentic/negotiation/seat-forecasts'),
      refreshSeatForecasts: () => request<{ task_id: string; status: string }>('/agentic/negotiation/seat-forecasts/refresh', { method: 'POST' }),
      seatForecastRefreshStatus: (taskId: string) => request<{ status: string; stage?: string; message?: string; forecasts_written?: number }>(`/agentic/negotiation/seat-forecasts/refresh/${encodeURIComponent(taskId)}`),
      briefSourceVersion: (vendorId: string) =>
        request<{ version: string }>(`/agentic/negotiation/brief/source-version?vendor_id=${encodeURIComponent(vendorId)}`),
      upcomingRenewals: async (params?: {
        days_ahead?: number;
        badge?: string;
        auto_renew_only?: boolean;
        search?: string;
      }): Promise<UpcomingRenewal[]> => {
        const searchParams = new URLSearchParams();
        if (params) {
          if (params.days_ahead) searchParams.set('days_ahead', String(params.days_ahead));
          if (params.badge && params.badge !== 'all') searchParams.set('badge', params.badge);
          if (params.auto_renew_only) searchParams.set('auto_renew_only', 'true');
          if (params.search) searchParams.set('search', params.search);
        }
        const query = searchParams.toString();
        const raw = await request<RawUpcomingRenewalResponse[]>(
          `/agentic/negotiation/upcoming-renewals${query ? `?${query}` : ''}`
        );
        return (raw || []).map((r) => ({
          id: r.id,
          contractId: r.contract_id,
          contractNumber: r.contract_number,
          vendorId: r.vendor_id,
          vendorName: r.vendor_name,
          productName: r.product_name,
          annualSpend: r.annual_spend,
          spendYoYPct: r.spend_yoy_pct,
          renewalDate: r.renewal_date,
          daysUntilRenewal: r.days_until_renewal,
          badge: r.badge,
          autoRenew: r.auto_renew,
          noticePeriodDays: r.notice_period_days,
          noticeDeadlineDate: r.notice_deadline_date,
          daysUntilNoticeDeadline: r.days_until_notice_deadline,
          isNoticeWindowActive: r.is_notice_window_active,
          utilizationPct: r.utilization_pct,
          assignedOwner: r.assigned_owner,
          status: r.status,
          keyLeveragePoints: r.key_leverage_points || [],
        }));
      },
      prepareBrief: (data: {
        vendor_id: string;
        contract_id?: string;
        objectives?: string[];
      }) =>
        request<NegotiationBriefResponse>('/agentic/negotiation/brief', {
          method: 'POST',
          body: JSON.stringify(data),
        }),
      renewalPrep: (data: { vendor_id: string; contract_id?: string }) =>
        request<RenewalPreparationResponse>('/agentic/negotiation/renewal-prep', {
          method: 'POST',
          body: JSON.stringify(data),
        }),
      createReminder: (data: RenewalReminderRequest) =>
        request<RenewalReminderResponse>('/agentic/negotiation/remind', {
          method: 'POST',
          body: JSON.stringify(data),
        }),
      listReminders: () =>
        request<RenewalReminderItem[]>('/agentic/negotiation/reminders'),
    },
    vendors: {
      list: (params?: VendorListParams) => {
        const searchParams = new URLSearchParams();
        if (params) {
          Object.entries(params).forEach(([key, value]) => {
            if (value !== undefined && value !== null) {
              if (Array.isArray(value)) {
                value.forEach((v) => searchParams.append(key, String(v)));
              } else {
                searchParams.set(key, String(value));
              }
            }
          });
        }
        const query = searchParams.toString();
        return request<VendorListResponse>(`/v1/vendors${query ? `?${query}` : ''}`);
      },
      get: (id: string) => request<Vendor>(`/v1/vendors/${id}`),
      create: (data: Partial<Vendor>) =>
        request<Vendor>('/v1/vendors', {
          method: 'POST',
          body: JSON.stringify(data),
        }),
      update: (id: string, data: Partial<Vendor>) =>
        request<Vendor>(`/v1/vendors/${id}`, {
          method: 'PATCH',
          body: JSON.stringify({
            name: data.canonicalName,
            canonicalName: data.canonicalName,
            domain: data.domain?.trim() || null,
            categories: data.categories,
            paymentTerms: data.paymentTerms,
            customPaymentTerms: data.customPaymentTerms,
            status: data.status,
            primaryContact: data.primaryContact,
          }),
        }),
      delete: (id: string) => request<void>(`/v1/vendors/${id}`, { method: 'DELETE' }),
    },
    contracts: {
      listByVendor: (vendorId: string) => request<VendorContractLine[]>(`/v1/vendors/${vendorId}/contracts`),
      history: (contractId: string) => request<ContractHistory>(`/v1/contracts/${contractId}/history`),
      get: (id: string) => request<Contract>(`/v1/contracts/${id}`),
      create: (vendorId: string, data: Partial<Contract>) =>
        request<Contract>(`/v1/vendors/${vendorId}/contracts`, {
          method: 'POST',
          body: JSON.stringify(data),
        }),
      update: (id: string, data: Partial<Contract>) =>
        request<Contract>(`/v1/contracts/${id}`, {
          method: 'PATCH',
          body: JSON.stringify(data),
        }),
    },
    invoices: {
      listByVendor: (vendorId: string) => request<Invoice[]>(`/vendors/${vendorId}/invoices`),
      get: (id: string) => request<Invoice>(`/invoices/${id}`),
    },
    transactions: {
      listByVendor: (vendorId: string) => request<CardTransaction[]>(`/vendors/${vendorId}/transactions`),
      listUnmanaged: () => request<CardTransaction[]>('/transactions/unmanaged'),
    },
    documents: {
      listByVendor: async (vendorId: string): Promise<DocumentRecord[]> => {
        const documents: DocumentRecord[] = [];
        let page = 1;
        let total = 0;
        let hasMore = true;
        while (hasMore) {
          const params = new URLSearchParams({
            vendor_id: vendorId,
            page: String(page),
            page_size: '100',
          });
          const result = await request<DocumentListResponse>(`/v1/documents?${params}`);
          documents.push(...result.documents);
          total = result.total;
          hasMore = result.documents.length > 0 && documents.length < total;
          page += 1;
        }
        return documents;
      },
      upload: (file: File, documentType: string, vendorId?: string) => {
        const formData = new FormData();
        formData.append('file', file);
        formData.append('documentType', documentType);
        if (vendorId) formData.append('vendorId', vendorId);
        return upload<Document>('/documents/upload', formData);
      },
      delete: (id: string) => request<void>(`/v1/documents/${id}`, { method: 'DELETE' }),
      // Document Explorer — read-only over the ingestion pipeline (GET /api/v1/documents).
      list: (params?: DocumentListParams) => {
        const searchParams = new URLSearchParams();
        if (params) {
          Object.entries(params).forEach(([key, value]) => {
            if (value !== undefined && value !== null && value !== '') {
              searchParams.set(key, String(value));
            }
          });
        }
        const query = searchParams.toString();
        return request<DocumentListResponse>(`/v1/documents${query ? `?${query}` : ''}`);
      },
      get: (id: string) => request<DocumentDetail>(`/v1/documents/${id}`),
      commitReview: (id: string, data: ContractReviewCommitRequest) =>
        request<ContractReviewCommitResponse>(`/v1/documents/${id}/review/commit`, {
          method: 'POST',
          body: JSON.stringify(data),
        }),
      contractCandidates: (id: string, vendorName?: string) =>
        request<ContractCandidatesResponse>(
          `/v1/documents/${id}/contract-candidates${vendorName ? `?vendor_name=${encodeURIComponent(vendorName)}` : ''}`
        ),
      commitInvoiceReview: (id: string, data: InvoiceReviewCommitRequest) =>
        request<InvoiceReviewCommitResponse>(`/v1/documents/${id}/review/commit-invoice`, {
          method: 'POST',
          body: JSON.stringify(data),
        }),
      fileUrl: (id: string) => request<DocumentFileResponse>(`/v1/documents/${id}/file`),
      fileContent: async (id: string): Promise<Blob> => {
        const endpoint = `/v1/documents/${id}/content`;
        const attempt = (token: string | null) =>
          fetch(`${API_BASE}${endpoint}`, {
            headers: token ? { Authorization: `Bearer ${token}` } : {},
          });

        let token = await getValidAccessToken();
        let response = await attempt(token);
        if (response.status === 401) {
          const refreshedToken = await getValidAccessToken(true);
          if (refreshedToken && refreshedToken !== token) {
            token = refreshedToken;
            response = await attempt(token);
          }
        }

        if (!response.ok) {
          throw new Error(await parseError(response));
        }
        return response.blob();
      },
    },
    upload: {
      uploadFile: (file: File, documentType: string, vendorId?: string, onProgress?: (progress: number) => void) => {
        const formData = new FormData();
        formData.append('file', file);
        formData.append('documentType', documentType);
        if (vendorId) formData.append('vendorId', vendorId);
        return upload<Document>('/documents/upload', formData, onProgress);
      },
    },
    // Direct-to-GCS manual upload leases (ingestion gateway, /api/v1).
    uploads: {
      init: (data: {
        filename: string;
        mime_type: string;
        size_bytes: number;
        /** Optional hint; the backend defaults to `other` and the pipeline classifies. */
        document_type?: string;
        vendor_id?: string | null;
      }) => {
        return (async () => {
          const token = await getValidAccessToken();
          const response = await fetch('/api/v1/uploads/init', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
            },
            body: JSON.stringify({ ...data, vendor_id: data.vendor_id ?? null }),
          });
          return handleResponse<UploadInitResponse>(response);
        })();
      },
      putBytes: (
        signedUrl: string,
        file: File,
        contentType: string,
        onProgress?: (progress: number) => void,
        onXhr?: (xhr: XMLHttpRequest) => void
      ) => new Promise<void>((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open('PUT', signedUrl);
        if (onXhr) onXhr(xhr);
        xhr.setRequestHeader('Content-Type', contentType || 'application/octet-stream');
        xhr.upload.onprogress = (event) => {
          if (event.lengthComputable && onProgress) {
            onProgress(Math.round((event.loaded / event.total) * 100));
          }
        };
        xhr.onload = () => {
          if (xhr.status >= 200 && xhr.status < 300) resolve();
          else reject(new Error(`GCS upload failed: ${xhr.status}`));
        };
        xhr.onerror = () => reject(new Error('Network error during GCS upload'));
        xhr.send(file);
      }),
      complete: (uploadId: string) => {
        return (async () => {
          const token = await getValidAccessToken();
          const response = await fetch(`/api/v1/uploads/${uploadId}/complete`, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
            },
          });
          return handleResponse<UploadCompleteResponse>(response);
        })();
      },
      get: (uploadId: string) => {
        return (async () => {
          return request<UploadLease>(`/v1/uploads/${uploadId}`);
        })();
      },
      list: (status?: string, page = 1, pageSize = 20) => {
        const params = new URLSearchParams({ page: String(page), page_size: String(pageSize) });
        if (status) params.set('status', status);
        return request<UploadLeaseList>(`/v1/uploads?${params.toString()}`);
      },
      remove: (uploadId: string) => {
        return (async () => {
          const token = await getValidAccessToken();
          const headers: HeadersInit = {
            'Content-Type': 'application/json',
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
          };
          return request<void>(`/v1/uploads/${uploadId}`, { method: 'DELETE', headers });
        })();
      },
    },
    compliance: {
      getOverview: () => request<{
        total_invoices_count: number;
        exception_invoices_count: number;
        unreconciled_invoices_count: number;
      }>('/v1/compliance/kpis'),
      getKpis: (tenantId?: string) => {
        const query = tenantId ? `?tenant_id=${encodeURIComponent(tenantId)}` : '';
        return request<APAuditKPIs>(`/v1/compliance/kpis${query}`);
      },
      listExceptions: (params?: {
        rule_type?: string;
        status?: string;
        severity?: string;
        search?: string;
        page?: number;
        page_size?: number;
      }) => {
        const searchParams = new URLSearchParams();
        if (params) {
          Object.entries(params).forEach(([k, v]) => {
            if (v !== undefined && v !== null && v !== '') {
              searchParams.set(k, String(v));
            }
          });
        }
        const query = searchParams.toString();
        return request<{
          items: ReconciliationItem[];
          total: number;
          page: number;
          page_size: number;
        }>(`/v1/compliance/exceptions${query ? `?${query}` : ''}`);
      },
      updateStatus: (exceptionId: string, status: string) =>
        request<{ status: string; exception_id: string; new_status: string }>(
          `/v1/compliance/exceptions/${exceptionId}/status`,
          {
            method: 'PATCH',
            body: JSON.stringify({ status }),
          }
        ),
      triggerReconcile: (invoiceId: string, force = true) =>
        request<{
          tenant_id: string;
          invoice_id: string;
          status: string;
          exception_count: number;
          total_discrepancy_amount: number;
        }>(`/v1/compliance/invoices/${invoiceId}/reconcile?force=${force}`, {
          method: 'POST',
        }),
      termCandidates: (invoiceId: string) =>
        request<InvoiceTermCandidatesResponse>(
          `/v1/compliance/invoices/${invoiceId}/term-candidates`
        ),
      mapTerms: (invoiceId: string, data: InvoiceTermMappingRequest) =>
        request<InvoiceTermMappingResponse>(
          `/v1/compliance/invoices/${invoiceId}/term-mapping`,
          {
            method: 'POST',
            body: JSON.stringify(data),
          }
        ),
      purgeOrphans: (tenantId?: string) => {
        const query = tenantId ? `?tenant_id=${encodeURIComponent(tenantId)}` : '';
        return request<{
          status: string;
          tenant_id: string;
          purged: Record<string, number>;
        }>(`/v1/compliance/purge-orphans${query}`, {
          method: 'POST',
        });
      },
    },
    maverick: {
      getFeed: (params?: { department?: string; status?: string; min_overlap?: number; tenant_id?: string }) => {
        const queryParams = new URLSearchParams();
        queryParams.set('tenant_id', params?.tenant_id || 'default-org');
        if (params?.department && params.department !== 'all') queryParams.set('department', params.department);
        if (params?.status && params.status !== 'all') queryParams.set('status', params.status);
        if (params?.min_overlap) queryParams.set('min_overlap', String(params.min_overlap));
        const qs = queryParams.toString();
        return request<{
          alerts: MaverickAlertItem[];
          kpis: MaverickSpendKPIs;
        }>(`/v1/maverick-spend?${qs}`);
      },
      updateStatus: (alertId: string, status: string, tenantId = 'default-org') => {
        const query = `?tenant_id=${encodeURIComponent(tenantId)}`;
        return request<{ id: string; status: string; updated: boolean }>(
          `/v1/maverick-spend/${alertId}/status${query}`,
          {
            method: 'PATCH',
            body: JSON.stringify({ status }),
          }
        );
      },
      reindexContractProducts: (tenantId = 'default-org') =>
        request<{ task_id: string; status: string; summary?: Record<string, number> | null; error?: string | null }>(
          '/v1/maverick-spend/contract-products/reindex',
          {
            method: 'POST',
            body: JSON.stringify({ tenant_id: tenantId }),
          }
        ),
      getContractProductReindexStatus: (taskId: string) =>
        request<{ task_id: string; status: string; summary?: Record<string, number> | null; error?: string | null }>(
          `/v1/maverick-spend/contract-products/reindex/${encodeURIComponent(taskId)}`
        ),
      triggerDetection: (
        lookbackDays = 90,
        tenantId = 'default-org',
        options?: { gcsKey?: string; syncId?: string; source?: 'gcs' | 'db'; runInline?: boolean }
      ) =>
        request<{
          status: string;
          task_id: string;
          tenant_id: string;
          lookback_days: number;
          mode?: string;
          gcs_key?: string | null;
          sync_id?: string | null;
        }>('/v1/maverick-spend/trigger', {
          method: 'POST',
          body: JSON.stringify({
            tenant_id: tenantId,
            lookback_days: lookbackDays,
            source: options?.source ?? 'gcs',
            gcs_key: options?.gcsKey,
            sync_id: options?.syncId,
            run_inline: options?.runInline,
          }),
        }),
    },
    decisionFeed: {
      get: (params?: { packet_type?: string; status?: string; limit?: number; auto_hydrate?: boolean }) => {
        const searchParams = new URLSearchParams();
        if (params?.packet_type && params.packet_type !== 'all') searchParams.set('packet_type', params.packet_type);
        if (params?.status) searchParams.set('status', params.status);
        if (params?.limit) searchParams.set('limit', String(params.limit));
        if (params?.auto_hydrate !== undefined) searchParams.set('auto_hydrate', String(params.auto_hydrate));
        const qs = searchParams.toString();
        return request<DecisionFeedResponse>(`/v1/decision-feed${qs ? `?${qs}` : ''}`);
      },
      byEntity: (entityType: string, entityId: string) =>
        request<DecisionPacketItem>(
          `/v1/decision-feed/by-entity?entity_type=${encodeURIComponent(entityType)}&entity_id=${encodeURIComponent(entityId)}`
        ),
      refresh: () =>
        request<DecisionFeedRefreshResponse>('/v1/decision-feed/refresh', { method: 'POST' }),
      executeAction: (
        packetId: string,
        action: 'acknowledge' | 'resolve' | 'dismiss' | 'mark_migrated' | 'create_workflow',
        notes?: string
      ) =>
        request<DecisionPacketActionResponse>(`/v1/decision-feed/${encodeURIComponent(packetId)}/action`, {
          method: 'POST',
          body: JSON.stringify({ action, notes }),
        }),
    },
    workflows: {
      list: (params?: { workflow_type?: string; status?: string; page?: number; page_size?: number }) => {
        const searchParams = new URLSearchParams();
        if (params?.workflow_type) searchParams.set('workflow_type', params.workflow_type);
        if (params?.status) searchParams.set('status', params.status);
        if (params?.page) searchParams.set('page', String(params.page));
        if (params?.page_size) searchParams.set('page_size', String(params.page_size));
        const qs = searchParams.toString();
        return request<{ workflows: WorkflowItem[]; total: number; page: number; page_size: number }>(
          `/v1/workflows${qs ? `?${qs}` : ''}`
        );
      },
      create: (data: {
        tenant_id?: string;
        workflow_type: 'invoice_approval' | 'contract_review' | 'vendor_onboarding' | 'purchase_order_approval' | 'renewal_negotiation' | 'human_review';
        title: string;
        description?: string;
        reference_id?: string;
        reference_type?: string;
        metadata?: Record<string, unknown>;
      }) =>
        request<WorkflowItem>('/v1/workflows', {
          method: 'POST',
          body: JSON.stringify({ tenant_id: data.tenant_id || 'default-org', ...data }),
        }),
      action: (workflowId: string, action: 'submit' | 'approve' | 'reject' | 'request_changes' | 'cancel', comment?: string) =>
        request<WorkflowItem>(`/v1/workflows/${encodeURIComponent(workflowId)}/action`, {
          method: 'POST',
          body: JSON.stringify({ action, comment }),
        }),
    },
  }), [request, upload, getValidAccessToken]);
}

export interface UploadInitResponse {
  upload_id: string;
  gcs_key: string;
  signed_url: string;
  expires_at: string;
}

export interface UploadCompleteResponse {
  upload_id: string;
  gcs_key: string;
  status: string;
  size_actual: number;
  task_id: string | null;
}

export interface UploadLease {
  id: string;
  tenant_id: string;
  filename: string;
  document_type: string;
  status: string;
  gcs_key: string;
  size_expected: number;
  mime_type: string;
  vendor_id: string | null;
  error: string | null;
  expires_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface UploadLeaseList {
  uploads: UploadLease[];
  total: number;
  page: number;
  page_size: number;
}

export type ApiClient = ReturnType<typeof useApi>;
