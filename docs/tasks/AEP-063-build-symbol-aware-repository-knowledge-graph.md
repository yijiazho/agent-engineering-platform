# AEP-063: Build Python Definition Indexing And Bounded Context Retrieval

**Status:** Completed

## Context

File and path retrieval can miss definitions named in an issue or consume context budget on unrelated source. AEP needs precise Python definition lookup and bounded implementation evidence in ContextPackages.

The index is generated automatically from committed source. Contributors do not maintain symbol records when changing code. Identity distinguishes definitions within a snapshot; tracking a logical symbol across revisions is outside this task.

## Deliverable

Extend the provider-neutral repository knowledge API with automatic Python definition indexing, bounded lookup, and Context Builder integration. Preserve immutable revision/snapshot binding, existing file retrieval, evidence validation, and token budgeting.

## Dependencies

* AEP-015
* AEP-016
* AEP-017
* AEP-039
* AEP-045

## Implementation Decisions

### Extraction And Lifecycle

* Parse regular tracked `.py` and `.pyi` blobs from the requested Git commit using standard-library `ast`, with Python 3.12 syntax as the supported baseline. Apply existing scanner exclusions. Never import or execute repository code.
* Index classes, functions, async functions, methods, and nested definitions. Record name, qualified lexical name, kind, enclosing definition, path, and source coordinates. Use an explicit function-local marker to distinguish nested definitions from class members.
* Source spans include decorators and the complete body. Record definition position separately from the materialization span.
* Fully rebuild for each requested revision. Store metadata and deterministic diagnostics; materialize source from the bound commit through the existing trusted evidence boundary.
* Unsupported syntax, decoding failures, and parse failures retain file evidence with diagnostics. Never invent definitions or relationships.

### Identity And Snapshot Binding

* Canonical output depends on revision, committed content, format, analyzer version, and configuration, including parser compatibility. Discovery order and scan timestamps do not affect identity.
* Derive the published knowledge-snapshot identity from revision, configuration, existing inventory facts, canonical definition records, and diagnostics. Exclude timestamps and snapshot-derived definition IDs from that hash.
* Derive definition IDs from the completed snapshot identity, path, kind, qualified name, and definition position. Repeated names remain distinct. IDs need not survive edits, moves, renames, or snapshot changes.
* Represent enclosing definitions by canonical keys during hashing and resolve published IDs afterward. File and definition results use the same bound knowledge snapshot. Reject mixed revisions or snapshots.

### Queries And Bounded Context

* Support lookup by definition ID, exact qualified name, or exact simple name, with an optional exact path filter. Identifier matching is case-sensitive; fuzzy and semantic ranking are deferred.
* Extract simple and dotted identifier candidates from issue text using a versioned deterministic rule and configured candidate ceiling. Persist extraction/selection reasons. Issues without matches continue through existing bounded file retrieval.
* Return ambiguous matches explicitly as ordered candidates; never silently choose a unique definition. Order by path, definition position, kind, and qualified name. Deduplicate by definition ID.
* Require explicit positive limits for query identifiers, returned candidates, bytes per definition, and total materialized bytes. Define versioned defaults and hard ceilings in Task/context configuration; reject invalid or unbounded requests. Apply existing ContextPackage token budgets as well.
* Materialize complete definition spans only. Oversized definitions retain metadata and file/location evidence with a stable omission reason; do not truncate bodies or silently substitute entire files.
* Record configured bounds, ambiguity, truncation, and omission reasons in query/context provenance. Candidate truncation indicates that further matches exist. Selected evidence carries revision, snapshot, definition ID, source location/digest, lookup path, and selection reason.
* Deduplicate identical source slices before token accounting. For overlapping enclosing/nested spans, choose a deterministic covering selection when bounds allow and preserve selection reasons; otherwise record omissions explicitly.

## Scope Boundaries

Variables/constants, import/reference resolution, call graphs, test-coverage relationships, commit/issue/pull-request entities, cross-revision identity tracking, incremental indexing, embeddings, and semantic ranking are deferred. No graph traversal or graph database is required.

AEP-069 and AEP-070 own semantic indexing and hybrid retrieval. Definition lookup supplements existing retrieval and works independently of those tasks. Additional relationships require a separate task justified by demonstrated context-selection failures.

## Acceptance Criteria

