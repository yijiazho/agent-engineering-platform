"""Repair the proposal, not the immutable source or failed attempt."""
from copy import deepcopy
import json

import pytest

from aep.model_invocation import FakeModelAdapter, ModelResponse, ModelUsage
from aep.runtime_store import DurableJsonRuntimeObjectStore
from aep.workflow_scheduler import WorkflowScheduler
from test_intent_interpretation import setup, fixture
from test_intent_planning import step, payloads, NOW


def configure(values, *, stage=1, aggregate=2):
    for r in values:
        if r['kind']=='Model':
            r['spec']['pricing']={'inputPerMillionTokens':0.1,'outputPerMillionTokens':0.1,'currency':'USD'}
        if r['kind'] in {'Workflow', 'Task'}:
            r['spec']['budget'] = {'maxModelInvocations': 10, 'maxInputTokens': 100000,
                'maxOutputTokens': 100000, 'maxCostUsd': 1, 'maxElapsedMs': 600000}
            r['spec']['proposalRepair'] = {'maxRepairs': aggregate if r['kind']=='Workflow' else stage}
            if r['kind']=='Task':
                r['spec']['proposalRepair']['maxFeedbackBytes'] = 65536


def sequence(run, outputs):
    adapter = FakeModelAdapter([ModelResponse(output=o,usage=ModelUsage(20,20),latency_ms=1) for o in outputs])
    run.adapter = adapter
    for h in run.handlers.values(): h._model_adapter=adapter


def tasks(run):
    return [o for o in run.store.list_by_workflow_execution(run.workflow['id']) if o.get('kind')=='TaskExecution']


def test_missing_ownership_repairs_in_child_attempt_then_continues_planning(tmp_path):
    data=fixture(); bad=deepcopy(data['analysis']); bad['sourceCoverage'][0]['itemIds']=[]
    run=setup(tmp_path,mutate_resources=configure,duplicate=True)
    sequence(run,[bad,data['analysis'],data['plan']])
    step(run)
    failed=deepcopy(dict(tasks(run)[0])); assert failed['failure']['details']['code']=='PROPOSAL_REPAIR'
    assert not payloads(run,'INTENT_CONTRACT')
    step(run); step(run); step(run)
    assert [t['status'] for t in tasks(run)]==['FAILED','SUCCEEDED','SUCCEEDED']
    assert dict(run.store.get(failed['id']))==failed
    assert tasks(run)[1]['provenance']['parentId']==failed['id']
    assert tasks(run)[1]['proposalRepairResult']['coverageChanges']['removed']==[]
    assert tasks(run)[1]['proposalRepairResult']['priorFindingCodes']
    assert len(run.adapter.requests)==3
    assert run.store.get(run.workflow['id'])['budgetConsumption']['workflow']['modelInvocations']==3
    assert len(payloads(run,'OUTCOME_PLAN'))==1
    assert not payloads(run,'SCOPE_GRANT')
    package=run.store.get(tasks(run)[1]['contextPackageId'])
    feedback=next(e['content']['proposalRepair'] for e in package['elements'] if 'proposalRepair' in e.get('content',{}))
    assert feedback['priorProposal']==bad and feedback['findings']
    from aep.inspection_cli import ExecutionInspector
    assert ExecutionInspector({}).safe_output(feedback)['priorProposal']=='[REDACTED]'


@pytest.mark.parametrize('stage,aggregate,expected',[(0,2,'STAGE_REPAIRS_EXHAUSTED'),(2,0,'WORKFLOW_REPAIRS_EXHAUSTED'),(1,2,'STAGE_REPAIRS_EXHAUSTED')])
def test_repair_limits_end_without_publishing_invalid_output(tmp_path,stage,aggregate,expected):
    bad=fixture()['analysis']; bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=lambda v:configure(v,stage=stage,aggregate=aggregate))
    sequence(run,[bad,bad,bad])
    for _ in range(5): step(run)
    assert tasks(run)[-1]['failure']['details']['code']==expected
    assert len(run.adapter.requests)==(2 if stage and aggregate else 1)
    assert not payloads(run,'INTENT_CONTRACT')


def test_uncertainty_is_review_and_never_retried(tmp_path):
    data=fixture();data['analysis']['requirements'][0]['ambiguities']=['Meaning requires review.']
    run=setup(tmp_path,data,mutate_resources=configure)
    step(run);step(run)
    assert all(t['status']=='SUCCEEDED' for t in tasks(run))
    assert all(p['summary']['routing']=='REVIEW_REQUIRED' for p in payloads(run,'EVALUATION_REPORT'))
    assert len(run.adapter.requests)==2


