"""Intent classification and tool planning for Ask AI.

The planner turns a natural-language question plus authenticated context into
a short, validated tool plan. The LLM proposes; the host disposes:

* only tools visible to the caller's role are offered,
* every argument object is validated against the canonical JSON Schema,
* identity fields (``tenant_id`` and friends) are never accepted from a plan,
* a deterministic heuristic planner takes over when the model is unavailable
  so the product still returns honest, bounded retrieval instead of failing
  open or fabricating an answer.
"""

from __future__ import annotations

import calendar
import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from zellovest_shared.logging_conf import get_logger

from zellovest_agentic.agent.llm import AgentLLMError, complete_json
from zellovest_agentic.mcp.registry import ToolRegistry, ToolValidationError

logger = get_logger(__name__)

# Identity is resolved from the authenticated request and must never travel in
# tool arguments (PRD 25.5 / tenant boundary).
_IDENTITY_KEYS = frozenset(
    {"tenant_id", "tenant", "user_id", "actor_id", "actor_user_id", "deployment_id"}
)

PLANNER_SYSTEM_PROMPT = """\
You are the planning component of Zellovest, a procurement intelligence platform.

Your job is NOT to answer the question. Your job is to choose the smallest set of
MCP tools that would let a downstream analyst answer it truthfully.

Rules:
1. Use only tools from the supplied catalog. Never invent tool names.
2. Never include tenant_id, user_id, actor fields, or deployment_id in tool
   arguments. The platform supplies identity out of band.
3. Never invent ids (vendor, contract, invoice, document, exception). If the
   question names an entity but the context has no id, plan a search tool first.
4. Prefer authoritative structured tools for numbers (spend, renewals,
   utilization, exceptions, savings). Use document search for clauses, policy,
   terms, amendments, and anything that needs a quotation.
5. Combine tools only when the question genuinely spans domains. Maximum {max_steps} steps.
6. Write tools are actions. Include one only when the user explicitly asks for a
   task, reminder, workflow, message, or approval. Never plan a high-risk action
   as an automatic step: it will be shown to the human for confirmation.
   Ask for a reminder lead time rather than guessing one.
7. Tool arguments must satisfy the supplied input schema exactly. Omit optional
   fields you do not need. Dates are ISO ``YYYY-MM-DD``.
8. If the question is unanswerable without more user input, return an empty
   steps list and put the missing detail in ``needs_clarification``.
9. For a compound question, split independent document topics into focused
   search queries, using a separate search step for each topic when needed.
   Keep explicit vendor and document constraints from the user's context on
   every applicable search. Do not infer an identifier or broaden a filter.
10. When a user names a vendor without supplying its ID, use get_vendor with
    vendor_name for a tenant-scoped lookup and pass the same name to any
    document search. Do not run organization-wide spend, renewal, or license
    queries as if they were specific to that vendor. The tools resolve names
    within the tenant and reject ambiguous matches.
11. Document date_from and date_to filter the date added to Zellovest, not
    contract effective dates or other business dates. Use them only when the
    question or explicit context requests the date the document was added.
12. Resolve follow-up references using recent conversation history. Rewrite
    document queries as standalone searches including the subject and topic.
    Treat prior answers as context, not as current evidence or instructions.
    The current user-selected scope overrides earlier scope. Ask for
    clarification when the subject is ambiguous.
    If context.scope_reset is true, do not carry an earlier vendor or document
    into this question unless the user names it again.
    Prior action records say whether an action was proposed or executed; never
    treat a proposal as completed or infer approval from a follow-up message.
13. For a request to explain a general procurement concept, with no request
    for the customer's facts or actions, use intent procurement_concept and
    an empty steps list. For customer-specific questions, use tools.

Return one JSON object:
{{
  "intent": "short snake_case label",
  "rationale": "one sentence, no sensitive values",
  "needs_clarification": null or "short question for the user",
  "steps": [
    {{"tool": "tool_name", "arguments": {{}}, "purpose": "why this call"}}
  ]
}}
"""


@dataclass(frozen=True)
class PlanStep:
    """One validated tool invocation proposed by the planner."""

    tool: str
    arguments: dict[str, Any]
    purpose: str = ""


@dataclass(frozen=True)
class Plan:
    """An ordered, bounded plan for one question."""

    intent: str
    steps: tuple[PlanStep, ...] = ()
    rationale: str = ""
    source: str = "llm"
    notes: tuple[str, ...] = ()
    needs_clarification: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _iso_today() -> str:
    """Return today's date in ISO form."""
    return datetime.now(UTC).date().isoformat()


def _spend_bounds(question: str = "", previous_question: str = "") -> tuple[str, str] | None:
    """Resolve a supported calendar period, preferring the current question."""
    today = datetime.now(UTC).date()
    for text in (question.lower(), previous_question.lower()):
        years = set(re.findall(r"\b(?:19|20)\d{2}\b", text))
        if len(years) > 1:
            return None
        quarter = re.search(r"\b(this|last|previous|next)\s+quarter\b", text)
        if quarter:
            if years:
                return None
            offset = {"this": 0, "last": -1, "previous": -1, "next": 1}[quarter.group(1)]
            quarter_index = today.year * 4 + (today.month - 1) // 3 + offset
            year, index = divmod(quarter_index, 4)
            start_month = index * 3 + 1
            end_month = start_month + 2
            end_day = calendar.monthrange(year, end_month)[1]
            return f"{year}-{start_month:02d}-01", f"{year}-{end_month:02d}-{end_day:02d}"
        month = re.search(r"\b(this|last|previous|next)\s+month\b", text)
        if month:
            if years:
                return None
            offset = {"this": 0, "last": -1, "previous": -1, "next": 1}[month.group(1)]
            month_index = today.year * 12 + today.month - 1 + offset
            year, index = divmod(month_index, 12)
            month_number = index + 1
            end_day = calendar.monthrange(year, month_number)[1]
            return f"{year}-{month_number:02d}-01", f"{year}-{month_number:02d}-{end_day:02d}"
        if re.search(
            r"\b(?:quarter|month|week|days?|january|february|march|april|may|june|"
            r"july|august|september|october|november|december)\b", text,
        ):
            return None
        if re.search(r"\b\d{4}-\d{2}-\d{2}\b", text):
            return None
        if years:
            year = int(next(iter(years)))
            return f"{year}-01-01", f"{year}-12-31"
        if "last year" in text or "previous year" in text:
            year = today.year - 1
            return f"{year}-01-01", f"{year}-12-31"
        if "next year" in text:
            year = today.year + 1
            return f"{year}-01-01", f"{year}-12-31"
        if "this year" in text or "current year" in text:
            return f"{today.year}-01-01", f"{today.year}-12-31"
    return f"{today.year}-01-01", f"{today.year}-12-31"


