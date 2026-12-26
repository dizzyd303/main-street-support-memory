# Live Meko run

Reproduce the live demo with your own Meko key. Environment variable
names only; never commit values.

- `MEKO_API_KEY`: Meko user API key from Settings > API Keys.
- `MEKO_DATAPACK_ID` or `MEKO_DATAPACK_NAME`: required. Live mode refuses
  to guess a datapack. `MEKO_ALLOW_DEFAULT_DATAPACK=1` deliberately uses
  the account default datapack instead.
- `MEKO_MCP_URL`: optional, defaults to `https://mcp.mekodata.ai/mcp`.

In a new terminal from the repo root:

```bash
cd main-street-support-memory && MEKO_API_KEY=... MEKO_DATAPACK_ID=... python3 main_street.py demo
```

Expected output, in order: store labeled `MEKO (live MCP)`; knowledge
upload state completed; policy lookup hits; receptionist intake;
support search then solve or reuse; repeat issue in different words with
`reused_prior_fix: true`; cross-agent handoff `handoff: true` with
written_by support-agent and read_by receptionist-agent; safety
look-alike `safety_escalated: true` with no fix; knowledge-gated refund
`knowledge_gated: true`; price ask held pending owner; owner approval
with promotion attempted and a result; artifact `round_trip_verified:
true`; final line `DEMO RESULT: repeat issue reused prior fix without
restarting intake.` Exit code 0. Any failure exits nonzero with a readable
error, never a silent local fallback.

Free-tier caution: Meko free allowances may not renew. One live run at a
time; do not loop the demo. Record the redacted transcript in
`docs/live-run-transcript.md`.

## Owner-taught fix fresh-process proof (recorded Dec 26, 2026)

First live check that day failed: owner-taught fix promotion
returned success, but a fresh Shop process repeat did not reuse it;
search for the taught issue key returned only an older washer
record, with no promoted metadata. The confirmation-record fix
(`c6847cc`, 121 tests) writes a structured confirmation record
after confirmed promotion (see README).

Live re-proof after that fix, one lean sequence: the owner taught a
unique synthetic dishwasher grinding issue and the result was
promoted, activated, and `fix_registered`, with `executed=false`.
A fresh, separate process against the same datapack then received
the exact repeat, "My dishwasher makes a grinding noise when it
starts.", and returned `reused_prior_fix: true` with the canonical
taught fix. Live taught-fix continuity across a fresh Shop process
is proven .

Paraphrase reuse is handled by mechanism, not a phrase list: after the hazard gate, support searches memory first and learns symptom vocabulary from the trusted confirmation record's structured symptom groups, bound to equipment and polarity, then classifies, so "Dishwasher grinding at start, what do I check?" reuses the taught fix in a fresh Shop. Hazard evidence still escalates before any search or reuse.

To reproduce: teach a unique synthetic issue, confirm
`promoted=true`, `activated=true`, `fix_registered=true`,
`executed=false`, and a confirmation memory id; start a fresh
process against the same datapack; submit the repeat issue, exact or paraphrased
and require `reused_prior_fix: true`. One lean live sequence only;
do not loop it.
