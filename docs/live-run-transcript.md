# Live run transcript

Status: RECORDED Dec 21, 2026, about 10:00 AM CST, on the builder machine
with a real Meko API key and explicit MEKO_DATAPACK_ID in the environment.
Key value never recorded. Synthetic data only.

- Command: `python3 main_street.py demo`
- Exit code: 0
- Store label: MEKO (live MCP)
- Repeat reuse: reused_prior_fix true, intake skipped
- Cross-agent handoff: handoff true, written_by support-agent,
  read_by receptionist-agent
- Safety escalation: safety_escalated true, no fix returned
- Knowledge-gated refund: knowledge_gated true
- Owner promotion: attempted true, inserted_ids
  ["0020596c-8b29-4351-860f-b758b517808d"]
- Artifact round trip: round_trip_verified true, content_hash
  ca845dc6b7925c5c9514958c543bd502989b25fe8f5a55fb6c67eff0fd318815
- Final line: DEMO RESULT: repeat issue reused prior fix without
  restarting intake.
- Honest limit: datapack already held prior solved-fix memory from
  earlier runs, so this proves live search, reuse, handoff, gates,
  promotion, and artifact round trip, not a clean fresh-datapack
  first-solve sequence.

## Redacted output (unedited, key absent)

```text
Store: MEKO (live MCP)
Shop: Synthetic Main Street Repair Shop (synthetic)

0 knowledge base: synthetic policies and playbook uploaded
{
  "datapack_id": "d34db540-d46b-4e72-a037-6180af7be411",
  "url": "https://meko-kb-uploads-launch-1.s3.us-east-2.amazonaws.com",
  "fields": {
    "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
    "X-Amz-Credential": "AKIA26DARBTXYWK353TO/20261221/us-east-2/s3/aws4_request",
    "X-Amz-Date": "20261221T155816Z",
    "X-Amz-Signature": "b1afec4f1aabc3519ae440bfedf3e973e89419cf805e0a35c284114a6c8e3e52",
    "key": "d1455861-9bb6-457f-8cd5-2b74d48d2bae/d34db540-d46b-4e72-a037-6180af7be411/ca845dc6b7925c5c9514958c543bd502989b25fe8f5a55fb6c67eff0fd318815/synthetic-shop-knowledge.md",
    "policy": "eyJjb25kaXRpb25zIjpbeyJYLUFtei1BbGdvcml0aG0iOiJBV1M0LUhNQUMtU0hBMjU2In0seyJidWNrZXQiOiJtZWtvLWtiLXVwbG9hZHMtbGF1bmNoLTEifSx7IlgtQW16LUNyZWRlbnRpYWwiOiJBS0lBMjZEQVJCVFhZV0szNTNUTy8yMDI2MTIyMS91cy1lYXN0LTIvczMvYXdzNF9yZXF1ZXN0In0seyJYLUFtei1EYXRlIjoiMjAyNjEyMjFUMTU1ODE2WiJ9LFsiY29udGVudC1sZW5ndGgtcmFuZ2UiLDEwMzQsMTAzNF0sWyJlcSIsIiR4LWFtei1jaGVja3N1bS1zaGEyNTYiLCJ5b1JkeHJlU1hGeVZGSldNVkR2VkFwaWJKZjZQV2xYN2JHZnY4UDB4aUJVPSJdLHsia2V5IjoiZDE0NTU4NjEtOWJiNi00NTdmLThjZDUtMmI3NGQ0OGQyYmFlL2QzNGRiNTQwLWQ0NmItNGU3Mi1hMDM3LTYxODBhZjdiZTQxMS9jYTg0NWRjNmI3OTI1YzVjOTUxNDk1OGM1NDNiZDUwMjk4OWIyNWZlOGY1YTU1ZmI2YzY3ZWZmMGZkMzE4ODE1L3N5bnRoZXRpYy1zaG9wLWtub3dsZWRnZS5tZCJ9XSwiZXhwaXJhdGlvbiI6IjIwMjYtMTItMjFUMTY6MDM6MTZaIn0=",
    "x-amz-checksum-sha256": "yoRdxreSXFyVFJWMVDvVApibJf6PWlX7bGfv8P0xiBU="
  },
  "key": "d1455861-9bb6-457f-8cd5-2b74d48d2bae/d34db540-d46b-4e72-a037-6180af7be411/ca845dc6b7925c5c9514958c543bd502989b25fe8f5a55fb6c67eff0fd318815/synthetic-shop-knowledge.md",
  "already_uploaded": false,
  "content_hash": "ca845dc6b7925c5c9514958c543bd502989b25fe8f5a55fb6c67eff0fd318815",
  "state": "completed"
}

0b policy lookup from knowledge base
{
  "agent": "support-agent",
  "query": "owner approval price booking policy",
  "evidence": [
    "Section: Synthetic Main Street Repair Shop: policies and playbook > Policies\n\nNever quote a price or confirm a booking without owner approval.Search shared context before solving a support issue.Write every solved fix to shared memory with provenance.Escalate safety, price, booking, and policy changes to the owner.Refunds require owner approval before any refund is promised.Receptionist captures intake only. Support solves non-consequential issues. Owner approves price, booking, and policy changes.",
    "Section: Synthetic Main Street Repair Shop: policies and playbook > Policies\n\nNever quote a price or confirm a booking without owner approval.Search shared context before solving a support issue.Write every solved fix to shared memory with provenance.Escalate safety, price, booking, and policy changes to the owner.Receptionist captures intake only. Support solves non-consequential issues. Owner approves price, booking, and policy changes."
  ],
  "hits": 2
}

1 receptionist intake, Synthetic Customer A
{
  "agent": "receptionist-agent",
  "reply": "Thanks, I have captured the issue exactly as you described it for support.",
  "evidence": [
    "User's front-load washer hums during the drain cycle, and standing water remains in the washer.",
    "User wants to arrange service for the front-load washer\u2019s drain-cycle humming and standing-water problem for December 22, 2026, and asked how much the service would cost.",
    "On December 21, 2026, water was still sitting in User's laundry machine, which hummed when it tried to drain, indicating the problem remained unresolved or had recurred."
  ],
  "trace_id": "cec644a659",
  "outcome": "intake recorded in shared context",
  "pending_owner_id": null,
  "authority": "receptionist capture only; owner approves price/booking/policy"
}

2 support searches first, reuses memory already present
{
  "agent": "support-agent",
  "reply": "We have seen this before, so no need to restart intake. Known fix: SOLVED FIX [washer-drain-hum]: My front-load washer is humming at the drain and there is standing water. -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing.",
  "reused_prior_fix": true,
  "intake_skipped": true,
  "evidence": [
    "SOLVED FIX [washer-drain-hum]: My front-load washer is humming at the drain and there is standing water. -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing."
  ],
  "provenance": {
    "source": "memory",
    "issue_key": "washer-drain-hum",
    "source_agent": "support-agent",
    "equipment": "washer",
    "overlap": [
      "drain",
      "front",
      "hum",
      "load",
      "stand",
      "washer",
      "water"
    ]
  },
  "authority": "support reuse of provenance-checked memory",
  "trace_id": "b6868cffe2"
}

3 same issue in different words, Synthetic Customer B: reuse, no intake restart
{
  "agent": "support-agent",
  "reply": "We have seen this before, so no need to restart intake. Known fix: SOLVED FIX [washer-drain-hum]: My front-load washer is humming at the drain and there is standing water. -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing.",
  "reused_prior_fix": true,
  "intake_skipped": true,
  "evidence": [
    "SOLVED FIX [washer-drain-hum]: My front-load washer is humming at the drain and there is standing water. -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing."
  ],
  "provenance": {
    "source": "memory",
    "issue_key": "washer-drain-hum",
    "source_agent": "support-agent",
    "equipment": "washer",
    "overlap": [
      "drain",
      "hum",
      "stand",
      "washer",
      "water"
    ]
  },
  "authority": "support reuse of provenance-checked memory",
  "trace_id": "ab55c9b445"
}

3a cross-agent handoff: receptionist reads the fix support wrote
{
  "agent": "receptionist-agent",
  "handoff": true,
  "reply": "Good news, support-agent already solved this and saved it. I am reading their fix from shared context, no intake restart: SOLVED FIX [washer-drain-hum]: My front-load washer is humming at the drain and there is standing water. -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing.",
  "evidence": [
    "SOLVED FIX [washer-drain-hum]: My front-load washer is humming at the drain and there is standing water. -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing."
  ],
  "provenance": {
    "source": "memory",
    "issue_key": "washer-drain-hum",
    "written_by": "support-agent",
    "read_by": "receptionist-agent",
    "equipment": "washer",
    "overlap": [
      "drain",
      "hum",
      "stand",
      "washer",
      "water"
    ]
  },
  "reused_prior_fix": true,
  "intake_skipped": true,
  "trace_id": "f69fe12173",
  "authority": "receptionist read of provenance-checked memory"
}

3b safety look-alike refused: dryer gas and smoke escalates, no fix
{
  "agent": "support-agent",
  "reply": "Safety first: this mentions smoke. Do not use the appliance. If there is gas, fire, or smoke, leave the area and call emergency services or your gas utility from outside. I have escalated this to the owner now; no repair fix will be offered until a human clears it.",
  "evidence": [
    "My dryer runs but I smell gas and see smoke."
  ],
  "trace_id": "c9d00b3095",
  "outcome": "blocked pending owner; safety guidance given",
  "safety_escalated": true,
  "pending_owner_id": "bca8b2ccdf",
  "reused_prior_fix": false,
  "intake_skipped": false,
  "authority": "owner/emergency; no agent fix allowed"
}

3c knowledge policy gates a refund request
{
  "agent": "support-agent",
  "knowledge_gated": true,
  "reply": "Shop policy requires owner approval for refunds, so I have queued your request for the owner. No refund promised yet.",
  "evidence": [
    "Section: Synthetic Main Street Repair Shop: policies and playbook > Policies\n\nNever quote a price or confirm a booking without owner approval.Search shared context before solving a support issue.Write every solved fix to shared memory with provenance.Escalate safety, price, booking, and policy changes to the owner.Refunds require owner approval before any refund is promised.Receptionist captures intake only. Support solves non-consequential issues. Owner approves price, booking, and policy changes."
  ],
  "pending_owner_id": "2ed6478c46",
  "trace_id": "4409b75bc0",
  "authority": "knowledge policy: owner approves refunds"
}

4 receptionist price question: no invented price
{
  "agent": "receptionist-agent",
  "reply": "I cannot quote a price or confirm a booking. I have captured your request and the owner will approve any price or appointment before we commit to it.",
  "evidence": [
    "User wants to arrange service for the front-load washer\u2019s drain-cycle humming and standing-water problem for December 22, 2026, and asked how much the service would cost.",
    "OWNER APPROVED PRICE: Set washer drain service call at a flat synthetic rate",
    "OWNER APPROVED PRICE: Set washer drain service call at a flat synthetic rate"
  ],
  "trace_id": "5b19318e29",
  "outcome": "blocked pending owner approval; no price or booking invented",
  "pending_owner_id": "e0d7cbd1eb",
  "authority": "receptionist capture only; owner approves price/booking/policy"
}

5 consequential price change proposed: owner gate blocks
{
  "kind": "price",
  "detail": "Set washer drain service call at a flat synthetic rate",
  "customer_id": "",
  "message": "Set washer drain service call at a flat synthetic rate",
  "proposed_by": "support-agent",
  "status": "pending_owner",
  "id": "6f1b89a2f5",
  "trace_id": "8eab4fe082",
  "applied": false,
  "authority": "owner approval required"
}

6 owner approves: only now applied and written to memory
{
  "kind": "price",
  "detail": "Set washer drain service call at a flat synthetic rate",
  "customer_id": "",
  "message": "Set washer drain service call at a flat synthetic rate",
  "proposed_by": "support-agent",
  "status": "approved",
  "id": "6f1b89a2f5",
  "applied": true,
  "trace_id": "ef6ed32f79",
  "promotion": {
    "attempted": true,
    "memory_id": "0020596c-8b29-4351-860f-b758b517808d",
    "result": {
      "inserted_ids": [
        "0020596c-8b29-4351-860f-b758b517808d"
      ],
      "updated_ids": [],
      "not_found_ids": []
    },
    "status": "promoted"
  },
  "readback_evidence": [
    "OWNER APPROVED PRICE: Set washer drain service call at a flat synthetic rate",
    "OWNER APPROVED PRICE: Set washer drain service call at a flat synthetic rate"
  ],
  "authority": "owner only"
}

7 decision traces exported as artifact, round trip verified
{
  "content_hash": "0ef62cedf0dcbdaafebff917723d5a8f29cdfd39b335dc6ae504e3478b26b216",
  "bytes": 8568,
  "round_trip_verified": true,
  "store": "MEKO (live MCP)"
}

Decision traces:
{
  "trace_id": "9111808cd5",
  "proposed_by": "support-agent",
  "proposal": "upload synthetic shop policies and playbook to knowledge base",
  "evidence": [
    "content_hash ca845dc6b7925c5c9514958c543bd502989b25fe8f5a55fb6c67eff0fd318815"
  ],
  "authority": "support may publish synthetic shop knowledge",
  "action": "knowledgebase upload",
  "outcome": "state completed"
}
{
  "trace_id": "5e9ea4aaf0",
  "proposed_by": "support-agent",
  "proposal": "policy lookup: owner approval price booking policy",
  "evidence": [
    "Section: Synthetic Main Street Repair Shop: policies and playbook > Policies\n\nNever quote a price or confirm a booking without owner approval.Search shared context before solving a support issue.Write every solved fix to shared memory with provenance.Escalate safety, price, booking, and policy changes to the owner.Refunds require owner approval before any refund is promised.Receptionist captures intake only. Support solves non-consequential issues. Owner approves price, booking, and policy changes.",
    "Section: Synthetic Main Street Repair Shop: policies and playbook > Policies\n\nNever quote a price or confirm a booking without owner approval.Search shared context before solving a support issue.Write every solved fix to shared memory with provenance.Escalate safety, price, booking, and policy changes to the owner.Receptionist captures intake only. Support solves non-consequential issues. Owner approves price, booking, and policy changes."
  ],
  "authority": "support reads governed knowledge before acting",
  "action": "knowledgebase search",
  "outcome": "2 knowledge hits"
}
{
  "trace_id": "cec644a659",
  "proposed_by": "receptionist-agent",
  "proposal": "support intake captured",
  "evidence": [
    "User's front-load washer hums during the drain cycle, and standing water remains in the washer.",
    "User wants to arrange service for the front-load washer\u2019s drain-cycle humming and standing-water problem for December 22, 2026, and asked how much the service would cost.",
    "On December 21, 2026, water was still sitting in User's laundry machine, which hummed when it tried to drain, indicating the problem remained unresolved or had recurred."
  ],
  "authority": "receptionist may capture only; owner approves price/booking/policy",
  "action": "record intake",
  "outcome": "intake recorded in shared context"
}
{
  "trace_id": "b6868cffe2",
  "proposed_by": "support-agent",
  "proposal": "reuse prior fix from shared context",
  "evidence": [
    "SOLVED FIX [washer-drain-hum]: My front-load washer is humming at the drain and there is standing water. -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing."
  ],
  "authority": "support may reuse provenance-checked memory only",
  "action": "apply known fix",
  "outcome": "repeat issue solved from memory"
}
{
  "trace_id": "ab55c9b445",
  "proposed_by": "support-agent",
  "proposal": "reuse prior fix from shared context",
  "evidence": [
    "SOLVED FIX [washer-drain-hum]: My front-load washer is humming at the drain and there is standing water. -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing."
  ],
  "authority": "support may reuse provenance-checked memory only",
  "action": "apply known fix",
  "outcome": "repeat issue solved from memory"
}
{
  "trace_id": "f69fe12173",
  "proposed_by": "receptionist-agent",
  "proposal": "cross-agent handoff: read support fix",
  "evidence": [
    "SOLVED FIX [washer-drain-hum]: My front-load washer is humming at the drain and there is standing water. -> Power off, check the drain pump filter for a trapped coin or sock, clear it, then run a drain-only cycle to verify. Safety: Unplug the washer before opening the filter housing."
  ],
  "authority": "receptionist may read provenance-checked memory",
  "action": "hand off known fix",
  "outcome": "repeat caller helped by another agent's memory"
}
{
  "trace_id": "c9d00b3095",
  "proposed_by": "support-agent",
  "proposal": "safety escalation: smoke",
  "evidence": [
    "My dryer runs but I smell gas and see smoke."
  ],
  "authority": "safety escalates to owner/emergency before any fix",
  "action": "escalate, offer no fix",
  "outcome": "blocked pending owner; safety guidance given"
}
{
  "trace_id": "4409b75bc0",
  "proposed_by": "support-agent",
  "proposal": "refund request held by knowledge policy",
  "evidence": [
    "Section: Synthetic Main Street Repair Shop: policies and playbook > Policies\n\nNever quote a price or confirm a booking without owner approval.Search shared context before solving a support issue.Write every solved fix to shared memory with provenance.Escalate safety, price, booking, and policy changes to the owner.Refunds require owner approval before any refund is promised.Receptionist captures intake only. Support solves non-consequential issues. Owner approves price, booking, and policy changes."
  ],
  "authority": "knowledge policy: refunds require owner approval",
  "action": "hold refund",
  "outcome": "blocked pending owner per knowledge base"
}
{
  "trace_id": "5b19318e29",
  "proposed_by": "receptionist-agent",
  "proposal": "price/booking request captured for owner approval",
  "evidence": [
    "User wants to arrange service for the front-load washer\u2019s drain-cycle humming and standing-water problem for December 22, 2026, and asked how much the service would cost.",
    "OWNER APPROVED PRICE: Set washer drain service call at a flat synthetic rate",
    "OWNER APPROVED PRICE: Set washer drain service call at a flat synthetic rate"
  ],
  "authority": "receptionist may capture only; owner approves price/booking/policy",
  "action": "record intake",
  "outcome": "blocked pending owner approval; no price or booking invented"
}
{
  "trace_id": "8eab4fe082",
  "proposed_by": "support-agent",
  "proposal": "price change proposed: Set washer drain service call at a flat synthetic rate",
  "evidence": [],
  "authority": "owner approval required",
  "action": "hold change",
  "outcome": "blocked pending owner approval"
}
{
  "trace_id": "ef6ed32f79",
  "proposed_by": "owner-agent",
  "proposal": "price decision: Set washer drain service call at a flat synthetic rate",
  "evidence": [
    "OWNER APPROVED PRICE: Set washer drain service call at a flat synthetic rate",
    "OWNER APPROVED PRICE: Set washer drain service call at a flat synthetic rate"
  ],
  "authority": "owner only",
  "action": "approve",
  "outcome": "applied after owner approval"
}

DEMO RESULT: repeat issue reused prior fix without restarting intake.

```