* Automatic extraction covers methods, async functions, nested definitions, decorators, and repeated names. Dirty working-tree changes do not affect committed-revision indexing.
* Identical inputs produce identical canonical snapshot and definition identities. Revision or analyzer/configuration changes cannot silently reuse stale identities. Every result matches the requested revision and bound snapshot.
* ID, qualified-name, simple-name, and optional path-filter queries work through the provider-neutral API with stable ordering, explicit ambiguity, deduplication, and bounded results.
* Versioned, bounded issue identifier extraction retrieves expected definitions for exact identifier examples and preserves existing file retrieval when identifiers do not match.
* Context Builder includes complete definition source with decorators and inspection provenance without requiring full repository inventory in model context.
* Identifier, result, per-definition byte, total byte, and token limits are enforced. Oversized, ambiguous, overlapping, and omitted candidates have deterministic, inspectable outcomes.
* Invalid or unsupported Python produces diagnostics and file evidence without executing repository code or inventing relationships.
* Deterministic fixtures compare required evidence found, unrelated source bytes, and token use with existing file retrieval for representative identifier-bearing issues, demonstrating precise selection within configured bounds.
* Tests cover extraction, repeated/qualified names, identity reproducibility, revision/configuration isolation, dirty worktrees, parse/encoding failures, ambiguity, every bound, overlapping spans, and deterministic ContextPackage selection.
* Architecture and Context Builder documentation distinguish implemented Python definition indexing from future graph capabilities and describe syntax support, automatic lifecycle, configuration, fallback behavior, and inspection provenance. Agents receive platform-selected immutable evidence and cannot query repository knowledge providers directly.

## Implementation Notes

`src/aep/python_definitions.py` implements Python 3.12 AST extraction, immutable definition metadata, version 1 query limits, deterministic identifier extraction, and verified committed-source materialization. The scanner rebuilds definitions automatically using streaming Git blob reads and publishes a canonical snapshot shared by file and definition queries. Source inputs above 16 MiB retain file evidence with a size diagnostic.

`RepositoryKnowledgeProvider.lookup_definitions` exposes exact ID/name/qualified-name lookup, path filtering, ambiguity, result truncation, and diagnostics. Context Builder's opt-in `python-definitions` category consumes versioned Task `definitionRetrieval` configuration, materializes complete spans under byte/token bounds, and persists final selection outcomes under `selection.definitionRetrieval`. Existing self-hosting Task versions remain unchanged; enabling the category requires a newly versioned Task and updated references.

[Python definition indexing](../architecture/python-definition-index.md) documents configuration, identity, source ceilings, fallback, inspection, and deferred capabilities. The existing curated KnowledgeBase references README and architecture documents, so its source configuration requires no change. Derived snapshots are regenerated from committed revisions, never hand-edited.

Acceptance coverage lives in `tests/test_python_definitions.py`, with deterministic source fixtures under `fixtures/python-definitions/`. It includes representative issue retrieval comparisons against file lookup plus whole-file materialization; source bytes/token estimates are measured separately from metadata overhead.

PR review follow-up: analyzer version 2 uses token positions for decorator opening
markers, preserving complete parenthesized and explicitly continued decorators.
Normal inspection redacts issue-derived identifiers and their ambiguity/selection
copies while preserving full reports for explicit unsafe inspection. Regression
tests cover decorator spans across physical newline styles and safe/unsafe CLI
inspection, including unmatched identifiers.

Initial implementation validation on Windows with CPython 3.12.1:

* `.\.venv\Scripts\python.exe -m pytest tests/test_python_definitions.py tests/test_repository_knowledge.py tests/test_context_builder.py tests/test_resource_loader.py -q`: 148 passed.
* `.\.venv\Scripts\python.exe -m pytest -q`: 1,297 passed, 4 skipped.
* `git diff --check`: passed.

PR review follow-up validation on the same interpreter/platform:

* `.\.venv\Scripts\python.exe -m pytest tests/test_python_definitions.py tests/test_repository_knowledge.py tests/test_context_builder.py tests/test_inspection_cli.py -q`: 199 passed.
* `.\.venv\Scripts\python.exe -m pytest -q`: 1,336 passed, 4 skipped, and one failure in the existing localhost redirect transport test (`test_urllib_transport_rejects_redirect_without_forwarding_authorization`, `ConnectionError`). The same intermittent failure occurred before these review fixes.
* `.\.venv\Scripts\python.exe -m pytest tests/test_openai_model_provider.py -q`: all 56 provider tests passed on the isolated rerun, including the redirect test. The follow-up full-suite run is not recorded as green.
* `git diff --check` and changed-document local links: passed.
