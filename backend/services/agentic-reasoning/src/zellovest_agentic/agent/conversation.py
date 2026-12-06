"""Conversation persistence for Ask AI.

Conversation state belongs to the Agentic Reasoning Service (PRD 25.5). This
store reads and writes only conversation metadata and messages - never domain
tables - and every query is tenant-scoped.

Persistence errors are surfaced so that a missing history cannot silently
change the meaning of a follow-up question.
"""

from __future__ import annotations

import hashlib
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from zellovest_shared.db.conversations import AskAiConversation, AskAiMessage
from zellovest_shared.db.session import async_session_context, get_async_engine
from zellovest_shared.logging_conf import get_logger

from zellovest_agentic.schemas.ask_ai import (
    AnswerSections,
    Citation,
    ConversationHistory,
    ConversationMessage,
    DataGap,
    EvidenceItem,
    ProposedAction,
    ToolCall,
)

logger = get_logger(__name__)


class ConversationNotFound(LookupError):
    """Raised when a conversation is absent or belongs to another tenant."""


class ConversationUnavailable(RuntimeError):
    """Raised when conversation state cannot be read or saved."""


class ConversationBusy(RuntimeError):
    """Raised when another request is already processing this conversation."""


def _as_uuid(value: str | uuid.UUID | None) -> uuid.UUID | None:
    """Return a UUID or None for malformed input."""
    if isinstance(value, uuid.UUID):
        return value
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _owner_filter(user_id: str | uuid.UUID | None) -> Any:
    """Restrict a conversation to its owner, including service-owned rows."""
    owner = _as_uuid(user_id)
    if user_id is not None and owner is None:
        raise ConversationNotFound("invalid conversation owner")
    return AskAiConversation.user_id == owner


