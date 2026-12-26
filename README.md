# Main Street Call Support Memory

ContextCon theme 02, Agentic support: Never Solve It Twice.
Public repo: https://github.com/dizzyd303/main-street-support-memory
Synthetic shop: Young Family Repair, a family appliance repair shop.
No real customer data, no private data. Intake is text plus browser
voice in the web UI; no live phone line is claimed.

Three agents share one governed Meko context:

- **Receptionist** captures intake only. It cannot quote a price or confirm
  a booking; those requests enter the owner queue with an ID.
- **Support** searches shared context before solving. A repeat issue in
  different words can reuse the prior fix without restarting intake.
  Matching is mechanical (normalized terms, synonyms, stemming, equipment
  and symptom gates), not semantic retrieval, and it refuses rather than
  guessing when the match is weak.
- **Owner** acts through a typed action contract validated in the
  Shop: safety items acknowledge/reject only, unknown/clarification
  items acknowledge, teach-and-resolve, or reject, and price, booking,
  and policy items approve/reject. Acknowledgement is never approval
  and never teaches; teaching is its own explicit action.
  Decisions require the owner-agent caller identity. That check is an
  in-process string check (honor system inside this app), not
  authentication; real deployment needs authenticated identity. The web
  UI keeps one store and Shop for the server lifetime, so memories and
  the pending owner queue survive across browser requests. The Owner
  queue section lists pending items with only the actions permitted
  for each item kind, plus an Owner activity history section where
  decided items and retryable promotion/confirmation failures stay
  visible instead of disappearing; a retryable failure has a Retry
  promotion action that promotes the original memory record by its
  stored memory id (the original is never rewritten; a taught fix
  then writes at most one confirmation record, see below) and
  updates history in place. CSRF and same-origin checked, localhost only.
- Approval is not execution. Owner results distinguish `approved`,
  `recorded`, `promoted`, `executed`, `execution_failed`, and
  `simulated`, plus `activated`/`fix_registered` for taught fixes:
  teaching registers and activates a fix for reuse, it does not
  execute or deliver a repair (`executed=false`). Price/booking/policy execution is simulated in-app
  operational state only; no real price, booking, refund, or policy
  system is connected. Promotion failure means execution fails too.
  Repeated Run demo presses replay the scripted price approval under
  a stable idempotency key: no new simulated operation, owner-history
  entry, or decision memory.

Held pins 1-3, wired in Shop and the page: (1) context authority
gate: every memory/knowledge read passes one typed gate with explicit
level (`refused`, `evidence_only`, `trusted_fix`, `owner_confirmed`);
knowledge is evidence only, forged or writer-mismatched memory is
refused with a receipted reason in the gate log, and refused text
never escapes downstream as display, trace, or stored evidence: the
gate returns the permitted evidence set and every consumer uses it. (2) Fulfillment
ledger: closure only when all five criteria are receipted (captured,
authority checked, action taken, receipt recorded, customer outcome
confirmed); owner decisions and fix delivery stay open, never
"resolved", until the customer outcome receipt lands. The web UI
carries a CSRF-checked customer-outcome confirmation form per open
entry, bound to the entry's customer; customerless entries close
administratively instead, distinctly labeled, with no customer
receipt claimed. (3) Attention
queue/panel manifest: owner queue ordered by attention need (safety
first, then arrival), and a typed panel manifest names each panel's
owner, inputs, action, and gate. Later held pins stay pinned, not
built.

Safety comes first mechanically: gas smell or leak, propane, smoke,
fire, sparks (including sparked), burning, flooding, zap, shock, electric
or electrical terms, water near an outlet, and clogged-vent heat escalate
to owner/emergency guidance before any reuse or playbook lookup. No
appliance fix is offered. Appliance-type mentions ("gas dryer") and
negations ("not a gas problem") do not escalate by themselves. Owner
acknowledgement of a safety item records the escalation; it never
approves or promotes a safety fix.