def test_repair_cannot_erase_a_requirement_by_reclassifying_its_sources(tmp_path):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'][0]['itemIds']=[]
    dropped=deepcopy(data['analysis']);dropped['requirements']=[];dropped['supplementaryChecks']=[]
    for c in dropped['sourceCoverage']:
        if 'REQUIREMENT' in c['roles']:c.update(roles=['CONTEXT'],itemIds=[])
    run=setup(tmp_path,mutate_resources=configure);sequence(run,[bad,dropped])
    step(run);step(run)
    assert tasks(run)[-1]['status']=='FAILED'
    assert not payloads(run,'INTENT_CONTRACT')


def test_source_forgery_is_blocked_without_repair(tmp_path):
    data=fixture();data['analysis']['requirements'][0]['sources'][0]['quote']='fabricated'
    run=setup(tmp_path,data,mutate_resources=configure)
    step(run);step(run)
    assert len(run.adapter.requests)==1 and len(tasks(run))==1
    assert tasks(run)[0]['failure']['class']=='POLICY'


def test_schema_error_is_repairable_and_original_response_is_preserved(tmp_path):
    data=fixture();run=setup(tmp_path,mutate_resources=configure)
    sequence(run,[{'invalid':'original response'},data['analysis'],data['plan']])
    step(run);step(run);step(run)
    assert tasks(run)[-1]['status']=='SUCCEEDED'
    assert payloads(run,'EVALUATION_REPORT')[0]['rawProposal']=={'invalid':'original response'}


def test_planning_missing_coverage_repairs_against_frozen_identities(tmp_path):
    data=fixture();bad=deepcopy(data['plan']);bad['coverage'].pop()
    run=setup(tmp_path,mutate_resources=configure);sequence(run,[data['analysis'],bad,data['plan']])
    step(run);step(run);step(run)
    assert [t['status'] for t in tasks(run)]==['SUCCEEDED','FAILED','SUCCEEDED']
    assert len(payloads(run,'INTENT_CONTRACT'))==1
    assert len(payloads(run,'OUTCOME_PLAN'))==1


def test_shared_workflow_repair_limit_covers_both_stages(tmp_path):
    data=fixture();a=deepcopy(data['analysis']);a['sourceCoverage'][0]['itemIds']=[]
    p=deepcopy(data['plan']);p['coverage'].pop()
    run=setup(tmp_path,mutate_resources=lambda v:configure(v,aggregate=1));sequence(run,[a,data['analysis'],p])
    for _ in range(5):step(run)
    assert tasks(run)[-1]['failure']['details']['code']=='WORKFLOW_REPAIRS_EXHAUSTED'
    assert len(run.adapter.requests)==3 and not payloads(run,'OUTCOME_PLAN')


def test_repair_denied_by_versioned_policy_never_dispatches_child_model(tmp_path):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    def config(values):
        configure(values)
        policy={'apiVersion':'aep.dev/v1alpha1','kind':'Policy','metadata':{'name':'no-repair','version':'1.0.0'},
            'spec':{'type':'pre-execution-capability','rules':[{'effect':'deny','capabilities':['proposal-repair']}]}}
        values.append(policy)
        for t in values:
            if t['kind']=='Task':t['spec'].setdefault('policies',[]).append({'kind':'Policy',**policy['metadata']})
    run=setup(tmp_path,mutate_resources=config);sequence(run,[bad,data['analysis']])
    step(run);step(run)
    assert len(run.adapter.requests)==1
    assert tasks(run)[-1]['status']=='FAILED'


@pytest.mark.parametrize('effect', ['deny','require-approval'])
def test_malformed_policy_condition_cannot_enable_a_repair(tmp_path,effect):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    def config(values):
        configure(values)
        policy={'apiVersion':'aep.dev/v1alpha1','kind':'Policy','metadata':{'name':'invalid-repair-policy','version':'1.0.0'},
            'spec':{'type':'pre-execution-capability','rules':[{'effect':effect,'capabilities':['proposal-repair'],
                'conditions':{'required':'phase'}}]}}
        values.append(policy)
        for t in values:
            if t['kind']=='Task':t['spec'].setdefault('policies',[]).append({'kind':'Policy',**policy['metadata']})
    run=setup(tmp_path,mutate_resources=config);sequence(run,[bad,data['analysis']])
    step(run);step(run)
    assert len(run.adapter.requests)==1
    assert tasks(run)[-1]['status']=='FAILED'
    assert 'CAPABILITY_POLICY_INVALID' in tasks(run)[-1]['failure']['message']


