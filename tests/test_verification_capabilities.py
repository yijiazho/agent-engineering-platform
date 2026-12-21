"""Capability bindings authorize no effects and never turn opinions into proof."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from aep.intent_contracts import IntentContractError
from aep.resource_loader import Resource, ResourceCollection, ResourceRef
from aep.verification_capabilities import FAMILIES, VerificationCapabilities, VerificationIdentity


def resource(kind,name,spec,version='1.0.0'):
    return Resource(ResourceRef(kind,name,version),Path(name+'.json'),
        {'apiVersion':'aep.dev/v1alpha1','kind':kind,'metadata':{'name':name,'version':version},'spec':spec},())


def configured(family='TEXT_PRESENT', *, version='1.0.0', policy=None):
    evaluation=resource('Evaluation','fixture-verifier',{'type':'schema','verification':{
        'name':'fixture-verifier','version':version,'implementationDigest':'sha256:'+'1'*64,
        'assertionFamilies':[family],'evidenceMode':'SEMANTIC' if family=='SEMANTIC_ASSESSMENT' else 'DETERMINISTIC',
        'inputSchema':{'type':'object'},'evidenceSchema':{'type':'boolean'},
        'limitations':['Fixture descriptor only. Candidate verifier execution is a separate boundary.']}},version)
    ref={'kind':'Evaluation','name':evaluation.name,'version':evaluation.version}
    task=resource('Task','build-implementation-plan',{'evaluations':[ref],'verification':{'evaluationRefs':[ref]}})
    values=[task,evaluation]
    if policy:
        p=resource('Policy','verify-policy',{'type':'pre-execution-capability','rules':[policy]})
        task.data['spec']['policies']=[{'kind':'Policy','name':p.name,'version':p.version}];values.append(p)
    registry=VerificationCapabilities(ResourceCollection(task,tuple(values)),task)
    identity=VerificationIdentity('sha256:'+'a'*64,'sha256:'+'b'*64,'sha256:'+'c'*64)
    proposal={'obligationId':'requirement-1','family':family,'verifier':'fixture-verifier:'+version,'assertion':{'expected':'value'}}
    return registry,identity,proposal


def binding(registry,identity,proposal):
    return registry.resolve(obligations={'requirement-1'},proposal=proposal,identity=identity)


def evidence(b,*,outcome='PASS'):
    return {**{k:b[k] for k in ('intentDigest','candidateDigest','environmentDigest','assertionDigest','verifierConfigurationDigest')},
        'bindingId':b['id'],'executionStatus':'SUCCEEDED','result':True,'outcome':outcome}


@pytest.mark.parametrize('family',sorted(FAMILIES))
def test_all_families_have_deterministic_versioned_resolution_without_natural_language_matching(family):
    r,i,p=configured(family);b=binding(r,i,p)
    assert b==binding(r,i,p)
    assert b['reason']=='CAPABILITY_RESOLVED' and b['status']=='UNKNOWN'
    assert r.check_evidence(b,None,identity=i)=={'status':'UNKNOWN','reason':'EVIDENCE_MISSING'}


def test_unknown_verifier_preserves_requirement_as_unknown():
    r,i,p=configured();p['verifier']='unknown:1.0.0';b=binding(r,i,p)
    assert b['obligationId']=='requirement-1' and b['reason']=='VERIFIER_UNAVAILABLE'
    assert r.check_evidence(b,None,identity=i)=={'status':'UNKNOWN','reason':'VERIFIER_UNAVAILABLE'}


def test_unknown_requirement_and_supplementary_check_cannot_become_an_obligation():
    r,i,p=configured()
    for unknown in ('invented','check-1'):
        p['obligationId']=unknown
        with pytest.raises(IntentContractError,match='UNKNOWN_CRITERION_ID'):binding(r,i,p)


def test_path_constraints_cannot_be_verified_by_text_or_whitespace_capability():
    r,i,p=configured();p['family']='CHANGED_PATHS';b=binding(r,i,p)
    assert b['reason']=='INCOMPATIBLE_CAPABILITY'


@pytest.mark.parametrize('verifier', ['fixture-verifier:1.0.0', 'unknown:1.0.0', None])
def test_unsupported_semantic_goal_is_expressible_without_fabricated_pass(verifier):
    r,i,p=configured();p.update(family='ARBITRARY_BEHAVIOR',verifier=verifier);b=binding(r,i,p)
    assert b['status']=='UNKNOWN' and b['reason']=='UNSUPPORTED_ASSERTION'
    for result in (None,evidence(b)):
        assert r.check_evidence(b,result,identity=i)=={'status':'UNKNOWN','reason':'UNSUPPORTED_ASSERTION'}


@pytest.mark.parametrize('field,value', [('reason','CAPABILITY_RESOLVED'),('descriptor',{}),
    ('evaluationRef',{}),('verifierConfigurationDigest','sha256:'+'0'*64),('family','TEXT_PRESENT')])
def test_unsupported_binding_cannot_forge_resolution_even_with_recomputed_id(field,value):
    from aep.intent_contracts import content_digest
    r,i,p=configured();p['family']='ARBITRARY_BEHAVIOR';b=binding(r,i,p)
    b[field]=value
    b['id']='verification-binding-'+content_digest({k:v for k,v in b.items() if k!='id'})[7:31]
    with pytest.raises(IntentContractError,match='FORGED_VERIFICATION_BINDING'):
        r.check_evidence(b,None,identity=i)


def test_capability_version_and_configuration_are_bound():
    r,i,p=configured();a=binding(r,i,p)
    other,j,q=configured(version='2.0.0');b=binding(other,j,q)
    assert a['id']!=b['id'] and a['configurationDigest']!=b['configurationDigest']
    with pytest.raises(IntentContractError,match='CAPABILITY_CONFIGURATION_MISMATCH'):
        other.check_evidence(a,evidence(a),identity=i)


@pytest.mark.parametrize('field',['intentDigest','candidateDigest','environmentDigest','assertionDigest','bindingId','verifierConfigurationDigest'])
def test_stale_or_forged_evidence_is_rejected(field):
    r,i,p=configured();b=binding(r,i,p);e=evidence(b);e[field]='stale'
    with pytest.raises(IntentContractError,match='EVIDENCE_BINDING_MISMATCH'):r.check_evidence(b,e,identity=i)


def test_missing_evidence_execution_failure_and_requirement_failure_are_distinct():
    r,i,p=configured();b=binding(r,i,p);e=evidence(b,outcome='FAIL')
    assert r.check_evidence(b,e,identity=i)['status']=='FAIL'
    e['executionStatus']='FAILED'
    e.pop('result')
    assert r.check_evidence(b,e,identity=i)=={'status':'UNKNOWN','reason':'VERIFIER_EXECUTION_FAILED'}
    assert r.check_evidence(b,None,identity=i)['reason']=='EVIDENCE_MISSING'


def test_model_opinion_cannot_be_deterministic_pass():
    r,i,p=configured('SEMANTIC_ASSESSMENT');b=binding(r,i,p);e=evidence(b)
    with pytest.raises(IntentContractError,match='SEMANTIC_REVIEW_BINDING_MISSING'):r.check_evidence(b,e,identity=i)
    e['reviewer']={'modelRef':{'kind':'Model','name':'reviewer','version':'1.0.0'},
        'promptRef':{'kind':'Prompt','name':'review','version':'1.0.0'},
        'evidenceAddresses':['sha256:'+'d'*64],'uncertainty':'A model opinion is not deterministic proof.','confidence':1}
    assert r.check_evidence(b,e,identity=i)=={'status':'UNKNOWN','reason':'SEMANTIC_REVIEW_REQUIRED'}


@pytest.mark.parametrize('effect',['deny','require-approval'])
def test_policy_cannot_be_bypassed_by_an_agent_proposal(effect):
    r,i,p=configured(policy={'effect':effect,'capabilities':['verify:fixture-verifier:1.0.0']})
    with pytest.raises(IntentContractError,match='POLICY_DENIED'):binding(r,i,p)


@pytest.mark.parametrize('effect',['deny','require-approval'])
@pytest.mark.parametrize('conditions',[{'required':'phase'},{'type':'not-a-type'},{'properties':[]}])
def test_malformed_policy_condition_is_rejected_before_matching(effect,conditions):
    r,i,p=configured(policy={'effect':effect,'capabilities':['verify:fixture-verifier:1.0.0'],
        'conditions':conditions})
    with pytest.raises(IntentContractError,match='CAPABILITY_POLICY_INVALID'):binding(r,i,p)


def test_pre_candidate_binding_cannot_be_reused_as_proof():
    r,i,p=configured();i=replace(i,candidate_digest=None,environment_digest=None);b=binding(r,i,p)
    assert r.check_evidence(b,evidence(b),identity=i)=={'status':'UNKNOWN','reason':'PRE_CANDIDATE'}


def test_unrelated_reviewer_result_cannot_change_binding_to_pass():
    r,i,p=configured();b=binding(r,i,p);b['status']='PASS'
    with pytest.raises(IntentContractError,match='FORGED_VERIFICATION_BINDING'):r.check_evidence(b,evidence(b),identity=i)


def test_unavailable_schema_reference_is_a_configuration_error_without_remote_retrieval():
    r,i,p=configured()
    # An unresolved local reference proves fail-closed behavior without network.
    r.entries[p['verifier']]['descriptor']['inputSchema']={'$ref':'#/$defs/missing'}
    with pytest.raises(IntentContractError,match='CAPABILITY_SCHEMA_UNAVAILABLE'):binding(r,i,p)
