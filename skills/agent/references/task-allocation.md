# Task Allocation

## 1. Allocation evidence and judgment

### 1.1. Allocation judgment

- Main decomposes independent outcomes with completion evidence; keep strong dependencies/shared
  state with one owner. Only ready, conflict-free work is a parallel candidate. File count,
  elapsed time and performer count are not complexity limits.
- Choose role/profile separately from model, effort, Fast and permissions: explore investigates;
  workLight handles settled local changes; work handles uncertain design/integration/diagnosis;
  scribe researches, checks sources, writes, integrates and shortens authorized Documents;
  designer creates or edits raster images with an image-generation tool, on OpenAI or Google models only.
  Independent Verification requires explicit Human request. Only Main dispatches.
  Prefer existing sessions for same-task corrections whose work fits the session's profile; a
  correction needing another profile starts a new loop ([re-run or new](execution-modes.md#rerun-or-new)).
  Explain new/reuse choice from continuity, purpose and boundaries, not elapsed time.
- Keep prerequisites, read/write scope, shared ownership and unit/profile/model/session
  reasons in the allocation evidence or Main's run records, not the brief, which follows
  [relay](../prompt/main.md#relay). Never claim unconfirmed results or ownership ready.

### 1.2. Captured allocation and brief inputs

- With installed `submit.taskAllocation: true`, optionally use `loop.py start --allocation-file
  <run>/allocation.json` for a brief, or `tasks[].allocation` in the existing task list, never both.
  Older runtimes receive prose only; source support does not prove installed capability.
- All fields are required when allocation is present; empty arrays explicitly mean none.
  The only optional field is `taskType`, accepted when installed `submit.modelRecommendation: true`
  ([model recommendation](#model-recommendation)). Work-area domains were removed (Human decision 2026-11-05):
  do not set `domain`; allocations accepted earlier may still carry it, and nothing uses it.
- Preserve Human-specified model, effort, Fast and permissions independently of the
  profile. A supplied model catalog is selection evidence, not authority or a ranking.
  Compare task suitability and important constraints only within the allowed selection
  scope; unknown cost/quality stays unknown. Read the candidate's exact detail source
  when needed and recheck its revision. Retain choice and detail-read reasons in the
  existing task/run evidence, including source/revision and unresolved constraints.
- Forward the brief under [relay](../prompt/main.md#relay) with exact settings passed as
  flags. Main's own preparation errors and retries stay in Main's run records. Reference unrelated task
  bodies/logs through their original run instead of copying them. References never
  replace required scope or permission evidence; full originals remain accessible.

### 1.3. Measured comparisons

- For same-input comparisons, `exec.py measure --input <JSON>` reads schemaVersion 1
  cases with id, input, completionCriteria and before/after messages/runStatePaths.
  It launches no model. Static bytes and fixture checks are separate from reported run
  usage and task quality. Run totals already include retries; cache/reasoning are
  subsets. Supply sourced quality, detailReads, elapsedSeconds, allocationErrors and
  rework only when observed. Missing values remain null; no unmeasured savings rate.

### 1.4. Binding lifecycle and limits

- Runtime validates declared consistency, retains allocation in task-list snapshots, loop execution
  binding, run taskBinding and immutable dispatch tuples, and supplies it to Work as evidence.
  Query the exact Agent/run with `exec.py status --document state --field /taskBinding/allocation`;
  historical records may lack this field. Queries never start work.
- Revision/retry/resume uses the accepted snapshot. Same-task sends reject changed/removed accepted
  allocation/scope; different tasks can reuse the session. Planned reasons remain unchanged;
  actual fallback profile/session is recorded separately by the existing run contract.
- Confirmation is Main's evidence assertion, not proof that an external source is true/current.
  Unconfirmed evidence can be retained but cannot be parallel-ready. Declared writes do not
  discover hidden shared state or other workflows' writers. No resource locks are introduced.
- This stage records/validates judgment; it does not automatically decompose work, learn model
  routing or schedule dependencies. Loops stay sequential; Main handles external prerequisites
  and parallel chains. Preserve existing failureClass retries, authority, receipt and Verification.
  A scheduler, learned routing, new UI or framework requires a later scope.

### 1.5. Allocation schema

| Field | Meaning and validation |
|---|---|
| schemaVersion | Integer 1. Unknown fields/versions are rejected. |
| unitReason | Nonempty independent-outcome/completion-evidence reason. |
| profile | id: explore/workLight/work/scribe/designer/verification; nonempty reason. Records judgment, selects no model. |
| session | strategy: new/reuse; nonempty reason. Actual session uses the Agent binding. |
| inputs | Entries: nonempty source, revision, timezone-bearing ISO capturedAt, boolean confirmed. Unresolved revisions may be explicit unknown with confirmed=false. |
| dependencies | Same evidence fields; optional taskId must be a preceding task in this ordered list. Unknown/self/forward/duplicate IDs fail. External prerequisites use source references without local taskId. |
| readScope | Nonempty path/source strings; descriptive, grants no permission. |
| writeScopeReason | Nonempty explanation of the existing brief Scope or requiredFileOperations/documentPaths/workspace. No second write list. |
| sharedResources | Entries: nonempty resource, evidence; boolean confirmed; ownerTaskId: self or an existing task ID. One resource has one owner. Unknown external ownership remains unresolved evidence. |
| taskType | Optional. research, small-change, design-diagnosis or documentation, classified by Main. The runtime then adds `modelRecommendation`; never submit that field. |
| parallelCandidate | Boolean judgment. True requires confirmed inputs/dependencies/ownership and ownership of declared resources; overlapping existing declared writes fail. |

<a id="model-recommendation"></a>

## 2. Model recommendation and provider handoff

- With installed `submit.modelRecommendation: true`, add the allocation `taskType` and pass
  the supplied modelCatalog as `loop.py start --model-catalog-file`. A Human-specified model always wins.
  The runtime matches it against the Human's `model-affinity.json` in the project runtime root
  (schemaVersion 1; per task type an optional `profile` and ordered `preferences` of exact IDs or `*`
  patterns) and records `allocation.modelRecommendation`: status, recommended/selected model,
  alternatives, excluded and undetected entries, table and catalog hashes. The runtime never creates
  the table; without it the status is `no-affinity-table` and nothing is recommended.
- Only detected candidates are chosen; a missing catalog is `recheck-required`. A specified `--work-model`/`--model` or the Human's captured role model is
  kept (`human-specified`, flagged if undetected). Only a single-task loop applies the recommendation;
  task lists record `recommended`. An existing Work session limits candidates to its provider.
- When a provider's usage limit runs out, every role moves to another provider without asking (Human
  decision 2026-10-18, message 73404444): new work and the owner's own turns use the same role's model on
  a provider with quota left, and a loop stopped with failureClass `quota` continues with
  `loop.py handoff --actor main --trigger quota` to another provider. A correction for a finished
  session whose provider ran out starts a new brief on the switched model, its References naming the
  earlier run, instead of asking (observed 2026-11-07). Each switch is told to the Human in one line.
- With installed `submit.providerHandoff: true`, the Human may move a running or stopped loop's Work
  task; for any other reason Main performs this only after explicit Human approval:
  `loop.py handoff --work-agent <owner> --loop-id <id> --to-agent <new> --to-model <model>
  --actor human --authorization-reference <ref> --decision-evidence <text> [--reason <text>]`.
  It cancels a live Work run and waits for it to end, writes a bundle (original request, progress,
  changed paths, remaining work and open findings) as the new session's request, reassigns the current
  and later tasks and records `handoffs[]` linking both sessions. The prior session stays read-only.
  Pending dispatches or decisions must be resolved first; Verification steps are not handed off.
