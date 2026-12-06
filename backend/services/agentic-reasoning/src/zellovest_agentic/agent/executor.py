"""Bounded tool execution with risk gating.

The executor is where PRD 24-25 become concrete:

* read-only tools run immediately;
* low-risk writes run inline only when the user allowed actions, always with an
  idempotency key;
* high-risk writes are never executed automatically - they become
  ``ProposedAction`` records, with a dry-run preview when the tool supports it;
* any transport/tool failure becomes an explicit ``DataGap`` so synthesis can
  say "unavailable" instead of inferring "zero".
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from zellovest_shared.logging_conf import get_logger
from zellovest_shared.mcp_contracts import ToolContract

from zellovest_agentic.agent.planner import Plan, PlanStep
from zellovest_agentic.mcp.client import McpHostError, McpIdentity, McpToolResult
from zellovest_agentic.mcp.pool import McpPool
from zellovest_agentic.schemas.ask_ai import (
    DataGap,
    EvidenceItem,
    ProposedAction,
    ToolCall,
)

logger = get_logger(__name__)

_DOCUMENT_SEARCH_TOOLS = frozenset(
    {
        "search_documents",
        "search_contracts",
        "search_invoices",
        "search_vendor_policies",
        "search_document_chunks",
    }
)

_MAX_EVIDENCE_PER_CALL = 8
_MAX_ADJACENT_EVIDENCE_PER_CALL = 4
_MAX_EXCERPT_CHARS = 1200


def _user_facing_gap_message(
    *, tool: str | None, server: str | None, code: str, retryable: bool,
) -> str:
    """Map source failures to concise, non-technical user-facing language."""
    if code == "no_matches":
        return "No matching passages were found in the connected procurement documents."
    if code == "no_eligible_documents":
        return "There are no documents on file for the selected scope."
    if code == "index_pending":
        return "Some documents are still being prepared for search. Please retry shortly."
    if code == "index_unverified":
        return "Some documents are on file, but their search availability has not been verified."
    if code == "degraded_search":
        return "Document search is partially available, so some supporting passages may be missing."
    if code == "partial_results":
        return "Some agreement records could not be included in this answer."
    if retryable or code in {"timeout", "unavailable", "integration_unavailable", "circuit_open"}:
        if tool in _DOCUMENT_SEARCH_TOOLS:
            return (
                "Procurement document search is temporarily unavailable, so I couldn't "
                "verify the requested contract or document details. Please retry shortly."
            )
        if server == "mcp-1-procurement" or (tool or "").startswith(
            ("get_", "find_", "calculate_")
        ):
            return (
                "Vendor procurement records are temporarily unavailable, so I couldn't "
                "verify the requested information. Please retry shortly."
            )
        return "A connected procurement source is temporarily unavailable. Please retry shortly."
    if code == "not_found":
        return "The requested vendor or record could not be found in this workspace."
    if code == "scope_mismatch":
        return "The requested record could not be verified for the selected vendor."
    if code in {"forbidden", "invalid_arguments"}:
        return "The requested information could not be retrieved with the current scope."
    return "The requested information could not be verified from the connected source."


@dataclass
class ToolOutcome:
    """Internal record of one tool attempt (success or controlled failure)."""

    tool: str
    server: str
    risk_class: str
    operation: str
    purpose: str
    success: bool
    data: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False
    latency_ms: int = 0
    attempts: int = 1
    idempotency_key: str | None = None


@dataclass
class ExecutionResult:
    """Everything gathered for synthesis and for the API response."""

    outcomes: list[ToolOutcome] = field(default_factory=list)
    evidence: list[EvidenceItem] = field(default_factory=list)
    data_gaps: list[DataGap] = field(default_factory=list)
    proposed_actions: list[ProposedAction] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)


def _action_id(tool: str, arguments: dict[str, Any]) -> str:
    """Return a stable identifier for a proposed action."""
    payload = json.dumps(
        {"tool": tool, "arguments": arguments},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _excerpt(value: Any, limit: int = _MAX_EXCERPT_CHARS) -> str | None:
    """Serialize a tool value to a bounded, display-safe excerpt."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, default=str, ensure_ascii=False)
    text = text.strip()
    return text[:limit] if text else None


