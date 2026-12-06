"""Ask AI orchestration: intent -> plan -> MCP tools -> synthesis.

This is the MCP host pipeline from PRD 25.5. The service owns conversation
state, planning, tool selection, orchestration, and synthesis. It never queries
PostgreSQL, the vector store, object storage, or an external system directly:
every domain fact and every side effect goes through one of the three MCP
servers.

High-risk actions are exposed as proposals. :class:`ActionService` mints the
HMAC confirmation token only when a signed-in user explicitly confirms the exact
tool and parameters, then invokes MCP-3 with that token.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from zellovest_shared.logging_conf import get_logger
from zellovest_shared.mcp_confirmation import mint_confirmation_token
from zellovest_shared.mcp_contracts import ToolContract

from zellovest_agentic.agent.conversation import ConversationStore, ConversationUnavailable
from zellovest_agentic.agent.executor import ExecutionResult, PlanExecutor
from zellovest_agentic.agent.planner import (
    _extract_vendor_name,
    _history_memory,
    _is_broad_request,
    AgentPlanner,
    Plan,
    PlanStep,
)
from zellovest_agentic.agent.synthesizer import AnswerSynthesizer, SynthesizedAnswer
from zellovest_agentic.config import AgenticReasoningSettings
from zellovest_agentic.mcp.client import McpHostError, McpIdentity
from zellovest_agentic.mcp.pool import McpPool
from zellovest_agentic.mcp.registry import ToolValidationError
from zellovest_agentic.schemas.ask_ai import (
    AnswerSections,
    Citation,
    DataGap,
    EvidenceItem,
    ProposedAction,
    ToolCall,
)
from zellovest_agentic.services.tracing import trace_span

logger = get_logger(__name__)

EmitFn = Callable[[dict[str, Any]], Awaitable[None]]


async def _emit(emit: EmitFn | None, event: dict[str, Any]) -> None:
    """Send one streaming event, never letting a closed stream break the turn."""
    if emit is None:
        return
    try:
        await emit(event)
    except Exception as exc:
        logger.debug("ask_ai_stream_emit_failed", error_class=type(exc).__name__)


def _conversation_memory(plan: Plan, execution: ExecutionResult) -> dict[str, str]:
    """Preserve the active subject and prefer a tenant-resolved vendor reference."""
    planned = plan.extra.get("conversation_memory")
    memory = {
        key: value[:256]
        for key, value in (planned.items() if isinstance(planned, dict) else [])
        if key in {
            "vendor_id", "vendor_name", "document_id", "reference_type", "reference_id", "topic",
        }
        and isinstance(value, str) and value
    }
    if plan.extra.get("multi_subject"):
        return {"topic": memory["topic"]} if memory.get("topic") else {}
    resolved_vendors: dict[str, str] = {}
    for outcome in execution.outcomes:
        if outcome.tool != "get_vendor" or not outcome.success or not outcome.data:
            continue
        vendor = outcome.data.get("vendor")
        if not isinstance(vendor, dict):
            continue
        if isinstance(vendor.get("id"), str) and vendor["id"]:
            resolved_vendors[vendor["id"][:256]] = str(vendor.get("name") or "")[:256]
    if len(resolved_vendors) == 1:
        vendor_id, vendor_name = next(iter(resolved_vendors.items()))
        memory["vendor_id"] = vendor_id
        if vendor_name:
            memory["vendor_name"] = vendor_name
    elif len(resolved_vendors) > 1:
        return {}
    references: dict[tuple[str, str], tuple[dict[str, Any], Any]] = {}
    scoped_vendor = memory.get("vendor_id")
    reference_tools = {
        "get_contract": ("contract", "contract"),
        "get_invoice": ("invoice", "invoice"),
        "get_purchase_order": ("purchase_order", "purchase_order"),
        "get_reconciliation_exception": ("exception", "exception"),
    }
    for outcome in execution.outcomes:
        if not outcome.success or not outcome.data or outcome.tool not in reference_tools:
            continue
        reference_type, result_key = reference_tools[outcome.tool]
        record = outcome.data.get(result_key)
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            continue
        owner = record.get("vendor_id")
        if not owner and reference_type == "exception":
            invoice = outcome.data.get("invoice")
            owner = invoice.get("vendor_id") if isinstance(invoice, dict) else None
        if owner and scoped_vendor and owner != scoped_vendor:
            continue
        references[(reference_type, record["id"])] = (record, owner)
    if len(references) == 1:
        (reference_type, reference_id), (record, owner) = next(iter(references.items()))
        if (memory.get("reference_type"), memory.get("reference_id")) != (
            reference_type, reference_id,
        ):
            memory.pop("document_id", None)
        memory.update(reference_type=reference_type, reference_id=reference_id[:256])
        if isinstance(owner, str) and owner:
            memory.setdefault("vendor_id", owner[:256])
        if isinstance(record.get("vendor_name"), str) and record["vendor_name"]:
            memory.setdefault("vendor_name", record["vendor_name"][:256])
        if isinstance(record.get("document_id"), str) and record["document_id"]:
            memory["document_id"] = record["document_id"][:256]
    elif len(references) > 1:
        memory.pop("reference_type", None)
        memory.pop("reference_id", None)
    document_ids = {
        item.document_id for item in execution.evidence
        if item.kind == "document" and item.document_id
    }
    if len(document_ids) == 1 and not memory.get("reference_id"):
        memory["document_id"] = next(iter(document_ids))[:256]
    elif len(document_ids) > 1 and not memory.get("reference_id"):
        memory.pop("document_id", None)
    return memory


@dataclass
class AgentAnswer:
    """Everything the API returns and the store persists for one turn."""

    answer: str
    conversation_id: uuid.UUID
    citations: list[Citation]
    tool_calls: list[ToolCall]
    confidence: float
    evidence: list[EvidenceItem]
    proposed_actions: list[ProposedAction]
    data_gaps: list[DataGap]
    sections: AnswerSections
    intent: str | None
    plan_source: str | None
    processing_time_ms: int
    trace_id: str
    synthesis_source: str


class AskAIAgent:
    """Coordinate planning, MCP execution, synthesis, and persistence."""

    def __init__(
        self,
        settings: AgenticReasoningSettings,
        pool: McpPool,
        *,
        planner: AgentPlanner | None = None,
        synthesizer: AnswerSynthesizer | None = None,
        store: ConversationStore | None = None,
    ) -> None:
        """Wire the agent stages.

        Args:
            settings: Service configuration.
            pool: MCP host pool.
            planner: Optional planner override (tests).
            synthesizer: Optional synthesizer override (tests).
            store: Optional conversation store override (tests).
        """
        self.settings = settings
        self.pool = pool
        self.planner = planner or AgentPlanner(max_steps=settings.agent_max_plan_steps)
        self.synthesizer = synthesizer or AnswerSynthesizer(settings)
        self.store = store or ConversationStore(
            enabled=settings.agent_conversation_persistence
        )
        self.executor = PlanExecutor(pool)

    async def _recover_contract_evidence(
        self, *, question: str, plan: Plan, execution: ExecutionResult, identity: McpIdentity,
    ) -> None:
        """Discover and fetch a bounded set of agreements for contract questions."""
        if any(step.tool == "get_contract" for step in plan.steps):
            await self._complete_contract_pages(plan, execution, identity)
            return
        if (plan.needs_clarification or plan.extra.get("multi_subject")
                or not (any(step.tool == "search_contracts" for step in plan.steps)
                        or re.search(r"\b(contract|agreement|amendment|pricing|contracted)\w*\b",
                                     question, re.IGNORECASE))):
            return
        vendors = {
            str(vendor["id"])
            for outcome in execution.outcomes
            if outcome.tool == "get_vendor" and outcome.success
            and isinstance((outcome.data or {}).get("vendor"), dict)
            and (vendor := (outcome.data or {})["vendor"]).get("id")
        }
        if len(vendors) != 1:
            return
        vendor_id = next(iter(vendors))
        document_ids = {str(step.arguments["document_id"]) for step in plan.steps
                        if step.arguments.get("document_id")}
        if len(document_ids) > 1:
            return
        remaining_calls = max(0, getattr(self.settings, "agent_max_tool_calls", 8)
                              - len(execution.tool_calls))
        if remaining_calls < 2:
            execution.data_gaps.append(DataGap(
                tool="get_contract", code="partial_results",
                message="Agreement details could not be checked in this answer.",
            ))
            return
        registry = self.pool.registry_for(identity.role)
        if not registry.get("list_vendor_contracts") or not registry.get("get_contract"):
            return

        async def run(steps: tuple[PlanStep, ...]) -> ExecutionResult:
            """Run recovery calls through the same scope and risk checks as the plan."""
            return await self.executor.execute(
                Plan(intent=plan.intent, steps=steps, extra={"scope_vendor_id": vendor_id}),
                identity, auto_execute_actions=False,
            )

        def merge(other: ExecutionResult) -> None:
            """Assign unique evidence references when merging a recovery round."""
            for item in other.evidence:
                item.evidence_id = f"ev-{len(execution.evidence)}"
                execution.evidence.append(item)
            execution.outcomes.extend(other.outcomes)
            execution.tool_calls.extend(other.tool_calls)
            execution.data_gaps.extend(other.data_gaps)

        discovery_args: dict[str, Any] = {
            "vendor_id": vendor_id, "limit": min(5, remaining_calls - 1),
        }
        if document_ids:
            discovery_args["document_id"] = next(iter(document_ids))
        discovered = await run((PlanStep(
            "list_vendor_contracts", discovery_args,
            "Find the vendor's agreements",),))
        merge(discovered)
        outcome = next((item for item in discovered.outcomes if item.success), None)
        if outcome is None:
            return
        data = outcome.data or {}
        if data.get("next_offset") is not None:
            execution.data_gaps.append(DataGap(
                tool="list_vendor_contracts", code="partial_results",
                message="There are more agreements on file than could be checked in this answer.",
            ))
        records = data.get("contracts") if isinstance(data.get("contracts"), list) else []
        date_match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", question)
        steps = []
        for record in records[:min(5, remaining_calls - 1)]:
            if not isinstance(record, dict) or not record.get("id"):
                continue
            args: dict[str, Any] = {"contract_id": str(record["id"]), "terms_limit": 100}
            if date_match:
                args["as_of"] = date_match.group()
            steps.append(PlanStep("get_contract", args, "Fetch the agreement and its terms"))
        # Independent agreement reads can run together once vendor scope is known.
        fetched_results = await asyncio.gather(*(run((step,)) for step in steps))
        for fetched in fetched_results:
            merge(fetched)
        await self._complete_contract_pages(plan, execution, identity)

    async def _complete_contract_pages(
        self, plan: Plan, execution: ExecutionResult, identity: McpIdentity,
    ) -> None:
        """Fetch remaining term pages within the request's read-call budget."""
        calls_left = max(0, getattr(self.settings, "agent_max_tool_calls", 8)
                         - len(execution.tool_calls))
        outcomes = [item for item in execution.outcomes
                    if item.tool == "get_contract" and item.success and isinstance(item.data, dict)]
        calls = [item for item in execution.tool_calls if item.tool == "get_contract" and item.success]
        evidence_items = [item for item in execution.evidence if item.tool == "get_contract"]
        for outcome, call, evidence in zip(outcomes, calls, evidence_items):
            data = outcome.data or {}
            contract = data.get("contract") if isinstance(data.get("contract"), dict) else {}
            while data.get("terms_next_offset") is not None and calls_left > 0:
                offset = data["terms_next_offset"]
                args = {**call.arguments, "terms_offset": offset}
                page = await self.executor.execute(
                    Plan(intent=plan.intent, steps=(PlanStep(
                        "get_contract", args, "Fetch more agreement terms",
                    ),), extra={"scope_vendor_id": contract.get("vendor_id")}),
                    identity, auto_execute_actions=False,
                )
                calls_left -= 1
                execution.tool_calls.extend(page.tool_calls)
                execution.data_gaps.extend(page.data_gaps)
                page_outcome = next((item for item in page.outcomes if item.success), None)
                if page_outcome is None or not isinstance(page_outcome.data, dict):
                    break
                page_data = page_outcome.data
                if not isinstance(page_data.get("terms"), list):
                    break
                data.setdefault("terms", []).extend(page_data["terms"])
                data["terms_next_offset"] = page_data.get("terms_next_offset")
                if data["terms_next_offset"] == offset:
                    break
            evidence.source_context = json.dumps(data, default=str, ensure_ascii=False)
            if data.get("terms_next_offset") is not None:
                execution.data_gaps.append(DataGap(
                    tool="get_contract", code="partial_results",
                    message="Some agreement terms could not be included in this answer.",
                ))

    async def answer(
        self,
        *,
        question: str,
        identity: McpIdentity,
        context: dict[str, Any] | None = None,
        conversation_id: str | uuid.UUID | None = None,
        user_id: str | uuid.UUID | None = None,
        auto_execute_actions: bool = False,
        emit: EmitFn | None = None,
    ) -> AgentAnswer:
        """Answer one question end to end.

        Args:
            question: Natural-language question.
            identity: Authenticated caller context propagated to MCP.
            context: Optional UI context (for example ``vendor_id``).
            conversation_id: Existing conversation to continue.
            user_id: Signed-in user id for persistence.
            auto_execute_actions: Allow low-risk writes requested by the user.
            emit: Optional async callback receiving pipeline events for SSE.

        Returns:
            AgentAnswer with evidence, gaps, and proposed actions.

        Raises:
            ConversationNotFound: When an explicit conversation id is unknown.
        """
        started = time.perf_counter()
        stage_timings: dict[str, int] = {}
        trace_id = uuid.uuid4().hex
        context_update = dict(context) if context is not None else None
        reset_subject = bool(context_update and context_update.pop("reset_subject", False))
        if reset_subject and context_update is not None:
            for key in ("document_id", "contract_id", "invoice_id", "po_id", "exception_id"):
                context_update.setdefault(key, None)
        conversation_uuid = await self.store.resolve(
            tenant_id=identity.tenant_id,
            user_id=user_id,
            conversation_id=conversation_id,
            context=context_update,
            question=question,
        )
        async with self.store.turn_lock(
            tenant_id=identity.tenant_id, conversation_id=conversation_uuid,
        ):
            stored_context = await self.store.context(
                tenant_id=identity.tenant_id, user_id=user_id,
                conversation_id=conversation_uuid, update=context_update,
            )
            effective_context = dict(stored_context)
            if reset_subject:
                effective_context["_reset_subject"] = True
            await _emit(
                emit,
                {
                    "type": "start",
                    "conversation_id": str(conversation_uuid),
                    "trace_id": trace_id,
                },
            )
            history = await self.store.history(
                tenant_id=identity.tenant_id,
                conversation_id=conversation_uuid,
                user_id=user_id,
                limit=self.settings.agent_history_turns,
            )
            previous_memory = _history_memory(history)
            named_vendor = _extract_vendor_name(question)
            subject_changed = (
                bool(named_vendor)
                and named_vendor.casefold() != previous_memory.get("vendor_name", "").casefold()
            )
            if not stored_context.get("vendor_id") and (
                _is_broad_request(question) or subject_changed
            ):
                clear_scope = {
                    key: None
                    for key in (
                        "document_id", "contract_id", "invoice_id", "po_id", "exception_id",
                    )
                    if stored_context.get(key) and key not in (context_update or {})
                }
                if clear_scope:
                    stored_context = await self.store.context(
                        tenant_id=identity.tenant_id, user_id=user_id,
                        conversation_id=conversation_uuid, update=clear_scope,
                    )
                    effective_context = dict(stored_context)
                    if reset_subject:
                        effective_context["_reset_subject"] = True
            user_message_id = await self.store.append_user(
                tenant_id=identity.tenant_id,
                conversation_id=conversation_uuid,
                user_id=user_id,
                content=question,
                correlation_id=identity.correlation_id,
            )

            registry = self.pool.registry_for(identity.role)
            stage_started = time.perf_counter()
            stage_timings["conversation_ms"] = int((stage_started - started) * 1000)
            with trace_span(
                "ask_ai.plan",
                {
                    "trace_id": trace_id,
                    "tenant_id": identity.tenant_id,
                    "role": identity.role,
                    "history_turns": len(history),
                },
            ) as plan_span:
                plan = await asyncio.to_thread(
                    self.planner.plan,
                    question=question,
                    context=effective_context,
                    history=history,
                    registry=registry,
                )
                if plan_span:
                    plan_span.update(
                        metadata={
                            "intent": plan.intent,
                            "source": plan.source,
                            "tools": [step.tool for step in plan.steps],
                        }
                    )
            stage_timings["planning_ms"] = int((time.perf_counter() - stage_started) * 1000)
            await _emit(
                emit,
                {
                    "type": "plan",
                    "intent": plan.intent,
                    "source": plan.source,
                    "tools": [step.tool for step in plan.steps],
                    "needs_clarification": plan.needs_clarification,
                },
            )

            stage_started = time.perf_counter()
            with trace_span(
                "ask_ai.execute",
                {
                    "trace_id": trace_id,
                    "tenant_id": identity.tenant_id,
                    "intent": plan.intent,
                    "steps": len(plan.steps),
                },
            ) as execution_span:
                try:
                    execution = await self.executor.execute(
                        plan,
                        identity,
                        auto_execute_actions=auto_execute_actions,
                    )
                    try:
                        await self._recover_contract_evidence(
                            question=question, plan=plan, execution=execution, identity=identity,
                        )
                    except Exception as recovery_error:
                        logger.warning(
                            "ask_ai_contract_recovery_failed", tenant_id=identity.tenant_id,
                            error_class=type(recovery_error).__name__,
                        )
                        execution.data_gaps.append(DataGap(
                            code="unavailable", tool="get_contract", retryable=True,
                            message="Agreement details are temporarily unavailable. Please retry.",
                        ))
                except Exception as exc:
                    logger.exception(
                        "ask_ai_execution_failed",
                        tenant_id=identity.tenant_id,
                        correlation_id=identity.correlation_id,
                        error_class=type(exc).__name__,
                    )
                    execution = ExecutionResult(
                        data_gaps=[
                            DataGap(
                                code="internal",
                                message="Tool execution stopped unexpectedly; check action status before retrying.",
                            )
                        ]
                    )
                if execution_span:
                    execution_span.update(
                        metadata={
                            "evidence": len(execution.evidence),
                            "gaps": len(execution.data_gaps),
                            "actions": len(execution.proposed_actions),
                        }
                    )
            stage_timings["execution_ms"] = int((time.perf_counter() - stage_started) * 1000)
            for call in execution.tool_calls:
                await _emit(
                    emit,
                    {
                        "type": "tool",
                        "tool": call.tool,
                        "server": call.server,
                        "risk_class": call.risk_class,
                        "success": call.success,
                        "error": call.error,
                    },
                )
            if execution.proposed_actions:
                await _emit(
                    emit,
                    {
                        "type": "actions",
                        "proposed_actions": [
                            action.model_dump(mode="json")
                            for action in execution.proposed_actions
                        ],
                    },
                )
            await _emit(emit, {"type": "status", "stage": "synthesizing"})

            stage_started = time.perf_counter()
            with trace_span(
                "ask_ai.synthesize",
                {
                    "trace_id": trace_id,
                    "tenant_id": identity.tenant_id,
                    "evidence": len(execution.evidence),
                },
            ) as synthesis_span:
                synthesis: SynthesizedAnswer = await asyncio.to_thread(
                    self.synthesizer.synthesize,
                    question=question,
                    plan=plan,
                    execution=execution,
                    history=history,
                )
                if synthesis_span:
                    synthesis_span.update(
                        metadata={
                            "source": synthesis.source,
                            "citations": len(synthesis.citations),
                            "confidence": synthesis.confidence,
                        }
                    )
            stage_timings["synthesis_ms"] = int((time.perf_counter() - stage_started) * 1000)
            await _emit(emit, {"type": "token", "content": synthesis.answer})
            if execution.data_gaps:
                await _emit(
                    emit,
                    {
                        "type": "gaps",
                        "data_gaps": [gap.model_dump(mode="json") for gap in execution.data_gaps],
                    },
                )

            processing_time_ms = int((time.perf_counter() - started) * 1000)
            answer = AgentAnswer(
                answer=synthesis.answer,
                conversation_id=conversation_uuid,
                citations=synthesis.citations,
                tool_calls=execution.tool_calls,
                confidence=synthesis.confidence,
                evidence=execution.evidence,
                proposed_actions=execution.proposed_actions,
                data_gaps=execution.data_gaps,
                sections=synthesis.sections,
                intent=plan.intent,
                plan_source=plan.source,
                processing_time_ms=processing_time_ms,
                trace_id=trace_id,
                synthesis_source=synthesis.source,
            )
            payload = self._payload(answer)
            payload["conversation_memory"] = _conversation_memory(plan, execution)
            pending = plan.extra.get("pending_action")
            if isinstance(pending, dict):
                payload["pending_action"] = {
                    key: value[:256] for key, value in pending.items()
                    if key in {"tool", "contract_id", "vendor_id"} and isinstance(value, str)
                }
            stage_started = time.perf_counter()
            await self.store.append_assistant(
                tenant_id=identity.tenant_id,
                conversation_id=conversation_uuid,
                user_id=user_id,
                content=answer.answer,
                correlation_id=identity.correlation_id,
                payload=payload,
                user_message_id=user_message_id,
            )
            stage_timings["persistence_ms"] = int((time.perf_counter() - stage_started) * 1000)
            logger.info(
                "ask_ai_answered",
                tenant_id=identity.tenant_id,
                correlation_id=identity.correlation_id,
                trace_id=trace_id,
                intent=plan.intent,
                plan_source=plan.source,
                synthesis_source=synthesis.source,
                tools=[call.tool for call in execution.tool_calls],
                evidence_count=len(execution.evidence),
                gap_count=len(execution.data_gaps),
                proposed_actions=len(execution.proposed_actions),
                processing_time_ms=processing_time_ms,
                total_elapsed_ms=int((time.perf_counter() - started) * 1000),
                stage_timings_ms=stage_timings,
            )
            return answer

    @staticmethod
    def _payload(answer: AgentAnswer) -> dict[str, Any]:
        """Serialize the structured half of an answer for storage."""
        return {
            "citations": [item.model_dump(mode="json") for item in answer.citations],
            "evidence": [item.model_dump(mode="json") for item in answer.evidence],
            "proposed_actions": [
                item.model_dump(mode="json") for item in answer.proposed_actions
            ],
            "data_gaps": [item.model_dump(mode="json") for item in answer.data_gaps],
            "tool_calls": [item.model_dump(mode="json") for item in answer.tool_calls],
            "sections": answer.sections.model_dump(mode="json"),
            "confidence": answer.confidence,
            "intent": answer.intent,
            "plan_source": answer.plan_source,
            "trace_id": answer.trace_id,
            "processing_time_ms": answer.processing_time_ms,
        }