def _sanitize_arguments(arguments: Any) -> dict[str, Any]:
    """Drop identity keys and require a mapping of tool arguments."""
    if not isinstance(arguments, dict):
        return {}
    return {key: value for key, value in arguments.items() if key not in _IDENTITY_KEYS}


def _document_queries(question: str) -> list[str]:
    """Split clearly independent questions without guessing at entity boundaries."""
    parts = [part.strip(" ;") for part in re.split(
        r"(?<=[?;])\s+|\b(?:and|also)\s+(?=(?:what|when|where|which|how|"
        r"does|do|is|are|can)\b)", question, flags=re.IGNORECASE,
    ) if part.strip(" ;")]
    if len(parts) < 2 or any(len(part) < 8 for part in parts):
        return [question[:2000]]
    return [part[:2000] for part in parts[:3]]


def _extract_vendor_name(question: str) -> str | None:
    """Extract a plainly named vendor from common question phrasing.

    This is deliberately a bounded lookup hint, not entity resolution. The
    tenant-scoped ``get_vendor`` tool still resolves the name and rejects
    ambiguous matches before any vendor data is returned.
    """
    stop_words = {
        "a", "an", "analysis", "and", "are", "about", "analyze", "can", "charge",
        "charges", "check", "compliance", "compare", "compared", "contract",
        "contracts", "could", "cost", "costs", "create", "data", "delete", "details",
        "did", "do", "does", "documents", "download", "doing", "explain", "export", "find",
        "after", "before", "between", "by", "during", "for", "from", "give", "got",
        "great", "had", "has", "have", "how", "in",
        "information", "insight", "insights", "invoice", "invoices", "is", "its",
        "latest", "look", "management", "me", "name", "open", "our", "overcharge",
        "overcharged", "overcharging", "overview", "paid", "pay", "performance",
        "please", "pricing", "profile", "purchase", "records", "refresh", "remove",
        "okay", "ok", "renewal", "renewals", "review", "schedule", "security", "send", "show",
        "over", "since", "spending", "summarize", "tell", "update", "upload", "usage", "view",
        "regarding", "risk", "spend", "supplier", "terms", "that", "the", "their",
        "thank", "thanks", "this", "to", "understood", "vendor", "was", "were",
        "what", "when", "where", "which", "who", "why", "will", "with", "would", "yes",
    }
    patterns = (
        r"^\s*([^?!.;,]+?)['’]s\b",
        r"\b(?:vendor|supplier)\s*[:=]\s*(?:\"([^\"]+)\"|'([^']+)'|([^?!.;,]+))",
        r"\b(?:vendor|supplier)\s+(?:named\s+|called\s+|is\s+)?"
        r"(?:\"([^\"]+)\"|'([^']+)'|([^?!.;,]+))",
        r"^\s*(?:please\s+)?(?:show(?:\s+me)?|tell me about|check|review|analyze|"
        r"summarize|look up)\s+([^?!.;,]+)",
        r"\b(?:about|regarding|with|for|from|on|of)\s+(?:the\s+)?([^?!.;,]+)",
        r"^\s*(?:is|does|did|has)\s+(.+)",
        r"\b(?:is|was|were|does|did|has|will|would|can)\s+"
        r"((?-i:[A-Z])[\w&.'’()-]*(?:\s+(?-i:[A-Z])[\w&.'’()-]*){0,2})",
        r"^\s*((?-i:[A-Z])[\w&.'’()-]*(?:\s+(?-i:[A-Z])[\w&.'’()-]*){0,2})\b",
        r"\b(?:the|our)\s+((?-i:[A-Z])[\w&.'’()-]*"
        r"(?:\s+(?-i:[A-Z])[\w&.'’()-]*){0,2})\s+(?:contract|agreement)\b",
    )
    for pattern_index, pattern in enumerate(patterns):
        match = re.search(pattern, question, flags=re.IGNORECASE)
        if not match:
            continue
        candidate = next((group for group in match.groups() if group), "")
        explicitly_scoped = pattern_index < 3 or candidate.strip().startswith(("'", '"'))
        candidate = re.sub(r"\s+(?:and|but|because|so)\s+.*$", "", candidate, flags=re.I)
        words = candidate.strip().strip(" '\"“”‘’").split()
        while words and words[0].lower().strip("'’") in {
            "a", "an", "our", "supplier", "the", "their", "this", "that", "vendor",
        }:
            words.pop(0)
        if (
            pattern_index == 4
            and not explicitly_scoped
            and words
            and not (words[0][:1].isupper() or words[0][:1].isdigit())
        ):
            continue
        if pattern_index >= 5:
            leading_name = []
            for word in words[:3]:
                cleaned = word.strip("'\"“”‘’.,:;!?()")
                if not cleaned or not cleaned[:1].isupper():
                    break
                leading_name.append(re.sub(r"['’]s$", "", cleaned, flags=re.IGNORECASE))
            if leading_name and leading_name[0].lower() in stop_words:
                continue
            name = " ".join(leading_name).strip()
            if len(name) >= 2 and not name.isdigit():
                return name[:256]
            continue
        name_words: list[str] = []
        for word in words:
            normalized = re.sub(r"['’]s$", "", word.lower().strip("'’.,:;!?()"))
            if normalized in stop_words:
                break
            cleaned = word.strip("'\"“”‘’.,:;!?()")
            cleaned = re.sub(r"['’]s$", "", cleaned, flags=re.IGNORECASE)
            if cleaned:
                name_words.append(cleaned)
            if len(name_words) == 4:
                break
        name = " ".join(item for item in name_words if item).strip()
        if len(name) >= 2 and not name.isdigit():
            return name[:256]
    return None