def _document_evidence(
    tool: str,
    server: str,
    data: dict[str, Any],
    start_index: int,
) -> list[EvidenceItem]:
    """Convert document chunks into citation-ready evidence items."""
    items: list[EvidenceItem] = []
    chunks = data.get("chunks")
    if not isinstance(chunks, list):
        return items
    neighbor_items: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for chunk in chunks[:_MAX_EVIDENCE_PER_CALL]:
        if not isinstance(chunk, dict):
            continue
        filename = chunk.get("filename") or "Document"
        page = chunk.get("page")
        section = chunk.get("section")
        title = str(filename)
        items.append(
            EvidenceItem(
                evidence_id=f"ev-{start_index + len(items)}",
                kind="document",
                title=title,
                tool=tool,
                server=server,
                document_id=str(chunk.get("document_id") or "") or None,
                upload_id=str(chunk.get("upload_id") or "") or None,
                chunk_id=str(chunk.get("chunk_id") or "") or None,
                page=int(page) if isinstance(page, int) else None,
                section=str(section) if section else None,
                bbox=chunk.get("bbox") if isinstance(chunk.get("bbox"), list) else None,
                excerpt=_excerpt(chunk.get("content") or chunk.get("parent_content"), 1500),
                source_context=_excerpt(chunk.get("parent_content") or chunk.get("content"), 3200),
                source_parent_id=str(chunk.get("parent_id") or "") or None,
                as_of=str(chunk.get("as_of") or "") or None,
            )
        )
        neighbors = chunk.get("adjacent_context")
        if isinstance(neighbors, list):
            neighbor_items.extend((chunk, neighbor) for neighbor in neighbors
                                  if isinstance(neighbor, dict))
    seen_parents = {(item.document_id, item.source_parent_id) for item in items
                    if item.source_parent_id}
    for chunk, neighbor in neighbor_items:
        if len(items) >= _MAX_EVIDENCE_PER_CALL + _MAX_ADJACENT_EVIDENCE_PER_CALL:
            break
        page = neighbor.get("page")
        content = neighbor.get("content")
        if not isinstance(page, int) or not content:
            continue
        key = (str(chunk.get("document_id") or "") or None,
               str(neighbor.get("parent_id") or "") or None)
        if key[1] and key in seen_parents:
            continue
        if key[1]:
            seen_parents.add(key)
        items.append(EvidenceItem(
            evidence_id=f"ev-{start_index + len(items)}", kind="document",
            title=str(chunk.get("filename") or "Document"), tool=tool, server=server,
            document_id=str(chunk.get("document_id") or "") or None, page=page,
            upload_id=str(chunk.get("upload_id") or "") or None,
            section=str(neighbor.get("section") or "") or None,
            excerpt=_excerpt(content, 1000), source_context=_excerpt(content, 3200),
            source_parent_id=str(neighbor.get("parent_id") or "") or None,
        ))
    return items


def _structured_evidence(
    tool: str,
    server: str,
    data: dict[str, Any],
    start_index: int,
) -> EvidenceItem:
    """Create one evidence item for a structured/analytic tool result."""
    kind = "calculation" if tool.startswith("calculate_") else "structured"
    if server == "mcp-3-external":
        kind = "external"
    summary = str(data.get("summary") or "").strip() or f"{tool} result"
    vendor = data.get("vendor") if isinstance(data.get("vendor"), dict) else {}
    source = data.get("source_document") if isinstance(data.get("source_document"), dict) else {}
    return EvidenceItem(
        evidence_id=f"ev-{start_index}",
        kind=kind,  # type: ignore[arg-type]
        title=summary[:256],
        tool=tool,
        server=server,
        source_id=str(
            data.get("vendor_id")
            or vendor.get("id")
            or data.get("contract_id")
            or data.get("invoice_id")
            or data.get("document_id")
            or ""
        )
        or None,
        document_id=str(source.get("document_id") or "") or None,
        upload_id=str(source.get("upload_id") or "") or None,
        excerpt=_excerpt(data),
        source_context=json.dumps(data, default=str, ensure_ascii=False),
        as_of=str(data.get("as_of") or "") or None,
    )


