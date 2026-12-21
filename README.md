# Main Street Support Memory (ContextCon first slice)

Working title only, branding not locked. ContextCon theme 02, Agentic support:
Never Solve It Twice. Synthetic shop only. No real customer data, no SIC core,
no private data.

## What this slice is

Three deterministic agents share one governed context store:

- Receptionist: captures intake only. Mechanically cannot quote a price or
  confirm a booking; those requests go to the owner queue.
- Support: searches shared context before solving. A repeat issue reuses the
  prior fix without restarting intake. A new solved fix is written back as
  governed memory with provenance (source agent, customer id, issue key,
  evidence searched first).
- Owner: price, booking, and policy changes stay blocked until the owner
  approves. Approval writes the decision to shared memory.

Every step records a decision trace: proposed by, proposal, evidence,
authority, action, outcome.

No LLM is wired in this slice. Agent decisions are mechanical rules so memory,
provenance, traces, and the owner gate can be proven without model cost or
model-provider terms. A model layer can sit on top of the same store later.

## Honest status

- Proven locally in explicit local-dev mode (labeled NOT MEKO): repeat-issue
  reuse, owner gate blocks and approves, receptionist invents no price,
  missing Meko key fails loud, malformed Meko response fails loud.
- Live Meko first slice proven on Abyss Dec 21, 2026: live search/reuse and
  owner gates, repeat issue reused prior fix. Honest scope in CONTEXT.md.
- Next slice built locally, live pending one Orion run on Abyss: knowledge
  base upload/search, artifact trace export round trip, judge web UI.
  Fake-transport and local-dev tests pass; no live knowledge/artifact call yet.
- Not finished, not submitted, no public repo yet.

## Run local-dev demo (offline, NOT MEKO)

In a new terminal:

```bash
cd ~/workspace/hackathons/contextcon-twilio-2027/app && python3 main_street.py --local-dev demo
```

## Run tests

In a new terminal:

```bash
cd ~/workspace/hackathons/contextcon-twilio-2027/app && python3 -m unittest discover -s tests -v
```

## Live Meko mode

Environment variables (names only, never commit values):

- `MEKO_API_KEY`: Meko user API key from Settings > API Keys in the Meko
  portal. Sent as `Authorization: Bearer <key>` with a User-Agent header,
  per official Meko docs.
- `MEKO_DATAPACK_ID` or `MEKO_DATAPACK_NAME`: the ContextCon datapack,
  passed as `datapack_id` on tool calls.
- `MEKO_MCP_URL`: optional, defaults to `https://mcp.mekodata.ai/mcp`.

In a new terminal, after Daniel places the key in the environment himself:

```bash
cd ~/workspace/hackathons/contextcon-twilio-2027/app && python3 main_street.py demo
```

Without `MEKO_API_KEY` or a datapack, live mode exits with a clear error.
It never falls back to local memory silently.

Meko tools used, per official docs at docs.mekodata.ai/reference/mcp-server
(checked Dec 21, 2026): `context_search`, `memory_add`,
`conversation_create`, `conversation_add_message`,
`knowledgebase_upload_document` (presigned URL, size, SHA-256,
content_head_base64, already_uploaded idempotent, bounded status polling),
`knowledgebase_search`, `artifact_put`, `artifact_get` (hash verified). The client speaks MCP
streamable HTTP JSON-RPC (initialize, notifications/initialized, tools/call)
and accepts JSON or SSE responses. Any HTTP error, JSON-RPC error, tool
isError, or malformed body raises and stops the run.

Free-tier caution: official Meko pages conflict on free limits, and free
allowances do not renew. Treat every live search and memory write as metered.
Do not loop the live demo.

Live-mode note: seed policies and the seed prior fix live in `seed.json` for
local-dev. They are not auto-written to Meko, to avoid duplicate metered
writes on every run. First live run should seed the datapack once, deliberately,
then prove search-before-solve against Meko itself.

## Architecture

- `main_street.py`: agents, traces, owner gate, `ContextStore` interface,
  `LocalDevStore` (explicit `--local-dev` only), `MekoStore` (live MCP).
- `seed.json`: synthetic shop policies, synthetic customers, one prior fix,
  one playbook entry. Clearly labeled synthetic, no PII.
- `tests/test_main_street.py`: repeat issue, owner gate, receptionist,
  Meko fail-loud, Meko tool-call shape with a fake transport.

## ContextCon mapping

- Use of Meko (30%): shared datapack context across three agents,
  `context_search` before solving, `memory_add` governed fix writes with
  provenance, `conversation_add_message` turn capture, decision traces.
- Impact (25%): small shops stop re-solving the same issue and stop
  re-asking intake questions the system already knows.
- Technical execution (20%): mechanical owner gate, fail-loud store,
  provenance on every memory write, tests.
- Innovation (15%): authority is part of memory. A fix is reusable, a price
  is not committable, and the trace shows which is which.
- Presentation (10%): repeat-issue demo in under five minutes, second
  customer solved from memory on screen.

## Web UI for judges

In a new terminal, local-dev labeled NOT MEKO:

```bash
cd ~/workspace/hackathons/contextcon-twilio-2027/app && python3 main_street.py --local-dev serve
```

Open http://127.0.0.1:8765 and press Run demo. Binds localhost only, port
from `PORT` env or `--port`. Without `--local-dev`, the same UI runs live
Meko and fails loud at startup if `MEKO_API_KEY` is missing. No secrets are
rendered in the page. Structured detail is collapsible under each step.

Demo now also uploads `synthetic-shop-knowledge.md` to the knowledge base
(idempotent when already uploaded), runs a policy lookup, and exports
decision traces as an artifact with hash-verified round trip. Local-dev
artifact files land in `local_artifacts/` labeled local-not-meko.
