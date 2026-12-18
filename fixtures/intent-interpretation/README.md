# V2 Intent Interpretation Fixture

This is a synthetic, credential-free equivalent of the issue #153 failure shape:
one requested README example, an independent `onlyreadmechanged` constraint and
an optional agent-proposed `diffcheck`. The check is not a user requirement.
The test suite also uses `diffcheck` as an invalid planner obligation reference
and verifies the precise UNKNOWN_CRITERION_ID finding.

`issue-and-proposal.json` contains the normalized Event, committed README input,
analysis proposal and planning proposal. Both title and body retain source
coverage. Requirement/constraint/check references in the plan are generated from
the controller's frozen manifest, not model-authored criterion names.

`resources.json` is a separate, pinned graph: Workflow `2.0.0` and
Task/Agent/Prompt/Evaluation versions `3.0.0`, selecting
`Task.spec.executionContract: intent-grounded/v2`. Payload schemas use `2.0.0`.
The v1 fixture's Resource versions and the production `.ai/` graph are unchanged.
The local Model is a deterministic fake, not a live provider configuration.

The fixture produces source/interpretation evidence and an unverified plan.
It creates no grant, candidate, verifier result or publication. Tests exercise
uncertainty, malformed proposal evidence, immutable amendments, budgets,
controller-projected references, safe inspection and rebuilt replay.

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_intent_interpretation.py -q
```
