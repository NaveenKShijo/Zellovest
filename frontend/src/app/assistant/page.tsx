'use client';

import React, { Suspense, useEffect, useRef, useState, useCallback } from 'react';
import type { FormEvent, KeyboardEvent } from 'react';
import { useSearchParams } from 'next/navigation';
import type {
  ProposedAction,
  ToolCall,
  ConversationMessage,
  ConversationHistory,
  ActionPreviewResponse,
  Vendor,
} from '@/types';
import { useApi } from '@/lib/api';
import { useToast } from '@/contexts/ToastContext';
import { MarkdownRenderer } from '@/components/assistant/MarkdownRenderer';
import { AnswerSectionsView } from '@/components/assistant/AnswerSectionsView';
import { DataGapsAlert } from '@/components/assistant/DataGapsAlert';
import { CitationCard } from '@/components/assistant/CitationCard';
import { ActionCard } from '@/components/assistant/ActionCard';
import { HighRiskActionModal } from '@/components/assistant/HighRiskActionModal';
import { DocumentViewerModal } from '@/components/assistant/DocumentViewerModal';
import { ConversationSidebar } from '@/components/assistant/ConversationSidebar';
import { PromptPresets } from '@/components/assistant/PromptPresets';
import { TelemetryChips } from '@/components/assistant/TelemetryChips';
import styles from './assistant.module.css';

interface AskActionContext {
  vendorId?: string;
  contractId?: string;
  exceptionId?: string;
  agentAction?: string;
  startNewConversation?: boolean;
}

type AskFunction = (value: string, context?: AskActionContext) => Promise<void>;

export default function AssistantPage() {
  return (
    <Suspense fallback={null}>
      <AssistantContent />
    </Suspense>
  );
}