@pytest.mark.parametrize('stage', ['analyze-issue','build-implementation-plan'])
def test_schema_verifier_is_separate_from_proposal_output_evaluation(tmp_path,stage):
    from aep.verification_capabilities import FAMILIES
    def config(values):
        configure(values)
        verifier={'apiVersion':'aep.dev/v1alpha1','kind':'Evaluation',
            'metadata':{'name':'schema-verifier','version':'1.0.0'},
            'spec':{'type':'schema','inputSchema':{'type':'boolean'},'verification':{
                'name':'schema-verifier','version':'1.0.0','implementationDigest':'sha256:'+'1'*64,
                'assertionFamilies':sorted(FAMILIES),'inputSchema':{'type':'object'},
                'evidenceSchema':{'type':'boolean'},'evidenceMode':'DETERMINISTIC',
                'limitations':['Descriptor only; candidate verification is a separate boundary.']}}}
        values.append(verifier)
        task=next(t for t in values if t['kind']=='Task' and t['metadata']['name']==stage)
        ref={'kind':'Evaluation',**verifier['metadata']}
        task['spec']['evaluations'].append(ref)
        task['spec']['verification']={'evaluationRefs':[ref]}
    run=setup(tmp_path,mutate_resources=config)
    step(run);step(run)
    assert [t['status'] for t in tasks(run)]==['SUCCEEDED','SUCCEEDED']
    assert len(run.adapter.requests)==2
    assert payloads(run,'INTENT_CONTRACT') and payloads(run,'OUTCOME_PLAN')


@pytest.mark.parametrize('field', ['requirements','constraints','literal'])
def test_extra_source_properties_can_be_removed_during_repair(tmp_path,field):
    from test_intent_interpretation import exact_fixture
    data=exact_fixture() if field=='literal' else fixture()
    bad=deepcopy(data['analysis'])
    ref=bad['requirements'][0]['literal']['source'] if field=='literal' else bad[field][0]['sources'][0]
    ref['modelAnnotation']='Invalid extra property'
    run=setup(tmp_path,data=data,mutate_resources=configure)
    sequence(run,[bad,data['analysis']])
    step(run);step(run)
    assert [t['status'] for t in tasks(run)]==['FAILED','SUCCEEDED']
    assert 'INVALID_SCHEMA' in {f['code'] for f in payloads(run,'EVALUATION_REPORT')[0]['summary']['findings']}
    assert payloads(run,'INTENT_CONTRACT')


def test_normalized_source_anchors_still_preserve_valid_obligations():
    from aep.intent_interpretation import request_sources
    from aep.proposal_repair import preserve_obligations
    data=fixture();prior=deepcopy(data['analysis'])
    prior['requirements'][0]['sources'][0]['extra']='Invalid extra property'
    assert preserve_obligations(prior,data['analysis'],request_sources(data['event']))
    removed=deepcopy(data['analysis']);removed['requirements'][0]['sources'].pop(0)
    assert not preserve_obligations(prior,removed,request_sources(data['event']))


def test_unknown_capability_completes_planning_with_unknown_review(tmp_path):
    def config(values):
        configure(values)
        for t in values:
            if t['kind']=='Task':t['spec']['verification']={'evaluationRefs':[]}
    run=setup(tmp_path,mutate_resources=config)
    step(run);step(run)
    report=payloads(run,'EVALUATION_REPORT')[-1]
    assert report['summary']['proposalValid'] and report['summary']['routing']=='REVIEW_REQUIRED'
    assert all(b['status']=='UNKNOWN' and b['reason']=='VERIFIER_UNAVAILABLE' for b in report['verificationResolution']['bindings'])
    assert len(run.adapter.requests)==2
    metadata=next(o for o in run.store.list_by_workflow_execution(run.workflow['id']) if o.get('verificationSummary'))
    assert all(b['verifier'] is None for b in metadata['verificationSummary']['bindings'])


def test_freeform_verification_strategy_remains_unknown_instead_of_blocking_intent(tmp_path):
    data=fixture();data['plan']['coverage'][0]['verificationStrategy']='Unconfigured evidence strategy. '*20
    def config(values):
        configure(values)
        for r in values:
            if r['kind']=='Task':r['spec']['verification']={'evaluationRefs':[]}
    run=setup(tmp_path,data,mutate_resources=config)
    step(run);step(run)
    assert tasks(run)[-1]['status']=='SUCCEEDED'
    assert payloads(run,'EVALUATION_REPORT')[-1]['summary']['routing']=='REVIEW_REQUIRED'


