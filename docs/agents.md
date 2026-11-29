# Agent Integration

ai-memory-hub exposes one public write operation and one public read operation.
An agent should never need to choose between validation, insertion, search,
retrieval, fact, profile, or timeline tools.

```text
Need to remember something -> memory_save
Need anything from memory  -> memory_ask
```

The hub owns validation, query planning, retrieval strategy, grounding,
authorization, and response shaping. Search, exact retrieval, fact and profile
projections, review state, and project resolution remain internal hub
capabilities or explicit operator workflows.

## Current Contract

The streamable HTTP MCP endpoint is:

```text
http://127.0.0.1:8000/mcp/
```

It advertises exactly:

- `memory_save`
- `memory_ask`

No public MCP resources or prompts are registered. There is no compatibility
profile and no legacy alias for removed tools.

The equivalent public HTTP routes are:

- `POST /memory/save`
- `POST /memory/ask`

Health, readiness, OAuth discovery, and Connect UI routes are transport and
operations infrastructure, not additional memory operations.

## Agent Rules

1. Call `memory_save` only when the user asked to save, confirmed saving, or
   explicitly enabled auto-save.
2. Send one complete conversation or memory event per save call. Do not split a
   conversation into one call per message.
3. Pass `conversation_json` as a nested JSON object, not a JSON string.
4. Omit `id` unless preserving a valid canonical UUID is necessary; the hub
   normally generates it.
5. Include `metadata.save_intent` as `explicit_user_request`, `user_confirmed`,
   or `client_auto_save`.
6. Use `memory_ask` once for every read intent. Ask a non-empty natural-language
   question and let the hub choose its internal retrieval path.
7. Pass `project_id` only when the user or application explicitly selected a
   shared project. Omit it for the authenticated user's default private project.
8. Treat citations and `interpreted_scope` as the evidence for an answer. Do not
   retry with a broader source or time range unless the user requests that change.

## `memory_save`

`memory_save` validates and stores one complete event. Validation, save-intent
policy, owner/project authorization, deduplication, append repair, review
routing, redaction, metrics, and auditing all happen inside the operation.

Example MCP arguments:

```json
{
  "conversation_json": {
    "source": "codex",
    "timestamp": "2026-11-29T20:00:00Z",
    "title": "Local-first preference",
    "messages": [
      {"role": "user", "text": "Remember that I prefer local-first tools."},
      {"role": "assistant", "text": "I'll remember that."}
    ],
    "metadata": {
      "save_intent": "explicit_user_request",
      "tags": ["preference"]
    }
  }
}
```

The compact receipt contains:

```json
{
  "status": "ok",
  "id": "8a3f0f62-169a-40e1-92a1-a63d22b6ddaa",
  "outcome": "created",
  "deduplicated": false,
  "appended_messages": 0,
  "review_state": "active"
}
```

`outcome` can report creation, deduplication, append, stale input, or a review
state. The receipt is sufficient; an agent should not perform a follow-up read
just to confirm the save.

Corrections are immutable new events. Include
`metadata.correction.corrects_memory_id` in the new saved event rather than
trying to mutate an older memory or projected fact.

## `memory_ask`

`memory_ask` handles semantic recall, exact cited evidence, historical user
questions, facts, profiles, timelines, and handoff continuation. It requires a
non-empty natural-language `question`.

Optional trusted scope fields include:

- `project_id`
- `source`, `source_client`, and `source_session_id`
- `date_from` and `date_to`
- `tags` and `thread_id`
- `handoff_only`
- `memory_status` for authorized operator-style inspection
- `top_k` and `max_context_tokens` for bounded results

The hub can also infer supported source and calendar language from the question,
including source names such as Hermes and DeepSeek. For example, “three months
ago” means the single calendar month at that offset, while “the past three
months” means a rolling range.

Example MCP arguments:

```json
{
  "question": "What was I asking Hermes three months ago?",
  "top_k": 5
}
```

Answers are bounded and include citations. Historical-question answers prefer
user-authored messages, group duplicate chunks, and expose the interpreted
source, date range, and intent. A cited answer is the exact-source verification;
there is no separate public retrieve call.

For a continuation packet, ask the handoff question with `handoff_only: true`
and `result_mode: "handoff"`. The packet remains ephemeral and cited; saving a
new durable checkpoint still requires an explicit `memory_save` call.

## HTTP Examples

Save:

```bash
curl -fsS -X POST http://127.0.0.1:8000/memory/save \
  -H "Content-Type: application/json" \
  -d '{
    "source": "codex",
    "messages": [
      {"role": "user", "text": "Remember that the project codename is Juniper."}
    ],
    "metadata": {"save_intent": "explicit_user_request"}
  }'
```

Ask:

```bash
curl -fsS -X POST http://127.0.0.1:8000/memory/ask \
  -H "Content-Type: application/json" \
  -d '{"question":"What is the project codename?","top_k":5}'
```

When authentication is enabled, use a bearer token with `memory:write` for save
and `memory:read` for ask. The same owner and project isolation applies through
HTTP and MCP.

## Imports And Operator Workflows

Conversation-file import is deliberately not an agent memory operation. Use the
Connect UI at `/connect/import`, the `aim import` CLI, or the authenticated
operator endpoint `POST /operator/memory/import` with an explicit parser.

Review, project administration, exact diagnostics, and other maintenance
workflows live under `/operator/memory/*` or local CLI commands. General agents
must not be taught those routes as alternatives to `memory_save` and
`memory_ask`.

## Client Setup

Open `/connect` for copyable MCP client configuration and OAuth guidance. The
MCP endpoint supports streamable HTTP. Authenticated clients discover the
required `memory:read` and `memory:write` scopes through the hub's OAuth metadata.

See [Connect UI and OAuth Setup](connect_ui.md) for verified client commands and
[Import Conversations](importing_conversations.md) for explicit operator import
paths.

## Storage Awareness

Agents do not select metadata, vector, or embedding providers. Provider choices
are hub configuration. Clients should preserve source, timestamps, stable source
session identifiers, and explicit project scope so the hub can deduplicate,
append, authorize, and cite memories correctly.
