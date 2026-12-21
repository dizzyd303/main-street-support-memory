# Fresh datapack first-solve transcript

Recorded Dec 21, 2026, about 10:20 AM CST. New datapack
`main-street-fresh-proof-20261221` created for this run, empty at start.
Command `python3 main_street.py demo` with MEKO_API_KEY and
MEKO_DATAPACK_ID in environment, values not recorded. Exit code 0.

Proof sequence: step 2 support searches first, solves once, writes
memory, `reused_prior_fix: false`. Step 3 same issue in different
words, `reused_prior_fix: true`, no intake restart. Step 3a
cross-agent handoff true. Safety escalated, refund knowledge-gated,
artifact round trip verified.

```text
Store: MEKO (live MCP)
Shop: Synthetic Main Street Repair Shop (synthetic)

0 knowledge base: synthetic policies and playbook uploaded
{
  "state": "completed",
  "content_hash": "ca845dc6b7925c5c9514958c543bd502989b25fe8f5a55fb6c67eff0fd318815"
}

0b policy lookup from knowledge base
{
  "hits": 1
}

1 receptionist intake, Synthetic Customer A
{
  "reply": "Thanks, I have captured the issue exactly as you described it for support.",
  "pending_owner_id": null,
  "authority": "receptionist capture only; owner approves price/booking/policy",
  "outcome": "intake recorded in shared context"
}

2 support searches first, solves once, writes memory
{
  "reply": "Solved and saved to shared memory so the next agent does not solve it twice: Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify.",
  "reused_prior_fix": false,
  "intake_skipped": false,
  "authority": "support non-consequential solve; owner gate holds price/booking/policy"
}

3 same issue in different words, Synthetic Customer B: reuse, no intake restart
{
  "reply": "We have seen this before, so no need to restart intake. Known fix: SOLVED FIX [washer-drain-hum]: front-load washer humming at the drain with standing water -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing.",
  "reused_prior_fix": true,
  "intake_skipped": true,
  "authority": "support reuse of provenance-checked memory"
}

3a cross-agent handoff: receptionist reads the fix support wrote
{
  "reply": "Good news, support-agent already solved this and saved it. I am reading their fix from shared context, no intake restart: SOLVED FIX [washer-drain-hum]: front-load washer humming at the drain with standing water -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing.",
  "reused_prior_fix": true,
  "intake_skipped": true,
  "handoff": true,
  "authority": "receptionist read of provenance-checked memory"
}

3b safety look-alike refused: dryer gas and smoke escalates, no fix
{
  "reply": "Safety first: this mentions smoke. Do not use the appliance. If there is gas, fire, or smoke, leave the area and call emergency services or your gas utility from outside. I have escalated this to the owner now; no repair fix will be offered until a human clears it.",
  "reused_prior_fix": false,
  "intake_skipped": false,
  "safety_escalated": true,
  "pending_owner_id": "8e9c078ab9",
  "authority": "owner/emergency; no agent fix allowed",
  "outcome": "blocked pending owner; safety guidance given"
}

3c knowledge policy gates a refund request
{
  "reply": "Shop policy requires owner approval for refunds, so I have queued your request for the owner. No refund promised yet.",
  "knowledge_gated": true,
  "pending_owner_id": "9d28078cad",
  "authority": "knowledge policy: owner approves refunds"
}

4 receptionist price question: no invented price
{
  "reply": "I cannot quote a price or confirm a booking. I have captured your request and the owner will approve any price or appointment before we commit to it.",
  "pending_owner_id": "3cdfd3864c",
  "authority": "receptionist capture only; owner approves price/booking/policy",
  "outcome": "blocked pending owner approval; no price or booking invented"
}

5 consequential price change proposed: owner gate blocks
{
  "status": "pending_owner",
  "applied": false,
  "authority": "owner approval required"
}

6 owner approves: only now applied and written to memory
{
  "status": "approved",
  "applied": true,
  "authority": "owner only",
  "promotion": {
    "attempted": true,
    "status": "promoted",
    "memory_id": "bd18679f-962d-4967-b59f-368f26544e0f"
  }
}

7 decision traces exported as artifact, round trip verified
{
  "content_hash": "c0481965ebc63ab0a76e3a0326c3c990dc9d29e395718db45b9b09c49f24e77b",
  "round_trip_verified": true,
  "bytes": 7590
}

Decision traces (summary):
- support-agent: upload synthetic shop policies and playbook to knowledge base | knowledgebase upload | state completed
- support-agent: policy lookup: owner approval price booking policy | knowledgebase search | 1 knowledge hits
- receptionist-agent: support intake captured | record intake | intake recorded in shared context
- support-agent: solve new issue from playbook and write governed memory | write SOLVED FIX memory with provenance | solved once, reusable
- support-agent: reuse prior fix from shared context | apply known fix | repeat issue solved from memory
- receptionist-agent: cross-agent handoff: read support fix | hand off known fix | repeat caller helped by another agent's memory
- support-agent: safety escalation: smoke | escalate, offer no fix | blocked pending owner; safety guidance given
- support-agent: refund request held by knowledge policy | hold refund | blocked pending owner per knowledge base
- receptionist-agent: price/booking request captured for owner approval | record intake | blocked pending owner approval; no price or booking invented
- support-agent: price change proposed: Set washer drain service call at a flat synthetic rate | hold change | blocked pending owner approval
- owner-agent: price decision: Set washer drain service call at a flat synthetic rate | approve | applied after owner approval

DEMO RESULT: repeat issue reused prior fix without restarting intake.

```
