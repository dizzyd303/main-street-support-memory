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
