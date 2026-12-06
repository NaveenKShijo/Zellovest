"""Regression coverage for multi-turn Ask AI context and action status."""

from __future__ import annotations

import unittest
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from zellovest_agentic.agent.agent import AskAIAgent, _conversation_memory
from zellovest_agentic.agent.conversation import ConversationStore, _history_actions
from zellovest_agentic.agent.executor import ExecutionResult, ToolOutcome
from zellovest_agentic.agent.llm import AgentLLMError
from zellovest_agentic.agent.planner import AgentPlanner, Plan
from zellovest_agentic.agent.synthesizer import AnswerSynthesizer
from zellovest_agentic.mcp import McpIdentity, McpToolResult
from zellovest_agentic.mcp.registry import ToolRegistry
from zellovest_shared.mcp_contracts import TOOL_CONTRACTS

ADOBE = "24fd4919-b10f-4c25-939e-226931809117"
SALESFORCE = "b847879a-1500-4c91-b67e-6ff2d94ee499"
DOCUMENT = "e1fc2ea0-0eba-4aaf-bcb6-3cd3a9997d03"
CONTRACT = "cced4919-b10f-4c25-939e-226931809117"
INVOICE = "94ad4919-b10f-4c25-939e-226931809117"
IDENTITY = McpIdentity(
    tenant_id="memory-test", actor_id="user-test", role="procurement_member",
    correlation_id="memory-test", deployment_id="memory-test",
)


@dataclass
class Settings:
    """Minimal settings for the conversation pipeline."""

    agent_max_plan_steps: int = 6
    agent_history_turns: int = 3
    agent_evidence_chars: int = 4000
    agent_conversation_persistence: bool = True


@contextmanager
def no_tracing(*args: Any, **kwargs: Any):
    """Avoid sending traces from isolated tests."""
    yield None


class MemoryStore:
    """Exercise completed turns without a database dependency."""

    def __init__(self) -> None:
        """Start an empty owned conversation."""
        self.conversation_id = uuid.uuid4()
        self.scope: dict[str, Any] = {}
        self.messages: list[dict[str, Any]] = []

    async def resolve(self, **kwargs: Any) -> uuid.UUID:
        """Return one conversation identifier."""
        return self.conversation_id

    @asynccontextmanager
    async def turn_lock(self, **kwargs: Any):
        """Provide the per-conversation lock interface."""
        yield

    async def context(self, **kwargs: Any) -> dict[str, Any]:
        """Merge explicit scope changes."""
        if kwargs.get("update") is not None:
            self.scope.update(kwargs["update"])
        return dict(self.scope)

    async def history(self, **kwargs: Any) -> list[dict[str, Any]]:
        """Return completed turns with the same bounded metadata as the store."""
        entries = []
        for message in self.messages:
            if message.get("pending"):
                continue
            entry = {"role": message["role"], "content": message["content"]}
            if message["role"] == "assistant":
                payload = message["payload"]
                entry["conversation_memory"] = payload.get("conversation_memory", {})
                if payload.get("pending_action"):
                    entry["pending_action"] = payload["pending_action"]
                actions = _history_actions(payload)
                if actions:
                    entry["actions"] = actions
            entries.append(entry)
        return entries[-kwargs["limit"] * 2:]

    async def append_user(self, **kwargs: Any) -> uuid.UUID:
        """Record a pending user message."""
        message_id = uuid.uuid4()
        self.messages.append({
            "id": message_id, "role": "user", "content": kwargs["content"], "pending": True,
        })
        return message_id

    async def append_assistant(self, **kwargs: Any) -> None:
        """Complete the user turn and retain the assistant payload."""
        for message in self.messages:
            if message.get("id") == kwargs["user_message_id"]:
                message["pending"] = False
        self.messages.append({
            "role": "assistant", "content": kwargs["content"], "payload": kwargs["payload"],
        })


