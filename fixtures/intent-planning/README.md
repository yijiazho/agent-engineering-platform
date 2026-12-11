# Intent Analysis And Planning Fixture

`resources.json` contains a complete, separately pinned two-Task Resource graph.
Tests materialize its Resources under a temporary repository's `.ai/` directory,
load them through ResourceLoader, commit the fixture files, scan the committed
revision and use the production pinned reader and Context Builder. The local
Model is replaced by deterministic responses; no credentials or provider access
are required. This does not replace or promote the production `.ai/` bundle.

`issue-and-responses.json` includes the original normalized issue, exact repository
preimages and two model proposals. The scenario removes obsolete wording and adds
new wording, with shared assertion coverage and a separate quoted example/path
restriction. A plan describes outcomes without insertion bindings or authority.

`tests/test_intent_planning.py` derives deterministic variants for absence-only
plans, unsupported behavior, ambiguity, explicit literals, structural conditions,
missing/ambiguous/oversized targets, files/absence/definitions, typed requests,
foreign evidence, duplicate calls, invalid outputs and mixed legacy consumers.
Review regressions also cover complete multi-target obligations with combined or
split assertions, UTF-8 BOM definition digests/original byte spans across LF/CRLF
and decorated/later definitions, stale definition digests, and repeated
example-derived ambiguity reasons. Further variants cover mixed text/structure
capabilities, blocking dispositions, nonretryable request-bound violations with
diagnostics, and successful requests at source-line/source-unit limits.
Further review variants cover correct/reversed explicit text polarity, indented
restrictions with imperative path names, real replay with optional follow-up
proposals, preserved source evidence and rejection of changed replay analysis.
Ambiguity-boundary variants cover 15/16/17 unresolved restrictions, the 128-source
request limit, full model ambiguity lists and controller-generated quotation,
example and polarity reasons while preserving complete assessment evidence.
Temporary repositories disable Git newline
conversion so committed blob bytes match the intended newline fixtures.

See [the operations guide](../../docs/operations/intent-grounded-planning.md)
for configuration, source identity, uncertainty and compatibility boundaries.

`resources-v2.json` and `issue-and-responses-v2.json` provide a separate
`intent-grounded/v2` graph with cognitive Resource versions `3.0.0` and Workflow
version `2.0.0`. They add
per-outcome targetIndexes, readOnlyTargets and advisory suggestedChecks. The v1
graph is unchanged. `tests/test_intent_planning_v2.py` exercises swapped and
missing outcome/target pairs, split/combined assertions, read-only omissions and
promotion rejection, conflicting restrictions, optional missing targets, v1
rejection of v2 fields, strict provider schemas, and stable/changed replay.
