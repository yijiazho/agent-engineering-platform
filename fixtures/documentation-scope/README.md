# Documentation Scope Fixtures

`issue-120.json` preserves the public issue's title/body in a synthetic normalized
Event envelope. Its documentation/behavior criterion is not an explicit exact
path restriction and must not be certified by changed-path evidence alone.

`normalized-issue.json` and `supported-analysis.json` describe a separate,
credential-free exact-path follow-up using `Only modify README.md.`. The analysis
must validate against the versioned documentation-scope schema.

`legacy-analysis.schema.json` and `legacy-ownership-examples.json` freeze the
pre-AEP-072 contract/examples for historical semantic-failure regressions.
Historical source/replay variation is constructed from these in the tests.
None of these files is a live execution checkpoint or a replacement for stored
WorkflowExecution evidence. No original execution is rewritten or replayed.
