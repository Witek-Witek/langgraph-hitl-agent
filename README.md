# LangGraph HITL Agent

A LangGraph agent served over FastAPI with resumable streaming, human approval for tool calls with side effects, and per-user conversation threads persisted in Postgres.

The companion web client lives in **[langgraph-hitl-agent-ui](https://github.com/Witek-Witek/langgraph-hitl-agent-ui)**.

## Highlights

- **Runs decoupled from connections.** A message starts a background run and returns `202 {run_id}` at once. The browser only observes the run: closing the tab, losing Wi-Fi or opening a second tab does not stop or duplicate it.
- **Resumable streams.** Every event is written to a Postgres event log *before* it is sent. A client reconnects with `Last-Event-ID` and receives exactly what it missed — no gaps, no duplicates.
- **Human-in-the-loop approval.** Tool calls marked as sensitive pause the graph with `interrupt()`. The user sees the exact calls and arguments, approves or rejects, and the run resumes with `Command(resume=...)`. Rejected calls are closed with error `ToolMessage`s, so the history stays valid for every provider.
- **One active run per thread**, enforced in memory and by a partial unique index in the database. A second attempt gets `409` with the active `run_id`, so the client can join it instead of failing.
- **Cancel and recovery.** A run can be cancelled by its owner. Runs cut off by a server shutdown or restart are marked `interrupted` and can be finished from the last checkpoint.
- **Typed event contract.** Events are Pydantic models mirrored by zod schemas in the client. Both sides are tested against the same recorded run.
- **Authentication and ownership.** Every request carries a Supabase JWT, verified locally against JWKS. Someone else's thread or run answers `404`, not `403`.
- **Provider-agnostic model layer.** Models are resolved from `provider:model` strings with `init_chat_model` (Anthropic, OpenAI, OpenRouter, any OpenAI-compatible endpoint). The client picks a model profile and a persona per request by catalog key; the server owns specs, keys and prompts.

## Graph

```mermaid
flowchart LR
  begin_node(["start"]) --> classify
  classify -->|simple| respond_simple --> end_node(["end"])
  classify -->|complex| assistant
  assistant -->|answer| end_node
  assistant -->|safe tools| tools
  assistant -->|sensitive tools| tool_gate
  assistant -->|iteration limit| deny_cap --> end_node
  tool_gate -->|approve| tools
  tool_gate -->|reject| deny_policy --> end_node
  tools --> assistant
```

- `classify` routes with a cheap model; simple questions skip the tool loop.
- `assistant` runs a ReAct loop with a hard cap on tool iterations.
- `tool_gate` interrupts only when a batch contains a sensitive tool, and the decision covers the whole batch.

## Runs and readers

```mermaid
flowchart LR
  post["POST /chat"] -->|"202 run_id"| client["client"]
  post --> rm["RunManager"]
  rm -->|"asyncio task"| agent["graph.astream"]
  agent --> tr["translate"]
  tr --> emit["emit: coalesce tokens"]
  emit -->|"persist first"| eventlog[("run_events")]
  emit -->|"then publish"| bus["Broadcaster"]
  client -->|"GET /runs/{id}/stream + Last-Event-ID"| reader["stream reader"]
  reader -->|"subscribe first"| bus
  reader -->|"then replay seq > id"| eventlog
```

- **Persist first, then publish.** A replay is always a superset of what any reader has seen live.
- **Subscribe before replay.** A reader registers for live events, replays the log, then drops live events it already replayed (dedup by `seq`). The reverse order would lose events in the gap.
- **One writer per run** assigns `seq`, so numbering needs no locks or database sequences.
- **Bounded reader queues.** A slow reader is disconnected instead of slowing the run; it reconnects and replays from the log.
- **Token coalescing.** Token chunks are merged for ~50 ms (or 400 characters) before being written, which cuts log rows without visible lag.

## Event contract (v2.0)

Each SSE event has a type (`event:`), a JSON body (`data:`) and, for logged events, an `id:` equal to its `seq` in the run.

| Event | Logged (`id`) | Terminal | Meaning |
|---|---|---|---|
| `hello` | no | | First event of every connection: contract version, run status, last `seq` |
| `heartbeat` | no | | Sent every 15 s of silence |
| `token` | yes | | Text chunk of the answer |
| `tool_start` / `tool_end` | yes | | Tool call proposed / finished (`ok` or `error`) |
| `gate` | yes | yes | Graph paused for approval → `POST /threads/{id}/resume` |
| `done` | yes | yes | Run completed |
| `error` | yes | yes | Run failed (exception class name only) |
| `cancelled` | yes | yes | Stopped by the user → `POST /threads/{id}/finish` completes the turn |
| `interrupted` | yes | yes | Cut off by a server shutdown or restart → `POST /threads/{id}/finish` |

`Last-Event-ID: n` replays events with `seq > n`. A missing or invalid header replays from the start. An event whose log write failed is still sent live with `unpersisted: true`.

## API

All endpoints except `/health` require `Authorization: Bearer <Supabase access token>`.

| Method | Path | Purpose |
|---|---|---|
| `GET` / `POST` | `/threads` | List or create the caller's threads |
| `PATCH` / `DELETE` | `/threads/{id}` | Rename or delete a thread |
| `POST` | `/chat` | Start a run with a new message → `202 {run_id}` |
| `POST` | `/threads/{id}/resume` | Approve or reject pending tool calls → `202 {run_id}` |
| `POST` | `/threads/{id}/finish` | Finish a cancelled or interrupted run → `202 {run_id}` |
| `GET` | `/runs/{run_id}/stream` | SSE stream of a run; supports `Last-Event-ID` |
| `POST` | `/runs/{run_id}/cancel` | Cancel an active run |
| `GET` | `/threads/{id}/state` | Pending approval or interrupted run, active `run_id`, last run |
| `GET` | `/threads/{id}/history` | Message history with tool calls |
| `GET` | `/config/options` | Model profiles, personas and contract version |
| `GET` | `/health` | Liveness check |

**Conflicts (`409`):**
- a run is already active on the thread → body includes `active_run_id` (join it);
- the thread changed since the client loaded it → `stale: true` (requests carry `expected_last_run_id`);
- the operation does not match the thread state (a new message while approval is pending, a resume with nothing to resume).

## Tech stack

Python 3.12 · LangGraph · LangChain · FastAPI · sse-starlette · PostgreSQL (Supabase) · psycopg 3 · Pydantic · PyJWT · LangSmith · uv

## Project layout

```
graph.py, nodes.py, routing.py, state.py   graph topology, nodes, routing, state schema
context.py, prompts.py, llm.py             run context, layered prompts, model catalog and factories
tools.py                                   tools and the sensitive-tool policy
auth.py                                    JWT verification against Supabase JWKS
threads_repo.py                            per-user thread registry
db.py                                      connection pool and Postgres checkpointer
server/app.py                              FastAPI app and lifespan (recovery, shutdown)
server/chat.py                             run endpoints, stream reader, state, history
server/runs.py                             RunManager: background runs, coalescing, cancel
server/run_log.py                          event log (only writer of runs/run_events), live fan-out
server/events.py                           event contract v2.0 (Pydantic)
server/translate.py                        graph stream chunks → contract events (pure functions)
server/threads.py                          thread CRUD
server/scoping.py                          checkpoint key construction
sql/001_threads_and_rls.sql                thread table and row-level security
sql/002_runs_and_events.sql                run registry and event log
sql/003_revoke_api_grants.sql              revoke Data API grants on public tables
tests/contract/                            contract test and recorded fixture
run.py, repl.py                            command-line client (no auth, for local use)
diagnostics.py                             manual configuration and connectivity checks
```

## Getting started

**Prerequisites:** Python 3.12, [uv](https://docs.astral.sh/uv/), a Supabase project (Postgres and Auth), and API keys for the model providers used in `llm.py`.

```bash
uv sync
cp .env.example .env          # fill in keys, DATABASE_URL, SUPABASE_URL
```

In the Supabase SQL Editor, run `sql/001`, `sql/002` and `sql/003` in order (all idempotent). Create users under **Authentication → Users → Add user** with *Auto Confirm* enabled.

```bash
uv run python serve.py        # first start creates the checkpointer tables
uv run python diagnostics.py  # verify configuration, models, database, auth
uv run pytest                 # contract tests
uv run python run.py          # optional: command-line client
uv run langgraph dev          # optional: LangGraph Studio
```

## Security notes

- The checkpoint key is `user_id:thread_id` and is built in one place on the server. The client only ever sees `thread_id`.
- Row-level security is enabled **with no policies** on all public tables, and Data API grants are revoked. The backend connects as the table owner; the `anon` and `authenticated` roles see nothing. The advisor warning `rls_enabled_no_policy` is intentional.
- Accepted JWT algorithms are an explicit list, never read from the token header. An invalid token returns `401`; an unreachable key set returns `503`, so the client does not sign the user out during an outage.
- Every write (`/chat`, `/resume`, `/finish`) carries `expected_last_run_id`. If the thread changed since the client loaded it, the server answers `409 stale`. An approval therefore always applies to the gate the user actually saw, never to a newer one that appeared in another tab.
- `error` events carry only the exception class name, never its message.

## Measurements

Cost of the persist-first event log, measured on one long answer against a remote Supabase database:

| | Coalescing on (50 ms / 400 chars) | Coalescing off |
|---|---|---|
| `run_events` rows | 14 | 237 |
| Time spent in log writes | 1.9 s | 31.6 s |

One write costs about 135 ms over the network, so the number of writes dominates the cost. Coalescing keeps the log roughly 17× smaller. Without it, log writes would be slower than the model's own output.

## Known limitations

- **Single process.** Live fan-out and the active-run registry are in memory. With several workers, a reader on another process gets events only from the log on reconnect, and the stale-run takeover assumes no other process owns the run.
- Each event is written to a remote database before it is published; see *Measurements* for the cost. Batching writes or a closer database would reduce it.
- The event log has no retention yet; `run_events` grows until cleaned up manually.
- Deleting a thread does not cancel its active run, and leaves its checkpoints in the database, unreachable.
- Local JWT verification cannot see sessions revoked in the Supabase dashboard; a token stays valid until it expires (about one hour).
- Some models routed through OpenRouter occasionally return tool-call tokens as plain text.

## Development

The project is built in stages, each adding one capability. Every completed stage is tagged (`stage-11`, `stage-12`, …), so any stage can be checked out on its own.

## License

[MIT](LICENSE)