class MemoryPool:
    """Return tenant-scoped vendor and document results for the test conversation."""

    def __init__(self) -> None:
        """Start with no tool calls."""
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def registry_for(self, role: str) -> ToolRegistry:
        """Use the real role-filtered tool contracts."""
        return ToolRegistry(role)

    def derive_idempotency_key(self, tool: str, arguments: dict[str, Any], identity: Any) -> str:
        """Provide a stable key for a proposed action."""
        return "memory-action-key"

    async def call_tool(
        self, tool: str, arguments: dict[str, Any], identity: McpIdentity, **kwargs: Any,
    ) -> McpToolResult:
        """Return deterministic results and record every attempted call."""
        self.calls.append((tool, dict(arguments)))
        vendor_id = arguments.get("vendor_id")
        if tool == "get_vendor":
            name = arguments.get("vendor_name")
            if name:
                vendor_id = SALESFORCE if name.lower() == "salesforce" else ADOBE
            name = "Salesforce" if vendor_id == SALESFORCE else "Adobe"
            data = {"vendor": {"id": vendor_id, "name": name}, "counts": {"contracts": 1}}
        elif tool == "get_contract":
            data = {"contract": {
                "id": CONTRACT, "vendor_id": ADOBE, "vendor_name": "Adobe",
                "document_id": DOCUMENT, "renewal_date": "2027-06-30",
            }, "summary": "Adobe agreement"}
        elif tool == "get_invoice":
            data = {"invoice": {
                "id": INVOICE, "vendor_id": ADOBE, "vendor_name": "Adobe",
                "document_id": DOCUMENT,
            }, "summary": "Adobe invoice"}
        elif tool in {"search_contracts", "search_documents", "search_invoices"}:
            data = {"chunks": [{
                "document_id": DOCUMENT, "chunk_id": "chunk-1", "filename": "Agreement.pdf",
                "page": 1, "content": "The agreed unit price is 100 USD.",
            }], "count": 1}
        elif tool == "get_license_usage":
            data = {"vendor_id": vendor_id, "assigned_seats": 20, "inactive_seats": 4}
        else:
            data = {"count": 0, "renewals": [], "summary": "No renewals in this window"}
        contract = TOOL_CONTRACTS[tool]
        return McpToolResult(
            server=contract.server, tool=tool, tool_version=contract.version,
            risk_class=contract.risk_class, operation=contract.operation, data=data,
            latency_ms=1, attempts=1, correlation_id=identity.correlation_id,
            arguments_digest="test", result_size=1,
        )


