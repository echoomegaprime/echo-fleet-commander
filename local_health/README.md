# Fleet Health Aggregator on QUENCH

Run with Python 3.11 or newer. The process binds only to 127.0.0.1. Start one writer per state directory.

```powershell
python -B local_health/serve.py --manifest C:\Users\Sovereign\mega-gateway-work\deploy\HEALTH_READBACK.ps1 --state-dir "$env:LOCALAPPDATA\EchoFleetHealth" --esh-port 27890
Invoke-RestMethod http://127.0.0.1:18742/fleet/health
python -B -m unittest discover -s local_health -v
```

Read the current ESH port from `~/.echo/esh/mcp_http.port`. Stop the process to stop polling. Keep the state directory across restarts. The JSON transition journal and structured stderr logs belong outside Git. The first observation establishes a baseline.

## Inputs

The process parses the literal worker list from the MEGA readback script every fleet cycle. It adds Board 4.2's held model host. Worker requests are single public GETs with a timeout, bounded body size and no redirects. Polling uses a 120-second interval with four seconds of jitter. Reading the rollup serves a cached snapshot. Optional `--debug` logs the HTTP codes and normalized worker states.

Use `--nexus` and `--ecf` for existing admitted, stateless loopback MCP brokers that accept JSON responses to `tools/call`. Authorization belongs to the broker. The aggregator sends no credentials or initialization requests. Nexus also accepts the governed public URL `https://mcp.echo-op.com/oauth-mcp-nexus-v1`. It calls `node_status` on the six enrolled nodes. A shared authorization refusal ends that cycle's upstream calls.

On QUENCH, pass `--doctor-registry C:\Users\Sovereign\echo-plugins\connector_doctor\endpoints.json`. Each 300-second cycle reads the Doctor's current inventory. It sends each declared read-only search probe once from the credential-free service client, checks service doors using GET /health, and reports unchecked for entries without a safe call. A grant for another client must come from that client's governed feed. The installed Doctor's initialize-first runner is outside the Phase 1 probe path.

Alternatively, a governed producer can atomically replace the JSON file named by `--observations`. Its optional `nodes` object maps uppercase node names to the corresponding Nexus observation, `services` contains service name, node, state, HTTP/body status and observation time, and `sentinel_records` contains the Board 4.2 per-worker records. The collector validates each sentinel record's endpoint, time, source and fields before suppressing its direct GET. Use `--doctor-feed` for an existing doctor's snapshot with a `connectors` array. Stale inputs yield unknown or unchecked. ESH, Crystal and ECF health reads check the service identity. SDK gate, Vault door and Swarm use governed service observations.

## ECF attention

The journal records the previous state and missing table for each target. A change adds a durable pending item with an immutable request ID before delivery. The ECF adapter calls `continuity_capture` with kind `task` and confirms the attention ID using `continuity_recall`. Uncertain outcomes remain held for reconciliation. A 429 holds delivery without a retry.

For an authorized host handling the outbox, use the journal item's key as `requestId`, its detail serialized as the capture detail, and the title `Fleet health · <target> · <previous> to <next>`. Before acknowledging delivery, read back the attention row and the event ID and hash from Fabric. Atomically place one JSON receipt at `STATE/receipts/<requestId>.json` with `requestId`, the original `detail` object, `id` (attention ID), `eventId`, and `eventHash`. These files are trusted host evidence. The service imports receipts and clears the matching pending items on the next cycle. With no broker or host consumer attached, changes remain pending. Only confirmed items appear in the response's `attention` array.
