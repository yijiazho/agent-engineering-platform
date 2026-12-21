# Bounded Proposal Repair Fixture

`resources.json` is a separate versioned, credential-free two-Task v2 graph.
It opts into one semantic correction per stage, two across the Workflow, full
execution budgets, and a fixture changed-path capability descriptor. Its Model
uses fixture pricing; it does not call a live provider. Production `.ai/`
Resources do not opt in.

`issue-and-proposals.json` contains the immutable request, an analysis with a
missing source owner, its valid correction, and the subsequent plan. This is the
same missing-ownership failure class observed in issues #153/#160; it is not a
claim that their legacy JSON is a v2 proposal. The content requirement has no
configured semantic verifier and remains UNKNOWN/review. The README-only
constraint binds the changed-path descriptor without acquiring an insertion
predicate or a verified PASS. No candidate, scope grant or publication is made.

The regression tests in `tests/test_proposal_repair.py` and
`tests/test_verification_capabilities.py` also exercise bad corrections, dropped
obligations, policy denial, repair/feedback/execution budgets, restart claims,
concurrent reconciliation and historical evidence. Existing v2 fixtures retain
their exact schemas and behavior unless explicitly opted in.