class PlannerMemoryTests(unittest.TestCase):
    """Cover scope resolution with and without the planning model."""

    def setUp(self) -> None:
        """Create a catalog and a prior vendor conversation."""
        self.registry = ToolRegistry("procurement_member")
        self.history = [
            {"role": "user", "content": "Show me Adobe's agreement"},
            {"role": "assistant", "content": "Found an agreement.", "conversation_memory": {
                "vendor_id": ADOBE, "vendor_name": "Adobe", "document_id": DOCUMENT,
            }},
        ]

    def test_model_plan_uses_verified_history_reference(self) -> None:
        """A model-generated follow-up remains scoped to the resolved vendor."""
        candidate = {"intent": "license_usage", "steps": [{
            "tool": "get_license_usage", "arguments": {"vendor_id": "invented-id"},
        }]}
        with patch("zellovest_agentic.agent.planner.complete_json", return_value=candidate):
            plan = AgentPlanner().plan(
                question="How many licenses are unused?", context={"vendor_id": None},
                history=self.history, registry=self.registry,
            )
        usage = next(step for step in plan.steps if step.tool == "get_license_usage")
        self.assertEqual(usage.arguments["vendor_id"], ADOBE)

    def test_fallback_uses_document_subject_and_asks_when_ambiguous(self) -> None:
        """Model outages still produce scoped queries or an honest clarification."""
        with patch("zellovest_agentic.agent.planner.complete_json", side_effect=AgentLLMError()):
            plan = AgentPlanner().plan(
                question="What about its price?", context={"vendor_id": None},
                history=self.history, registry=self.registry,
            )
        search = next(step for step in plan.steps if step.tool == "search_contracts")
        self.assertEqual(search.arguments["vendor_id"], ADOBE)
        self.assertEqual(search.arguments["document_id"], DOCUMENT)
        self.assertIn("Adobe", search.arguments["query"])
        ambiguous = AgentPlanner(enabled=False).plan(
            question="What about its price?", context={},
            history=[{"role": "user", "content": "Compare Adobe and Salesforce"}],
            registry=self.registry,
        )
        self.assertTrue(ambiguous.needs_clarification)
        self.assertFalse(ambiguous.steps)

    def test_explicit_vendor_and_portfolio_request_change_scope(self) -> None:
        """A new vendor or a portfolio question cannot inherit the previous vendor."""
        planner = AgentPlanner(enabled=False)
        other = planner.plan(question="What about Salesforce?", context={},
                             history=self.history, registry=self.registry)
        vendor = next(step for step in other.steps if step.tool == "get_vendor")
        self.assertEqual(vendor.arguments, {"vendor_name": "Salesforce"})
        broad = planner.plan(question="Which vendors renew this quarter?", context={},
                             history=self.history, registry=self.registry)
        renewals = next(step for step in broad.steps if step.tool == "find_renewals")
        self.assertNotIn("vendor_id", renewals.arguments)
        self.assertFalse(broad.needs_clarification)

    def test_question_about_task_does_not_plan_a_write(self) -> None:
        """Asking whether a task exists must not create another task."""
        candidate = {"intent": "task", "steps": [{
            "tool": "create_procurement_task", "arguments": {"title": "Review Adobe"},
        }]}
        with patch("zellovest_agentic.agent.planner.complete_json", return_value=candidate):
            plan = AgentPlanner().plan(
                question="Did you create a task?", context={}, history=self.history,
                registry=self.registry,
            )
        self.assertFalse(any(
            TOOL_CONTRACTS[step.tool].operation == "write" for step in plan.steps
        ))

    def test_model_uses_verified_record_reference(self) -> None:
        """A prior contract may be read again without trusting a model-supplied ID."""
        self.history[-1]["conversation_memory"].update(
            reference_type="contract", reference_id=CONTRACT,
        )
        candidate = {"intent": "contract", "steps": [{
            "tool": "get_contract", "arguments": {"contract_id": "invented-id"},
        }]}
        with patch("zellovest_agentic.agent.planner.complete_json", return_value=candidate):
            plan = AgentPlanner().plan(
                question="When does it renew?", context={}, history=self.history,
                registry=self.registry,
            )
        contract = next(step for step in plan.steps if step.tool == "get_contract")
        self.assertEqual(contract.arguments["contract_id"], CONTRACT)

    def test_conflicting_selected_vendor_requires_scope_change(self) -> None:
        """A named vendor is not silently replaced by another selected vendor."""
        plan = AgentPlanner(enabled=False).plan(
            question="What about Salesforce?",
            context={"vendor_id": ADOBE, "vendor_name": "Adobe"},
            history=self.history, registry=self.registry,
        )
        self.assertIn("scoped to Adobe", plan.needs_clarification or "")
        self.assertFalse(plan.steps)

    def test_multiple_vendors_do_not_become_one_implicit_subject(self) -> None:
        """A comparison cannot cause the last returned vendor to become the subject."""
        outcomes = [
            ToolOutcome(
                tool="get_vendor", server="mcp-1-procurement", risk_class="read_only",
                operation="read", purpose="comparison", success=True,
                data={"vendor": {"id": vendor_id, "name": name}},
            )
            for vendor_id, name in ((ADOBE, "Adobe"), (SALESFORCE, "Salesforce"))
        ]
        memory = _conversation_memory(
            Plan(intent="comparison"), ExecutionResult(outcomes=outcomes),
        )
        self.assertEqual(memory, {})
        single_result = _conversation_memory(
            Plan(intent="comparison", extra={
                "multi_subject": True, "conversation_memory": {"topic": "spend"},
            }),
            ExecutionResult(outcomes=outcomes[:1]),
        )
        self.assertEqual(single_result, {"topic": "spend"})


class ConversationMemoryTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the full agent across repeated turns and action proposals."""

    async def asyncSetUp(self) -> None:
        """Wire the real agent and planner to isolated tool and store doubles."""
        self.pool = MemoryPool()
        self.store = MemoryStore()
        self.agent = AskAIAgent(
            Settings(), self.pool, planner=AgentPlanner(enabled=False),
            synthesizer=AnswerSynthesizer(Settings(), enabled=False), store=self.store,
        )
        self.trace_patch = patch("zellovest_agentic.agent.agent.trace_span", no_tracing)
        self.trace_patch.start()

    async def asyncTearDown(self) -> None:
        """Restore tracing after each test."""
        self.trace_patch.stop()

    async def ask(self, question: str, context: dict[str, Any] | None = None):
        """Continue the same owned conversation."""
        return await self.agent.answer(
            question=question, identity=IDENTITY, user_id=uuid.UUID(int=1),
            context=context if context is not None else {"vendor_id": None},
            conversation_id=self.store.conversation_id,
        )

    async def test_followups_survive_history_window_and_fetch_fresh_data(self) -> None:
        """A verified vendor survives the rolling window and drives fresh tool calls."""
        await self.ask("Tell me about Adobe")
        thanks = await self.ask("Thanks!")
        self.assertIn("welcome", thanks.answer)
        for _ in range(5):
            answer = await self.ask("How many licenses are unused?")
            self.assertIn("inactive seats 4", answer.answer)
        usage_calls = [args for tool, args in self.pool.calls if tool == "get_license_usage"]
        self.assertEqual(len(usage_calls), 5)
        self.assertTrue(all(args["vendor_id"] == ADOBE for args in usage_calls))
        await self.ask("What about its price?")
        search = [args for tool, args in self.pool.calls if tool == "search_contracts"][-1]
        self.assertEqual(search["vendor_id"], ADOBE)
        self.assertEqual(search["document_id"], DOCUMENT)

    async def test_task_proposal_and_confirmation_status(self) -> None:
        """A follow-up may prepare a task without claiming it was executed."""
        await self.ask("Tell me about Adobe")
        answer = await self.ask("Create a task to review it")
        self.assertEqual(len(answer.proposed_actions), 1)
        action = answer.proposed_actions[0]
        self.assertEqual(action.arguments["vendor_id"], ADOBE)
        self.assertFalse(action.executed)
        self.assertFalse(any(tool == "create_procurement_task" for tool, _ in self.pool.calls))
        affirmation = await self.ask("Yes, please")
        self.assertIn("confirmation control", affirmation.answer)
        self.assertFalse(any(tool == "create_procurement_task" for tool, _ in self.pool.calls))
        proposal_payload = next(
            message["payload"]["proposed_actions"][0]
            for message in self.store.messages
            if message.get("payload", {}).get("proposed_actions")
        )
        status = await self.ask("Was the task created?")
        self.assertIn("awaiting confirmation", status.answer)
        proposal_payload.update(executed=True, result={"status": "created", "workflow_id": "w1"})
        status = await self.ask("Was the task created?")
        self.assertIn("recorded as executed", status.answer)
        self.assertIn("created", status.answer)

    async def test_scope_reset_does_not_reuse_previous_vendor(self) -> None:
        """Switching to all suppliers prevents implicit reuse of the old subject."""
        await self.ask("Tell me about Adobe")
        answer = await self.ask(
            "What about its price?", {"vendor_id": None, "reset_subject": True},
        )
        self.assertIn("name the vendor", answer.answer)
        self.assertNotIn("reset_subject", self.store.scope)

    async def test_contract_followup_and_reminder_details(self) -> None:
        """A verified contract supports follow-up questions and a multi-turn reminder."""
        await self.ask("Show this contract", {"vendor_id": None, "contract_id": CONTRACT})
        memory = self.store.messages[-1]["payload"]["conversation_memory"]
        self.assertEqual(memory["reference_type"], "contract")
        self.assertEqual(memory["reference_id"], CONTRACT)
        await self.ask("When does it renew?")
        contract_calls = [args for tool, args in self.pool.calls if tool == "get_contract"]
        self.assertGreaterEqual(len(contract_calls), 2)
        self.assertEqual(contract_calls[-1]["contract_id"], CONTRACT)
        question = await self.ask("Create a reminder for it")
        self.assertIn("How many days", question.answer)
        acknowledgement = await self.ask("Okay")
        self.assertIn("How many days", acknowledgement.answer)
        invalid = await self.ask("300 days")
        self.assertIn("between 1 and 180", invalid.answer)
        response = await self.ask("30 days before")
        self.assertEqual(len(response.proposed_actions), 1)
        action = response.proposed_actions[0]
        self.assertEqual(action.tool, "create_renewal_reminder")
        self.assertEqual(action.arguments["contract_id"], CONTRACT)
        self.assertEqual(action.arguments["remind_before_days"], 30)
        self.assertFalse(action.executed)

    async def test_new_vendor_clears_previously_selected_contract(self) -> None:
        """A named vendor switch cannot reuse a contract from the prior vendor."""
        await self.ask("Show this contract", {"vendor_id": None, "contract_id": CONTRACT})
        previous_calls = len(self.pool.calls)
        await self.ask("What about Salesforce?")
        new_calls = self.pool.calls[previous_calls:]
        self.assertFalse(any(tool == "get_contract" for tool, _ in new_calls))
        self.assertIsNone(self.store.scope["contract_id"])
        await self.ask("How many licenses are unused?")
        usage = [args for tool, args in self.pool.calls if tool == "get_license_usage"][-1]
        self.assertEqual(usage["vendor_id"], SALESFORCE)

    async def test_invoice_followup_uses_verified_invoice(self) -> None:
        """An invoice follow-up keeps the exact previously retrieved invoice."""
        await self.ask("Show this invoice", {"vendor_id": None, "invoice_id": INVOICE})
        memory = self.store.messages[-1]["payload"]["conversation_memory"]
        self.assertEqual(memory["reference_type"], "invoice")
        self.assertEqual(memory["reference_id"], INVOICE)
        await self.ask("Why was it flagged?")
        invoice_calls = [args for tool, args in self.pool.calls if tool == "get_invoice"]
        self.assertGreaterEqual(len(invoice_calls), 2)
        self.assertEqual(invoice_calls[-1]["invoice_id"], INVOICE)

    async def test_short_followup_keeps_spend_topic_and_changes_year(self) -> None:
        """An elliptical year follow-up reuses the subject while changing the period."""
        await self.ask("What was our spend with Adobe in 2025?")
        await self.ask("What about 2024?")
        spend = [args for tool, args in self.pool.calls if tool == "calculate_spend"][-1]
        self.assertEqual(spend["vendor_id"], ADOBE)
        self.assertEqual((spend["start_date"], spend["end_date"]),
                         ("2024-01-01", "2024-12-31"))
        vendor_spend = [args for tool, args in self.pool.calls if tool == "get_vendor_spend"][-1]
        self.assertEqual(vendor_spend["start_date"], "2024-01-01")
        self.assertEqual(vendor_spend["end_date"], "2024-12-31")

    async def test_portfolio_spend_followup_remains_unscoped(self) -> None:
        """A year follow-up can retain a portfolio topic without inventing a vendor."""
        await self.ask("What was total spend in 2025?")
        await self.ask("What about 2024?")
        spend = [args for tool, args in self.pool.calls if tool == "calculate_spend"][-1]
        self.assertNotIn("vendor_id", spend)
        self.assertEqual(spend["start_date"], "2024-01-01")

    async def test_record_outside_selected_vendor_is_not_used(self) -> None:
        """A selected vendor cannot receive evidence from another vendor's record."""
        answer = await self.ask(
            "Show this contract", {"vendor_id": SALESFORCE, "contract_id": CONTRACT},
        )
        self.assertTrue(any(gap.code == "scope_mismatch" for gap in answer.data_gaps))
        self.assertFalse(any(item.tool == "get_contract" for item in answer.evidence))
        memory = self.store.messages[-1]["payload"]["conversation_memory"]
        self.assertEqual(memory["vendor_id"], SALESFORCE)
        self.assertNotIn("reference_id", memory)

    async def test_renewal_date_is_not_assumed_to_be_notice_deadline(self) -> None:
        """A reminder before renewal requires an explicit notice-deadline lead time."""
        await self.ask("Show this contract", {"vendor_id": None, "contract_id": CONTRACT})
        answer = await self.ask("Create a reminder 30 days before renewal")
        self.assertFalse(answer.proposed_actions)
        self.assertIn("notice deadline", answer.answer)


