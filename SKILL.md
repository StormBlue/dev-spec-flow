---
name: dev-spec-flow
description: Deliver non-trivial software changes with risk-based verification, recoverable plans, and stable behavior specs. Use for public contracts, risky repairs, migrations, or work that needs coordination and closure. Routine reversible fixes can finish with a targeted check.
---

<!-- docs-architect-meta {"schema_version":1,"id":"SYS-dev-spec-flow","type":"system-doc","title":"Dev Spec Flow canonical workflow","status":"active","owners":[],"sources":["SKILL.md","references/**","templates/**","scripts/**"],"update_when":["The workflow, artifact contract, verification policy, close behavior, or runtime tooling changes"],"relations":[{"type":"documents","target":"REQ-2026-001"}],"evidence":[],"affected_docs":[],"verified_at":null,"verified_against":null} -->

# Dev Spec Flow

Start with the user's outcome, applicable repository instructions, worktree, and existing behavior. Resume the active change for the same intent. An implementation request authorizes its stated scope; research ends with findings. Follow the user's Git and release instructions.

## Route the request

| Work | Finish when |
|---|---|
| Research | The question is answered with evidence. |
| Routine reversible repair, internal change, or copy edit | Reproduce the problem where applicable, make the smallest useful change, and check it through the caller's normal entry point. Report the result. Zero new governance files is valid. |
| Routine work requiring handoff | Record intent, acceptance, observed result and next step in one existing issue, PR or note. |
| Public contract, permissions, money, migration, material failure risk, or required formal tracking | Use the managed workflow below. An existing managed change stays managed. |

Use `route --intent repair --complexity small --risk-level low --json` when the choice is unclear. Supply `--handoff` or `--no-handoff` when the actual collaboration need is known, and `--change <slug>` when resuming an active change. The result is read-only. A project's `.dev-spec-flow.json` selects development routing independently of its documentation checks. Existing strict projects retain managed routing until a maintainer opts in. See [project policy](references/docs-architect-integration.md).

Work one verifiable slice at a time. When successive fixes based on the same assumption fail the same check, inspect that assumption before making another edit. Reassess risk when the scope changes.

## Manage a change

1. **Capture intent once.** Find the existing requirement or allocate a stable ID. Reuse an issue or other resolvable approval; capture an explicit user request locally when needed. Resolve material product choices with the user, then proceed through approved work. See [action contracts](references/workflow.md).
2. **Select artifacts.** Change the spec when observable behavior changes. For a repair to an already correct clause, use `new ... --domain <domain> --existing-behavior <BR-ID>`. Use `--no-tasks` for a single unit that needs no durable plan. Keep a plan for coordination or resumption, and a design or ADR only for consequential decisions. Pass repeatable `--acceptance` text when known. See [artifact model](references/openspec-model.md).
3. **Verify behavior.** Select tests, runtime observations, commands or inspection according to regression value. A Scenario is an acceptance example. Reuse a still-applicable observation across the criteria it actually proves. For a git-backed change, `observe` can run a check and record its result. Require appropriate negative-path, rollback, concurrency or security evidence at higher risk. See [verification](references/verification.md) and [risk policy](references/risk-policy.md).
4. **Review.** Start with an integrated review. Add a specialist for the specific failure mode. Detect runtime capabilities before delegating. Return conclusions to the coordinator and retain only evidence and actionable findings under normal retention. See [review policy](references/review-policy.md).
5. **Synchronize and close.** With docs-architect configured, ask which current documented claims changed and update the authoritative documents. Record a substantiated documentation disposition. Strict integration and high-risk managed changes require the full documentation checks; scoped integration accepts a fresh assessment on eligible changes. Close validates readiness, merges any delta by stable ID, applies retention and archives the change. Run an explicit preview when the user or repository requires it, or when you need to inspect a planned merge. See [close and recovery](references/close-and-retention.md).

```text
python <skill-root>/scripts/dev_spec_flow.py --root <project> new <slug> --title <title> --domain <domain>
python <skill-root>/scripts/dev_spec_flow.py --root <project> status
python <skill-root>/scripts/dev_spec_flow.py --root <project> close <slug> --dry-run
python <skill-root>/scripts/dev_spec_flow.py --root <project> close <slug>
```

Report the delivered behavior and observed checks. For managed work include the documentation disposition, archive, and any unresolved risk or waiver. Keep platform differences in [discovery and capabilities](references/platforms.md).