function AssistantContent() {
  const api = useApi();
  const { notify } = useToast();
  const notifyInfo = notify.info;
  const searchParams = useSearchParams();

  // Scope & Vendor State
  const [vendors, setVendors] = useState<Vendor[]>([]);
  const [vendorId, setVendorId] = useState(() => searchParams.get('vendorId') ?? '');

  // Conversation & Chat State
  const [conversations, setConversations] = useState<ConversationHistory[]>([]);
  const [activeConversationId, setActiveConversationId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ConversationMessage[]>([]);
  const [question, setQuestion] = useState(() => searchParams.get('prompt') ?? '');
  const [isAsking, setIsAsking] = useState(false);
  const [isHistoryOpen, setIsHistoryOpen] = useState(true);
  const [historyPage, setHistoryPage] = useState(1);
  const [historyTotal, setHistoryTotal] = useState(0);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [isLoadingHistory, setIsLoadingHistory] = useState(false);
  const [hasOlderMessages, setHasOlderMessages] = useState(false);
  const [loadedMessageCount, setLoadedMessageCount] = useState(0);
  const [isLoadingOlder, setIsLoadingOlder] = useState(false);

  // Live SSE Streaming State
  const [streamingStage, setStreamingStage] = useState<string | null>(null);
  const [streamingIntent, setStreamingIntent] = useState<string | null>(null);
  const [streamingToolCalls, setStreamingToolCalls] = useState<ToolCall[]>([]);
  const [streamingContent, setStreamingContent] = useState('');
  const abortControllerRef = useRef<AbortController | null>(null);
  const requestGeneration = useRef(0);
  const previewGeneration = useRef(0);
  const activeConversationRef = useRef<string | null>(null);
  const autoRunKeyRef = useRef<string | null>(null);
  const askRef = useRef<AskFunction | null>(null);
  const scopeChangedRef = useRef(false);

  // Document Inspection Modal State (@ exact page + bbox)
  const [isDocModalOpen, setIsDocModalOpen] = useState(false);
  const [docModalData, setDocModalData] = useState<{
    documentId: string;
    page: number;
    bbox?: number[] | null;
    title?: string;
    excerpt?: string | null;
  }>({
    documentId: '',
    page: 1,
    bbox: null,
  });

  // High-Risk Human Confirmation Modal State
  const [isHighRiskModalOpen, setIsHighRiskModalOpen] = useState(false);
  const [pendingHighRiskAction, setPendingHighRiskAction] = useState<ProposedAction | null>(null);
  const [actionPreviewData, setActionPreviewData] = useState<ActionPreviewResponse | null>(null);
  const [isLoadingPreview, setIsLoadingPreview] = useState(false);
  const [isExecutingAction, setIsExecutingAction] = useState(false);

  const messageEndRef = useRef<HTMLDivElement>(null);
  const nearBottomRef = useRef(true);
  const [showJumpToLatest, setShowJumpToLatest] = useState(false);

  useEffect(() => () => {
    requestGeneration.current += 1;
    abortControllerRef.current?.abort();
  }, []);

  // 1. Initial Load: Vendors & Conversation History
  useEffect(() => {
    let cancelled = false;

    // Load vendors
    api.vendors
      .list()
      .then((res) => {
        if (!cancelled) setVendors(res.vendors ?? []);
      })
      .catch(() => {});

    // Load conversations
    api.askAi
      .listConversations()
      .then((res) => {
        if (!cancelled) {
          setConversations(res.conversations);
          setHistoryTotal(res.total);
          setHistoryError(null);
        }
      })
      .catch(() => { if (!cancelled) setHistoryError('Could not load chat history.'); });

    return () => {
      cancelled = true;
    };
  }, [api]);

  // 2. Auto-scroll on new messages or streaming tokens
  useEffect(() => {
    if (nearBottomRef.current) {
      messageEndRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
    }
  }, [messages, streamingContent, isAsking]);

  // 3. New Conversation
  const handleNewConversation = useCallback(() => {
    requestGeneration.current += 1;
    if (isAsking && abortControllerRef.current) {
      abortControllerRef.current.abort();
    }
    setActiveConversationId(null);
    activeConversationRef.current = null;
    scopeChangedRef.current = false;
    previewGeneration.current += 1;
    setIsHighRiskModalOpen(false);
    setPendingHighRiskAction(null);
    setMessages([]);
    setHasOlderMessages(false);
    setLoadedMessageCount(0);
    nearBottomRef.current = true;
    setShowJumpToLatest(false);
    setQuestion('');
    setStreamingContent('');
    setStreamingStage(null);
    setStreamingIntent(null);
    setStreamingToolCalls([]);
    setIsAsking(false);
    setIsLoadingHistory(false);
  }, [isAsking]);

  // 4. Select Conversation from History
  const handleSelectConversation = useCallback(
    async (id: string) => {
      const generation = ++requestGeneration.current;
      if (abortControllerRef.current) {
        abortControllerRef.current.abort();
      }
      setIsAsking(false);
      setStreamingContent('');
      setStreamingStage(null);
      setIsLoadingHistory(true);

      try {
        const history = await api.askAi.getConversation(id);
        if (generation !== requestGeneration.current) return;
        setActiveConversationId(id);
        activeConversationRef.current = id;
        previewGeneration.current += 1;
        setIsHighRiskModalOpen(false);
        setPendingHighRiskAction(null);
        nearBottomRef.current = true;
        setShowJumpToLatest(false);
        setMessages(history.messages ?? []);
        setHasOlderMessages(Boolean(history.has_older_messages));
        setLoadedMessageCount(history.messages?.length ?? 0);
        setVendorId(typeof history.context?.vendor_id === 'string' ? history.context.vendor_id : '');
        scopeChangedRef.current = false;
        if (window.matchMedia('(max-width: 768px)').matches) setIsHistoryOpen(false);
      } catch (error) {
        if (generation === requestGeneration.current) {
          notify.error('Could not open chat', error instanceof Error ? error.message : 'Please try again.');
        }
      } finally {
        if (generation === requestGeneration.current) setIsLoadingHistory(false);
      }
    },
    [api, notify]
  );

  const loadMoreHistory = async (reset = false) => {
    setIsLoadingHistory(true);
    try {
      const page = reset ? 1 : historyPage + 1;
      const result = await api.askAi.listConversations(page);
      setConversations((current) => reset ? result.conversations : [...current, ...result.conversations]);
      setHistoryPage(page);
      setHistoryTotal(result.total);
      setHistoryError(null);
    } catch {
      setHistoryError('Could not load chat history.');
    } finally {
      setIsLoadingHistory(false);
    }
  };

  const loadOlderMessages = async () => {
    if (!activeConversationId || isLoadingOlder || isAsking) return;
    const generation = requestGeneration.current;
    setIsLoadingOlder(true);
    try {
      const older = await api.askAi.getConversation(activeConversationId, loadedMessageCount);
      if (generation !== requestGeneration.current) return;
      nearBottomRef.current = false;
      setMessages((current) => [...older.messages, ...current]);
      setLoadedMessageCount((count) => count + older.messages.length);
      setHasOlderMessages(Boolean(older.has_older_messages));
    } catch (error) {
      if (generation === requestGeneration.current) {
        notify.error('Could not load earlier messages', error instanceof Error ? error.message : 'Please try again.');
      }
    } finally {
      setIsLoadingOlder(false);
    }
  };

  // 5. Ask Question via Real-Time SSE Streaming
  const ask = useCallback(async (value = question, actionContext?: AskActionContext) => {
    const trimmed = value.trim();
    if (!trimmed || isAsking || isLoadingHistory) return;
    const generation = ++requestGeneration.current;

    if (actionContext?.startNewConversation) {
      setActiveConversationId(null);
      activeConversationRef.current = null;
      setMessages([]);
      setHasOlderMessages(false);
      setLoadedMessageCount(0);
      scopeChangedRef.current = false;
    }

    setQuestion('');
    nearBottomRef.current = true;
    setShowJumpToLatest(false);
    const userMsgId = crypto.randomUUID();
    const userMsg: ConversationMessage = {
      message_id: userMsgId,
      role: 'user',
      content: trimmed,
      created_at: new Date().toISOString(),
    };

    setMessages((current) => [...current, userMsg]);
    setIsAsking(true);
    setStreamingContent('');
    setStreamingStage('planning');
    setStreamingIntent(null);
    setStreamingToolCalls([]);

    const abortController = new AbortController();
    abortControllerRef.current = abortController;
    let requestTimedOut = false;
    let timeoutId: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_, reject) => {
      timeoutId = setTimeout(() => {
        requestTimedOut = true;
        abortController.abort();
        reject(new Error('The request took too long. Please try again.'));
      }, 195_000);
    });

    let accumulatedText = '';
    let currentIntent: string | null = null;
    let currentTools: ToolCall[] = [];
    let currentActions: ProposedAction[] = [];
    let resolvedConversationId = actionContext?.startNewConversation
      ? null
      : activeConversationId;
    const requestVendorId = actionContext?.vendorId ?? vendorId;

    try {
      const response = await Promise.race([api.askAi.stream(
        trimmed,
        {
          vendorId: requestVendorId || undefined,
          vendorName: vendors.find((vendor) => vendor.id === requestVendorId)?.canonicalName,
          contractId: actionContext?.contractId,
          exceptionId: actionContext?.exceptionId,
          agentAction: actionContext?.agentAction,
          conversationId: actionContext?.startNewConversation
            ? undefined
            : activeConversationId || undefined,
          autoExecuteActions: false,
          resetSubject: actionContext?.startNewConversation ? false : scopeChangedRef.current,
        },
        (event) => {
          if (generation !== requestGeneration.current) return;
          if (event.type === 'start') {
            resolvedConversationId = event.conversation_id;
            setActiveConversationId(event.conversation_id);
            activeConversationRef.current = event.conversation_id;
            scopeChangedRef.current = false;
          } else if (event.type === 'plan') {
            currentIntent = event.intent;
            setStreamingIntent(event.intent);
            setStreamingStage('executing_tools');
          } else if (event.type === 'tool') {
            const toolCall: ToolCall = {
              tool: event.tool,
              server: event.server,
              risk_class: event.risk_class,
              success: event.success,
              error: event.error,
            };
            currentTools = [...currentTools, toolCall];
            setStreamingToolCalls(currentTools);
          } else if (event.type === 'actions') {
            currentActions = event.proposed_actions || [];
          } else if (event.type === 'status') {
            setStreamingStage(event.stage);
          } else if (event.type === 'token') {
            accumulatedText += event.content;
            setStreamingContent(accumulatedText);
          }
        },
        abortController.signal
      ), deadline]);

      if (generation !== requestGeneration.current) return;
      resolvedConversationId = response.conversation_id;
      setActiveConversationId(resolvedConversationId);
      activeConversationRef.current = resolvedConversationId;

      // Final assistant message
      const assistantMsg: ConversationMessage = {
        message_id: crypto.randomUUID(),
        role: 'assistant',
        content: response.answer || accumulatedText,
        created_at: new Date().toISOString(),
        citations: response.citations ?? [],
        evidence: response.evidence ?? [],
        proposed_actions: response.proposed_actions ?? currentActions,
        data_gaps: response.data_gaps ?? [],
        tool_calls: response.tool_calls ?? currentTools,
        sections: response.sections,
        intent: response.intent ?? currentIntent,
        confidence: response.confidence,
        processing_time_ms: response.processing_time_ms,
      };

      setMessages((current) => [...current, assistantMsg]);
      try {
        const [history, list] = await Promise.all([
          api.askAi.getConversation(resolvedConversationId),
          api.askAi.listConversations(),
        ]);
        if (generation !== requestGeneration.current) return;
        setMessages(history.messages);
        setHasOlderMessages(Boolean(history.has_older_messages));
        setLoadedMessageCount(history.messages.length);
        setConversations(list.conversations);
        setHistoryPage(1);
        setHistoryTotal(list.total);
        setHistoryError(null);
      } catch {
        if (generation === requestGeneration.current) {
          setHistoryError('Could not refresh saved chat history.');
        }
      }
    } catch (error) {
      if (generation !== requestGeneration.current) return;
      setMessages((current) => current.map((message) =>
        message.message_id === userMsgId ? { ...message, status: 'interrupted' } : message
      ));
      if (abortController.signal.aborted && !requestTimedOut) {
        notifyInfo('Response stopped', 'You can retry the question.');
        return;
      }
      const message = requestTimedOut
        ? 'The request took too long. Please try again. If you requested an action, check its status first.'
        : error instanceof Error ? error.message : 'Could not answer this question.';
      setMessages((current) => [
        ...current,
        {
          message_id: crypto.randomUUID(),
          role: 'assistant',
          content: message,
          created_at: new Date().toISOString(),
          error: true,
        },
      ]);
    } finally {
      if (timeoutId) clearTimeout(timeoutId);
      if (generation === requestGeneration.current) {
        setIsAsking(false);
        setStreamingContent('');
        setStreamingStage(null);
        abortControllerRef.current = null;
      }
    }
  }, [activeConversationId, api, isAsking, isLoadingHistory, notifyInfo, question, vendorId, vendors]);

  useEffect(() => {
    askRef.current = ask;
  }, [ask]);

  const searchParamsKey = searchParams.toString();
  useEffect(() => {
    const params = new URLSearchParams(searchParamsKey);
    if (params.get('autoRun') !== '1') {
      autoRunKeyRef.current = null;
      return;
    }
    const prompt = params.get('prompt')?.trim();
    if (!prompt || isAsking || isLoadingHistory) return;

    const actionContext: AskActionContext = {
      vendorId: params.get('vendorId') || undefined,
      contractId: params.get('contractId') || undefined,
      exceptionId: params.get('exceptionId') || undefined,
      agentAction: params.get('agentAction') || undefined,
      startNewConversation: true,
    };
    const runKey = JSON.stringify({ prompt, ...actionContext });
    if (autoRunKeyRef.current === runKey) return;
    const timer = window.setTimeout(() => {
      if (autoRunKeyRef.current === runKey) return;
      autoRunKeyRef.current = runKey;
      void askRef.current?.(prompt, actionContext);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [isAsking, isLoadingHistory, searchParamsKey]);

  const stopStreaming = () => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
    }
  };

  const submitQuestion = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void ask();
  };

  const onQuestionKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      void ask();
    }
  };

  // 6. Action Handlers: Low-Risk Inline Execution
  const handleExecuteLowRisk = async (action: ProposedAction) => {
    const conversationAtStart = activeConversationId;
    try {
      const confirmRes = await api.askAi.confirmAction(action.tool, action.arguments, {
        idempotencyKey: action.idempotency_key,
        conversationId: activeConversationId || undefined,
        note: 'Executed inline low-risk action from Ask AI',
      });

      if (confirmRes.success) {
        notify.success('Action Executed', `${action.tool.replace(/_/g, ' ')} completed successfully.`);
        if (confirmRes.warning) notify.error('Action result not saved', confirmRes.warning);
        // Mark action executed in message state
        if (activeConversationRef.current === conversationAtStart) setMessages((current) =>
          current.map((msg) => ({
            ...msg,
            proposed_actions: msg.proposed_actions?.map((act) =>
              act.action_id === action.action_id ? { ...act, executed: true, result: confirmRes.result } : act
            ),
          }))
        );
      } else {
        throw new Error(confirmRes.error || 'Execution failed');
      }
    } catch (err) {
      notify.error('Action status unknown', `${err instanceof Error ? err.message : 'The request failed.'} Check the destination before retrying.`);
    }
  };

  // 7. Action Handlers: High-Risk Human Confirmation Trigger & Modal
  const handleRequestHighRiskConfirm = async (action: ProposedAction) => {
    const generation = ++previewGeneration.current;
    setPendingHighRiskAction(action);
    setActionPreviewData(null);
    setIsHighRiskModalOpen(true);
    setIsLoadingPreview(true);

    try {
      const preview = await api.askAi.previewAction(action.tool, action.arguments);
      if (generation === previewGeneration.current) setActionPreviewData(preview);
    } catch (error) {
      if (generation === previewGeneration.current) {
        notify.error('Preview unavailable', error instanceof Error ? error.message : 'Please try again.');
      }
    } finally {
      if (generation === previewGeneration.current) setIsLoadingPreview(false);
    }
  };

  const handleConfirmHighRisk = async (note: string) => {
    if (!pendingHighRiskAction) return;
    const conversationAtStart = activeConversationId;
    setIsExecutingAction(true);

    try {
      const confirmRes = await api.askAi.confirmAction(
        pendingHighRiskAction.tool,
        pendingHighRiskAction.arguments,
        {
          idempotencyKey: pendingHighRiskAction.idempotency_key,
          conversationId: activeConversationId || undefined,
          note,
        }
      );

      if (confirmRes.success) {
        notify.success(
          'Action Authorized & Executed',
          `Successfully authorized ${pendingHighRiskAction.tool.replace(/_/g, ' ')}.`
        );
        if (confirmRes.warning) notify.error('Action result not saved', confirmRes.warning);

        if (activeConversationRef.current === conversationAtStart) setMessages((current) =>
          current.map((msg) => ({
            ...msg,
            proposed_actions: msg.proposed_actions?.map((act) =>
              act.action_id === pendingHighRiskAction.action_id
                ? { ...act, executed: true, result: confirmRes.result }
                : act
            ),
          }))
        );

        setIsHighRiskModalOpen(false);
        setPendingHighRiskAction(null);
      } else {
        throw new Error(confirmRes.error || 'Confirmation failed');
      }
    } catch (err) {
      notify.error('Action status unknown', `${err instanceof Error ? err.message : 'The request failed.'} Check the destination before retrying.`);
      throw err;
    } finally {
      setIsExecutingAction(false);
    }
  };

  // 8. Citation Click Handler: Opens Exact Page & BBox Highlight Modal
  const handleOpenDocument = (
    documentId: string,
    page: number,
    bbox?: number[] | null,
    title?: string,
    excerpt?: string | null
  ) => {
    setDocModalData({
      documentId,
      page,
      bbox: bbox ?? null,
      title: title || 'Procurement Document',
      excerpt: excerpt ?? null,
    });
    setIsDocModalOpen(true);
  };

  return (
    <div className={styles.page}>
      {/* Top Page Header */}
      <header className={styles.header}>
        <div>
          <div className={styles.eyebrow}>AGENTIC AI PROCUREMENT REASONING</div>
          <h1 className={styles.title}>“Ask AI” Conversational Workspace</h1>
          <p className={styles.subtitle}>
            Multi-system intelligence across Spend, Contracts, Invoices, Okta Licenses, and Maverick SaaS.
            Evidence-grounded with strict human-in-the-loop governance.
          </p>
        </div>
      </header>

      {/* Scope Bar */}
      <div className={styles.scopeBar}>
        <div className={styles.scopeBarLeft}>
          <button
            type="button"
            className={styles.historyToggleBtn}
            onClick={() => setIsHistoryOpen((open) => !open)}
            title={isHistoryOpen ? 'Hide History' : 'Show History'}
          >
            <span>{isHistoryOpen ? '◀ Hide History' : '▶ History'}</span>
            {conversations.length > 0 && (
              <span
                style={{
                  backgroundColor: '#eee7f0',
                  padding: '1px 6px',
                  borderRadius: '999px',
                  fontSize: '11px',
                }}
              >
                {conversations.length}
              </span>
            )}
          </button>

          <label htmlFor="vendor-scope">Vendor Scope:</label>
          <select
            id="vendor-scope"
            value={vendorId}
            onChange={(event) => {
              scopeChangedRef.current = true;
              setVendorId(event.target.value);
            }}
            disabled={isAsking}
          >
            <option value="">All enterprise suppliers</option>
            {vendors.map((v) => (
              <option key={v.id} value={v.id}>
                {v.canonicalName}
              </option>
            ))}
          </select>
          <span className={styles.scopeHint}>
            Scope applies to the next question and is saved with this chat.
          </span>
        </div>

        <div className={styles.scopeBarRight}>
          <button
            type="button"
            onClick={handleNewConversation}
            style={{
              padding: '6px 12px',
              borderRadius: '7px',
              border: '1px solid #ebdbe4',
              backgroundColor: '#fff',
              color: 'var(--color-brand, #8a526f)',
              fontSize: '12px',
              fontWeight: 700,
              cursor: 'pointer',
            }}
          >
            ＋ New Chat
          </button>
        </div>
      </div>

      {/* Main Workspace */}
      <div className={styles.workspaceLayout}>
        {/* Conversation History Drawer */}
        <ConversationSidebar
          className={styles.historyPanel}
          isOpen={isHistoryOpen}
          onToggle={() => setIsHistoryOpen(false)}
          conversations={conversations}
          activeConversationId={activeConversationId}
          onSelectConversation={handleSelectConversation}
          onNewConversation={handleNewConversation}
          historyError={historyError}
          isLoading={isLoadingHistory}
          hasMore={conversations.length < historyTotal}
          onLoadMore={() => void loadMoreHistory()}
          onRetry={() => void loadMoreHistory(true)}
        />

        {/* Workspace Center + Explorer */}
        <div className={styles.workspaceMain}>
          {/* Chat Panel */}
          <section className={styles.chatPanel} aria-labelledby="ask-heading">
            <div className={styles.panelHeader}>
              <div className={styles.panelHeaderLeft}>
                <div className={styles.panelIcon} aria-hidden="true">✦</div>
                <div>
                  <h2 id="ask-heading">Ask AI Procurement Analyst</h2>
                  <p>Ask about procurement, explore evidence, and review proposed actions.</p>
                </div>
              </div>

              {activeConversationId && (
                <div style={{ fontSize: '11px', color: '#9791a0', fontFamily: 'Consolas, monospace' }}>
                  ID: {activeConversationId.slice(0, 8)}…
                </div>
              )}
            </div>

            {/* Messages Thread */}
            <div
              className={styles.messages}
              aria-live="polite"
              aria-label="Conversation history"
              onScroll={(event) => {
                const element = event.currentTarget;
                const near = element.scrollHeight - element.scrollTop - element.clientHeight < 100;
                nearBottomRef.current = near;
                setShowJumpToLatest(!near);
              }}
            >
              {hasOlderMessages && (
                <button type="button" onClick={() => void loadOlderMessages()} disabled={isLoadingOlder || isAsking}>
                  {isLoadingOlder ? 'Loading…' : 'Load earlier messages'}
                </button>
              )}
              {messages.length === 0 && !isAsking ? (
                <div className={styles.emptyChat}>
                  <div className={styles.emptyMark}>✦</div>
                  <h3>Ask AI Procurement Workspace</h3>
                  <p>
                    Synthesize questions across spend ledgers, contract clauses, reconciliation exceptions,
                    seat forecasting, maverick SaaS, or cross-domain root causes.
                  </p>

                  {/* PRD #23 Preset Prompts Library */}
                  <PromptPresets onSelectPrompt={(p) => void ask(p)} isAsking={isAsking} />
                </div>
              ) : (
                messages.map((message) => {
                  const isUser = message.role === 'user';
                  const confirmedZeros =
                    message.sections?.facts.filter((f) =>
                      /\bconfirmed zero\b|\b(?:no|zero)\b[^.]{0,100}\b(?:detected|found|recorded|confirmed)\b/i.test(f)
                    ) || [];

                  return (
                    <article
                      key={message.message_id}
                      className={`${styles.message} ${isUser ? styles.userMessage : styles.assistantMessage}`}
                    >
                      <div className={styles.messageLabel}>
                        <span>{isUser ? 'You' : 'Ask AI Procurement Agent'}</span>
                        <time dateTime={message.created_at}>
                          {new Date(message.created_at).toLocaleString()}
                        </time>
                      </div>

                      {/* Assistant Telemetry Chips */}
                      {!isUser && (
                        <TelemetryChips
                          intent={message.intent}
                          toolCalls={message.tool_calls}
                          dataGaps={message.data_gaps}
                          processingTimeMs={message.processing_time_ms}
                        />
                      )}

                      {isUser && message.status === 'interrupted' && (
                        <div role="status" style={{ fontSize: '12px', marginTop: '6px' }}>
                          Response interrupted. Reopen this chat to check whether it finished.{' '}
                          <button type="button" onClick={() => setQuestion(message.content)}>
                            Retry question
                          </button>
                        </div>
                      )}

                      {/* Main Message Text / Markdown */}
                      {isUser ? (
                        <p className={styles.messageText}>{message.content}</p>
                      ) : (
                        <MarkdownRenderer content={message.content} />
                      )}

                      {/* Answer Sections Breakdown (Facts vs Calculations vs Hypotheses vs Needs Review) */}
                      {!isUser && message.sections && (
                        <AnswerSectionsView sections={message.sections} />
                      )}

                      {/* Data Gaps Alert: Distinguishes Unavailable Data vs Confirmed Zero */}
                      {!isUser && (message.data_gaps?.length || confirmedZeros.length > 0) ? (
                        <DataGapsAlert
                          dataGaps={message.data_gaps}
                          confirmedZeros={confirmedZeros}
                        />
                      ) : null}

                      {/* Citation Cards (Click opens doc @ page + bbox) */}
                      {!isUser && message.citations && message.citations.length > 0 && (
                        <div className={styles.citations}>
                          <div className={styles.citationsHeading}>
                            Evidence sources · {message.citations.length}
                          </div>
                          {message.citations.map((citation, cIdx) => {
                            const evidenceItem = citation.evidence_id
                              ? message.evidence?.find((e) => e.evidence_id === citation.evidence_id)
                              : message.evidence?.find(
                                  (e) =>
                                    (e.document_id === citation.source_id || e.source_id === citation.source_id) &&
                                    (citation.page == null || e.page === citation.page)
                                );
                            return (
                              <CitationCard
                                key={`${citation.source_id}-${cIdx}`}
                                citation={citation}
                                evidenceItem={evidenceItem}
                                index={cIdx}
                                onOpenDocument={handleOpenDocument}
                              />
                            );
                          })}
                        </div>
                      )}

                      {/* Proposed Actions (Low-Risk Inline & High-Risk Confirmation) */}
                      {!isUser && message.proposed_actions && message.proposed_actions.length > 0 && (
                        <div className={styles.actionsSection}>
                          <div className={styles.actionsHeading}>
                            Proposed Procurement Actions ({message.proposed_actions.length})
                          </div>
                          {message.proposed_actions.map((action) => (
                            <ActionCard
                              key={action.action_id}
                              action={action}
                              onExecuteLowRisk={handleExecuteLowRisk}
                              onRequestHighRiskConfirm={handleRequestHighRiskConfirm}
                            />
                          ))}
                        </div>
                      )}

                      {!isUser && message.processing_time_ms !== undefined && (
                        <div className={styles.responseMeta}>
                          <span>{(message.processing_time_ms / 1000).toFixed(1)}s elapsed</span>
                        </div>
                      )}
                    </article>
                  );
                })
              )}

              {/* Live Streaming Message Box */}
              {isAsking && (
                <article className={`${styles.message} ${styles.assistantMessage}`}>
                  <div className={styles.messageLabel}>
                    <span>Ask AI Procurement Agent</span>
                    <span style={{ color: 'var(--color-brand, #8a526f)', fontSize: '10.5px' }}>
                      ● Working
                    </span>
                  </div>

                  <TelemetryChips
                    intent={streamingIntent}
                    toolCalls={streamingToolCalls}
                    isStreaming={true}
                    streamingStage={streamingStage}
                  />

                  {streamingContent ? (
                    <MarkdownRenderer content={streamingContent} isStreaming={true} />
                  ) : (
                    <div className={styles.loadingMessage}>
                      <span className={styles.spinner} />
                      <span>
                        {streamingStage === 'executing_tools'
                          ? 'Checking the relevant sources…'
                          : streamingStage === 'synthesizing'
                          ? 'Preparing the answer…'
                          : 'Understanding your question…'}
                      </span>
                    </div>
                  )}
                </article>
              )}

              <div ref={messageEndRef} />
            </div>

            {showJumpToLatest && (
              <button
                type="button"
                onClick={() => {
                  nearBottomRef.current = true;
                  setShowJumpToLatest(false);
                  messageEndRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
                }}
              >
                Jump to latest message
              </button>
            )}

            {/* Composer */}
            <form className={styles.composer} onSubmit={submitQuestion}>
              <textarea
                aria-label="Ask a procurement question"
                placeholder="Ask about SaaS spend increases, 90-day renewals, unmanaged card tools, or seat commitment forecasts…"
                value={question}
                onChange={(event) => setQuestion(event.target.value)}
                onKeyDown={onQuestionKeyDown}
                maxLength={2000}
                rows={2}
              />
              <div className={styles.composerFooter}>
                <span>Enter to send · Shift + Enter for newline</span>

                <div className={styles.composerButtons}>
                  {isAsking && (
                    <button type="button" onClick={stopStreaming} className={styles.stopButton}>
                      ■ Stop Generation
                    </button>
                  )}

                  <button
                    type="submit"
                    disabled={!question.trim() || isAsking}
                    className={styles.submitButton}
                  >
                    <span>{isAsking ? 'Reasoning…' : 'Ask AI'}</span>
                    <span aria-hidden="true">→</span>
                  </button>
                </div>
              </div>
            </form>
          </section>

        </div>
      </div>

      {/* Document Viewer Modal (@ exact page + bbox highlight) */}
      <DocumentViewerModal
        isOpen={isDocModalOpen}
        onClose={() => setIsDocModalOpen(false)}
        documentId={docModalData.documentId}
        initialPage={docModalData.page}
        bbox={docModalData.bbox}
        documentTitle={docModalData.title}
        excerpt={docModalData.excerpt}
      />

      {/* High-Risk Action Confirmation Modal (Strict Human-in-the-Loop) */}
      <HighRiskActionModal
        key={pendingHighRiskAction?.action_id ?? 'closed'}
        isOpen={isHighRiskModalOpen}
        action={pendingHighRiskAction}
        previewData={actionPreviewData}
        isLoadingPreview={isLoadingPreview}
        isExecuting={isExecutingAction}
        onClose={() => {
          previewGeneration.current += 1;
          setIsHighRiskModalOpen(false);
          setPendingHighRiskAction(null);
        }}
        onConfirm={handleConfirmHighRisk}
      />
    </div>
  );
}