class ConversationStoreTests(unittest.IsolatedAsyncioTestCase):
    """Verify persistence adapters preserve scope and action state."""

    async def test_scope_updates_merge_and_clear_old_document(self) -> None:
        """Partial updates retain scope until the selected vendor changes."""
        row = SimpleNamespace(context={"vendor_id": ADOBE, "document_id": DOCUMENT})

        class Session:
            """Supply a mutable conversation row to the real store."""

            async def scalar(self, statement: Any) -> Any:
                """Return the conversation row."""
                return row

            async def commit(self) -> None:
                """Commit the in-memory row."""

        @asynccontextmanager
        async def session_context():
            """Yield the isolated session."""
            yield Session()

        store = ConversationStore()
        with patch("zellovest_agentic.agent.conversation.async_session_context", session_context):
            merged = await store.context(
                tenant_id="memory-test", user_id=uuid.UUID(int=1), conversation_id=uuid.uuid4(),
                update={"vendor_id": ADOBE},
            )
            self.assertEqual(merged["document_id"], DOCUMENT)
            changed = await store.context(
                tenant_id="memory-test", user_id=uuid.UUID(int=1), conversation_id=uuid.uuid4(),
                update={"vendor_id": SALESFORCE},
            )
        self.assertEqual(changed, {"vendor_id": SALESFORCE})

    async def test_history_excludes_interrupted_turn_and_includes_action_status(self) -> None:
        """The real history adapter exposes only completed, bounded context."""
        proposal = {
            "tool": "create_procurement_task", "executed": True,
            "arguments": {"title": "Review Adobe", "idempotency_key": "secret"},
            "result": {"status": "created", "workflow_id": "w1", "private": "ignored"},
        }
        rows = [
            SimpleNamespace(
                role="user", content="Interrupted", payload={"turn_status": "pending"},
            ),
            SimpleNamespace(role="assistant", content="Task prepared", payload={
                "conversation_memory": {"vendor_id": ADOBE, "vendor_name": "Adobe"},
                "proposed_actions": [proposal],
            }),
            SimpleNamespace(
                role="user", content="Create a task", payload={"turn_status": "complete"},
            ),
        ]

        class Result:
            """Expose rows in the order returned by the database."""

            def scalars(self):
                """Return the scalar result."""
                return self

            def all(self):
                """Return the selected rows."""
                return rows

        class Session:
            """Supply a recorded query result."""

            async def execute(self, statement: Any) -> Result:
                """Return the mocked result."""
                return Result()

        @asynccontextmanager
        async def session_context():
            """Yield the isolated session."""
            yield Session()

        store = ConversationStore()
        with patch("zellovest_agentic.agent.conversation.async_session_context", session_context):
            history = await store.history(
                tenant_id="memory-test", user_id=uuid.UUID(int=1),
                conversation_id=uuid.uuid4(), limit=3,
            )
        self.assertEqual(
            [entry["content"] for entry in history], ["Create a task", "Task prepared"],
        )
        action = history[-1]["actions"][0]
        self.assertEqual(action["status"], "executed")
        self.assertNotIn("idempotency_key", action["arguments"])
        self.assertNotIn("private", action["result"])


if __name__ == "__main__":
    unittest.main()
