"""Regression tests for agreement discovery, evidence budgets, and index fencing."""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from zellovest_agentic.agent.agent import AskAIAgent
from zellovest_agentic.agent.executor import ExecutionResult, PlanExecutor, ToolOutcome
from zellovest_agentic.agent.planner import AgentPlanner, Plan, PlanStep
from zellovest_agentic.agent.synthesizer import (
    _bounded_json, _contract_observation, _structured_facts,
)
from zellovest_agentic.mcp import McpIdentity, McpToolResult
from zellovest_agentic.mcp.registry import ToolRegistry
from zellovest_shared.db.core import Vendor
from zellovest_shared.db.models import Base, ExtractionArtifact, Upload, UploadStatus
from zellovest_shared.db.transact import (
    Contract, ContractChangeType, ContractLine, ContractStatus, ContractTermsVersion,
    ContractVersion, DocStatus, DocType, Document,
)
from zellovest_shared.mcp_contracts import PROCUREMENT_ROLE, TOOL_CONTRACTS
from zellovest_workers.tasks import document_index


def test_obvious_product_question_uses_scoped_fast_route(monkeypatch) -> None:
    """A named vendor product-list question avoids an unnecessary planning call."""
    def unexpected_model(*args, **kwargs):
        """Reject accidental use of the planner model."""
        pytest.fail("the deterministic question should not call the planner model")

    monkeypatch.setattr("zellovest_agentic.agent.planner.complete_json", unexpected_model)
    plan = AgentPlanner().plan(question="Which products are in the Microsoft contract?",
                               context={}, history=[], registry=ToolRegistry(PROCUREMENT_ROLE))
    assert plan.source == "deterministic"
    assert plan.steps[0].tool == "get_vendor"
    assert plan.steps[0].arguments["vendor_name"] == "Microsoft"
    search = next(item for item in plan.steps if item.tool == "search_contracts")
    assert search.arguments["vendor_name"] == "Microsoft"


@pytest.mark.asyncio
@pytest.mark.parametrize("paginate", [False, True])
@pytest.mark.parametrize("scoped_document", [False, True])
@pytest.mark.parametrize("direct_contract", [False, True])
async def test_recovery_discovers_agreement_and_fetches_terms(
    paginate: bool, scoped_document: bool, direct_contract: bool,
) -> None:
    """A vendor result and empty document search trigger bounded structured recovery."""
    vendor_id, contract_id = str(uuid.uuid4()), str(uuid.uuid4())

    class Pool:
        """Return tenant-scoped discovery and contract responses."""

        def __init__(self) -> None:
            """Start an empty call log."""
            self.calls = []

        def registry_for(self, role):
            """Expose the real read-only tool contracts."""
            return ToolRegistry(role)

        async def call_tool(self, name, arguments, identity, **kwargs):
            """Return a discovery result or one page of agreement terms."""
            self.calls.append((name, arguments))
            data = ({"vendor_id": vendor_id, "contracts": [{"id": contract_id}],
                     "total_matching": 1, "next_offset": None}
                    if name == "list_vendor_contracts" else
                    {"contract": {"id": contract_id, "vendor_id": vendor_id,
                                  "commitment_available": False},
                     "terms": [{"description": "Product B" if arguments.get("terms_offset")
                                else "Product A", "unit_price": "10", "currency": "USD"}],
                     "terms_next_offset": 100 if paginate and not arguments.get("terms_offset")
                                          else None, "terms_as_of": "2026-01-01"})
            tool = TOOL_CONTRACTS[name]
            return McpToolResult(server=tool.server, tool=name, tool_version=tool.version,
                                 risk_class=tool.risk_class, operation=tool.operation,
                                 data=data, latency_ms=1, attempts=1, correlation_id="test",
                                 arguments_digest="test", result_size=100)

    pool = Pool()
    agent = AskAIAgent(SimpleNamespace(agent_max_plan_steps=6), pool,
                       planner=object(), synthesizer=object(), store=object())
    identity = McpIdentity(tenant_id="t", deployment_id="t", actor_id="u",
                           role=PROCUREMENT_ROLE, correlation_id="test")
    vendor = ToolOutcome(tool="get_vendor", server="mcp-1-procurement", risk_class="read_only",
                         operation="read", purpose="", success=True,
                         data={"vendor": {"id": vendor_id, "name": "Microsoft"}})
    document_id = str(uuid.uuid4())
    search_args = {"query": "products"}
    if scoped_document:
        search_args["document_id"] = document_id
    if direct_contract:
        plan = Plan(intent="contract", steps=(PlanStep("get_contract", {"contract_id": contract_id}),))
        execution = await agent.executor.execute(plan, identity, auto_execute_actions=False)
    else:
        execution = ExecutionResult(outcomes=[vendor])
        plan = Plan(intent="contract", steps=(PlanStep("search_contracts", search_args),))
    await agent._recover_contract_evidence(question="What products are in the contract?",
                                           plan=plan, execution=execution, identity=identity)
    expected_calls = ([] if direct_contract else ["list_vendor_contracts"]) + ["get_contract"]
    if paginate:
        expected_calls.append("get_contract")
    assert [name for name, _ in pool.calls] == expected_calls
    if not direct_contract:
        assert pool.calls[0][1]["vendor_id"] == vendor_id
        assert pool.calls[0][1].get("document_id") == (document_id if scoped_document else None)
    assert "Product A" in " ".join(_structured_facts(execution.evidence[-1]))
    if paginate:
        assert "Product B" in " ".join(_structured_facts(execution.evidence[-1]))
    assert "not confirmed" in " ".join(_structured_facts(execution.evidence[-1]))
    assert len({item.evidence_id for item in execution.evidence}) == len(execution.evidence)


