# Terminal Wake reconciliation

A stale read-only CASE in CLAIMED or VERIFYING may release its session only when
its lease and exact Wake assignment deadline expired, its session owns that CASE,
there is no competing live delivery, and all commands belong to the same patient
and CASE and are terminal read-only requests without uncertain execution.
TREATING and uncertain mutations are deliberately excluded. The existing journal
reaper releases ownership; the existing assignment ledger prevents replay.

A failed House delivery can be reviewed automatically only if every job in its
exact expired manifest has one committed matching-patient/card decision. A
DISPATCH_SUZIE decision requires its existing correctly routed CASE. No live
House slot/dialog or overlapping live assignment is allowed. The delivery
remains FAILED. Its immutable review proof permits only a subsequent regular
cycle and existing no-replay guards remain in effect.

Native point observations do not certify sustained recovery. New RED envelopes
explain the existing HUMAN_REQUIRED / MISSING_CAPABILITY completion contract.
No successful treatment or sustained recovery is asserted from point measurements.

Tests: test_wake_terminal_review; existing Wake, routing, scientific eligibility
and Field action regressions. The Field action regression now explicitly rejects
merging unrelated primary runtime errors with related Repair evidence.
