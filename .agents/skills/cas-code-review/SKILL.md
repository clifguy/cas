---
name: cas-code-review
description: This skill should be used when the user asks to review a CAS commit, branch, or diff for the documented failure modes (F1-F5), the gate-integrity check (G1), the claims, surface-parity and stored-data checks (C1, S1, R1), the failure-path check (E1), and the public-posture gate (P1) catalogued in the skill's own section list. Trigger phrases include "cas code review", "review for CAS failure modes", "audit cas changes", "check this commit for cas drift", "run cas-code-review", and similar. The skill is tuned to the CAS repository specifically; do not invoke it on unrelated codebases.
---

# CAS code review

Read and follow the complete [canonical review skill](../../../.claude/skills/cas-code-review/SKILL.md) before reviewing.
Resolve that path relative to this file. The canonical skill owns the review procedure and scope.

This entry point follows the canonical skill’s current revision. Its version is maintained there; the Codex skill validator does not accept a top-level `version` field.