def test_contract_evidence_preserves_complete_lines_and_marks_omissions() -> None:
    """Evidence budgets cannot cut a pricing term or silently claim completeness."""
    terms = [{"description": f"Product {n}", "unit_price": str(n), "currency": "USD"}
             for n in range(6)]
    data = {"contract": {"contract_number": "C1"}, "terms": terms, "terms_total": 6}
    full = json.loads(_contract_observation(data, 4000))
    assert len(full["terms"]) == 6 and not full["terms_partial"]
    limited = json.loads(_contract_observation(data, 240))
    assert len(limited["terms"]) < 6 and limited["terms_partial"]
    assert all("description" in term and "unit_price" in term for term in limited["terms"])
    truncated = json.loads(_bounded_json({"summary": "ok", "rows": ["x" * 500]}, 100))
    assert truncated == {"partial": True, "summary": "ok"}


@pytest.mark.asyncio
async def test_independent_reads_run_concurrently() -> None:
    """A slow read cannot prevent an independent read from starting."""
    started = 0
    both_started = asyncio.Event()

    class Pool:
        """Hold both read calls until they have started."""

        def registry_for(self, role):
            """Expose the real read-only tool contracts."""
            return ToolRegistry(role)

        async def call_tool(self, name, arguments, identity, **kwargs):
            """Signal when both independent calls have reached the transport."""
            nonlocal started
            started += 1
            if started == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            contract = TOOL_CONTRACTS[name]
            return McpToolResult(server=contract.server, tool=name, tool_version=contract.version,
                                 risk_class=contract.risk_class, operation=contract.operation,
                                 data={"summary": name}, latency_ms=1, attempts=1,
                                 correlation_id="test", arguments_digest="test", result_size=1)

    identity = McpIdentity(tenant_id="t", deployment_id="t", actor_id="u",
                           role=PROCUREMENT_ROLE, correlation_id="test")
    plan = Plan(intent="test", steps=(PlanStep("get_vendor", {"vendor_name": "Acme"}),
                                      PlanStep("find_renewals", {})))
    result = await PlanExecutor(Pool()).execute(plan, identity, auto_execute_actions=False)
    assert [item.tool for item in result.tool_calls] == ["get_vendor", "find_renewals"]
    assert all(item.success for item in result.tool_calls)