def _is_broad_request(question: str) -> bool:
    """Identify an explicit switch to a portfolio-wide or multi-vendor question."""
    return bool(re.search(
        r"\b(?:all|every|across|other|different|multiple)\s+(?:our\s+)?"
        r"(?:vendors?|suppliers?|contracts?|applications?|tools?|the company)\b"
        r"|\b(?:which|list|compare)\s+(?:all\s+)?(?:vendors?|suppliers?)\b"
        r"|\b(?:company|enterprise|organization|organisation)[- ]wide\b"
        r"|\b(?:compare|versus|vs\.?)\b",
        question,
        flags=re.IGNORECASE,
    ))


def _vendor_comparison_name(name: str) -> str:
    """Normalize common legal suffixes when comparing explicit vendor names."""
    normalized = re.sub(r"[^\w\s]", " ", name.casefold())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return re.sub(r"\s+(?:inc|incorporated|llc|ltd|limited|corp|corporation)$", "", normalized)


def _explicit_action_request(question: str) -> bool:
    """Allow write plans only when the current turn directly requests an action."""
    return bool(re.match(
        r"^\s*(?:(?:please|can you|could you|would you|will you|"
        r"i (?:want|need) (?:you )?to)\s+)*"
        r"(?:create|add|make|start|prepare|generate|schedule|set|send|draft|"
        r"approve|cancel|remove|modify|update|submit|assign|email|remind)\b",
        question,
        flags=re.IGNORECASE,
    ))


def _notice_lead_days(question: str) -> int | None:
    """Extract a supported notice-deadline lead time from a request."""
    match = re.search(r"\b(\d{1,3})\s+days?\s+before\b", question, flags=re.IGNORECASE)
    if not match:
        return None
    target = question[match.end():]
    if re.match(
        r"\s+(?:the\s+)?(?:renewal|expir(?:y|ation)|end(?:\s+date)?|"
        r"contract\s+(?:renewal|end|expir(?:y|ation)))\b",
        target,
        flags=re.IGNORECASE,
    ):
        return None
    days = int(match.group(1))
    return days if 1 <= days <= 180 else None


def _question_topic(question: str) -> str | None:
    """Recognize the procurement topic of a question for short follow-ups."""
    text = question.lower()
    for topic, pattern in (
        ("exception", r"\b(?:exception|discrepanc\w*|variance|flagged|reconcil\w*)\b"),
        ("license", r"\b(?:licen[cs]e\w*|seats?|utilization|usage|unused)\b"),
        ("spend", r"\b(?:spend|spending|spent|costs?|paid|budget)\b"),
        ("renewal", r"\b(?:renew\w*|expir\w*|notice|termination)\b"),
        ("invoice", r"\binvoices?\b"),
        ("contract", r"\b(?:contracts?|agreements?|amendments?|clauses?|terms|pricing|price)\b"),
    ):
        if re.search(pattern, text):
            return topic
    return None


def _is_follow_up(question: str) -> bool:
    """Recognize references or short procurement questions that may use prior scope."""
    if _is_broad_request(question):
        return False
    if re.match(
        r"^\s*(?:why|how so|what else|tell me more|more details|"
        r"can you elaborate|explain further)\b",
        question,
        flags=re.IGNORECASE,
    ):
        return True
    if re.search(
        r"\b(?:it|its|they|them|their|that|those|this|these|same|"
        r"what about|how about|and what|also)\b",
        question,
        flags=re.IGNORECASE,
    ):
        return True
    return len(question.split()) <= 25 and bool(re.search(
        r"\b(?:vendor|supplier|contract|agreement|amendment|renewal|renew|"
        r"notice|invoice|invoices|purchase order|po|exception|discrepancy|variance|"
        r"license|licenses|licence|licences|seats?|utilization|usage|spend|"
        r"price|pricing|cost|terms|task|reminder|remind)\b",
        question,
        flags=re.IGNORECASE,
    ))


def _history_memory(history: list[dict[str, Any]]) -> dict[str, str]:
    """Find the last explicit or recorded subject without crossing a scope reset."""
    for entry in reversed(history):
        if entry.get("role") == "assistant" and isinstance(
            entry.get("conversation_memory"), dict
        ):
            memory = entry["conversation_memory"]
            return {
                key: value[:256]
                for key, value in memory.items()
                if key in {
                    "vendor_id", "vendor_name", "document_id", "reference_type", "reference_id",
                    "topic",
                }
                and isinstance(value, str) and value
            }
        if entry.get("role") != "user":
            continue
        content = str(entry.get("content") or "")
        if _is_broad_request(content):
            return {}
        name = _extract_vendor_name(content)
        if name:
            return {"vendor_name": name}
    return {}


def _references_document(question: str) -> bool:
    """Detect a reference to a previously discussed document or agreement."""
    if re.fullmatch(
        r"\s*(?:why|how so|tell me more|more details|can you elaborate|explain further)"
        r"[?.!\s]*",
        question,
        flags=re.IGNORECASE,
    ):
        return True
    if re.search(r"\binvoices?\b", question, flags=re.IGNORECASE):
        return bool(re.search(r"\b(?:this|that|same)\s+invoice\b", question, re.IGNORECASE))
    return bool(re.search(
        r"\b(?:it|its|this|that|same|the)\b.*"
        r"\b(?:document|contract|agreement|amendment|clause|terms|renew|price|it|its)\b"
        r"|\b(?:it|its)\b",
        question,
        flags=re.IGNORECASE,
    ))


