# Wake recovery and native read-only patient

The watchdog may retire a delivered, reconciled, expired WAITING transport only
when every manifest member is proven safe. An ownerless FOR_SUZIE CASE is
eligible only with an exact expired session and matching assignment, claim,
expiry and requeue journal sequence, or an untouched escalation with no
commands. Existing read-only/terminal-command and uniqueness guards still apply.
Retirement does not complete a CASE, rewrite its history, or replay an old call.
Retired CASEs remain excluded from implicit redispatch; a new reviewed continuation
requires a separate assignment decision.

Native Linux patient:
- provision a separate Ed25519 key under a dedicated unprivileged service account;
- use the existing operator provisioning path (ServerDB.enroll) with the public
  key only and no treatment licence; do not reassign an existing HA identity;
- put the exact native patient ID in server config native_readonly_clients;
- configure the patient with its fixed HTTPS origin and trusted TLS certificate
  and server public signing key, using a private configuration file;
- run native_patient.py --config CONFIG with a read-only systemd service;
- the only commands are doctor.capabilities, doctor.suite and doctor.diagnose
  execute=false, bound to the exact accepted RED CASE. No shell, mutation, HA
  service, reboot or protocol execution is exposed.
- CPU/RAM/temperature are point observations, not evidence of sustained recovery.
  Positive clinical closure and treatment credit are deliberately forbidden until
  an independently verified sustained functional criterion is commissioned.
- use --check to verify the signed licence exchange and read local metrics.
  An inactive treatment licence is expected for a read-only patient.

Tests: test_wake_requeued, test_native_patient, test_native_transport (actual
HTTPS and Ed25519 with synthetic patient and isolated ledger). Existing functional
transport and routing regressions must continue to pass. Local identities,
configuration, certificates and key material are not part of this change.