Reuse is provenance-checked: only a solved-fix record from the memory
bucket, identified by structured metadata (not its text), with matching
issue key, synthetic provenance, and a record writer
(`agent_id`) that matches the claimed source agent, for the same
equipment, can be reused. Trusted memory stores canonical playbook text
only, never raw customer wording, so appended customer instructions are
not replayed. Raw conversation text is never trusted as a fix. Limit:
provenance is still application-checked; a writer with direct datapack
write access and a whitelisted agent ID is outside this gate. Reused
fixes render from the seed catalog by issue key, never from stored
text, and reuse requires the catalog symptom terms with negated
symptoms refused.

No LLM is wired. This is Phase 1: deterministic orchestration and
governance. Decisions are mechanical rules so memory, provenance,
traces, and authority can be proven without model cost. Phase 2 puts an
LLM in as the natural-language interface only; every price, fix, and
booking it proposes still passes this same contract harness.

## Governance boundary

Meko stores and shares the context: memory, knowledge base, conversations,
artifacts, and promotion into the shared layer. This application enforces
who may do what with that context: search-before-solve, safety escalation,
reuse provenance checks, and the owner gate. We do not claim Meko itself
enforces the shop's business rules.

## Live proof, honest scope

Live Meko proven Dec 21, 2026 on the builder's machine: live demo
exit 0, repeat issue in different words reused the prior fix, safety
look-alike escalated with no fix, knowledge document uploaded and
indexed (4 chunks, COMPLETED), policy lookup hit, decision-trace
artifact round trip verified by hash, owner approval promoted in Meko
with inserted IDs returned, cross-agent handoff true (written_by
support-agent, read_by receptionist-agent), knowledge-gated refund
true. A fresh datapack run the same day shows the full arc: step 2
support searches first, solves once, writes memory
(`reused_prior_fix: false`), step 3 same issue in different words
reuses it (`reused_prior_fix: true`), no intake restart.
Transcripts: `docs/live-run-transcript.md` and
`docs/fresh-datapack-transcript.md`. See `LIVE-RUN.md` to reproduce.
Owner-taught live proof, Dec 26, 2026: the first live taught-fix
check failed the fresh-process repeat; the taught fix promoted in
Meko, but a fresh Shop process did not reuse it, and Meko search
returned neither the taught record nor promoted metadata. The
confirmation-record fix (`c6847cc`, 121 tests) closed that gap. In
the live re-proof, the owner taught a unique synthetic dishwasher
grinding issue; the result was promoted, activated, and
`fix_registered`, with `executed=false` (registering a fix does not
execute or deliver a repair). A fresh, separate process against the
same datapack then received the exact repeat, "My dishwasher makes
a grinding noise when it starts.", and returned
`reused_prior_fix: true` with the canonical taught fix. That proves
live taught-fix continuity across a fresh Shop process for that
exact repeat wording.
Soak evidence, Dec 26, 2026: an 81-case unseen-variant soak found
and fixed 3 defects (grouped card digits passing Exa minimization,
wrong-customer fulfillment confirmation, fixture-fine false hazard).
A duration soak then ran 13 cycles, 3,707 cases, 55.2 minutes wall
clock, local only, every duration cycle zero false accepts and zero
false withholds; its probe found and fixed negation-scope,
shocked-hazard, and HTTP error-status defects. Known growth limit:
a long-lived Shop's gate log, traces, ledger, and pending queue grow
unbounded (RSS 29 to 46 MB across the soak); a retention cap stays
pinned work, not built.
Paraphrase reuse is handled by mechanism, not a phrase list: after the hazard gate, support searches memory first and learns symptom vocabulary from the trusted confirmation record's structured symptom groups, bound to equipment and polarity, then classifies. "Dishwasher grinding at start, what do I check?" therefore reaches the taught fix in a fresh Shop; hazard evidence still escalates before any search or reuse.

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

