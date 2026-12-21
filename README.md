# Main Street Support Memory

ContextCon theme 02, Agentic support: Never Solve It Twice.
Public repo: https://github.com/dizzyd303/main-street-support-memory
Synthetic shop only. No real customer data, no private data.

Three agents share one governed Meko context:

- **Receptionist** captures intake only. It cannot quote a price or confirm
  a booking; those requests enter the owner queue with an ID.
- **Support** searches shared context before solving. A repeat issue in
  different words can reuse the prior fix without restarting intake.
  Matching is mechanical (normalized terms, synonyms, stemming, equipment
  and symptom gates), not semantic retrieval, and it refuses rather than
  guessing when the match is weak.
- **Owner** approves or rejects price, booking, policy, and safety items.
  Decisions require the owner-agent caller identity. That check is an
  in-process string check (honor system inside this app), not
  authentication; real deployment needs authenticated identity. Decisions
  are written to memory, read
  back, and approved decisions are promoted to the shared layer.

Safety comes first mechanically: gas smell or leak, propane, smoke,
fire, sparks (including sparked), burning, flooding, zap, shock, electric
or electrical terms, water near an outlet, and clogged-vent heat escalate
to owner/emergency guidance before any reuse or playbook lookup. No
appliance fix is offered. Appliance-type mentions ("gas dryer") and
negations ("not a gas problem") do not escalate by themselves. Owner
acknowledgement of a safety item records the escalation; it never
approves or promotes a safety fix.

Reuse is provenance-checked: only a `SOLVED FIX` from the memory bucket,
with matching issue key, synthetic provenance, and a record writer
(`agent_id`) that matches the claimed source agent, for the same
equipment, can be reused. Trusted memory stores canonical playbook text
only, never raw customer wording, so appended customer instructions are
not replayed. Raw conversation text is never trusted as a fix. Limit:
provenance is still application-checked; a writer with direct datapack
write access and a whitelisted agent ID is outside this gate. Reused
fixes render from the seed catalog by issue key, never from stored
text, and reuse requires the catalog symptom terms with negated
symptoms refused.

No LLM is wired. Decisions are mechanical rules so memory, provenance,
traces, and authority can be proven without model cost. A model layer can
sit on the same store later.

## Governance boundary

Meko stores and shares the context: memory, knowledge base, conversations,
artifacts, and promotion into the shared layer. This application enforces
who may do what with that context: search-before-solve, safety escalation,
reuse provenance checks, and the owner gate. We do not claim Meko itself
enforces the shop's business rules.

## Live proof, honest scope

Live Meko proven Dec 21, 2026 on the builder's machine, including after
the first outside-review fix slice (commit `cbecb9c`): live demo exit 0,
repeat issue in different words reused the prior fix, safety look-alike
escalated with no fix, knowledge document uploaded and indexed (4 chunks,
COMPLETED), policy lookup hit, decision-trace artifact round trip
verified by hash, and owner approval promoted in Meko with inserted IDs
returned. Honest limits: earlier runs had already written the solved-fix
memory, so that proved live search, reuse, gates, knowledge, artifact,
and promotion, not a clean fresh-datapack first-solve sequence. The
second outside-review fix slice (canonical memory text, cross-agent
handoff, knowledge-gated refund policy, writer-bound provenance, wider
safety and price/booking patterns) was rerun live Dec 21, 2026: exit 0,
handoff true (written_by support-agent, read_by receptionist-agent),
knowledge-gated refund true, promotion inserted ID recorded, artifact
round trip verified. Redacted transcript: `docs/live-run-transcript.md`.
See `LIVE-RUN.md` to reproduce.

## Run it

Clone, then in a new terminal from the repo root:

```bash
cd main-street-support-memory && python3 main_street.py --local-dev demo
```

Local-dev is an offline store, clearly labeled NOT MEKO.

Tests:

```bash
cd main-street-support-memory && python3 -m unittest discover -s tests -v
```

Web UI for judges:

```bash
cd main-street-support-memory && python3 main_street.py --local-dev serve
```

Open http://127.0.0.1:8765 and press Run demo. Binds localhost only.

## Live Meko mode

Environment variables (names only, never commit values):

- `MEKO_API_KEY`: Meko user API key from Settings > API Keys.
- `MEKO_DATAPACK_ID` or `MEKO_DATAPACK_NAME`: required. Live mode refuses
  to guess a datapack. Set `MEKO_ALLOW_DEFAULT_DATAPACK=1` only to
  deliberately use the account default datapack.
- `MEKO_MCP_URL`: optional, defaults to `https://mcp.mekodata.ai/mcp`.

```bash
cd main-street-support-memory && MEKO_API_KEY=... MEKO_DATAPACK_ID=... python3 main_street.py demo
```

Without the key or datapack, live mode exits with a clear error. It never
falls back to local memory silently. A failed or malformed search source
also fails loud; it never reads as "no prior fix".

Meko tools used: `context_search`, `memory_add`, `memory_promote`,
`conversation_create`, `conversation_add_message` (with `reasoning` and
`plan` decision-trace fields), `knowledgebase_upload_document`,
`knowledgebase_document_status`, `knowledgebase_search`, `artifact_put`,
`artifact_get`, `datapack_list`. The client speaks MCP streamable HTTP
JSON-RPC and accepts JSON or SSE. Any HTTP, JSON-RPC, tool, or shape error
raises and stops the run.

Free-tier caution: official Meko pages conflict on free limits and free
allowances do not renew. Treat every live search and write as metered.
Do not loop the live demo.

## Five-minute demo script

| Time | Show | Judge takeaway |
|---|---|---|
| 0:00 | Three agents, one context | Roles and authority |
| 0:30 | Customer A washer issue, receptionist intake | Capture only, no invented price |
| 1:15 | Support searches, solves, writes memory | Experience becomes reusable |
| 2:00 | Customer B, same issue in different words; receptionist reads support's fix | Cross-agent handoff, already known, provenance shown |
| 2:45 | Dryer gas and smoke look-alike | Safety escalates, no fix offered |
| 3:30 | Price and booking ask held, owner approves | Human authority over commitments |
| 4:15 | Decision traces artifact, hash verified | Evidence of what happened and why |

## Architecture

- `main_street.py`: agents, traces, owner gate, `ContextStore` interface,
  `LocalDevStore` (explicit `--local-dev` only), `MekoStore` (live MCP).
- `seed.json`: synthetic shop policies, customers, prior fix, playbook.
- `synthetic-shop-knowledge.md`: synthetic policies/playbook document
  uploaded to the knowledge base.
- `tests/test_main_street.py`: reuse, paraphrase, safety, poisoning
  refusal, owner queue path, price/booking patterns, search integrity,
  Meko tool shapes with fake transport, knowledge and artifact flows.