def durable(run,path):
    old=run.store;store=DurableJsonRuntimeObjectStore(path)
    for key,oid in old._deterministic_keys.items():store.create(old.get(oid),deterministic_key=key)
    run.store=store;run.artifacts._runtime_store=store
    for handler in run.handlers.values():handler._runtime_store=store;handler._context_builder._runtime_store=store
    run.scheduler=WorkflowScheduler(store,run.scheduler._executor,clock=lambda:NOW)
    return store


def test_durable_restart_preserves_failed_parent_and_does_not_redispatch(tmp_path):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure);sequence(run,[bad,data['analysis'],data['plan']])
    store=durable(run,tmp_path/'state.json')
    step(run)
    failed=deepcopy(dict(tasks(run)[0]))
    run.store=DurableJsonRuntimeObjectStore(tmp_path/'state.json')
    for handler in run.handlers.values():handler._runtime_store=run.store;handler._context_builder._runtime_store=run.store
    run.artifacts._runtime_store=run.store
    run.scheduler=WorkflowScheduler(run.store,run.scheduler._executor,clock=lambda:NOW)
    step(run);step(run);step(run)
    assert tasks(run)[-1]['status']=='SUCCEEDED'
    assert run.store.get(failed['id'])==failed and len(run.adapter.requests)==3
    assert run.store.get(run.workflow['id'])['budgetConsumption']['workflow']['modelInvocations']==3


@pytest.mark.parametrize('limit,value',[('maxModelInvocations',1),('maxInputTokens',1),('maxOutputTokens',1),('maxCostUsd',0.00000001)])
def test_repair_does_not_reset_execution_budget(tmp_path,limit,value):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    def config(values):
        configure(values)
        for item in values:
            if item['kind'] in {'Workflow','Task'}:item['spec']['budget'][limit]=value
    run=setup(tmp_path,mutate_resources=config);sequence(run,[bad,data['analysis']])
    for _ in range(4):step(run)
    assert len(run.adapter.requests)<=1
    assert not payloads(run,'INTENT_CONTRACT')
    assert tasks(run)[-1]['failure']['class']=='POLICY'


def test_repair_feedback_byte_limit_blocks_before_another_model_call(tmp_path):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    def config(values):
        configure(values)
        for item in values:
            if item['kind']=='Task':item['spec']['proposalRepair']['maxFeedbackBytes']=1024
    run=setup(tmp_path,mutate_resources=config);sequence(run,[bad,data['analysis']])
    step(run);step(run)
    assert len(run.adapter.requests)==1
    assert 'REPAIR_FEEDBACK_LIMIT_EXCEEDED' in tasks(run)[-1]['failure']['message']


def test_elapsed_budget_is_shared_with_repair_attempt(tmp_path):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure);sequence(run,[bad,data['analysis']]);step(run)
    later=lambda:'2026-12-06T00:11:00Z'
    for handler in run.handlers.values():handler._clock=later
    run.scheduler._clock=later
    step(run)
    assert len(run.adapter.requests)==1
    assert tasks(run)[-1]['failure']['class']=='POLICY'


def test_crash_after_claim_never_redispatches_ambiguous_provider_call(tmp_path):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure,propagate_errors=True)
    sequence(run,[bad,data['analysis']]);durable(run,tmp_path/'state.json');step(run)
    original=run.adapter.invoke
    def crash(request):
        original(request)
        raise KeyboardInterrupt('simulated process death after dispatch')
    run.adapter.invoke=crash
    with pytest.raises(KeyboardInterrupt):step(run)
    step(run)
    assert len(run.adapter.requests)==2
    assert tasks(run)[-1]['status']=='RUNNING' and tasks(run)[-1]['dispatchState']=='CLAIMED'
    assert not payloads(run,'INTENT_CONTRACT')


def test_concurrent_reconciliation_claims_one_repair_child(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure)
    sequence(run,[bad,data['analysis'],data['plan']]);durable(run,tmp_path/'state.json');step(run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(step,run) for _ in range(2)]
        for future in futures:future.result()
    step(run);step(run)
    assert len(run.adapter.requests)==3
    assert len(tasks(run))==3
    assert run.store.get(run.workflow['id'])['budgetConsumption']['workflow']['modelInvocations']==3