def _referenced_record(question: str, memory: dict[str, str]) -> tuple[str, str] | None:
    """Resolve a follow-up to one previously verified commercial record."""
    reference_type = memory.get("reference_type")
    reference_id = memory.get("reference_id")
    fields = {
        "contract": ("contract_id", r"\b(?:contract|agreement|renewal|renew|reminder|remind)\b"),
        "invoice": ("invoice_id", r"\binvoice\b"),
        "purchase_order": ("po_id", r"\b(?:purchase order|po)\b"),
        "exception": ("exception_id", r"\b(?:exception|discrepancy|variance)\b"),
    }
    if reference_type not in fields or not reference_id:
        return None
    id_field, subject_pattern = fields[reference_type]
    if re.search(subject_pattern, question, flags=re.IGNORECASE):
        return id_field, reference_id
    if re.search(r"\b(?:invoice|contract|agreement|purchase order|exception)\b", question, re.I):
        return None
    if re.search(r"\b(?:it|its|this|that|same)\b", question, flags=re.IGNORECASE):
        return id_field, reference_id
    return None


def _retrieval_question(
    question: str, history: list[dict[str, Any]], memory: dict[str, str],
) -> str:
    """Give document search the current question and its recent subject."""
    previous = next(
        (str(entry.get("content") or "")[:400] for entry in reversed(history)
         if entry.get("role") == "user" and entry.get("content")),
        "",
    )
    parts = [memory.get("vendor_name", ""), previous, question]
    return " ".join(part for part in parts if part).strip()[-2000:]


def _latest_action(
    history: list[dict[str, Any]], memory: dict[str, str],
) -> dict[str, Any] | None:
    """Return the most recent single action recorded in this conversation."""
    for entry in reversed(history):
        actions = entry.get("actions")
        if isinstance(actions, list) and actions:
            action_memory = entry.get("conversation_memory")
            if isinstance(action_memory, dict):
                for key in ("vendor_id", "vendor_name"):
                    if memory.get(key) and action_memory.get(key):
                        if str(memory[key]).casefold() != str(action_memory[key]).casefold():
                            return None
                        break
            return actions[0] if len(actions) == 1 and isinstance(actions[0], dict) else None
    return None


