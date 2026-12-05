# zellovest-agentic-reasoning

Service 2 — Agentic Reasoning & Ask AI (FastAPI, :8002): Ask AI + SSE streaming, negotiation copilot, RAG orchestration, tool sandbox. MCP host/client for MCP-1/2/3.

## Ask AI conversations

Ask AI stores conversations per authenticated user and tenant. The selected vendor scope is saved
with the conversation and restored when it is reopened. Each follow-up supplies the current
question and up to `AGENT_HISTORY_TURNS` completed turns (default six) to the planner and answer
generator. Interrupted questions remain visible but are excluded from subsequent context. The
planner rewrites follow-ups into standalone document searches; when its model is unavailable and a
reference is ambiguous, it asks for clarification. Earlier messages can be loaded from the chat.

PostgreSQL is required for durable history and for the per-conversation advisory lock that prevents
simultaneous turns using stale history. A persistence failure is reported rather than silently
continuing without context. `AGENT_CONVERSATION_PERSISTENCE` must remain enabled for chat.

The chat proposes actions for review. A confirmed action is checked against the owning user's
stored proposal, and its result is saved with that proposal. Consequential actions require the
confirmation flow and a fresh preview in the UI. If a connection fails during an action, check its
destination before retrying. SSE provides progress and a final answer; synthesis currently emits
the answer in one chunk rather than token by token. Configured LLM and MCP services are needed for
live reasoning and retrieval. General concept explanations do not imply access to customer facts.