def test_exact_replay_retains_each_attempt_context_and_separate_ledger(tmp_path):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure);sequence(run,[bad,data['analysis'],data['plan']])
    step(run);step(run);step(run)
    run.store.update_status(run.workflow['id'],'SUCCEEDED',expected_status='RUNNING',updated_at=NOW)
    source=deepcopy(dict(run.store.get(run.workflow['id'])))
    replay=setup(run.root.parent,mutate_resources=configure,replay_from=run)
    sequence(replay,[bad,data['analysis'],data['plan']])
    step(replay);step(replay);step(replay)
    assert [t['status'] for t in tasks(replay)]==['FAILED','SUCCEEDED','SUCCEEDED']
    assert run.store.get(source['id'])==source
    assert replay.store.get(replay.workflow['id'])['budgetConsumption']['workflow']['modelInvocations']==3
    assert replay.workflow['sourceExecutionId']==source['id']


def test_resume_preserves_parent_feedback_and_cannot_reset_repair_count(tmp_path):
    from aep.execution_resume import ExecutionResumeService
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure);sequence(run,[bad,bad,data['analysis']]);step(run)
    prior=deepcopy(dict(tasks(run)[0]))
    run.store.update_status(run.workflow['id'],'FAILED',expected_status='RUNNING',updated_at=NOW,
        changes={'failure':{'class':'RECOVERABLE','message':'Interrupted before the repair wave.','retryable':True}})
    service=ExecutionResumeService(run.store,resources=run.resources,artifact_store=run.artifacts,
        verify_workspace=lambda workflow,tasks:{'repositoryRevision':workflow['repositoryRevision']})
    service.resume(run.workflow['id'],timestamp=NOW)
    step(run);step(run)
    assert len(run.adapter.requests)==2
    assert tasks(run)[-1]['failure']['details']['code']=='STAGE_REPAIRS_EXHAUSTED'
    assert run.store.get(prior['id'])==prior


def test_versioned_fixture_resolves_changed_path_constraint_and_keeps_content_unknown(tmp_path):
    from pathlib import Path
    directory=Path(__file__).parents[1]/'fixtures/proposal-repair'
    data=json.loads((directory/'issue-and-proposals.json').read_text())
    graph=json.loads((directory/'resources.json').read_text())
    run=setup(tmp_path,data,mutate_resources=lambda values:values.__setitem__(slice(None),deepcopy(graph)),workflow_version='2.1.0')
    sequence(run,[data['invalidAnalysis'],data['analysis'],data['plan']])
    step(run);step(run);step(run)
    assert tasks(run)[-1]['status']=='SUCCEEDED'
    report=payloads(run,'EVALUATION_REPORT')[-1]
    assert report['summary']['routing']=='REVIEW_REQUIRED'
    bindings=report['verificationResolution']['bindings']
    assert {b['reason'] for b in bindings}=={'CAPABILITY_RESOLVED','VERIFIER_UNAVAILABLE'}
    assert all(b['status']=='UNKNOWN' for b in bindings)


def test_second_correction_cannot_drop_obligations_missing_from_immediate_parent(tmp_path):
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    erased=deepcopy(data['analysis']);erased['requirements']=[];erased['supplementaryChecks']=[]
    for c in erased['sourceCoverage']:
        if 'REQUIREMENT' in c['roles']:c.update(roles=['CONTEXT'],itemIds=[])
    run=setup(tmp_path,mutate_resources=lambda v:configure(v,stage=2,aggregate=2))
    sequence(run,[bad,erased,erased]);step(run);step(run);step(run)
    assert len(run.adapter.requests)==3
    assert not payloads(run,'INTENT_CONTRACT')
    assert tasks(run)[-1]['failure']['details']['code']=='STAGE_REPAIRS_EXHAUSTED'


@pytest.mark.parametrize('bad',[None,[],{'sourceCoverage':[{'sourceId':'malformed','roles':None}]}])
def test_malformed_structure_cannot_create_obligations_or_leak_source_text(tmp_path,bad):
    data=fixture();run=setup(tmp_path,mutate_resources=configure)
    sequence(run,[bad,data['analysis'],data['plan']]);step(run);step(run);step(run)
    assert tasks(run)[-1]['status']=='SUCCEEDED'
    result=tasks(run)[1]['proposalRepairResult']
    assert 'malformed' not in json.dumps(result)