class PlanExecutor:
    """Execute a plan against the MCP pool with risk gating and idempotency."""

    def __init__(self, pool: McpPool) -> None:
        """Store the MCP pool and its transport configuration."""
        self.pool = pool

    async def execute(
        self,
        plan: Plan,
        identity: McpIdentity,
        *,
        auto_execute_actions: bool,
        preview_high_risk: bool = True,
    ) -> ExecutionResult:
        """Run every permitted step and classify each result.

        Args:
            plan: Validated plan.
            identity: Authenticated caller context.
            auto_execute_actions: When True, low-risk writes requested by the
                user run inline; when False every write is only proposed.
            preview_high_risk: Fetch a dry-run preview for high-risk proposals.

        Returns:
            ExecutionResult with evidence, gaps, proposals, and tool traces.
        """
        result = ExecutionResult()
        registry = self.pool.registry_for(identity.role)
        evidence_index = 0
        seen_document_parents: set[tuple[str, str]] = set()
        parallel_outcomes: dict[int, ToolOutcome] = {}
        visible = [registry.get(step.tool) for step in plan.steps]
        if plan.steps and all(contract is not None and contract.operation == "read"
                              for contract in visible):
            # Every argument is fixed by the validated plan. Keep writes and
            # action previews sequential; only independent reads run together.
            outcomes = await asyncio.gather(*(
                self._call(contract, step, identity, execute_write=True)
                for contract, step in zip(visible, plan.steps, strict=True)
                if contract is not None
            ), return_exceptions=True)
            for index, outcome in enumerate(outcomes):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                if isinstance(outcome, BaseException):
                    contract = visible[index]
                    assert contract is not None
                    logger.warning("ask_ai_read_failed", tool=plan.steps[index].tool,
                                   error_class=type(outcome).__name__)
                    parallel_outcomes[index] = ToolOutcome(
                        tool=plan.steps[index].tool, server=contract.server,
                        risk_class=contract.risk_class, operation=contract.operation,
                        purpose=plan.steps[index].purpose, success=False,
                        error_code="unavailable", error_message="Source temporarily unavailable",
                        retryable=True,
                    )
                else:
                    parallel_outcomes[index] = outcome

        for index, step in enumerate(plan.steps):
            contract = registry.get(step.tool)
            if contract is None:  # pragma: no cover - planner guarantees visibility
                continue
            if contract.operation == "write" and (
                contract.requires_confirmation or not auto_execute_actions
            ):
                proposal = await self._propose(
                    contract,
                    step,
                    identity,
                    preview=contract.requires_confirmation and preview_high_risk,
                )
                result.proposed_actions.append(proposal)
                result.tool_calls.append(
                    ToolCall(
                        tool=step.tool,
                        server=contract.server,
                        risk_class=contract.risk_class,
                        arguments=step.arguments,
                        success=proposal.error is None,
                        error=proposal.error,
                        purpose=step.purpose,
                    )
                )
                continue

            outcome = parallel_outcomes.get(index)
            if outcome is None:
                outcome = await self._call(contract, step, identity, execute_write=True)
            expected_vendor = plan.extra.get("scope_vendor_id")
            scoped_records = {
                "get_contract": "contract", "get_invoice": "invoice",
                "get_purchase_order": "purchase_order", "get_reconciliation_exception": "invoice",
            }
            if outcome.success and expected_vendor and step.tool in scoped_records:
                record = (outcome.data or {}).get(scoped_records[step.tool])
                actual_vendor = record.get("vendor_id") if isinstance(record, dict) else None
                if not actual_vendor or str(actual_vendor) != str(expected_vendor):
                    outcome.success = False
                    outcome.error_code = "scope_mismatch"
                    outcome.error_message = (
                        "The record could not be verified for the selected vendor."
                    )
                    logger.warning(
                        "ask_ai_record_scope_mismatch",
                        tenant_id=identity.tenant_id,
                        correlation_id=identity.correlation_id,
                        tool=step.tool,
                    )
            result.outcomes.append(outcome)
            result.tool_calls.append(
                ToolCall(
                    tool=step.tool,
                    server=contract.server,
                    risk_class=contract.risk_class,
                    arguments=step.arguments,
                    result=None,
                    error=outcome.error_message if not outcome.success else None,
                    success=outcome.success,
                    latency_ms=outcome.latency_ms,
                    attempts=outcome.attempts,
                    purpose=step.purpose,
                )
            )
            if not outcome.success:
                result.data_gaps.append(
                    DataGap(
                        tool=step.tool,
                        server=contract.server,
                        code=outcome.error_code or "unavailable",
                        message=_user_facing_gap_message(
                            tool=step.tool,
                            server=contract.server,
                            code=outcome.error_code or "unavailable",
                            retryable=outcome.retryable,
                        ),
                        retryable=outcome.retryable,
                    )
                )
                continue

            data = outcome.data or {}
            if step.tool in _DOCUMENT_SEARCH_TOOLS:
                items = _document_evidence(step.tool, contract.server, data, evidence_index)
                unique_items: list[EvidenceItem] = []
                for item in items:
                    key = (item.document_id or "", item.source_parent_id or item.chunk_id or "")
                    if key[1] and key in seen_document_parents:
                        continue
                    if key[1]:
                        seen_document_parents.add(key)
                    item.evidence_id = f"ev-{evidence_index + len(unique_items)}"
                    unique_items.append(item)
                items = unique_items
                search_status = str(data.get("search_status") or "")
                if (search_status in {"index_pending", "degraded_search"}
                        or (not items and int(data.get("count") or 0) == 0)):
                    gap_code = search_status if search_status in {
                        "no_eligible_documents", "index_pending", "index_unverified",
                        "degraded_search",
                    } else "no_matches"
                    result.data_gaps.append(
                        DataGap(
                            tool=step.tool,
                            server=contract.server,
                            code=gap_code,
                            message=_user_facing_gap_message(tool=step.tool, server=contract.server,
                                                             code=gap_code, retryable=False),
                            retryable=gap_code == "index_pending",
                        )
                    )
            else:
                items = [
                    _structured_evidence(step.tool, contract.server, data, evidence_index)
                ]
            result.evidence.extend(items)
            evidence_index += len(items)

            if contract.operation == "write":
                result.proposed_actions.append(
                    ProposedAction(
                        action_id=_action_id(step.tool, step.arguments),
                        tool=step.tool,
                        server=contract.server,
                        risk_class=contract.risk_class,
                        description=step.purpose or contract.description,
                        arguments=step.arguments,
                        idempotency_key=str(outcome.idempotency_key or ""),
                        requires_confirmation=False,
                        dry_run_by_default=False,
                        executed=True,
                        result=data,
                    )
                )

        return result

    async def _call(
        self,
        contract: ToolContract,
        step: PlanStep,
        identity: McpIdentity,
        *,
        execute_write: bool,
    ) -> ToolOutcome:
        """Invoke one tool, translating controlled failures into outcomes."""
        arguments = dict(step.arguments)
        idempotency_key: str | None = None
        if contract.operation == "write":
            idempotency_key = self.pool.derive_idempotency_key(
                step.tool, arguments, identity
            )
            arguments["idempotency_key"] = idempotency_key
            if execute_write:
                arguments["dry_run"] = False
        try:
            tool_result: McpToolResult = await self.pool.call_tool(
                step.tool,
                arguments,
                identity,
                purpose=step.purpose,
                idempotency_key=idempotency_key,
            )
        except McpHostError as exc:
            return ToolOutcome(
                tool=step.tool,
                server=contract.server,
                risk_class=contract.risk_class,
                operation=contract.operation,
                purpose=step.purpose,
                success=False,
                error_code=exc.code,
                error_message=exc.message,
                retryable=exc.retryable,
            )
        outcome = ToolOutcome(
            tool=step.tool,
            server=contract.server,
            risk_class=contract.risk_class,
            operation=contract.operation,
            purpose=step.purpose,
            success=True,
            data=tool_result.data,
            latency_ms=tool_result.latency_ms,
            attempts=tool_result.attempts,
            idempotency_key=idempotency_key,
        )
        return outcome

    async def _propose(
        self,
        contract: ToolContract,
        step: PlanStep,
        identity: McpIdentity,
        *,
        preview: bool,
    ) -> ProposedAction:
        """Build a proposed action and, for high risk, a dry-run preview."""
        arguments = dict(step.arguments)
        idempotency_key = self.pool.derive_idempotency_key(
            step.tool, arguments, identity
        )
        arguments["idempotency_key"] = idempotency_key
        preview_payload: dict[str, Any] | None = None
        error: str | None = None
        if preview:
            try:
                preview_result = await self.pool.call_tool(
                    step.tool,
                    {**arguments, "dry_run": True},
                    identity,
                    purpose="dry-run preview before human confirmation",
                    idempotency_key=idempotency_key,
                )
                preview_payload = preview_result.data
            except McpHostError as exc:
                error = exc.message
                logger.warning(
                    "mcp_action_preview_failed",
                    tool=step.tool,
                    server=contract.server,
                    error_code=exc.code,
                    correlation_id=identity.correlation_id,
                )
        return ProposedAction(
            action_id=_action_id(step.tool, arguments),
            tool=step.tool,
            server=contract.server,
            risk_class=contract.risk_class,
            description=step.purpose or contract.description,
            arguments=arguments,
            idempotency_key=idempotency_key,
            requires_confirmation=contract.requires_confirmation,
            dry_run_by_default=True,
            executed=False,
            preview=preview_payload,
            error=error,
        )


__all__ = ["ExecutionResult", "PlanExecutor", "ToolOutcome"]