@pytest.mark.asyncio
async def test_contract_terms_respect_dates_and_do_not_invent_commitment(monkeypatch) -> None:
    """Pricing brackets do not become spend and future amendments do not apply early."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from zellovest_mcp import procurement

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    vendor_id, contract_id, line_id, first_id, second_id, source_id = (
        uuid.uuid4() for _ in range(6)
    )
    async with maker() as session:
        session.add_all([
            Vendor(id=vendor_id, tenant_id="t", name="Acme"),
            Document(id=source_id, tenant_id="t", filename="amendment.pdf", gcs_key="amendment",
                     mime_type="application/pdf", document_type=DocType.AMENDMENT,
                     status=DocStatus.EXTRACTED),
            Contract(id=contract_id, tenant_id="t", vendor_id=vendor_id, contract_number="C1",
                     status=ContractStatus.ACTIVE, start_date=date(2025, 1, 1),
                     end_date=date(2028, 12, 31)),
            ContractLine(id=line_id, tenant_id="t", contract_id=contract_id),
            ContractVersion(id=first_id, tenant_id="t", contract_id=contract_id, version_no=1,
                            change_type=ContractChangeType.ORIGINAL,
                            effective_from=date(2025, 1, 1), effective_to=date(2025, 12, 31)),
            ContractVersion(id=second_id, tenant_id="t", contract_id=contract_id, version_no=2,
                            change_type=ContractChangeType.AMENDMENT,
                            source_document_id=source_id,
                            effective_from=date(2026, 1, 1)),
            ContractTermsVersion(tenant_id="t", contract_id=contract_id, contract_line_id=line_id,
                                 contract_version_id=first_id, version_no=1, line_no=1,
                                 description="Old product", unit_price=10, currency="USD",
                                 qty_max=999, effective_from=date(2025, 1, 1),
                                 effective_to=date(2025, 12, 31)),
            ContractTermsVersion(tenant_id="t", contract_id=contract_id, contract_line_id=line_id,
                                 contract_version_id=second_id, version_no=2, line_no=1,
                                 description="Amended product", unit_price=20, currency="USD",
                                 qty_max=999, effective_from=date(2026, 1, 1)),
        ])
        await session.commit()

    @asynccontextmanager
    async def fake_session():
        """Open a session against the isolated contract ledger."""
        async with maker() as session:
            yield session

    monkeypatch.setattr(procurement, "async_session_context", fake_session)
    try:
        historical = await procurement.get_contract(
            SimpleNamespace(tenant_id="t"), {"contract_id": str(contract_id), "as_of": "2025-06-01"}
        )
        amended = await procurement.get_contract(
            SimpleNamespace(tenant_id="t"), {"contract_id": str(contract_id), "as_of": "2026-06-01"}
        )
        assert [term["description"] for term in historical["terms"]] == ["Old product"]
        assert [term["description"] for term in amended["terms"]] == ["Amended product"]
        assert amended["contract"]["current_annual_value"] is None
        assert amended["contract"]["commitment_available"] is False
        scoped = await procurement.list_vendor_contracts(
            SimpleNamespace(tenant_id="t"),
            {"vendor_id": str(vendor_id), "document_id": str(source_id)},
        )
        other = await procurement.list_vendor_contracts(
            SimpleNamespace(tenant_id="t"),
            {"vendor_id": str(vendor_id), "document_id": str(uuid.uuid4())},
        )
        assert scoped["total_matching"] == 1 and other["total_matching"] == 0
    finally:
        await engine.dispose()


def test_publication_guard_rejects_metadata_changed_during_embedding(monkeypatch) -> None:
    """An old embedding job cannot publish after a document is reassigned."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    upload_id, doc_id, vendor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with Session(engine) as session:
        vendor = Vendor(id=vendor_id, tenant_id="t", name="Acme")
        upload = Upload(id=upload_id, tenant_id="t", filename="a.pdf", gcs_key="a",
                        mime_type="application/pdf", size_expected=1, document_type="contract",
                        status=UploadStatus.COMPLETED)
        document = Document(id=doc_id, tenant_id="t", upload_id=upload_id, vendor_id=vendor_id,
                            filename="a.pdf", gcs_key="a", mime_type="application/pdf",
                            document_type=DocType.CONTRACT, status=DocStatus.EXTRACTED)
        artifact = ExtractionArtifact(tenant_id="t", upload_id=upload_id, source_gcs_key="a",
                                      artifact_gcs_key="artifact")
        session.add_all([vendor, upload, document, artifact])
        session.commit()
        old_version = document_index.document_source_version(document, artifact, vendor.name)
        document.vendor_id = None
        session.commit()
    monkeypatch.setattr(document_index, "get_sync_engine", lambda: engine)
    with pytest.raises(RuntimeError, match="changed during indexing"):
        with document_index._publication_guard("t", doc_id, upload_id, old_version):
            pytest.fail("stale metadata was published")
    engine.dispose()