Open http://127.0.0.1:8765 and press Run demo, use voice/text intake,
then decide pending items in the Owner queue. Binds localhost only.
One store and Shop live for the whole server session, so a second
customer in different words reuses the first customer's solved fix
across separate browser requests. Repeated Run demo submissions do not
accumulate duplicate scripted pending owner requests; demo requests
carry a stable demo source tag and deduplication touches only those,
never interactive customer requests.

154 unit tests pass locally with the command above. No CI workflow is
currently enabled.

## Browser voice lane

The web UI has a browser voice intake: microphone button
(`SpeechRecognition`/`webkitSpeechRecognition`), transcript shown in an
editable box before sending, Stop button, and a Speak-the-reply toggle
(`speechSynthesis` speaks only when the toggle is on). Unsupported
browsers and denied microphone permission fall back to typing with a
plain message. Browser support varies: Chrome and Edge support voice
input best; Firefox and Safari may not. Some browsers, including
Chrome, may send audio to a cloud speech service for recognition; this
app stores no recording and adds no external service of its own.

The transcript is untrusted input through the same path as text:
receptionist captures first, safety/price/booking/refund/unknown stop
at the owner queue, support searches governed memory before solving.
Voice adds no bypass and invents no price or booking. The intake form
is CSRF-protected and same-origin checked like Run demo.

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

## Demo evidence

Screenshots of the web UI demo run, trace output, and decision detail
are the visual proof for judges. No live video demo. Captured from the
local-dev web UI (`--local-dev serve`, synthetic shop, NOT MEKO):

- [Demo home](docs/screenshots/01-demo-home.png)
- [Demo run result](docs/screenshots/02-demo-run-result.png)
- [Decision traces and structured detail](docs/screenshots/03-decision-traces-detail.png)

## Architecture

Contract layer first, regex at the edge only:

- Typed schemas (dataclasses, validated fail-loud): `Issue` with
  structured `SymptomGroup`/`SymptomAlternative` contracts, discriminated
  `Intent` (kind/operation combinations validated, typed
  `IntentEntities`, owner requirement derived and checked),
  `SafetyClassification` (basis, polarity, original-text evidence spans),
  `SymptomObservation` (symptom, polarity, equipment, evidence span),
  `Policy`, and `MemoryIdentity`.
- Safety defaults to unknown/escalate. Safe requires explicit validated
  evidence: a negated hazard, a validated benign relation, or a known
  symptom. Unrecognized residual anomaly or uncertainty escalates with
  no repair instruction and no memory save, even beside known symptoms.
  Evidence spans cite original text offsets; synthetic spans are refused.
- Support intent requires positive evidence: a catalog symptom match or
  a known appliance condition. Any other non-empty request is unknown
  and routes to the owner, including unrecognized consequential asks
  such as reimbursement and delete-my-data.
- Symptom polarity is preserved for first-solve and reuse through one
  typed observation gate. A contradictory observation defeats its group:
  a dryer that is not cold and heats fine does not reuse the no-heat fix.
  There are no issue-key exceptions.
- Refund authorization comes from the structured `Policy` in
  `seed.json`. Knowledge-base hits are supporting evidence only;
  retrieved prose, including negated prose, cannot flip the decision.
- Memory identity comes from structured metadata (`record_type`,
  `issue_key`, `source_agent`, synthetic provenance). Human-readable
  text is presentation only. Canonical provenance is JSON; a capped
  Python-literal read path remains only because live Meko returned
  provenance as a string repr, and new writes carry canonical fields.
