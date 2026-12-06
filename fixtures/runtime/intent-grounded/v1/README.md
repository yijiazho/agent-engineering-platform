# Intent-Grounded Contract Fixtures

These are deterministic, credential-free contract examples, not executed verifier
or live-pilot evidence. Each positive JSON file contains trusted test authority,
an ordered artifact publication list, and exact version/content references.
The authority section is test configuration, never Agent-supplied configuration.

* `replacement-shared-outcomes.json`: one replacement establishes absence and
  presence, with one assertion covering several original criteria. An example
  issue blockquote is retained as provenance, not a mandatory inserted marker.
* `absence-no-insertion.json`: removal is represented by ABSENCE and DELETE,
  without an invented insertion obligation.
* `unsupported-verification.json`: unsupported behavioral verification remains
  UNKNOWN, routes to REVIEW_REQUIRED, and denies accepted publication.
* `ambiguous-interpretation.json`: an unresolved interpretation remains UNKNOWN
  with explicit review routing.
* `invalid/`: complete schema-negative payloads for unknown fields, unsafe paths,
  unsupported versions, missing PASS evidence, arbitrary Tasks and invalid limits.
* `rejected-bindings.json`: schema-valid unpublished payloads referring to the
  shared-outcome fixture, with expected binding/authority rejection codes.

Publish each positive list into a separate store. The same deterministic IDs
across files describe independent scenarios, not mutations of published artifacts.
Raw reports use the existing EVALUATION_REPORT envelope; all new contracts use
their own explicit artifact types. The Python tests additionally cover amendment
history, canonical bytes, limits, read ownership and legacy content reads.

See [the contract reference](../../../../docs/architecture/intent-grounded-contracts.md)
for authority, versioning, migration and operational boundaries.