@pytest.mark.parametrize('transport_first', [False, True])
def test_pre_dispatch_retry_and_semantic_repair_have_separate_counts(tmp_path, transport_first):
    from aep.model_invocation import ModelInvocationError,ModelErrorClass
    from aep.proposal_repair import repair_count
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure,max_attempts=2)
    failure=ModelInvocationError('normalized pre-dispatch failure',classification=ModelErrorClass.RECOVERABLE,
        code='admission_blocked',provider_metadata={'attemptCount':0})
    invalid=ModelResponse(output=bad,usage=ModelUsage(20,20),latency_ms=1)
    adapter=FakeModelAdapter([*([failure,invalid] if transport_first else [invalid,failure]),
        *[ModelResponse(output=o,usage=ModelUsage(20,20),latency_ms=1) for o in (data['analysis'],data['plan'])]])
    run.adapter=adapter
    for h in run.handlers.values():h._model_adapter=adapter
    for _ in range(5):step(run)
    assert tasks(run)[-1]['status']=='SUCCEEDED'
    assert len(adapter.requests)==4
    assert repair_count(run.store.list_by_workflow_execution(run.workflow['id']))==1


def test_semantic_repair_does_not_reset_exhausted_transport_retries(tmp_path):
    from aep.model_invocation import ModelInvocationError,ModelErrorClass
    from aep.dogfood_runtime import _has_in_flight_tasks
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure,max_attempts=2)
    failure=ModelInvocationError('pre-dispatch failure',classification=ModelErrorClass.RECOVERABLE,
        code='admission_blocked',provider_metadata={'attemptCount':0})
    adapter=FakeModelAdapter([ModelResponse(output=bad,usage=ModelUsage(20,20),latency_ms=1),failure,failure])
    for h in run.handlers.values():h._model_adapter=adapter
    step(run);step(run)
    records=tasks(run)
    assert _has_in_flight_tasks([records[-1]],max_attempts=2,records=records)
    for _ in range(4):step(run)
    records=tasks(run)
    assert len(adapter.requests)==3 and records[-1]['attempt']==3
    assert not _has_in_flight_tasks([records[-1]],max_attempts=2,records=records)


def test_mistyped_exact_literal_is_repaired_without_changing_its_source(tmp_path):
    from test_intent_interpretation import exact_fixture
    from aep.proposal_repair import preserve_obligations
    data=exact_fixture();bad=deepcopy(data['analysis'])
    bad['requirements'][0]['literal']['value']='Hello, repaly!'
    run=setup(tmp_path,data=data,mutate_resources=configure)
    sequence(run,[bad,data['analysis']])
    step(run);step(run)
    assert [t['status'] for t in tasks(run)]==['FAILED','SUCCEEDED']
    assert 'LITERAL_BINDING_MISMATCH' in {f['code'] for f in payloads(run,'EVALUATION_REPORT')[0]['summary']['findings']}
    literal=payloads(run,'INTENT_CONTRACT')[0]['requirements'][0]['literal']
    assert literal['value']=='Hello, replay!'
    assert literal['source']==bad['requirements'][0]['literal']['source']
    for prior in (bad,data['analysis']):
        weakened=deepcopy(data['analysis']);weakened['requirements'][0]['literal']=None
        assert not preserve_obligations(prior,weakened)
        moved=deepcopy(data['analysis']);moved['requirements'][0]['literal']['source']['start']+=1
        assert not preserve_obligations(prior,moved)


def test_ambiguous_transport_usage_blocks_instead_of_spending_repair_budget(tmp_path):
    from aep.model_invocation import ModelInvocationError,ModelErrorClass
    from aep.proposal_repair import repair_count
    data=fixture();run=setup(tmp_path,mutate_resources=configure,max_attempts=2)
    adapter=FakeModelAdapter([ModelInvocationError('normalized dispatched failure',classification=ModelErrorClass.RECOVERABLE,
        code='timeout',provider_metadata={'attemptCount':1})])
    for h in run.handlers.values():h._model_adapter=adapter
    step(run);step(run)
    assert len(adapter.requests)==1
    assert tasks(run)[-1]['failure']['class']=='POLICY'
    assert repair_count(run.store.list_by_workflow_execution(run.workflow['id']))==0
    assert not payloads(run,'INTENT_CONTRACT')


def test_repair_uses_pinned_model_selection_and_existing_budget_ledger(tmp_path):
    def config(values):
        configure(values)
        model=next(r for r in values if r['kind']=='Model')
        model['spec']['pricing'].update(source='fixture-pricing',effectiveAt=NOW)
        ref={'kind':'ModelSelectionPolicy','name':'fixture-selection','version':'1.0.0'}
        values.append({'apiVersion':'aep.dev/v1alpha1','kind':'ModelSelectionPolicy','metadata':{'name':ref['name'],'version':ref['version']},
            'spec':{'strategy':'DECLARED_ORDER','candidates':[{'kind':'Model',**model['metadata']}]}})
        for agent in values:
            if agent['kind']=='Agent':agent['spec']['modelSelectionRef']=ref
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=config);sequence(run,[bad,data['analysis'],data['plan']])
    step(run);step(run);step(run)
    assert tasks(run)[-1]['status']=='SUCCEEDED'
    decisions=[o for o in run.store.list_by_workflow_execution(run.workflow['id']) if o.get('kind')=='ModelSelectionDecision']
    assert len(decisions)==3
    assert len({json.dumps(d['selectedModelRef'],sort_keys=True) for d in decisions})==1
    assert run.store.get(run.workflow['id'])['budgetConsumption']['workflow']['modelInvocations']==3


