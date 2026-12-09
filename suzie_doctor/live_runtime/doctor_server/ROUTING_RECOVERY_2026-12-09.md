# Doctor runtime synchronization — 2026-12-09

This branch captures the Doctor Server runtime and its Doctor-side Wake integration,
including dependency changes absent from the previous public snapshot.

## Changes
- Bind a House decision to its exact immutable trigger and canonical problem identity.
- Reject cross-problem merges and inconsistent Field claim/action/completion.
- Persist a decision snapshot and recover missing CASE materialization; replay is idempotent.
- Preserve the original functional verification criterion and fail closed until an exact
  attested functional probe is commissioned.
- Quarantine suspect historical clinical evidence from routine Wilson input and linked
  Knowledge Library search, without deleting records or rewriting validation counters.
- Retire an expired read-only Wake transport when its exact CASE and session have
  already closed and the terminal journal evidence is present. Never replay old calls.

## Configuration (public snapshot)
The deployed local values are intentionally not committed. Supply the following
environment variables in the service configuration before restoring a deployment:
- SUZIE_DOCTOR_ALLOWED_NETWORKS: comma-separated CIDRs; default loopback only.
- SUZIE_DOCTOR_HOUSE_PROJECT_ID and SUZIE_DOCTOR_HOUSE_PROJECT_URL.
- SUZIE_DOCTOR_WILSON_PROJECT_ID and SUZIE_DOCTOR_WILSON_PROJECT_URL.
- SUZIE_DOCTOR_LOCAL_THRESHOLD_CLIENT_ID: explicit local threshold patient identity.
  Setting this alone does not enroll a client or grant any execution authorization.

The public copy differs from the live files in these configuration substitutions.
Existing local config, credentials, trust keys, project URLs, databases, deployment
ledger, patient IDs and historical migration/audit data must be restored from private
backups. The external Wake dispatcher and service configuration are separate deployment
dependencies. Do not install this snapshot directly over a running system.

## Verification
Run `python -m unittest -v test_routing_identity` in this directory.
These synthetic tests check route identity and fail-closed transport retirement.
The live integration was separately tested on a private isolated database copy.
No real case data or host-specific recovery migration is included.
The historical clinical quarantine remains pending individual clinical evidence review.
