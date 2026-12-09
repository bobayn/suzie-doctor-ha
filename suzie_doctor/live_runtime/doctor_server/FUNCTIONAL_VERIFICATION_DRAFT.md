# Functional verification release candidate (not commissioned)

This branch contains paired Doctor Server and HA client changes. Do not deploy one
side independently or assume an unchanged app version advertises the new capability.
Target versions: App 0.2.75-dev, Suite 0.1.17-dev, Connector 0.1.9-dev, Server 0.2.29-v2-dev. The source is release-candidate code; real HA commissioning remains separate.

- Set the server config boolean functional_verification_enabled only after commissioning. Default false. The signed client poll advertises functional_probe_version=1; old clients get no probe. The server owns the probe contract and binds it to the original immutable CASE, current session and exact command.
- The client reads existing HA automation traces and history; it never triggers an
  automation, writes a state, or operates a physical device to prove success.
- Exact service, target, fresh action timestamp, and actual execution are required.
  The original media turn-on requires an observed matching state transition.
- Snapshot fallback needs two successful matching traces after the required cutoff
  and rejects wrong targets, missing triggers, skipped branches and later errors.
- Snapshot proof alone cannot prove continuity of the original end-to-end function.
- Only authenticated exact-client observations may justify observed RESOLVED.
  Read-only probes never provide successful-treatment or protocol validation credit.
- Missing or malformed evidence fails closed.

Optional server-side environment variable SUZIE_DOCTOR_SNAPSHOT_VERIFICATION_TARGETS
is a JSON object keyed by exact automation entity ID. Example (synthetic names):
```json
{"automation.example":{"target":"camera.example","trigger_entity":"switch.example"}}
```
Only camera targets and a specific trigger entity are accepted; absent mapping is
unsupported. The actual installation's target mapping must remain private.

Before production activation: verify real HA WebSocket trace response and recorder history semantics on the actual enrolled client. Synthetic tests include real HTTPS and Ed25519-authenticated client/server exchange; the HA adapter is mocked. A passing synthetic test is not a verified real device treatment.
Do not interrupt an active Field session. The installed server's existing
fail-closed guard remains in force until that review.

Synthetic tests:
- python -m unittest -v test_functional_contract (this directory)
- python ../../server_migration_v2/test_functional_trace.py
- python ../../server_migration_v2/test_functional_transport.py (requires aiohttp, cryptography, PyYAML)
