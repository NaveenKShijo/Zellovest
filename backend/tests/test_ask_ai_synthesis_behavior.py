"""Exercise answer generation, abstention, and model failure for document questions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from zellovest_agentic.agent import synthesizer as synthesis
from zellovest_agentic.agent.executor import ExecutionResult
from zellovest_agentic.agent.llm import AgentLLMError
from zellovest_agentic.agent.planner import Plan
from zellovest_agentic.schemas.ask_ai import DataGap, EvidenceItem


def _document() -> EvidenceItem:
    """Return a source whose useful clause is in the parent context."""
    return EvidenceItem(
        evidence_id="ev-1", kind="document", title="Agreement.pdf", tool="search_contracts",
        server="mcp-2-documents", document_id="doc-1", page=4,
        excerpt="Automatic renewal", source_context="Renewal requires 90 days written notice.",
    )


def _synthesizer() -> synthesis.AnswerSynthesizer:
    """Configure a small but sufficient evidence budget."""
    return synthesis.AnswerSynthesizer(SimpleNamespace(agent_evidence_chars=6000))


def test_model_receives_question_and_context_and_returns_cited_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Document context reaches the model and the chat answer is its cited synthesis."""
    def complete(system: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        """Check the prompt and return a grounded response."""
        assert payload["question"] == "What is the notice period?"
        assert payload["tool_evidence"][0]["passage"] == "Renewal requires 90 days written notice."
        return {"answer": "The notice period is 90 days [ev-1].", "citations": ["ev-1"],
                "insufficient_evidence": False}

    monkeypatch.setattr(synthesis, "complete_json", complete)
    answer = _synthesizer().synthesize(question="What is the notice period?",
                                      plan=Plan(intent="general_question"),
                                      execution=ExecutionResult(evidence=[_document()]))
    assert answer.source == "llm"
    assert answer.answer == "The notice period is 90 days [1]."
    assert answer.citations[0].source_id == "doc-1"


def test_unrelated_hits_return_no_relevant_information(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit model abstention does not leak retrieved passages as an answer."""
    monkeypatch.setattr(synthesis, "complete_json", lambda *args, **kwargs: {
        "answer": "No relevant data", "citations": [], "insufficient_evidence": True,
    })
    result = _synthesizer().synthesize(question="What is the price?",
                                       plan=Plan(intent="general_question"),
                                       execution=ExecutionResult(evidence=[_document()]))
    assert "couldn't find relevant information" in result.answer
    assert "Automatic renewal" not in result.answer
    assert result.citations == []


def test_model_failure_reports_unavailability_without_pasting_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider error is not misrepresented as an answer or as missing index data."""
    def fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        """Simulate a failed model request."""
        raise AgentLLMError("unavailable")

    monkeypatch.setattr(synthesis, "complete_json", fail)
    result = _synthesizer().synthesize(question="What is the notice?",
                                       plan=Plan(intent="general_question"),
                                       execution=ExecutionResult(evidence=[_document()]))
    assert "couldn't generate a reliable answer" in result.answer
    assert "Automatic renewal" not in result.answer
    assert result.citations == []


def test_invalid_citations_get_one_repair_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry malformed grounded output without accepting invented citations."""
    calls: list[dict[str, Any]] = []

    def complete(system: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        """Return an invalid response first and a sourced answer after repair."""
        calls.append(payload)
        if len(calls) == 1:
            return {"answer": "It is 90 days.", "citations": ["ev-999"]}
        return {"answer": "It is 90 days [ev-1].", "citations": ["ev-1"]}

    monkeypatch.setattr(synthesis, "complete_json", complete)
    result = _synthesizer().synthesize(question="What is the notice?",
                                       plan=Plan(intent="general_question"),
                                       execution=ExecutionResult(evidence=[_document()]))
    assert len(calls) == 2 and "repair_instruction" in calls[1]
    assert result.answer == "It is 90 days [1]."
    assert len(result.citations) == 1


def test_empty_search_and_unavailable_index_are_distinguished() -> None:
    """A missing result is different from a failed search service."""
    plan = Plan(intent="general_question")
    no_matches = ExecutionResult(data_gaps=[DataGap(code="no_matches", message="none")])
    outage = ExecutionResult(data_gaps=[DataGap(code="unavailable", message="down",
                                                tool="search_contracts", retryable=True)])
    assert "couldn't find relevant information" in _synthesizer().synthesize(
        question="notice?", plan=plan, execution=no_matches).answer
    result = _synthesizer().synthesize(question="notice?", plan=plan, execution=outage)
    assert "unavailable" in result.answer
    assert "couldn't find relevant information" not in result.answer


def test_context_budget_keeps_passage_text_for_selected_documents() -> None:
    """Many hits do not shrink all passages to snippets too short to synthesize."""
    evidence = [_document().model_copy(update={"evidence_id": f"ev-{i}",
                                               "source_context": "x" * 3000})
                for i in range(20)]
    payload, _, _ = synthesis._evidence_payload(ExecutionResult(evidence=evidence), 6000)
    assert len(payload) == 4
    assert all(len(item["passage"]) >= 600 for item in payload)
