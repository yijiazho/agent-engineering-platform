"""Legacy ownership correction uses the existing repair lifecycle and ledger."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

import test_analyze_issue as fixture
from test_documentation_scope import analysis, SCHEMA
from aep.analyze_issue import AnalyzeIssueTaskHandler
from aep.context_builder import ContextBuilder
from aep.generated_artifact_store import InMemoryGeneratedArtifactStore
from aep.model_invocation import FakeModelAdapter, ModelResponse, ModelUsage, ModelInvocationError, ModelErrorClass
from aep.resource_loader import ResourceCollection
from aep.runtime_store import InMemoryRuntimeObjectStore, DurableJsonRuntimeObjectStore
from aep.task_dag import resolve_task_dag
from aep.workflow_scheduler import WorkflowScheduler
from aep.resource_loader import ResourceRef


BUDGET = {'maxModelInvocations': 6, 'maxInputTokens': 120000, 'maxOutputTokens': 64000,
          'maxCostUsd': 2, 'maxElapsedMs': 600000}


@pytest.fixture(autouse=True)
def immutable_revision(monkeypatch):
    monkeypatch.setattr(fixture, 'REVISION', 'a' * 40)


def proposals():
    good = analysis()
    good['acceptanceCriteria'].append({'id': 'content', 'text': 'Add the requested example.'})
    good['acceptanceCriterionInsertions'].append({'criterionId': 'content',
        'requiredInsertions': [{'path': 'README.md', 'value': 'new'}]})
    good['planningPredicates'] = [{'criterionId': 'content', 'scopeType': 'EXACT', 'path': 'README.md',
        'maxPaths': 1, 'maxBytes': 4096, 'region': {'kind': 'MARKDOWN_SECTION', 'name': 'Examples'},
        'predicate': {'kind': 'TEXT_PRESENT', 'value': 'old'},
        'postcondition': {'kind': 'TEXT_PRESENT', 'value': 'new'}, 'selectionReason': 'Requested example'}]
    bad = deepcopy(good)
    duplicate = deepcopy(good['planningPredicates'][0]); duplicate['criterionId'] = 'scope'
    bad['planningPredicates'].append(duplicate)
    return good, bad


def setup(outputs, *, repairs=1, aggregate=1, denied=False, durable=None, max_attempts=1):
    resources, task = fixture.resource_collection(SCHEMA, workflow_budget=deepcopy(BUDGET),
        task_budget=deepcopy(BUDGET), model_pricing={'inputPerMillionTokens': 0.1,
            'outputPerMillionTokens': 0.1, 'currency': 'USD'})
    workflow = resources.by_kind('Workflow')[0]
    workflow.data['spec']['proposalRepair'] = {'maxRepairs': aggregate}
    task.data['spec']['proposalRepair'] = {'contract': 'documentation-scope/v1',
        'maxRepairs': repairs, 'maxFeedbackBytes': 65536}
    if denied:
        policy = fixture.resource('Policy', 'deny-repair', {'type': 'pre-execution-capability',
            'rules': [{'effect': 'deny', 'capabilities': ['proposal-repair']}]})
        task.data['spec']['policies'] = [fixture.ref('Policy', 'deny-repair')]
        resources = ResourceCollection(resources.workspace, (*resources.resources, policy))
    store = DurableJsonRuntimeObjectStore(durable) if durable else InMemoryRuntimeObjectStore()
    root = fixture.workflow_execution(); root['taskExecutionIds'] = []
    store.create(root, deterministic_key='workflow')
    artifacts = InMemoryGeneratedArtifactStore(runtime_store=store)
    event = fixture.normalized_event(); event['issue']['body'] = 'Only modify `README.md`.\nAdd the new example.'
    model = FakeModelAdapter([p if isinstance(p, ModelInvocationError) else
        ModelResponse(output=p, usage=ModelUsage(20, 20), latency_ms=1) for p in outputs])
    handler = AnalyzeIssueTaskHandler(resources=resources, runtime_store=store,
        context_builder=ContextBuilder(repository_knowledge=fixture.repository_provider(),
            artifact_store=artifacts, runtime_store=store), artifact_store=artifacts,
        model_adapter=model, event_resolver=lambda _: event, clock=lambda: fixture.TIMESTAMP)
    class Executor:
        def execute(self, resource, execution):
            return handler.execute(resource, execution)
    scheduler = WorkflowScheduler(store, Executor(), max_attempts=max_attempts, clock=lambda: fixture.TIMESTAMP)
    plan = resolve_task_dag(workflow, resources)
    def step():
        return scheduler.reconcile(plan, store.get(fixture.WORKFLOW_ID))
    return store, artifacts, model, step, handler


def tasks(store):
    return [r for r in store.list_by_workflow_execution(fixture.WORKFLOW_ID) if r.get('kind') == 'TaskExecution']


def test_conflicting_ownership_repairs_in_child_without_mutating_failure():
    good, bad = proposals()
    store, artifacts, model, step, _ = setup([bad, good])
    step(); parent = deepcopy(dict(tasks(store)[0]))
    assert parent['failure']['details']['code'] == 'PROPOSAL_REPAIR'
    assert not [a for a in artifacts.list_by_task_execution(parent['id']) if a['artifactType'] == 'ISSUE_ANALYSIS']
    step(); step()
    records = tasks(store)
    assert [r['status'] for r in records] == ['FAILED', 'SUCCEEDED']
    assert dict(store.get(parent['id'])) == parent
    assert records[1]['provenance']['parentId'] == parent['id']
    published = artifacts.list_by_task_execution(records[1]['id'])
    assert len(published) == 1 and published[0]['artifactType'] == 'ISSUE_ANALYSIS'
    content = json.loads(artifacts.get_content(published[0]['id']))
    assert content['evaluatorRequirements'][0]['criterionId'] == 'scope'
    feedback = next(e['content']['proposalRepair'] for e in store.get(records[1]['contextPackageId'])['elements']
                    if 'proposalRepair' in e.get('content', {}))
    assert feedback['priorProposal'] == bad
    assert feedback['findings'][0]['reference'] == 'CONFLICTING_OWNERSHIP'
    assert len(model.requests) == 2
    assert store.get(fixture.WORKFLOW_ID)['budgetConsumption']['workflow']['modelInvocations'] == 2


@pytest.mark.parametrize('kind', ['scope', 'literal'])
def test_correction_cannot_remove_prior_obligations(kind):
    good, bad = proposals(); changed = deepcopy(good)
    if kind == 'scope':
        changed['acceptanceCriteria'] = [r for r in changed['acceptanceCriteria'] if r['id'] != 'scope']
        changed['acceptanceCriterionInsertions'] = [r for r in changed['acceptanceCriterionInsertions'] if r['criterionId'] != 'scope']
        changed['evaluatorRequirements'] = []
    else:
        changed['acceptanceCriterionInsertions'][1]['requiredInsertions'] = [{'path': 'README.md', 'value': 'other'}]
    store, artifacts, model, step, _ = setup([bad, changed])
    step(); step(); step()
    assert all(r['status'] == 'FAILED' for r in tasks(store))
    assert not [a for t in tasks(store) for a in artifacts.list_by_task_execution(t['id']) if a['artifactType'] == 'ISSUE_ANALYSIS']
    assert len(model.requests) == 2


@pytest.mark.parametrize('mutation', ['replacement','postcondition','path','region','scope'])
def test_nonliteral_obligation_cannot_be_replaced_during_ownership_repair(mutation):
    good, _ = proposals()
    good['acceptanceCriteria'][1]['text'] = 'Remove obsolete advice from the README Examples section.'
    good['acceptanceCriterionInsertions'][1]['requiredInsertions'] = []
    good['planningPredicates'][0]['predicate'] = {'kind':'TEXT_PRESENT','value':'obsolete advice'}
    good['planningPredicates'][0]['postcondition'] = {'kind':'TEXT_ABSENT','value':'obsolete advice'}
    bad = deepcopy(good)
    duplicate = deepcopy(good['planningPredicates'][0]); duplicate['criterionId'] = 'scope'
    bad['planningPredicates'].append(duplicate)
    correction = deepcopy(good)
    if mutation in {'replacement','postcondition'}:
        correction['planningPredicates'][0]['postcondition'] = {'kind':'TEXT_PRESENT','value':'unrelated text'}
    if mutation == 'replacement':
        correction['acceptanceCriteria'][1]['text'] = 'Insert unrelated text into README.'
        correction['acceptanceCriterionInsertions'][1]['requiredInsertions'] = [{'path':'README.md','value':'unrelated text'}]
    if mutation == 'path': correction['planningPredicates'][0]['path'] = 'docs/other.md'
    if mutation == 'region': correction['planningPredicates'][0]['region']['name'] = 'Other section'
    if mutation == 'scope': correction['planningPredicates'][0]['scopeType'] = 'PREFIX'
    store, artifacts, model, step, _ = setup([bad,correction])
    for _ in range(3): step()
    assert len(model.requests) == 2
    assert all(t['status']=='FAILED' for t in tasks(store))
    assert not [a for t in tasks(store) for a in artifacts.list_by_task_execution(t['id']) if a['artifactType']=='ISSUE_ANALYSIS']


def test_nonliteral_outcome_allows_paraphrase_and_retrieval_strategy_changes():
    good, bad = proposals()
    for proposal in (good,bad):
        proposal['acceptanceCriterionInsertions'][1]['requiredInsertions'] = []
        proposal['planningPredicates'][0]['postcondition'] = {'kind':'TEXT_ABSENT','value':'obsolete advice'}
    correction = deepcopy(good)
    correction['acceptanceCriteria'][1]['text'] = 'Ensure obsolete advice is absent from the Examples section.'
    correction['planningPredicates'][0]['selectionReason'] = 'Equivalent outcome, revised explanation'
    correction['planningPredicates'][0]['predicate'] = {'kind':'TEXT_PRESENT','value':'different lookup anchor'}
    store, _, model, step, _ = setup([bad,correction])
    step(); step()
    assert tasks(store)[-1]['status']=='SUCCEEDED'
    assert len(model.requests)==2


@pytest.mark.parametrize('replace_outcome', [False,True])
def test_malformed_extra_fields_do_not_erase_a_valid_nonliteral_assertion(replace_outcome):
    good, _ = proposals()
    good['acceptanceCriterionInsertions'][1]['requiredInsertions']=[]
    good['planningPredicates'][0]['postcondition']={'kind':'TEXT_ABSENT','value':'obsolete advice'}
    bad=deepcopy(good)
    bad['planningPredicates'][0]['postcondition']['annotation']='invalid extra field'
    bad['planningPredicates'][0]['region']['annotation']='invalid extra field'
    correction=deepcopy(good)
    if replace_outcome:
        correction['planningPredicates'][0]['postcondition']={'kind':'TEXT_PRESENT','value':'other text'}
    store, _, model, step, _=setup([bad,correction])
    step(); step()
    assert tasks(store)[-1]['status']==('FAILED' if replace_outcome else 'SUCCEEDED')
    assert len(model.requests)==2


@pytest.mark.parametrize('replace_text', [False,True])
def test_unverifiable_obligation_cannot_be_rewritten_or_promoted_to_proof(replace_text):
    good, bad = proposals()
    for proposal in (good,bad):
        proposal['acceptanceCriterionInsertions'][1]['requiredInsertions'] = []
        proposal['planningPredicates'] = [p for p in proposal['planningPredicates'] if p['criterionId']=='scope']
        proposal['unsupportedCriteria'] = [{'criterionId':'content','reason':'No supported proof of this outcome'}]
    correction = deepcopy(good)
    if replace_text:
        correction['acceptanceCriteria'][1]['text'] = 'A different unverifiable outcome'
    else:
        correction['unsupportedCriteria'] = []
        predicate = proposals()[0]['planningPredicates'][0]
        correction['planningPredicates'].append(predicate)
    store, _, _, step, _ = setup([bad,correction])
    step(); step()
    assert tasks(store)[-1]['status']=='FAILED'


def test_source_backed_diff_check_cannot_be_replaced_by_a_document_predicate():
    good, bad = proposals()
    for proposal in (good,bad):
        proposal['acceptanceCriteria'].append({'id':'whitespace','text':'git diff --check passes'})
        proposal['acceptanceCriterionInsertions'].append({'criterionId':'whitespace','requiredInsertions':[]})
        proposal['evaluatorRequirements'].append({'criterionId':'whitespace','owner':'PATCH_EVALUATION',
            'requirementId':'DIFF_CHECK_PASSES','path':'README.md','selectionReason':'Requested check',
            'source':{'field':'body','line':3,'quote':'Run git diff --check.'}})
    correction = deepcopy(good)
    correction['evaluatorRequirements'] = [r for r in correction['evaluatorRequirements'] if r['criterionId']!='whitespace']
    predicate = deepcopy(correction['planningPredicates'][0]); predicate['criterionId']='whitespace'
    correction['planningPredicates'].append(predicate)
    store, _, model, step, handler = setup([bad,correction])
    handler._event_resolver(fixture.EVENT_ID)['issue']['body'] += '\nRun git diff --check.'
    step(); step()
    assert tasks(store)[-1]['status']=='FAILED'
    assert len(model.requests)==2


@pytest.mark.parametrize('limit', ['source-count','line-size','no-sources'])
def test_immutable_request_source_errors_are_specific_and_nonretryable(limit):
    good, _ = proposals()
    store, _, model, step, handler = setup([good],max_attempts=3)
    event = handler._event_resolver(fixture.EVENT_ID)
    if limit=='source-count': event['issue']['body']='\n'.join('line '+str(n) for n in range(130))
    if limit=='line-size': event['issue']['body']='x'*4097
    if limit=='no-sources': event['issue'].update(title='',body='')
    for _ in range(4): step()
    assert len(model.requests)==0
    records=tasks(store)
    assert len(records)==1
    assert records[0]['failure']['class']=='CONFIGURATION'
    assert records[0]['failure']['retryable'] is False
    assert records[0]['failure']['message'] in {'intent source units exceed contract bounds','intent request has no source units'}


def test_request_source_validation_preserves_diagnostic_metadata(monkeypatch):
    from aep.context_builder import ContextInputValidationError
    import aep.ownership_repair as recovery
    good, _ = proposals()
    store, _, model, step, _ = setup([good])
    def fail(_):
        error=ContextInputValidationError('request source validation failed')
        error.metadata={'code':'SOURCE_LIMIT_EXCEEDED'}
        raise error
    monkeypatch.setattr(recovery,'request_sources',fail)
    step()
    assert not model.requests
    assert tasks(store)[0]['failure']['details']=={'code':'SOURCE_LIMIT_EXCEEDED'}


@pytest.mark.parametrize('repairs,aggregate,calls', [(0,1,1), (1,0,1), (1,1,2)])
def test_limits_are_finite(repairs, aggregate, calls):
    _, bad = proposals()
    store, _, model, step, _ = setup([bad, bad, bad], repairs=repairs, aggregate=aggregate)
    for _ in range(4): step()
    assert len(model.requests) == calls
    assert all(t['status'] == 'FAILED' for t in tasks(store))


def test_policy_denial_stops_before_second_model_call():
    good, bad = proposals()
    store, _, model, step, _ = setup([bad, good], denied=True)
    step(); step()
    assert len(model.requests) == 1
    assert tasks(store)[-1]['failure']['class'] == 'POLICY'


def test_shared_budget_still_limits_the_repair_child():
    good, bad = proposals()
    store, _, model, step, handler = setup([bad, good])
    handler._resources.by_kind('Task')[0].data['spec']['budget']['maxModelInvocations'] = 1
    step(); step()
    assert len(model.requests) == 1
    assert tasks(store)[-1]['failure']['class'] == 'POLICY'


def test_transport_continuation_retains_original_semantic_feedback():
    from aep.proposal_repair import repair_count
    good, bad = proposals()
    failure = ModelInvocationError('pre-dispatch failure',classification=ModelErrorClass.RECOVERABLE,
        code='admission_blocked',provider_metadata={'attemptCount':0})
    store, _, model, step, _ = setup([bad, failure, good],max_attempts=2)
    for _ in range(4): step()
    records = tasks(store)
    assert [t['status'] for t in records] == ['FAILED','FAILED','SUCCEEDED']
    feedback = next(e['content']['proposalRepair'] for e in store.get(records[-1]['contextPackageId'])['elements']
        if 'proposalRepair' in e.get('content',{}))
    assert feedback['feedbackTaskExecutionId'] == records[0]['id']
    assert feedback['parentTaskExecutionId'] == records[1]['id']
    assert repair_count(store.list_by_workflow_execution(fixture.WORKFLOW_ID)) == 1
    assert len(model.requests) == 3


def test_replay_retains_per_attempt_inputs_and_normalizes_only_runtime_links():
    from aep.context_identity import context_identity
    from aep.dogfood_runtime import _historical_replay_inputs
    good, bad = proposals()
    store, _, _, step, _ = setup([bad,good])
    step(); step()
    event, contexts = _historical_replay_inputs(store.get(fixture.WORKFLOW_ID),
        store.list_by_workflow_execution(fixture.WORKFLOW_ID))
    assert event['id'] == fixture.EVENT_ID
    assert set(contexts) == {('Task','analyze-issue','1.0.0','1'),('Task','analyze-issue','1.0.0','2')}
    original = contexts[('Task','analyze-issue','1.0.0','2')]
    replayed = json.loads(json.dumps(dict(original)))
    feedback = next(e['content']['proposalRepair'] for e in replayed['elements']
        if 'proposalRepair' in e.get('content',{}))
    for key in ('parentTaskExecutionId','feedbackTaskExecutionId','assessmentId','assessmentDigest'):
        feedback[key] = 'new-runtime-value'
    assert context_identity(original) == context_identity(replayed)
    feedback['priorProposal']['requestedChange'] = 'Changed meaning'
    assert context_identity(original) != context_identity(replayed)


def test_forged_source_blocks_even_with_conflicting_ownership():
    _, bad = proposals(); bad['evaluatorRequirements'][0]['source']['quote'] = 'Fabricated instruction'
    store, _, model, step, _ = setup([bad])
    step(); step()
    assert len(model.requests) == 1
    assert tasks(store)[0]['failure']['class'] == 'POLICY'


def test_default_legacy_failure_remains_nonrecoverable():
    _, bad = proposals()
    store, _, model, step, handler = setup([bad])
    handler._resources.by_kind('Task')[0].data['spec'].pop('proposalRepair')
    step(); step()
    assert len(model.requests) == 1
    assert tasks(store)[0]['failure']['class'] == 'EVALUATION'


def test_feedback_limit_blocks_before_another_model_call():
    good, bad = proposals()
    store, _, model, step, handler = setup([bad, good])
    handler._resources.by_kind('Task')[0].data['spec']['proposalRepair']['maxFeedbackBytes'] = 1024
    step(); step()
    assert len(model.requests) == 1
    assert tasks(store)[-1]['failure']['class'] == 'EVALUATION'


def test_foreign_assessment_provenance_blocks_repair():
    good, bad = proposals()
    store, _, model, step, _ = setup([bad, good])
    step()
    artifact_id = tasks(store)[0]['failure']['details']['assessmentId']
    # Simulate a corrupted persisted binding; real terminal evidence is immutable.
    store._objects[artifact_id]['provenance']['taskExecutionId'] = 'taskexecution-foreign'
    step()
    assert len(model.requests) == 1
    assert tasks(store)[-1]['failure']['class'] == 'CONFIGURATION'


def test_durable_restart_reuses_parent_without_duplicate_dispatch(tmp_path):
    good, bad = proposals()
    store, artifacts, model, step, handler = setup([bad, good], durable=tmp_path/'objects.json')
    step(); parent = deepcopy(dict(tasks(store)[0]))
    restored = DurableJsonRuntimeObjectStore(tmp_path/'objects.json')
    handler._runtime_store = restored
    handler._context_builder._runtime_store = restored
    artifacts._runtime_store = restored
    class Executor:
        def execute(self, resource, execution):
            return handler.execute(resource, execution)
    scheduler = WorkflowScheduler(restored, Executor(), max_attempts=1, clock=lambda: fixture.TIMESTAMP)
    plan = resolve_task_dag(handler._resources.by_kind('Workflow')[0], handler._resources)
    for _ in range(3): scheduler.reconcile(plan, restored.get(fixture.WORKFLOW_ID))
    assert [r['status'] for r in tasks(restored)] == ['FAILED','SUCCEEDED']
    assert dict(restored.get(parent['id'])) == parent
    assert len(model.requests) == 2


def test_repair_continues_through_legacy_planning():
    from aep.build_implementation_plan import BuildImplementationPlanTaskHandler
    import test_build_implementation_plan as planner
    import test_context_builder as context
    good, bad = proposals()
    schema = json.loads((Path(__file__).parents[1]/'.ai/tasks/build-implementation-plan.yaml').read_text())['spec']['outputs']
    insertion = {'path':'README.md','value':'new'}
    output = {'intendedFiles':['README.md'],'deletionAuthorizedFiles':[],'noChangeFiles':[],
        'requiredInsertions':[insertion],'unsupportedAcceptanceCriteria':[],
        'acceptanceCriteriaClassifications':[
            {'criterionId':'scope','criterion':'Only README.md may change.','classification':'EVALUATOR_OWNED','requiredInsertions':[]},
            {'criterionId':'content','criterion':'Add the requested example.','classification':'REQUIRED_INSERTION','requiredInsertions':[insertion]}],
        'tests':['Inspect the example'],'assumptions':[],'risks':[],'implementationSteps':['Update the example'],
        **{key:[] for key in ('authorizedPaths','requiredChangePaths','verifiedNoChangePaths','unsupportedPaths','pathEvidence','evaluatorEvidence')}}
    store, artifacts, model, _, analyzer = setup([bad, good, output])
    planning, _ = planner.resource_collection(evaluation_schema=schema)
    by_ref = {r.ref:r for r in (*planning.resources,*analyzer._resources.resources)}
    task = by_ref[ResourceRef('Task','build-implementation-plan','1.0.0')]
    task.data['spec'].update(outputs=schema,requiredContext=['prior-artifacts','planning-evidence'],
        planningPredicateSource='PRIOR_ISSUE_ANALYSIS',budget=deepcopy(BUDGET),planningEvidenceInspection={
            'maxFileBytes':262144,'maxTotalBytes':1048576,'statusFieldScanBytes':65536})
    by_ref[ResourceRef('Agent','planner','1.0.0')].data['spec']['outputSchema'] = schema
    workflow = by_ref[ResourceRef('Workflow','issue-to-pr','1.0.0')]
    workflow.data['spec']['tasks'].append({'taskRef':fixture.ref('Task','build-implementation-plan'),
        'dependsOn':[fixture.ref('Task','analyze-issue')]})
    for resource in by_ref.values():
        if resource.kind == 'Model':
            resource.data['spec']['pricing']={'inputPerMillionTokens':0.1,'outputPerMillionTokens':0.1,'currency':'USD'}
    resources = ResourceCollection(analyzer._resources.workspace,tuple(by_ref.values()))
    event = analyzer._event_resolver(fixture.EVENT_ID)
    builder = ContextBuilder(repository_knowledge=context.knowledge_provider(revision=fixture.REVISION,
        snapshot_version=store.get(fixture.WORKFLOW_ID)['knowledgeGraphVersion']),artifact_store=artifacts,
        runtime_store=store,repository_file_reader=context.InspectionReader(lambda *args:'# Examples\nold\n'))
    common = dict(resources=resources,runtime_store=store,context_builder=builder,artifact_store=artifacts,
        model_adapter=model,event_resolver=lambda _:event,clock=lambda:fixture.TIMESTAMP)
    handlers = {'analyze-issue':AnalyzeIssueTaskHandler(**common),
        'build-implementation-plan':BuildImplementationPlanTaskHandler(**common)}
    class Executor:
        def execute(self, resource, execution):
            return handlers[resource.name].execute(resource,execution)
    scheduler = WorkflowScheduler(store,Executor(),max_attempts=1,clock=lambda:fixture.TIMESTAMP)
    plan = resolve_task_dag(workflow,resources)
    for _ in range(4): scheduler.reconcile(plan,store.get(fixture.WORKFLOW_ID))
    records = tasks(store)
    assert [r['status'] for r in records] == ['FAILED','SUCCEEDED','SUCCEEDED'], records
    published = artifacts.list_by_task_execution(records[-1]['id'])
    result = json.loads(artifacts.get_content(published[0]['id']))
    assert result['authorizedPaths'] == ['README.md']
    assert len(result['evaluatorEvidence']) == 1
    assert len(model.requests) == 3