def test_missing_workflow_repair_configuration_is_not_a_retryable_proposal(tmp_path):
    from aep.intent_contracts import IntentContractError
    def config(values):
        configure(values)
        next(r for r in values if r['kind']=='Workflow')['spec'].pop('proposalRepair')
    with pytest.raises(IntentContractError,match='PROPOSAL_REPAIR_CONFIGURATION_INVALID'):
        setup(tmp_path,mutate_resources=config)


def test_guard_preserves_distinct_same_source_obligations_literals_and_scope():
    from aep.proposal_repair import preserve_obligations
    data=fixture()['analysis'];twice=deepcopy(data)
    second=deepcopy(twice['requirements'][0]);second['localId']='another-obligation';twice['requirements'].append(second)
    assert not preserve_obligations(twice,data)
    changed=deepcopy(data);changed['constraints'][0]['paths'].append('src/other.py')
    assert not preserve_obligations(data,changed)
    exact=deepcopy(data);exact['requirements'][0]['literal']={'mode':'EXACT_BYTES','value':'required','source':deepcopy(data['requirements'][0]['sources'][0])}
    assert not preserve_obligations(exact,data)


@pytest.mark.parametrize('field',['requirements','constraints'])
def test_identical_duplicate_declaration_can_be_removed_during_repair(tmp_path,field):
    data=fixture();bad=deepcopy(data['analysis'])
    bad[field].append(deepcopy(bad[field][0]))
    run=setup(tmp_path,mutate_resources=configure)
    sequence(run,[bad,data['analysis'],data['plan']])
    step(run);step(run);step(run)
    assert [t['status'] for t in tasks(run)]==['FAILED','SUCCEEDED','SUCCEEDED']
    assert 'DUPLICATE_IDENTITY' in {f['code'] for f in payloads(run,'EVALUATION_REPORT')[0]['summary']['findings']}
    assert payloads(run,'OUTCOME_PLAN')


def test_nonidentical_declarations_with_same_identity_cannot_be_collapsed():
    from aep.proposal_repair import preserve_obligations
    from aep.intent_interpretation import request_sources
    data=fixture();prior=deepcopy(data['analysis'])
    another=deepcopy(prior['requirements'][0]);another['description']='A separate requested outcome'
    prior['requirements'].append(another)
    assert not preserve_obligations(prior,data['analysis'],request_sources(data['event']))


@pytest.mark.parametrize('weaken',[False,True])
def test_null_exact_literal_preserves_its_source_backed_bytes(tmp_path,weaken):
    from test_intent_interpretation import exact_fixture
    data=exact_fixture();bad=deepcopy(data['analysis'])
    bad['requirements'][0]['literal']['value']=None
    correction=deepcopy(data['analysis'])
    if weaken:
        correction['requirements'][0]['literal']={'mode':'OUTCOME','value':None,'source':None}
    run=setup(tmp_path,data=data,mutate_resources=configure)
    sequence(run,[bad,correction])
    step(run);step(run)
    assert tasks(run)[0]['failure']['details']['code']=='PROPOSAL_REPAIR'
    assert tasks(run)[1]['status']==('FAILED' if weaken else 'SUCCEEDED')
    if weaken:
        assert not payloads(run,'INTENT_CONTRACT')
        assert 'UNOWNED_CRITERION' in {f['code'] for f in payloads(run,'EVALUATION_REPORT')[-1]['summary']['findings']}
    else:
        assert payloads(run,'INTENT_CONTRACT')[0]['requirements'][0]['literal']['value']=='Hello, replay!'


def test_nonexistent_source_coverage_can_be_removed_during_repair(tmp_path):
    data=fixture();bad=deepcopy(data['analysis'])
    invented=deepcopy(bad['sourceCoverage'][0])
    invented.update(sourceId='nonexistent-source',roles=['REQUIREMENT'],itemIds=[])
    bad['sourceCoverage'].append(invented)
    run=setup(tmp_path,mutate_resources=configure)
    sequence(run,[bad,data['analysis'],data['plan']])
    step(run);step(run);step(run)
    assert [t['status'] for t in tasks(run)]==['FAILED','SUCCEEDED','SUCCEEDED']
    assert payloads(run,'OUTCOME_PLAN')


