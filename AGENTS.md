# Fleet Commander contributor instructions

Use the build and test commands in [CONTRIBUTING.md](CONTRIBUTING.md). The deployed Worker uses the registry and bindings described in [README.md](README.md). Changes to the Worker authentication gate must follow [SECURITY.md](SECURITY.md).

## Board 4.2 local aggregator

Run the aggregator on loopback. Use the Board 4.2 public health endpoints and existing governed observations. Polling may read health and consent. Only a state or missing-table transition may create an ECF attention item. Keep runtime state, receipts and logs outside this repository.

Phase 1 excludes deployment, database schema changes, secret reads, MCP initialization and retries on HTTP 429. Preserve this boundary when running tests.