def _history_actions(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Return bounded action context, including recorded confirmation outcomes."""
    actions: list[dict[str, Any]] = []
    argument_fields = {
        "title", "description", "vendor_id", "contract_id", "reference_type",
        "reference_id", "action", "due_at", "notes", "requested_sections",
        "to", "cc", "subject", "body", "remind_before_days", "parameters",
    }
    raw_actions = payload.get("proposed_actions")
    if not isinstance(raw_actions, list):
        return actions
    for action in raw_actions[:3]:
        if not isinstance(action, dict) or not isinstance(action.get("tool"), str):
            continue
        raw_arguments = action.get("arguments")
        arguments = {}
        if isinstance(raw_arguments, dict):
            for key, value in raw_arguments.items():
                if key in argument_fields and isinstance(value, str):
                    arguments[key] = value[:1200 if key == "body" else 500]
                elif key in {"to", "cc", "requested_sections"} and isinstance(value, list):
                    arguments[key] = [item[:256] for item in value[:10] if isinstance(item, str)]
                elif key == "remind_before_days" and isinstance(value, int):
                    arguments[key] = value
                elif key == "parameters" and isinstance(value, dict):
                    forbidden = ("token", "secret", "password", "authorization", "idempotency")
                    arguments[key] = {
                        str(name)[:80]: item[:300] if isinstance(item, str) else item
                        for name, item in list(value.items())[:10]
                        if not any(word in str(name).lower() for word in forbidden)
                        and isinstance(item, (str, int, float, bool))
                    }
        result = action.get("result")
        recorded_result = {}
        if isinstance(result, dict):
            for key in ("status", "workflow_id"):
                if isinstance(result.get(key), str):
                    recorded_result[key] = result[key][:200]
        status = "executed" if action.get("executed") is True else "proposed"
        if status == "proposed" and action.get("error"):
            status = "preview_failed"
        actions.append({
            "tool": action["tool"][:100],
            "status": status,
            "description": str(action.get("description") or "")[:500],
            "arguments": arguments,
            "result": recorded_result,
        })
    return actions


class ConversationStore:
    """Tenant-scoped conversation reader/writer."""

    def __init__(self, *, enabled: bool = True) -> None:
        """Enable or disable persistence (tests use the latter)."""
        self.enabled = enabled

    async def resolve(
        self,
        *,
        tenant_id: str,
        user_id: str | uuid.UUID | None,
        conversation_id: str | uuid.UUID | None,
        context: dict[str, Any] | None,
        question: str,
    ) -> uuid.UUID:
        """Load an existing conversation or create a new one.

        Args:
            tenant_id: Owning tenant.
            user_id: Signed-in user (may be None for service identities).
            conversation_id: Client-supplied conversation id.
            context: Optional UI context stored on first creation.
            question: First question, used to derive a title.

        Returns:
            The conversation id to use for this request.

        Raises:
            ConversationNotFound: When an explicit id does not exist for this
                tenant.
        """
        requested = _as_uuid(conversation_id)
        if conversation_id is not None and requested is None:
            raise ConversationNotFound("invalid conversation id")
        if not self.enabled:
            raise ConversationUnavailable("Conversation persistence is disabled")
        try:
            async with async_session_context() as session:
                if requested is not None:
                    existing = await session.scalar(
                        select(AskAiConversation).where(
                            AskAiConversation.id == requested,
                            AskAiConversation.tenant_id == tenant_id,
                            _owner_filter(user_id),
                        )
                    )
                    if existing is None:
                        raise ConversationNotFound(str(requested))
                    return existing.id
                conversation = AskAiConversation(
                    tenant_id=tenant_id,
                    user_id=_as_uuid(user_id),
                    title=question.strip()[:120] or "Untitled conversation",
                    context=context or {},
                    message_count=0,
                )
                session.add(conversation)
                await session.commit()
                await session.refresh(conversation)
                return conversation.id
        except ConversationNotFound:
            raise
        except Exception as exc:
            logger.error(
                "ask_ai_conversation_resolve_failed",
                tenant_id=tenant_id,
                error_class=type(exc).__name__,
            )
            raise ConversationUnavailable("Could not load or create the conversation") from exc

    async def context(
        self, *, tenant_id: str, user_id: str | uuid.UUID | None,
        conversation_id: uuid.UUID, update: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Load and update the selected scope for an owned conversation."""
        if not self.enabled:
            return {}
        try:
            async with async_session_context() as session:
                row = await session.scalar(select(AskAiConversation).where(
                    AskAiConversation.id == conversation_id,
                    AskAiConversation.tenant_id == tenant_id,
                    _owner_filter(user_id),
                ))
                if row is None:
                    raise ConversationNotFound(str(conversation_id))
                if update is not None:
                    scope = dict(row.context or {})
                    if "vendor_id" in update and update["vendor_id"] != scope.get("vendor_id"):
                        for key in (
                            "document_id", "contract_id", "invoice_id", "po_id", "exception_id",
                        ):
                            if key not in update:
                                scope.pop(key, None)
                    scope.update(update)
                    row.context = scope
                    await session.commit()
                return dict(row.context or {})
        except ConversationNotFound:
            raise
        except Exception as exc:
            logger.error("ask_ai_context_load_failed", tenant_id=tenant_id,
                         error_class=type(exc).__name__)
            raise ConversationUnavailable("Could not load conversation scope") from exc

    @asynccontextmanager
    async def turn_lock(self, *, tenant_id: str, conversation_id: uuid.UUID):
        """Prevent simultaneous turns from reading the same stale history."""
        if not self.enabled:
            yield
            return
        engine = get_async_engine()
        if engine.dialect.name != "postgresql":
            # SQLite is used for isolated tests, not production deployments.
            yield
            return
        digest = hashlib.sha256(f"{tenant_id}:{conversation_id}".encode()).digest()
        key = int.from_bytes(digest[:8], byteorder="big", signed=True)
        async with engine.connect() as connection:
            acquired = await connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
            await connection.commit()
            if not acquired:
                raise ConversationBusy("Another question is still being processed in this chat.")
            try:
                yield
            finally:
                try:
                    await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                    await connection.commit()
                except BaseException:
                    await connection.invalidate()
                    raise

    async def history(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        limit: int,
        user_id: str | uuid.UUID | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent completed turns with bounded subject and action context."""
        if not self.enabled or limit <= 0:
            return []
        try:
            async with async_session_context() as session:
                rows = (
                    await session.execute(
                        select(AskAiMessage).join(
                            AskAiConversation, AskAiConversation.id == AskAiMessage.conversation_id
                        )
                        .where(
                            AskAiMessage.tenant_id == tenant_id,
                            AskAiMessage.conversation_id == conversation_id,
                            AskAiMessage.role.in_(("user", "assistant")),
                            _owner_filter(user_id),
                        )
                        .order_by(AskAiMessage.created_at.desc(), AskAiMessage.id.desc())
                        .limit(limit * 4)
                    )
                ).scalars().all()
        except Exception as exc:
            logger.error(
                "ask_ai_history_load_failed",
                tenant_id=tenant_id,
                error_class=type(exc).__name__,
            )
            raise ConversationUnavailable("Could not load conversation history") from exc
        history: list[dict[str, Any]] = []
        for row in reversed(rows):
            payload = row.payload or {}
            if (
                not row.content
                or payload.get("turn_status") in ("pending", "failed")
                or payload.get("action")
            ):
                continue
            entry: dict[str, Any] = {"role": row.role, "content": row.content[:2000]}
            if row.role == "assistant":
                memory = payload.get("conversation_memory")
                if isinstance(memory, dict):
                    entry["conversation_memory"] = {
                        key: value[:256]
                        for key, value in memory.items()
                        if key in {
                            "vendor_id", "vendor_name", "document_id",
                            "reference_type", "reference_id", "topic",
                        }
                        and isinstance(value, str)
                    }
                pending = payload.get("pending_action")
                if isinstance(pending, dict):
                    entry["pending_action"] = {
                        key: value[:256] for key, value in pending.items()
                        if key in {"tool", "contract_id", "vendor_id"} and isinstance(value, str)
                    }
                actions = _history_actions(payload)
                if actions:
                    entry["actions"] = actions
            history.append(entry)
        return history[-limit * 2:]

    async def append_user(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        user_id: str | uuid.UUID | None,
        content: str,
        correlation_id: str,
    ) -> uuid.UUID | None:
        """Persist the user question."""
        return await self._append(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            user_id=user_id,
            role="user",
            content=content,
            correlation_id=correlation_id,
            payload={"turn_status": "pending"},
        )

    async def append_assistant(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        user_id: str | uuid.UUID | None,
        content: str,
        correlation_id: str,
        payload: dict[str, Any],
        user_message_id: uuid.UUID | None = None,
    ) -> None:
        """Persist the assistant answer and its structured payload."""
        await self._append(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            user_id=user_id,
            role="assistant",
            content=content,
            correlation_id=correlation_id,
            payload=payload,
            user_message_id=user_message_id,
        )

    async def _append(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        user_id: str | uuid.UUID | None,
        role: str,
        content: str,
        correlation_id: str,
        payload: dict[str, Any] | None,
        user_message_id: uuid.UUID | None = None,
    ) -> uuid.UUID | None:
        """Insert one message and update conversation counters."""
        if not self.enabled:
            return None
        try:
            async with async_session_context() as session:
                conversation = await session.scalar(
                    select(AskAiConversation).where(
                        AskAiConversation.id == conversation_id,
                        AskAiConversation.tenant_id == tenant_id,
                        _owner_filter(user_id),
                    )
                )
                if conversation is None:
                    raise ConversationNotFound(str(conversation_id))
                now = datetime.now(UTC)
                message = AskAiMessage(
                        conversation_id=conversation_id,
                        tenant_id=tenant_id,
                        user_id=_as_uuid(user_id),
                        role=role,
                        content=content[:20000],
                        correlation_id=correlation_id,
                        payload=payload,
                        created_at=now,
                    )
                session.add(message)
                if user_message_id is not None:
                    user_message = await session.scalar(select(AskAiMessage).where(
                        AskAiMessage.id == user_message_id,
                        AskAiMessage.conversation_id == conversation_id,
                        AskAiMessage.role == "user",
                    ))
                    if user_message is None:
                        raise ConversationUnavailable("The pending question was not found")
                    user_message.payload = {"turn_status": "complete"}
                conversation.message_count = int(conversation.message_count or 0) + 1
                conversation.last_message_at = now
                if role == "user" and not conversation.title:
                    conversation.title = content.strip()[:120]
                await session.commit()
                await session.refresh(message)
                return message.id
        except ConversationNotFound:
            raise
        except Exception as exc:
            logger.error(
                "ask_ai_message_persist_failed",
                tenant_id=tenant_id,
                role=role,
                error_class=type(exc).__name__,
            )
            raise ConversationUnavailable("Could not save the conversation") from exc

    async def list_conversations(
        self,
        *,
        tenant_id: str,
        user_id: str | uuid.UUID | None,
        page: int,
        page_size: int,
    ) -> tuple[list[ConversationHistory], int]:
        """Return a page of conversations for one tenant/user."""
        if not self.enabled:
            raise ConversationUnavailable("Conversation persistence is disabled")
        try:
            async with async_session_context() as session:
                filters = [AskAiConversation.tenant_id == tenant_id, _owner_filter(user_id)]
                total = await session.scalar(
                    select(func.count()).select_from(AskAiConversation).where(*filters)
                )
                rows = (
                    await session.execute(
                        select(AskAiConversation)
                        .where(*filters)
                        .order_by(
                            AskAiConversation.last_message_at.desc().nullslast(),
                            AskAiConversation.created_at.desc(),
                        )
                        .offset((page - 1) * page_size)
                        .limit(page_size)
                    )
                ).scalars().all()
                summaries: list[ConversationHistory] = []
                for row in rows:
                    messages = (
                        await session.execute(
                            select(AskAiMessage)
                            .where(
                                AskAiMessage.tenant_id == tenant_id,
                                AskAiMessage.conversation_id == row.id,
                            )
                            .order_by(AskAiMessage.created_at.desc(), AskAiMessage.id.desc())
                            .limit(200)
                        )
                    ).scalars().all()
                    question = next(
                        (item.content for item in reversed(messages) if item.role == "user"), ""
                    )
                    answer = next(
                        (
                            item.content
                            for item in messages
                            if item.role == "assistant"
                        ),
                        "",
                    )
                    summaries.append(
                        ConversationHistory(
                            conversation_id=row.id,
                            question=question,
                            answer=answer,
                            created_at=row.created_at,
                            title=row.title,
                            message_count=row.message_count,
                            last_message_at=row.last_message_at,
                        )
                    )
                return summaries, int(total or 0)
        except Exception as exc:
            logger.error(
                "ask_ai_conversation_list_failed",
                tenant_id=tenant_id,
                error_class=type(exc).__name__,
            )
            raise ConversationUnavailable("Could not load conversations") from exc

    async def find_action(
        self, *, tenant_id: str, user_id: str | uuid.UUID | None,
        conversation_id: str | uuid.UUID, tool: str, arguments: dict[str, Any],
        idempotency_key: str,
    ) -> ProposedAction:
        """Verify that the exact action was proposed in the owned conversation."""
        offset = 0
        while True:
            conversation = await self.get_conversation(
                tenant_id=tenant_id, user_id=user_id, conversation_id=conversation_id,
                offset=offset,
            )
            for message in conversation.messages:
                for action in message.proposed_actions:
                    if (action.tool == tool and action.arguments == arguments
                            and action.idempotency_key == idempotency_key):
                        return action
            if not conversation.has_older_messages or not conversation.messages:
                break
            offset += len(conversation.messages)
        raise ConversationNotFound("action proposal not found")

    async def record_action_result(
        self, *, tenant_id: str, user_id: str | uuid.UUID | None,
        conversation_id: uuid.UUID, tool: str, idempotency_key: str,
        result: dict[str, Any], confirmed_by: str, note: str | None,
    ) -> None:
        """Update the original proposal so its outcome survives a reload."""
        if not self.enabled:
            return
        try:
            async with async_session_context() as session:
                rows = (await session.execute(
                    select(AskAiMessage).join(
                        AskAiConversation, AskAiConversation.id == AskAiMessage.conversation_id
                    ).where(
                        AskAiConversation.id == conversation_id,
                        AskAiConversation.tenant_id == tenant_id,
                        _owner_filter(user_id), AskAiMessage.role == "assistant",
                    ).order_by(AskAiMessage.created_at.desc())
                )).scalars().all()
                for row in rows:
                    payload = dict(row.payload or {})
                    actions = [dict(action) for action in payload.get("proposed_actions", [])]
                    for action in actions:
                        if action.get("tool") == tool and action.get("idempotency_key") == idempotency_key:
                            action.update(executed=True, result=result, error=None,
                                          confirmed_by=confirmed_by, confirmation_note=note,
                                          confirmed_at=datetime.now(UTC).isoformat())
                            payload["proposed_actions"] = actions
                            row.payload = payload
                            await session.commit()
                            return
                raise ConversationNotFound("action proposal not found")
        except ConversationNotFound:
            raise
        except Exception as exc:
            logger.error("ask_ai_action_result_save_failed", tenant_id=tenant_id,
                         error_class=type(exc).__name__)
            raise ConversationUnavailable("Could not save the action result") from exc

    async def get_conversation(
        self,
        *,
        tenant_id: str,
        user_id: str | uuid.UUID | None,
        conversation_id: str | uuid.UUID,
        offset: int = 0,
    ) -> ConversationHistory:
        """Load one conversation with its ordered message history.

        Raises:
            ConversationNotFound: When the conversation does not exist for this
                tenant (or for this user, when a user id is supplied).
        """
        parsed = _as_uuid(conversation_id)
        if not self.enabled:
            raise ConversationUnavailable("Conversation persistence is disabled")
        if parsed is None:
            raise ConversationNotFound(str(conversation_id))
        async with async_session_context() as session:
            filters = [
                AskAiConversation.id == parsed,
                AskAiConversation.tenant_id == tenant_id,
            ]
            filters.append(_owner_filter(user_id))
            row = await session.scalar(select(AskAiConversation).where(*filters))
            if row is None:
                raise ConversationNotFound(str(conversation_id))
            messages = (
                await session.execute(
                    select(AskAiMessage)
                    .where(
                        AskAiMessage.tenant_id == tenant_id,
                        AskAiMessage.conversation_id == row.id,
                    )
                    .order_by(AskAiMessage.created_at.desc(), AskAiMessage.id.desc())
                    .offset(offset)
                    .limit(100)
                )
            ).scalars().all()

        messages = list(reversed(messages))

        parsed_messages: list[ConversationMessage] = []
        for item in messages:
            payload = item.payload or {}
            try:
                parsed_messages.append(
                    ConversationMessage(
                        message_id=item.id,
                        role=item.role,
                        content=item.content,
                        created_at=item.created_at,
                        citations=[
                            Citation(**citation)
                            for citation in payload.get("citations") or []
                        ],
                        evidence=[
                            EvidenceItem(**evidence)
                            for evidence in payload.get("evidence") or []
                        ],
                        proposed_actions=[
                            ProposedAction(**action)
                            for action in payload.get("proposed_actions") or []
                        ],
                        data_gaps=[
                            DataGap(**gap) for gap in payload.get("data_gaps") or []
                        ],
                        tool_calls=[
                            ToolCall(**call) for call in payload.get("tool_calls") or []
                        ],
                        sections=(
                            AnswerSections(**payload["sections"])
                            if isinstance(payload.get("sections"), dict)
                            else None
                        ),
                        intent=payload.get("intent"),
                        status=("interrupted" if payload.get("turn_status") == "pending"
                                else payload.get("turn_status")),
                        confidence=payload.get("confidence"),
                        processing_time_ms=payload.get("processing_time_ms"),
                    )
                )
            except Exception as exc:
                logger.warning(
                    "ask_ai_message_decode_failed",
                    tenant_id=tenant_id,
                    error_class=type(exc).__name__,
                )
        question = next((item.content for item in messages if item.role == "user"), "")
        answer = next(
            (item.content for item in reversed(messages) if item.role == "assistant"), ""
        )
        return ConversationHistory(
            conversation_id=row.id,
            question=question,
            answer=answer,
            created_at=row.created_at,
            title=row.title,
            message_count=row.message_count,
            last_message_at=row.last_message_at,
            messages=parsed_messages,
            context=row.context or {},
            has_older_messages=offset + len(messages) < row.message_count,
        )


__all__ = ["ConversationNotFound", "ConversationStore", "ConversationUnavailable"]