class ActionService:
    """Preview and execute actions under explicit human control."""

    def __init__(self, settings: AgenticReasoningSettings, pool: McpPool) -> None:
        """Store settings and the MCP pool."""
        self.settings = settings
        self.pool = pool
        self.store = ConversationStore(
            enabled=settings.agent_conversation_persistence
        )

    def _confirmation_secret(self) -> str:
        """Return the HMAC secret shared with MCP-3."""
        return self.settings.mcp_confirmation_secret or self.settings.mcp_service_token

    def _require_write(self, identity: McpIdentity, tool: str) -> ToolContract:
        """Return a visible write contract or raise a controlled error."""
        registry = self.pool.registry_for(identity.role)
        try:
            contract = registry.require(tool)
        except ToolValidationError as exc:
            raise McpHostError(
                "forbidden",
                "tool is not available to this role",
                tool=tool,
            ) from exc
        if contract.operation != "write":
            raise McpHostError(
                "invalid_arguments",
                f"{tool} is not an action tool",
                server=contract.server,
                tool=tool,
            )
        return contract

    async def preview(
        self,
        *,
        identity: McpIdentity,
        tool: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Run a side-effect-free dry-run of a proposed action.

        Args:
            identity: Authenticated caller.
            tool: Write tool to preview.
            arguments: Parameters the user is reviewing.

        Returns:
            A dictionary with the contract metadata and the tool preview.
        """
        contract = self._require_write(identity, tool)
        prepared = dict(arguments)
        prepared.setdefault(
            "idempotency_key",
            self.pool.derive_idempotency_key(tool, prepared, identity),
        )
        prepared["dry_run"] = True
        prepared.pop("confirmation_token", None)
        result = await self.pool.call_tool(
            tool,
            prepared,
            identity,
            purpose="human review dry-run",
            idempotency_key=str(prepared["idempotency_key"]),
        )
        return {
            "tool": tool,
            "server": contract.server,
            "risk_class": contract.risk_class,
            "requires_confirmation": contract.requires_confirmation,
            "arguments": prepared,
            "preview": result.data,
        }

    async def confirm(
        self,
        *,
        identity: McpIdentity,
        tool: str,
        arguments: dict[str, Any],
        idempotency_key: str | None = None,
        conversation_id: str | uuid.UUID | None = None,
        user_id: str | uuid.UUID | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Execute a proposed action after explicit human confirmation.

        High-risk actions additionally require an HMAC token minted here - only
        after the signed-in user confirmed the exact tool and parameters. The
        token binds tenant, tool, idempotency key, and a digest of the
        arguments. Low-risk actions may also be confirmed (for example when the
        caller disabled inline execution); they do not need a token.

        Args:
            identity: Authenticated caller (the human who confirmed).
            tool: Write tool.
            arguments: Exact parameters the human reviewed.
            idempotency_key: Optional key; derived deterministically otherwise.
            conversation_id: Conversation to append the action result to.
            user_id: Signed-in user id.
            note: Optional confirmation note (not sent to external systems).

        Returns:
            A dictionary with the tool result and confirmation expiry.

        Raises:
            McpHostError: For read-only tools, validation failures, or
                controlled transport/tool failures.
        """
        contract = self._require_write(identity, tool)
        prepared = dict(arguments)
        key = (
            idempotency_key
            or str(prepared.get("idempotency_key") or "")
            or self.pool.derive_idempotency_key(tool, prepared, identity)
        )
        if conversation_id is not None:
            proposal = await self.store.find_action(
                tenant_id=identity.tenant_id, user_id=user_id,
                conversation_id=conversation_id, tool=tool,
                arguments=arguments, idempotency_key=key,
            )
            if proposal.executed:
                return {
                    "tool": tool, "server": contract.server, "risk_class": contract.risk_class,
                    "success": True, "result": proposal.result, "error": None,
                    "expires_at": None, "conversation_id": conversation_id, "warning": None,
                }
        prepared["idempotency_key"] = key
        prepared.pop("confirmation_token", None)
        prepared["dry_run"] = False
        registry = self.pool.registry_for(identity.role)
        registry.validate(tool, prepared)
        expires_at: float | None = None
        if contract.requires_confirmation:
            token, expires_at = mint_confirmation_token(
                secret=self._confirmation_secret(),
                tenant_id=identity.tenant_id,
                tool_name=tool,
                idempotency_key=key,
                parameters=prepared,
                ttl_seconds=self.settings.ask_ai_confirmation_ttl_seconds,
            )
            prepared["confirmation_token"] = token
        result = await self.pool.call_tool(
            tool,
            prepared,
            identity,
            purpose="human-confirmed action",
            idempotency_key=key,
        )
        conversation_uuid = None
        parsed_conversation = None
        try:
            parsed_conversation = uuid.UUID(str(conversation_id)) if conversation_id else None
        except (ValueError, TypeError):
            parsed_conversation = None
        warning = None
        if parsed_conversation is not None:
            conversation_uuid = parsed_conversation
            try:
                await self.store.record_action_result(
                    tenant_id=identity.tenant_id, conversation_id=conversation_uuid,
                    user_id=user_id, tool=tool, idempotency_key=key, result=result.data,
                    confirmed_by=identity.actor_id, note=note,
                )
            except (ConversationUnavailable, LookupError):
                logger.exception("ask_ai_action_result_not_recorded", tool=tool,
                                 tenant_id=identity.tenant_id)
                warning = "The action completed, but its result could not be saved to the conversation."
        logger.info(
            "ask_ai_action_confirmed",
            tenant_id=identity.tenant_id,
            correlation_id=identity.correlation_id,
            actor_id=identity.actor_id,
            tool=tool,
            risk_class=contract.risk_class,
            expires_at=expires_at,
        )
        return {
            "tool": tool,
            "server": contract.server,
            "risk_class": contract.risk_class,
            "success": True,
            "result": result.data,
            "error": None,
            "expires_at": (
                datetime.fromtimestamp(expires_at, UTC)
                if expires_at is not None
                else None
            ),
            "conversation_id": conversation_uuid,
            "warning": warning,
        }


__all__ = ["ActionService", "AgentAnswer", "AskAIAgent"]
