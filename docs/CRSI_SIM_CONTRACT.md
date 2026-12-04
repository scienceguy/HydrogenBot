# CRSI SIM Contract (implemented from arXiv 2611.18856v1)

Source: "Self-Improvement Memory Enables Continual Recursive Self-Improvement"
(Yu, Xia, Pan, Tang, Liu, Yu, Jiang, Chen, Xue, Yu - Google Cloud AI, Penn
State, Google DeepMind; arXiv:2611.18856v1, 13 Nov 2026, CC BY 4.0).
The operator's 2026-12-04 directive ("use MemPalace as the SIM for the loop")
is implemented with this paper's schema because it is the only published,
measured design for exactly this loop.

## What the paper measured (the reason we adopt it)
- Full SIM beat harness-only and root-cause-only continuation in all six
  cross-dataset and four cross-model settings.
- Across ten independent source runs in coding, paired continuations with SIM
  improved 9 of 10 runs, mean +2.36 points over harness-only (p=0.003).
- Ablation: root causes ALONE are not enough - the rationale, the predicted
  vs observed outcome, and the provenance are what make the record usable.

## The schema this loop must write, every round
One record per (root cause / harness problem), append-only across attempts:

  problem:      the root-cause text, reused verbatim when the same problem
                recurs (entries merge; earlier attempts are never dropped)
  attempts[]:   modification + rationale (why this edit, for this problem)
                predicted outcome  - stated BEFORE the verification run
                observed outcome   - the measured result, recorded even when
                                    the edit regresses or misses its target
                provenance         - round id, HEAD sha, domain, command
Only the CHOSEN candidate is recorded. If no edit is accepted, the record for
that round is an explicit no-op with its evidence - never claimed as progress.
The proposer and the reviewer read the full record (no retrieval truncation)
when judging whether an inherited edit still applies.

## Where it lives here (MemPalace is the SIM)
- KG facts carry the loop's state: one fact per problem root cause with the
  current verdict, plus facts for the loop's last round and baseline.
- artifact_put carries each round's before/after evidence (exact command and
  counts), sha256 recorded in TASK_LEDGER.MD.
- logstream carries round lifecycle events (started/kept/reverted/no-op).

## The trap the paper names, which we have already hit
"Source improvement does not ensure a better target start": an
Opus-evolved harness starts at 68.41 on Gemini below the seed's 73.89, and
FewShotAll starts at 72.92 below the seed's 75.72. An evolved configuration
can be WORSE than the seed on a new setting, so every round must compare
against the CURRENT baseline (the running config), not against the
historically-better source config.