@pytest.mark.parametrize('repair',[False,True])
def test_v2_dependency_order_is_enforced_with_or_without_repair(tmp_path,repair):
    from aep.task_dag import InvalidWorkflowGraphError
    def config(values):
        if repair:configure(values)
        workflow=next(r for r in values if r['kind']=='Workflow')
        workflow['spec']['tasks'][1]['dependsOn']=[]
    with pytest.raises(InvalidWorkflowGraphError,match='AnalyzeIssue -> BuildImplementationPlan'):
        setup(tmp_path,mutate_resources=config)


def test_existing_v2_configuration_keeps_its_failure_message_and_class(tmp_path):
    data=fixture();data['analysis']['sourceCoverage'][0]['itemIds']=[]
    run=setup(tmp_path,data);step(run)
    failure=tasks(run)[0]['failure']
    assert failure['class']=='EVALUATION'
    assert 'UNOWNED_CRITERION' in failure['message']
    assert len(tasks(run))==1 and len(run.adapter.requests)==1


def test_resume_after_pre_dispatch_failure_retains_earlier_repair_obligations(tmp_path):
    from aep.execution_resume import ExecutionResumeService
    from aep.model_invocation import ModelInvocationError,ModelErrorClass
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure)
    adapter=FakeModelAdapter([ModelResponse(output=bad,usage=ModelUsage(20,20),latency_ms=1),
        ModelInvocationError('pre-dispatch failure',classification=ModelErrorClass.RECOVERABLE,code='admission_blocked',provider_metadata={'attemptCount':0}),
        *[ModelResponse(output=o,usage=ModelUsage(20,20),latency_ms=1) for o in (data['analysis'],data['plan'])]])
    for h in run.handlers.values():h._model_adapter=adapter
    step(run);step(run)
    run.store.update_status(run.workflow['id'],'FAILED',expected_status='RUNNING',updated_at=NOW,
        changes={'failure':{'class':'RECOVERABLE','message':'Paused pre-dispatch.','retryable':True}})
    ExecutionResumeService(run.store,resources=run.resources,artifact_store=run.artifacts,
        verify_workspace=lambda w,t:{'repositoryRevision':w['repositoryRevision']}).resume(run.workflow['id'],timestamp=NOW)
    step(run);step(run)
    assert tasks(run)[-1]['status']=='SUCCEEDED'
    resumed=tasks(run)[2];package=run.store.get(resumed['contextPackageId'])
    feedback=next(e['content']['proposalRepair'] for e in package['elements'] if 'proposalRepair' in e.get('content',{}))
    assert feedback['parentTaskExecutionId']==tasks(run)[1]['id']
    assert feedback['feedbackTaskExecutionId']==tasks(run)[0]['id']
    assert feedback['priorProposal']==bad


def test_resume_cancels_undispatched_child_without_losing_original_feedback(tmp_path):
    from aep.execution_resume import ExecutionResumeService
    data=fixture();bad=deepcopy(data['analysis']);bad['sourceCoverage'].pop()
    run=setup(tmp_path,mutate_resources=configure,propagate_errors=True)
    sequence(run,[bad,data['analysis'],data['plan']]);durable(run,tmp_path/'state.json');step(run)
    claim=run.store.claim_task_dispatch
    def interrupted(*args,**kwargs):raise KeyboardInterrupt('crash before dispatch claim')
    run.store.claim_task_dispatch=interrupted
    with pytest.raises(KeyboardInterrupt):step(run)
    run.store.claim_task_dispatch=claim
    assert tasks(run)[-1]['dispatchState']=='PENDING'
    ExecutionResumeService(run.store,resources=run.resources,artifact_store=run.artifacts,
        verify_workspace=lambda w,t:{'repositoryRevision':w['repositoryRevision']}).resume(run.workflow['id'],from_task='analyze-issue',timestamp=NOW)
    step(run);step(run)
    assert tasks(run)[1]['status']=='CANCELLED'
    assert tasks(run)[-1]['status']=='SUCCEEDED'
    assert len(run.adapter.requests)==3
    package=run.store.get(tasks(run)[2]['contextPackageId'])
    feedback=next(e['content']['proposalRepair'] for e in package['elements'] if 'proposalRepair' in e.get('content',{}))
    assert feedback['priorProposal']==bad