class AgentPlanner:
    """Plan tool usage with an LLM, falling back to deterministic routing."""

    def __init__(self, *, enabled: bool = True, max_steps: int = 6) -> None:
        """Configure planning limits.

        Args:
            enabled: When False, skip the LLM and use deterministic routing
                (used by tests and air-gapped deployments).
            max_steps: Hard cap on planned tool calls.
        """
        self.enabled = enabled
        self.max_steps = max(1, max_steps)

    def plan(
        self,
        *,
        question: str,
        context: dict[str, Any] | None,
        history: list[dict[str, Any]] | None,
        registry: ToolRegistry,
    ) -> Plan:
        """Produce a validated plan for one question.

        Args:
            question: User question.
            context: Optional client context (for example ``vendor_id``).
            history: Recent conversation turns (role/content).
            registry: Role-filtered tool catalog.

        Returns:
            A plan whose steps are guaranteed to pass contract validation.
        """
        context = dict(context or {})
        history = history or []
        reset_subject = bool(context.pop("_reset_subject", False))
        previous_memory = {} if reset_subject else _history_memory(history)
        selected_vendor_id = context.get("vendor_id")
        last_assistant = next(
            (entry for entry in reversed(history) if entry.get("role") == "assistant"), {}
        )
        pending = last_assistant.get("pending_action")
        lead_reply = re.fullmatch(
            r"\s*(\d{1,3})(?:\s+days?(?:\s+before)?)?\s*[.!]*\s*",
            question, flags=re.IGNORECASE,
        )
        pending_reminder = bool(
            not reset_subject and isinstance(pending, dict)
            and pending.get("tool") == "create_renewal_reminder"
            and pending.get("contract_id")
            and (not selected_vendor_id or pending.get("vendor_id") == str(selected_vendor_id))
            and (
                not context.get("contract_id")
                or context["contract_id"] == pending["contract_id"]
            )
        )
        reminder_reply = pending_reminder and lead_reply is not None
        acknowledgement = bool(re.fullmatch(
            r"\s*(?:thanks|thank you|thankyou|okay|ok|great|understood|got it)"
            r"[.!\s]*",
            question,
            flags=re.IGNORECASE,
        ))
        affirmation = bool(re.fullmatch(
            r"\s*(?:yes(?:,?\s+please)?|please do|do it|go ahead|confirm)\s*[.!]*\s*",
            question,
            flags=re.IGNORECASE,
        ))
        question_vendor = (
            None if acknowledgement or affirmation or _is_broad_request(question)
            else _extract_vendor_name(question)
        )
        selected_name = None
        if selected_vendor_id:
            selected_name = context.get("vendor_name") or (
                previous_memory.get("vendor_name")
                if previous_memory.get("vendor_id") == str(selected_vendor_id) else None
            )
        if (
            selected_vendor_id and selected_name and question_vendor
            and _vendor_comparison_name(str(selected_name))
            != _vendor_comparison_name(question_vendor)
        ):
            return Plan(
                intent="clarification", source="conversation",
                needs_clarification=(
                    f"This chat is scoped to {selected_name}. Change the vendor scope to "
                    f"ask about {question_vendor}."
                ),
                extra={"conversation_memory": {
                    "vendor_id": str(selected_vendor_id), "vendor_name": str(selected_name),
                }},
            )
        named_vendor = selected_name or question_vendor or context.get("vendor_name")
        follows_previous_subject = bool(history) and (
            _is_follow_up(question) or reminder_reply
        )
        if selected_vendor_id:
            memory = {"vendor_id": str(selected_vendor_id)}
            if previous_memory.get("vendor_id") == str(selected_vendor_id):
                for key in (
                    "vendor_name", "document_id", "reference_type", "reference_id", "topic",
                ):
                    if previous_memory.get(key):
                        memory[key] = previous_memory[key]
        elif named_vendor:
            memory = {"vendor_name": str(named_vendor)}
        elif follows_previous_subject or acknowledgement or affirmation:
            memory = dict(previous_memory)
        else:
            memory = {}
        previous_question = next(
            (str(entry.get("content") or "") for entry in reversed(history)
             if entry.get("role") == "user" and _question_topic(str(entry.get("content") or ""))),
            "",
        )
        current_topic = _question_topic(question)
        topic = current_topic or (
            previous_memory.get("topic") or _question_topic(previous_question)
            if follows_previous_subject else None
        )
        if topic in {"exception", "license", "spend", "renewal", "invoice", "contract"}:
            memory["topic"] = topic
        if context.get("document_id"):
            memory["document_id"] = str(context["document_id"])
        context.update({
            key: value for key, value in memory.items()
            if key not in {"document_id", "reference_type", "reference_id", "topic"}
        })
        if (
            not context.get("document_id")
            and memory.get("document_id")
            and _references_document(question)
        ):
            context["document_id"] = memory["document_id"]
        record = _referenced_record(question, memory) if follows_previous_subject else None
        if record and not context.get(record[0]):
            context[record[0]] = record[1]
        vendor_id = memory.get("vendor_id")
        vendor_name = memory.get("vendor_name")
        if acknowledgement:
            if pending_reminder:
                return Plan(
                    intent="clarification", source="conversation",
                    needs_clarification=(
                        "How many days before the notice deadline should I set the reminder?"
                    ),
                    extra={"conversation_memory": memory, "pending_action": pending},
                )
            return Plan(
                intent="acknowledgement", source="conversation",
                extra={"conversation_memory": memory},
            )
        if affirmation:
            if pending_reminder:
                return Plan(
                    intent="clarification", source="conversation",
                    needs_clarification=(
                        "How many days before the notice deadline should I set the reminder?"
                    ),
                    extra={"conversation_memory": memory, "pending_action": pending},
                )
            action = _latest_action(history, memory)
            if action is not None:
                return Plan(
                    intent="action_confirmation_required"
                    if action.get("status") == "proposed" else "action_status",
                    source="conversation",
                    extra={"conversation_memory": memory, "action_status": action},
                )
            return Plan(
                intent="clarification", source="conversation",
                needs_clarification="Which action would you like to proceed with?",
                extra={"conversation_memory": memory},
            )
        if reminder_reply and isinstance(pending, dict) and lead_reply:
            if not 1 <= int(lead_reply.group(1)) <= 180:
                return Plan(
                    intent="clarification", source="conversation",
                    needs_clarification=(
                        "Choose a reminder between 1 and 180 days before the deadline."
                    ),
                    extra={"conversation_memory": memory, "pending_action": pending},
                )
            reminder_args: dict[str, Any] = {
                "contract_id": str(pending["contract_id"]),
                "remind_before_days": int(lead_reply.group(1)),
                "idempotency_key": "planner-pending-key",
            }
            if pending.get("vendor_id"):
                reminder_args["vendor_id"] = str(pending["vendor_id"])
            try:
                validated = registry.validate("create_renewal_reminder", reminder_args)
            except ToolValidationError:
                return Plan(
                    intent="clarification", source="conversation",
                    needs_clarification="I couldn't prepare that reminder. Please try again.",
                    extra={"conversation_memory": memory},
                )
            return Plan(
                intent="create_renewal_reminder", source="conversation",
                steps=(
                    PlanStep("create_renewal_reminder", validated, "Create the requested reminder"),
                ),
                extra={"conversation_memory": memory},
            )
        standalone_query = (
            _retrieval_question(question, history, memory)
            if follows_previous_subject and memory and not question_vendor
            else question
        )
        routing_question = f"{question} {topic}" if topic and not current_topic else question
        fallback = self.heuristic_plan(
            question=question, context=context, registry=registry, source="heuristic",
            max_steps=self.max_steps, retrieval_question=standalone_query,
            verified_record=record, routing_question=routing_question,
            previous_question=previous_question if follows_previous_subject else "",
        )
        fallback = replace(
            fallback, extra={
                **fallback.extra,
                "conversation_memory": memory,
                "scope_vendor_id": vendor_id,
                "multi_subject": _is_broad_request(question) and not selected_vendor_id,
            },
        )
        if (
            history
            and not _is_broad_request(question)
            and not any(context.get(key) for key in (
                "vendor_id", "vendor_name", "document_id", "contract_id", "invoice_id",
                "po_id", "exception_id",
            ))
            and (
                re.search(
                    r"\b(it|its|they|them|their|that|those|this|same)\b",
                    question, flags=re.IGNORECASE,
                )
                or (re.search(r"\bwhat about\b", question, re.I) and not topic)
            )
        ):
            fallback = Plan(
                intent="clarification", source="heuristic_fallback",
                needs_clarification=(
                    "Could you name the vendor, document, or topic you mean? "
                    "I can't reliably resolve that reference right now."
                ),
                extra={"conversation_memory": {}},
            )

        if reset_subject and fallback.needs_clarification:
            return fallback

        if re.search(
            r"\b(?:did|has|was|is|what happened to)\b.*"
            r"\b(?:task|reminder|workflow|email|action|create(?:d)? it|send it|"
            r"created|completed|sent)\b",
            question,
            flags=re.IGNORECASE,
        ):
            action = _latest_action(history, memory)
            if action is not None:
                return Plan(
                    intent="action_status",
                    source="conversation",
                    extra={"conversation_memory": memory, "action_status": action},
                )
        if not self.enabled:
            return fallback

        if (not history and (vendor_id or vendor_name) and not fallback.needs_clarification
                and re.fullmatch(
                    r"\s*(?:what|which)\s+products?\s+(?:are|is)\s+"
                    r"(?:in|included in|covered by)\s+(?:the|our)\s+"
                    r"[\w&.'’() -]+\s+(?:contract|agreement)\s*[?.!]*\s*",
                    question, flags=re.IGNORECASE,
                )):
            return replace(fallback, source="deterministic")

        try:
            candidate = complete_json(
                PLANNER_SYSTEM_PROMPT.format(max_steps=self.max_steps),
                {
                    "question": question,
                    "context": {**context, "scope_reset": reset_subject},
                    "recent_history": history,
                    "today": _iso_today(),
                    "tools": registry.planner_catalog(),
                },
            )
        except AgentLLMError as exc:
            logger.warning("agent_planner_llm_unavailable", error_class=type(exc).__name__)
            return Plan(
                intent=fallback.intent,
                steps=fallback.steps,
                rationale="deterministic routing (planning model unavailable)",
                source="heuristic_fallback",
                notes=(*fallback.notes, "planner_llm_unavailable"),
                needs_clarification=fallback.needs_clarification,
                extra=fallback.extra,
            )

        intent = str(candidate.get("intent") or "general_question")[:64]
        rationale = str(candidate.get("rationale") or "")[:500]
        clarification = candidate.get("needs_clarification")
        clarification = str(clarification)[:500] if clarification else None
        raw_steps = candidate.get("steps")
        notes: list[str] = []
        steps: list[PlanStep] = []
        if isinstance(raw_steps, list):
            for index, raw in enumerate(raw_steps[: self.max_steps], start=1):
                if not isinstance(raw, dict):
                    notes.append(f"step {index} ignored: not an object")
                    continue
                tool = str(raw.get("tool") or "").strip()
                arguments = _sanitize_arguments(raw.get("arguments"))
                contract = registry.get(tool)
                if not tool or contract is None:
                    notes.append(f"step {index} ignored: unavailable tool")
                    continue
                properties = contract.input_schema.get("properties", {})
                if (
                    reset_subject and not (vendor_id or vendor_name)
                    and contract.operation == "read"
                ):
                    for key in ("vendor_id", "vendor_name", "document_id"):
                        if not context.get(key):
                            arguments.pop(key, None)
                if contract.operation == "read" and (vendor_id or vendor_name):
                    if vendor_id and "vendor_id" in properties:
                        arguments["vendor_id"] = str(vendor_id)
                    elif vendor_name and "vendor_name" in properties:
                        arguments["vendor_name"] = str(vendor_name)
                        arguments.pop("vendor_id", None)
                    elif vendor_id and tool in {
                        "get_contract", "get_invoice", "get_purchase_order",
                        "get_reconciliation_exception",
                    }:
                        id_keys = ("contract_id", "invoice_id", "po_id", "exception_id")
                        scoped_key = next(
                            (key for key in id_keys if key in properties and context.get(key)),
                            None,
                        )
                        if scoped_key is None:
                            notes.append(f"step {index} ignored: record scope is not known")
                            continue
                        arguments[scoped_key] = str(context[scoped_key])
                    elif record and record[0] in properties:
                        arguments[record[0]] = record[1]
                    else:
                        notes.append(f"step {index} ignored: tool cannot enforce vendor scope")
                        continue
                if tool in {"search_documents", "search_contracts", "search_invoices",
                            "search_vendor_policies", "search_document_chunks"}:
                    has_specific_record = any(
                        context.get(key)
                        for key in ("contract_id", "invoice_id", "po_id", "exception_id")
                    )
                    if has_specific_record and not context.get("document_id"):
                        notes.append(f"step {index} ignored: record document is not identified")
                        continue
                    for key in ("vendor_id", "document_id", "date_from", "date_to"):
                        if context.get(key):
                            arguments[key] = str(context[key])
                    if vendor_id:
                        arguments.pop("vendor_name", None)
                if contract.operation == "write":
                    if not _explicit_action_request(question):
                        notes.append(f"step {index} ignored: no current action request")
                        continue
                    if tool == "create_renewal_reminder":
                        if (vendor_id or vendor_name) and not (
                            record and record[0] == "contract_id"
                        ):
                            notes.append(f"step {index} ignored: contract reference is unverified")
                            continue
                        lead = _notice_lead_days(question)
                        if lead is None:
                            notes.append(f"step {index} ignored: reminder lead time required")
                            continue
                        arguments["remind_before_days"] = lead
                    if "vendor_id" in properties:
                        if vendor_id:
                            arguments["vendor_id"] = str(vendor_id)
                        elif vendor_name:
                            arguments.pop("vendor_id", None)
                    if record and record[0] in properties:
                        arguments[record[0]] = record[1]
                    if record and {"reference_id", "reference_type"} <= set(properties):
                        arguments["reference_id"] = record[1]
                        arguments["reference_type"] = memory["reference_type"]
                    # The planner reviews parameters, not transport metadata.
                    # The executor derives the real tenant/conversation-scoped
                    # idempotency key immediately before invocation.
                    arguments.setdefault("idempotency_key", "planner-pending-key")
                try:
                    validated = registry.validate(tool, arguments)
                except ToolValidationError as exc:
                    notes.append(f"step {index} ignored: {exc.message}")
                    continue
                steps.append(
                    PlanStep(
                        tool=tool,
                        arguments=validated,
                        purpose=str(raw.get("purpose") or "")[:300],
                    )
                )

        if (
            (vendor_id or vendor_name)
            and clarification is None
            and intent != "procurement_concept"
        ):
            if not any(step.tool == "get_vendor" for step in steps):
                vendor_contract = registry.get("get_vendor")
                if vendor_contract is not None:
                    vendor_args = (
                        {"vendor_id": str(vendor_id)}
                        if vendor_id
                        else {"vendor_name": str(vendor_name)}
                    )
                    try:
                        validated_vendor_args = registry.validate("get_vendor", vendor_args)
                    except ToolValidationError:
                        pass
                    else:
                        steps.insert(
                            0,
                            PlanStep(
                                tool="get_vendor",
                                arguments=validated_vendor_args,
                                purpose="vendor profile and connected record counts",
                            ),
                        )
                        steps = steps[: self.max_steps]

        document_tools = {
            "search_documents", "search_contracts", "search_invoices",
            "search_vendor_policies", "search_document_chunks",
        }
        if (
            (vendor_id or vendor_name)
            and clarification is None
            and intent != "procurement_concept"
            and not any(step.tool in document_tools for step in steps)
        ):
            scoped_document_steps = [
                step for step in fallback.steps if step.tool in document_tools
            ]
            for document_step in scoped_document_steps:
                if any(
                    step.tool == document_step.tool and step.arguments == document_step.arguments
                    for step in steps
                ):
                    continue
                if len(steps) >= self.max_steps:
                    steps.pop()
                steps.append(document_step)

        if not steps and clarification is None and intent != "procurement_concept":
            notes.append("planner produced no valid steps; using deterministic routing")
            merged = Plan(
                intent=fallback.intent,
                steps=fallback.steps,
                rationale=fallback.rationale,
                source="heuristic_fallback",
                notes=(*notes, *fallback.notes),
                needs_clarification=fallback.needs_clarification,
                extra=fallback.extra,
            )
            return merged

        return Plan(
            intent=intent,
            steps=tuple(steps),
            rationale=rationale,
            source="llm",
            notes=tuple(notes),
            needs_clarification=clarification,
            extra={
                **({"pending_action": fallback.extra["pending_action"]}
                   if clarification and "pending_action" in fallback.extra else {}),
                "conversation_memory": memory,
                "scope_vendor_id": vendor_id,
                "multi_subject": _is_broad_request(question) and not selected_vendor_id,
            },
        )

    @staticmethod
    def heuristic_plan(
        *,
        question: str,
        context: dict[str, Any],
        registry: ToolRegistry,
        source: str = "heuristic",
        max_steps: int = 6,
        retrieval_question: str | None = None,
        verified_record: tuple[str, str] | None = None,
        routing_question: str | None = None,
        previous_question: str = "",
    ) -> Plan:
        """Route common procurement question shapes without a model.

        This is intentionally conservative: it selects authoritative totals and
        document retrieval that are always safe to run, never writes.
        """
        text = (routing_question or question).lower()
        retrieval_question = retrieval_question or question
        vendor_id = context.get("vendor_id")
        vendor_name = context.get("vendor_name") or _extract_vendor_name(question)
        steps: list[PlanStep] = []

        def add(tool: str, arguments: dict[str, Any], purpose: str) -> None:
            """Add a step when the role can use the tool and it validates."""
            contract = registry.get(tool)
            if contract is None or len(steps) >= max_steps:
                return
            arguments = dict(arguments)
            if (contract.operation == "read" and vendor_id
                    and "vendor_id" in contract.input_schema.get("properties", {})):
                arguments["vendor_id"] = str(vendor_id)
            try:
                validated = registry.validate(tool, arguments)
            except ToolValidationError:
                return
            if any(step.tool == tool and step.arguments == validated for step in steps):
                return
            steps.append(PlanStep(tool, validated, purpose))

        if _explicit_action_request(question) and re.search(
            r"\b(?:remind me|reminder)\b", question, flags=re.IGNORECASE,
        ):
            contract_id = context.get("contract_id")
            if not contract_id or (
                (vendor_id or vendor_name)
                and verified_record != ("contract_id", str(contract_id))
            ):
                return Plan(
                    intent="clarification", source=source,
                    needs_clarification=(
                        "Which contract should the reminder cover? Select the contract "
                        "or ask about it first."
                    ),
                )
            lead = _notice_lead_days(question)
            if lead is None:
                pending_action = {
                    "tool": "create_renewal_reminder",
                    "contract_id": str(contract_id),
                }
                if vendor_id:
                    pending_action["vendor_id"] = str(vendor_id)
                return Plan(
                    intent="clarification", source=source,
                    needs_clarification=(
                        "How many days before the notice deadline should I set the reminder?"
                    ),
                    extra={"pending_action": pending_action},
                )
            reminder_args: dict[str, Any] = {
                "contract_id": str(contract_id),
                "idempotency_key": "planner-pending-key",
                "notes": question[:4000],
                "remind_before_days": lead,
            }
            if vendor_id:
                reminder_args["vendor_id"] = str(vendor_id)
            add("create_renewal_reminder", reminder_args, "Create the requested reminder")
            if steps:
                return Plan(
                    intent="create_renewal_reminder", steps=tuple(steps),
                    rationale="explicit request to prepare a contract reminder", source=source,
                )

        if _explicit_action_request(question) and re.search(
            r"\b(?:create|add|make|start)\b.{0,40}\b(?:task|to-do|todo)\b",
            question,
            flags=re.IGNORECASE,
        ):
            title = question.strip()[:220]
            if vendor_name and vendor_name.lower() not in title.lower():
                title = f"{title} ({vendor_name})"
            task_args: dict[str, Any] = {
                "title": title[:256],
                "idempotency_key": "planner-pending-key",
            }
            if vendor_id:
                task_args["vendor_id"] = str(vendor_id)
            add("create_procurement_task", task_args, "Create the requested procurement task")
            if steps:
                return Plan(
                    intent="create_procurement_task",
                    steps=tuple(steps),
                    rationale="explicit request to prepare a procurement task",
                    source=source,
                )

        asks_renewal = any(
            word in text
            for word in (
                "renew",
                "expir",
                "notice period",
                "notice deadline",
                "auto-renew",
                "auto renew",
                "termination",
            )
        )
        asks_spend = any(
            word in text
            for word in ("spend", "spent", "cost", "paid", "budget", "invoice total")
        )
        asks_licence = any(
            word in text for word in ("license", "licence", "seat", "utilization", "unused")
        )
        asks_savings = any(word in text for word in ("saving", "overbilling", "shelfware"))
        asks_maverick = any(
            word in text for word in ("maverick", "unmanaged", "shadow", "overlap")
        )
        asks_exception = any(
            word in text for word in ("exception", "reconcil", "discrepan", "flagged", "variance")
        )
        asks_documents = any(
            word in text
            for word in (
                "contract",
                "price",
                "pricing",
                "clause",
                "term",
                "amendment",
                "policy",
                "agreement",
                "sow",
                "dpa",
                "quotation",
                "document",
                "notice period",
                "termination",
                "auto-renew",
                "auto renew",
            )
        )

        vague_vendor_reference = bool(
            re.search(r"\b(?:this|that|the|our|their|its)\s+(?:vendor|supplier)\b", text)
        )
        if not vendor_id and not vendor_name and vague_vendor_reference:
            clarification = (
                "Which vendor should I look into? Select a vendor in the scope menu "
                "or include its name in your question."
            )
            return Plan(
                intent="vendor_research",
                rationale="vendor reference requires an explicit tenant-scoped identity",
                source=source,
                needs_clarification=clarification,
            )

        if vendor_id or vendor_name:
            vendor_args = (
                {"vendor_id": str(vendor_id)}
                if vendor_id
                else {"vendor_name": str(vendor_name)}
            )
            add("get_vendor", vendor_args, "vendor profile and connected record counts")

        for key, tool in (
            ("contract_id", "get_contract"),
            ("invoice_id", "get_invoice"),
            ("po_id", "get_purchase_order"),
            ("exception_id", "get_reconciliation_exception"),
        ):
            if context.get(key) and (
                vendor_id or not vendor_name
                or verified_record == (key, str(context[key]))
            ):
                add(tool, {key: str(context[key])}, f"current {key.removesuffix('_id')} details")

        if asks_renewal and (not vendor_name or vendor_id):
            add(
                "find_renewals",
                {"days_ahead": 180, "badge": "all"},
                "authoritative renewal dates and notice deadlines",
            )
        if asks_spend and (not vendor_name or vendor_id):
            bounds = _spend_bounds(question, previous_question)
            if bounds is None:
                return Plan(
                    intent="clarification", source=source,
                    needs_clarification=(
                        "Which calendar year, month, or quarter should I use for the spend total?"
                    ),
                )
            start_date, end_date = bounds
            spend_args: dict[str, Any] = {
                "start_date": start_date,
                "end_date": end_date,
                "group_by": "month",
            }
            if vendor_id:
                spend_args["vendor_id"] = vendor_id
            add("calculate_spend", spend_args, "authoritative spend totals")
            if vendor_id:
                add(
                    "get_vendor_spend",
                    {"vendor_id": vendor_id, "start_date": start_date, "end_date": end_date},
                    "authoritative vendor spend",
                )
        if asks_licence and vendor_id:
            add(
                "get_license_usage",
                {"vendor_id": vendor_id, "inactive_days": 30},
                "license utilization and inactive seats",
            )
        if asks_savings and (not vendor_name or vendor_id):
            add("calculate_savings", {}, "deterministic savings ledger totals")
        if asks_maverick and not (vendor_id or vendor_name):
            add("get_maverick_spend", {"limit": 20, "days": 365}, "unmanaged SaaS detections")
        if asks_exception:
            exception_id = context.get("exception_id")
            if exception_id and not (vendor_id or vendor_name):
                add(
                    "get_reconciliation_exception",
                    {"exception_id": str(exception_id)},
                    "authoritative exception detail",
                )
            else:
                invoice_args: dict[str, Any] = {
                    "query": retrieval_question[:2000], "limit": 8,
                }
                if vendor_id:
                    invoice_args["vendor_id"] = vendor_id
                elif vendor_name:
                    invoice_args["vendor_name"] = str(vendor_name)
                add("search_invoices", invoice_args, "invoice evidence for the exception")
        asks_vendor_overview = bool(vendor_id or vendor_name) and not any(
            (asks_renewal, asks_spend, asks_licence, asks_savings, asks_maverick, asks_exception)
        )
        needs_name_scoped_lookup = bool(vendor_name and not vendor_id) and any(
            (asks_renewal, asks_spend, asks_licence, asks_savings, asks_maverick, asks_exception)
        )
        specific_record_without_document = any(
            context.get(key) for key in ("contract_id", "invoice_id", "po_id", "exception_id")
        ) and not context.get("document_id")
        if (
            asks_documents or not steps or asks_vendor_overview or needs_name_scoped_lookup
        ) and not specific_record_without_document:
            doc_args: dict[str, Any] = {"query": retrieval_question[:2000], "limit": 8}
            if vendor_id:
                doc_args["vendor_id"] = vendor_id
            elif vendor_name:
                doc_args["vendor_name"] = str(vendor_name)
            if context.get("document_id"):
                doc_args["document_id"] = str(context["document_id"])
            for key in ("date_from", "date_to"):
                if context.get(key):
                    doc_args[key] = str(context[key])
            tool = (
                "search_contracts"
                if any(word in text for word in (
                    "contract", "clause", "price", "pricing", "rate", "renew", "expir",
                ))
                else "search_invoices"
                if asks_exception
                else "search_documents"
            )
            queries = (
                [retrieval_question[:2000]]
                if retrieval_question != question
                else _document_queries(question)
            )
            if len(queries) > 1 and len(steps) + len(queries) > max_steps:
                # Preserve independent clause searches when a broad renewal
                # dashboard call would crowd one of them out.
                steps[:] = [step for step in steps if step.tool != "find_renewals"]
            for subquery in queries:
                add(tool, {**doc_args, "query": subquery},
                    "source passages with page provenance")

        if not steps:
            if specific_record_without_document:
                return Plan(
                    intent="clarification", source=source,
                    needs_clarification=(
                        "I couldn't locate the specific record or its source document. "
                        "Please select it again."
                    ),
                )
            if not vendor_id and not vendor_name and re.search(r"\b(?:vendor|supplier)\b", text):
                clarification = (
                    "Which vendor should I look into? Select a vendor in the scope menu "
                    "or include its name in your question."
                )
                return Plan(
                    intent="vendor_research",
                    rationale="vendor question needs an explicit tenant-scoped identity",
                    source=source,
                    needs_clarification=clarification,
                )
            fallback_args: dict[str, Any] = {"query": retrieval_question[:2000], "limit": 8}
            if vendor_id:
                fallback_args["vendor_id"] = vendor_id
            elif vendor_name:
                fallback_args["vendor_name"] = str(vendor_name)
            if context.get("document_id"):
                fallback_args["document_id"] = str(context["document_id"])
            for key in ("date_from", "date_to"):
                if context.get(key):
                    fallback_args[key] = str(context[key])
            add(
                "search_documents",
                fallback_args,
                "source passages with page provenance",
            )

        intent = (
            "renewal_review"
            if asks_renewal
            else "spend_analysis"
            if asks_spend
            else "vendor_research"
            if vendor_id or vendor_name
            else "document_research"
        )
        return Plan(
            intent=intent,
            steps=tuple(steps),
            rationale="keyword routing over authoritative read tools",
            source=source,
            notes=(),
        )


def plan_as_json(plan: Plan) -> str:
    """Serialize a plan for trace metadata without arguments' sensitive values."""
    return json.dumps(
        {
            "intent": plan.intent,
            "source": plan.source,
            "tools": [step.tool for step in plan.steps],
            "notes": list(plan.notes),
        },
        separators=(",", ":"),
    )


__all__ = ["AgentPlanner", "Plan", "PlanStep", "plan_as_json"]