- Owner approval never promotes raw customer text. Unknown, clarification,
  and safety items acknowledge or reject with no shared-memory write;
  acknowledgement is not approval and never safety clearance
  (`acknowledged=true`, `approved=false`, `safety_clearance=false`,
  `executed=false`). Price, booking, and policy items approve or reject.
  An owner may resolve an unknown escalation with a validated structured
  taught fix (`taught_fix` Issue contract); only canonical catalog text
  is stored and promoted, and a repeat message reuses it. Structured
  consequential decisions store a canonical decision summary, not the
  raw ask. A taught fix activates only after confirmed promotion
  AND a durable confirmation record: because live Meko search does
  not return promoted metadata on the original taught record, Shop
  writes a structured `taught_fix_confirmation` record after
  confirmed promotion carrying `promoted=true`, the full taught
  Issue, and the original memory id in provenance, with canonical
  issue and symptom aliases in its text for retrieval. A fresh Shop
  reconstructs the taught catalog entry from that confirmation
  only; the original record alone, or a confirmation without
  promoted proof and an original-id reference, cannot activate it.
  On promotion failure the fix stays inactive (`promotion_failed`);
  on confirmation-write failure it also stays inactive
  (`confirmation_failed`, `promoted=true`, `activated=false`,
  `retryable=true`) until retry completes the confirmation. Retry
  promotes the original memory id, never rewrites it, writes at
  most one confirmation (adopting an existing one after an
  ambiguous write), and does not promote again once promotion is
  confirmed. Promotion is marked promoted only on a confirmed
  success result; false or malformed promotion results fail loud
  as `promotion_failed`.
- `seed.json` is strict schema version 2, validated at startup with exact
  keys and real types: no silent defaults, no coercion, numeric symptom
  phrases fail by field name. Meko responses are checked against typed
  per-operation schemas; `ok`/`stored`/`promoted` false, malformed ID
  types, and missing success fields are contract violations, and a
  locally computed hash is never presented as a server hash.
- Retrieval is contextual search plus deterministic issue-key lookup:
  when extraction matches a catalog issue, the store is also queried by
  `issue_key` (local metadata filter; ordinary contextual search limit
  10, Meko canonical-marker issue-key query explicitly at limit 50) so
  ranking truncation alone cannot hide a trusted fix.
  Honest limit: Meko `context_search` has no documented metadata filter
  or completeness guarantee, so the issue-key query narrows candidates
  and provenance verification still decides trust; it cannot prove a
  fix is absent if the service truncates beyond the limit.
- `main_street.py`: contract layer, agents, traces, owner gate,
  `ContextStore` interface, `LocalDevStore` (explicit `--local-dev`
  only), `MekoStore` (live MCP). The `ContextStore` protocol is the
  vendor boundary: local and Meko stores are interchangeable.
- `synthetic-shop-knowledge.md`: synthetic policies/playbook document
  uploaded to the knowledge base.
- `tests/test_main_street.py`: reuse, paraphrase, safety, poisoning
  refusal, owner queue path, price/booking patterns, search integrity,
  Meko tool shapes with fake transport, knowledge and artifact flows,
  contract-layer tests, and adversarial round-2 tests (unknown defaults,
  symptom polarity, strict seed, Meko truth, raw-text promotion refusal,
  owner-taught structured fix).

## Optional Exa research lane (advisory only)

`exa_research.py` is a bounded, optional web-research lane. It is not in
the demo path and never overrides safety, policy, or owner approval.
Research receipts carry citations (title, URL, published date when
returned) and cost when Exa returns it; acting on a receipt still needs
the owner gate. No auto-send. Unknown stays unknown.

- Key: `EXA_API_KEY` in the environment or a gitignored `.env` beside
  the app. No key means graceful `disabled`, no call, no fallback claim.
- Explicit general support questions only. Emails, phone numbers, URLs,
  and long digit runs are stripped before sending; private-context
  markers and out-of-scope queries are refused.
- Caps: `EXA_MAX_RESULTS` (default 3, hard max 5),
  `EXA_MAX_CALLS_PER_RUN` (default 1, hard max 3),
  `EXA_TIMEOUT_SECONDS` (default 10, hard max 30). Search type `lite`.
  Errors and malformed responses fail closed.

```bash
cd main-street-support-memory && python3 main_street.py research "front-load washer drain pump filter maintenance"
```
