"""Self-hosted semantic composition against a persistent fixture index."""
from dataclasses import replace
from pathlib import Path
import json

import pytest

from aep.context_builder import ContextBuilder, RequiredContextError
from aep.embedding_provider import EmbeddingError
from aep.generated_artifact_store import InMemoryGeneratedArtifactStore
from aep.model_rate_limits import ProcessLocalModelAdmissionCoordinator
from aep.repository_knowledge import InMemoryRepositoryKnowledgeProvider
from aep.resource_loader import Resource, ResourceRef
from aep.runtime_store import InMemoryRuntimeObjectStore
from aep.semantic_index import LocalSemanticIndex
from aep.semantic_runtime import compose_semantic_context
from test_context_builder import task, task_execution, workflow_execution, event, CREATED_AT
from test_hybrid_retrieval import policy
from test_semantic_index import setup, build, Provider, KNOWLEDGE


def configured(setup, tmp_path, *, build_index=True):
    root, resources, snapshot, _ = setup
    index = LocalSemanticIndex(tmp_path / "state/semantic/repository.sqlite")
    data = task("analyze", ["candidate-files"])
    selected = policy()
    selected.pop("generationId")
    selected.update(version="2", generationSelection="EXECUTION_REVISION")
    data["spec"].update(hybridRetrieval=selected,
        agentRef={"kind": "Agent", "name": "analyze", "version": "1.0.0"},
        knowledgeBases=[{"kind": KNOWLEDGE.kind, "name": KNOWLEDGE.name, "version": KNOWLEDGE.version}])
    task_resource = Resource(ResourceRef("Task", "analyze", "1.0.0"), Path("task.json"), data, ())
    agent = Resource(ResourceRef("Agent", "analyze", "1.0.0"), Path("agent.json"),
        {"kind": "Agent", "metadata": {"name": "analyze", "version": "1.0.0"}, "spec": {}}, ())
    resources = replace(resources, resources=resources.resources + (task_resource, agent))
    if build_index:
        build((root, resources, snapshot, index))
    workflow, execution = workflow_execution(), task_execution(data)
    workflow.update(repositoryRevision=snapshot.repository_revision, knowledgeGraphVersion=snapshot.snapshot_version)
    execution["provenance"]["repositoryRevision"] = snapshot.repository_revision
    store = InMemoryRuntimeObjectStore()
    store.create(workflow, deterministic_key="workflow")
    store.create(execution, deterministic_key="execution")
    provider = Provider()
    class Models:
        def embedding_runtime(self, model):
            return provider, ProcessLocalModelAdmissionCoordinator(
                requests_per_minute=100000, tokens_per_minute=100000000)
    knowledge, runtime = compose_semantic_context(resources=resources, tasks=[task_resource],
        snapshot=snapshot, knowledge=InMemoryRepositoryKnowledgeProvider(snapshot),
        runtime_store=store, state_root=tmp_path / "state", models=Models(), source_reader=None)
    return data, workflow, execution, provider, knowledge, runtime, index, store


def test_persistent_index_is_wired_into_real_context_builder(setup, tmp_path):
    data, workflow, execution, provider, knowledge, runtime, index, store = configured(setup, tmp_path)
    builder = ContextBuilder(repository_knowledge=knowledge, hybrid_retriever=runtime,
        artifact_store=InMemoryGeneratedArtifactStore(), runtime_store=store)
    issue = event()
    issue["issue"].update(title="session", body="recover")
    package = builder.build(task=data, task_execution=execution, workflow_execution=workflow,
        event=issue, created_at=CREATED_AT,
        knowledge_bases=[setup[1].get(KNOWLEDGE)])
    candidates = [e["content"]["hybridCandidate"] for e in package["elements"]
                  if "hybridCandidate" in e["content"]]
    assert any(c["path"] == "src/session.py" for c in candidates)
    queries = [q for q in LocalSemanticIndex(index.path).inspect() if q["kind"] == "SemanticQuery"]
    assert len(queries) == 1 and queries[0]["mode"] == "HYBRID"
    assert queries[0]["indexBinding"]["generationId"]
    assert queries[0]["policy"]["generationSelection"] == "EXECUTION_REVISION"
    assert len(provider.calls) == 1
    assert store.get(workflow["id"])["budgetConsumption"]["workflow"]["modelInvocations"] == 1


@pytest.mark.parametrize("problem", ["missing", "revision", "snapshot", "configuration"])
def test_no_implicit_build_or_provider_call_for_missing_exact_generation(setup, tmp_path, problem):
    data, workflow, execution, provider, knowledge, runtime, index, store = configured(
        setup, tmp_path, build_index=problem != "missing")
    if problem == "revision":
        workflow["repositoryRevision"] = "b" * 40
    if problem == "snapshot":
        workflow["knowledgeGraphVersion"] = "wrong-snapshot"
    if problem == "configuration":
        setup[1].get(KNOWLEDGE).data["spec"]["indexing"]["semantic"]["batchSize"] = 8
    with pytest.raises(EmbeddingError, match="GENERATION_UNAVAILABLE"):
        runtime.retrieve(knowledge=knowledge, task=data, workflow=workflow,
                         execution=execution, event={}, terms=())
    assert not provider.calls
    assert "budgetConsumption" not in store.get(workflow["id"])


def test_ambiguous_matching_generations_are_not_selected_or_built(setup, tmp_path):
    data, workflow, execution, provider, knowledge, runtime, index, _ = configured(setup, tmp_path)
    with index._db() as db:
        body = json.loads(db.execute("SELECT body FROM generations").fetchone()[0])
        body["id"] = "duplicate-generation"
        db.execute("INSERT INTO generations VALUES(?,?,1)", (body["id"], json.dumps(body)))
    with pytest.raises(EmbeddingError, match="INDEX_AMBIGUOUS"):
        runtime.retrieve(knowledge=knowledge, task=data, workflow=workflow,
                         execution=execution, event={}, terms=())
    assert not provider.calls


def test_embedding_runtime_uses_the_existing_provider_quota_owner():
    from aep.model_invocation import ModelConfiguration
    from aep.model_providers import ModelAdapterRegistry
    from aep.openai_model_provider import OpenAIModelAdapter, OpenAIProviderConfig
    from aep.model_provider_runtime import ProviderHttpResponse
    class Transport:
        def request(self, **request):
            self.requested = request
            return ProviderHttpResponse(status=200, headers={}, body=json.dumps(
                {"data": [{"index": 0, "embedding": [1]}]}).encode())
    transport = Transport()
    adapter = OpenAIModelAdapter(OpenAIProviderConfig("fixture-secret", "https://example.invalid/v1"), transport=transport)
    model = {"kind": "Model", "metadata": {"name": "embedding", "version": "1.0.0"}, "spec": {
        "provider": "openai", "model": "embedding", "timeoutMs": 1000,
        "rateLimitPolicy": {"requestsPerMinute": 10, "tokensPerMinute": 1000}}}
    provider, coordinator = ModelAdapterRegistry({"openai": adapter}).embedding_runtime(model)
    expected = adapter.admission_coordinator(ModelConfiguration(
        model_ref={"kind": "Model", "name": "embedding", "version": "1.0.0"}, provider="openai",
        model="embedding", rate_limit_policy=model["spec"]["rateLimitPolicy"]))
    assert coordinator is expected
    assert provider.api_url == "https://example.invalid/v1"
    assert "fixture-secret" not in repr(provider)
    assert provider.embed(model=model, inputs=("query",), dimensions=1, timeout_ms=1000).vectors == ((0, (1,)),)
    assert transport.requested["url"] == "https://example.invalid/v1/embeddings"


def test_explicit_build_uses_secret_file_and_pinned_runtime_configuration(setup, tmp_path, monkeypatch):
    from aep.semantic_index import build_from_repository
    from aep.openai_model_provider import OpenAIModelAdapter
    root, _, snapshot, _ = setup
    secret = tmp_path / "credential"
    secret.write_text("fixture-secret", encoding="utf-8")
    monkeypatch.setenv("AEP_OPENAI_API_KEY_FILE", str(secret))
    monkeypatch.setenv("AEP_STATE_ROOT", str(tmp_path / "state"))
    provider = Provider()
    monkeypatch.setattr(OpenAIModelAdapter, "embedding_provider", lambda self: provider)
    result = build_from_repository(index_file=tmp_path / "state/semantic/repository.sqlite",
        root=root, revision=snapshot.repository_revision, knowledge="semantic-repository:1.0.0", api_key="")
    assert result["status"] == "SUCCEEDED", result
    assert result["snapshot"] == snapshot.snapshot_version
    assert provider.calls


def test_missing_generation_is_a_classified_context_failure(setup, tmp_path):
    data, workflow, execution, provider, knowledge, runtime, _, store = configured(setup, tmp_path, build_index=False)
    builder = ContextBuilder(repository_knowledge=knowledge, hybrid_retriever=runtime,
        artifact_store=InMemoryGeneratedArtifactStore(), runtime_store=store)
    with pytest.raises(RequiredContextError, match="HYBRID_GENERATION_UNAVAILABLE"):
        builder.build(task=data, task_execution=execution, workflow_execution=workflow,
                      event=event(), created_at=CREATED_AT, knowledge_bases=[setup[1].get(KNOWLEDGE)])
    assert not provider.calls


def test_lexical_tasks_do_not_open_sqlite_or_require_embedding_credentials(setup, tmp_path):
    _, resources, snapshot, _ = setup
    knowledge = InMemoryRepositoryKnowledgeProvider(snapshot)
    result, runtime = compose_semantic_context(resources=resources, tasks=[], snapshot=snapshot,
        knowledge=knowledge, runtime_store=None, state_root=tmp_path / "unused", models=None, source_reader=None)
    assert result is knowledge and runtime is None
    assert not (tmp_path / "unused").exists()


def test_oversized_unindexed_lexical_candidate_is_a_recorded_omission(setup, tmp_path):
    from test_semantic_index import write, commit
    from aep.repository_knowledge import MvpRepositoryScanner
    from aep.dogfood_runtime import _pinned_workspace_reader
    root, resources, _, old_index = setup
    write(root, ".ai/agents/semantic.yaml", "x" * 38513)
    revision = commit(root)
    snapshot = MvpRepositoryScanner().scan(root, revision=revision)
    data, workflow, execution, provider, knowledge, runtime, _, _ = configured(
        (root, resources, snapshot, old_index), tmp_path)
    data["spec"]["hybridRetrieval"]["maxBytes"] = 12000
    runtime._retrievers[("analyze", "1.0.0")].source_reader = _pinned_workspace_reader(root, revision)
    report = runtime.retrieve(knowledge=knowledge, task=data, workflow=workflow,
        execution=execution, event={"issue": {"title": "Improve semantic retrieval", "body": ""}}, terms=("semantic",))
    assert report["mode"] == "HYBRID" and provider.calls
    assert {"path": ".ai/agents/semantic.yaml", "startLine": 1,
            "reason": "LEXICAL_SOURCE_SIZE_LIMIT"} in report["outcomes"]
    assert all(c["path"] != ".ai/agents/semantic.yaml" for c in report["candidates"])


def test_build_scanner_ignores_unrelated_relationship_tasks(setup):
    from aep.semantic_index import scanner_for_workflow
    from aep.repository_knowledge import scanner_for_tasks
    from test_repository_relationships import CONFIG
    root, resources, snapshot, _ = setup
    ordinary = Resource(ResourceRef("Task", "ordinary", "1.0.0"), Path("ordinary.json"),
        {"spec": {"requiredContext": []}}, ())
    unrelated = Resource(ResourceRef("Task", "unrelated", "1.0.0"), Path("unrelated.json"),
        {"spec": {"requiredContext": ["repository-relationships"], "relationshipRetrieval": CONFIG}}, ())
    workflow = Resource(ResourceRef("Workflow", "target", "1.0.0"), Path("workflow.json"),
        {"spec": {"tasks": [{"taskRef": {"kind": "Task", "name": "ordinary", "version": "1.0.0"}}]}}, ())
    resources = replace(resources, resources=resources.resources + (ordinary, unrelated, workflow))
    actual = scanner_for_workflow(resources, "target:1.0.0").scan(root, revision=snapshot.repository_revision)
    assert actual.snapshot_version == snapshot.snapshot_version
    assert scanner_for_tasks((ordinary, unrelated)).scan(root, revision=snapshot.repository_revision).snapshot_version != actual.snapshot_version
    assert scanner_for_workflow(resources).scan(root, revision=snapshot.repository_revision).snapshot_version == actual.snapshot_version
    second = replace(workflow, ref=ResourceRef("Workflow", "other", "1.0.0"))
    multiple = replace(resources, resources=resources.resources + (second,))
    with pytest.raises(EmbeddingError, match="WORKFLOW_REQUIRED"):
        scanner_for_workflow(multiple)


def test_non_size_source_errors_remain_failures(setup, tmp_path):
    from aep.planning_evidence import PlanningEvidenceInspectionError
    from test_semantic_index import write, commit
    from aep.repository_knowledge import MvpRepositoryScanner
    root, resources, _, old_index = setup
    write(root, ".ai/semantic.txt", "small unindexed file")
    revision = commit(root)
    snapshot = MvpRepositoryScanner().scan(root, revision=revision)
    data, workflow, execution, provider, knowledge, runtime, _, _ = configured(
        (root, resources, snapshot, old_index), tmp_path)
    class Reader:
        def inspect(self, path, *args, **kwargs):
            raise PlanningEvidenceInspectionError("REVISION_MISMATCH", path=path)
    runtime._retrievers[("analyze", "1.0.0")].source_reader = Reader()
    with pytest.raises(EmbeddingError, match="QUERY_FAILURE"):
        runtime.retrieve(knowledge=knowledge, task=data, workflow=workflow,
            execution=execution, event={}, terms=("semantic",))
    assert not provider.calls


def test_scheduled_analysis_and_planning_share_budget_with_semantic_query(tmp_path):
    from test_intent_interpretation import setup as workflow_setup
    from test_intent_planning import step, payloads
    from test_semantic_index import FIXTURES
    from aep.dogfood_runtime import _pinned_workspace_reader
    def opt_in(values):
        knowledge = json.loads((FIXTURES / "knowledgebase.json").read_text())
        knowledge["spec"]["sources"] = [{"type": "docs", "path": "README.md"}]
        knowledge["spec"]["indexing"]["semantic"]["egress"]["repository"] = "github:example/widgets"
        values.extend([knowledge, json.loads((FIXTURES / "model.json").read_text())])
        analyze = next(r for r in values if r["kind"] == "Task" and r["metadata"]["name"] == "analyze-issue")
        analyze["spec"]["requiredContext"].append("candidate-files")
        selected = policy()
        selected.pop("generationId")
        selected.update(version="2", generationSelection="EXECUTION_REVISION")
        selected["disclosure"]["repository"] = "github:example/widgets"
        analyze["spec"].update(hybridRetrieval=selected, knowledgeBases=[
            {"kind": "KnowledgeBase", "name": KNOWLEDGE.name, "version": KNOWLEDGE.version}])
    run = workflow_setup(tmp_path, mutate_resources=opt_in, duplicate=True)
    index = LocalSemanticIndex(tmp_path / "state/semantic/repository.sqlite")
    provider = Provider()
    coordinator = ProcessLocalModelAdmissionCoordinator(requests_per_minute=100000, tokens_per_minute=100000000)
    built = index.build(root=run.root, repository="github:example/widgets", snapshot=run.snapshot,
        resources=run.resources, knowledge_ref=KNOWLEDGE, provider=provider, coordinator=coordinator)
    assert built["status"] == "SUCCEEDED", built
    provider.calls.clear()
    class Models:
        def embedding_runtime(self, model):
            return provider, coordinator
    reader = _pinned_workspace_reader(run.root, run.snapshot.repository_revision)
    knowledge, runtime = compose_semantic_context(resources=run.resources,
        tasks=list(run.resources.by_kind("Task")), snapshot=run.snapshot,
        knowledge=InMemoryRepositoryKnowledgeProvider(run.snapshot), runtime_store=run.store,
        state_root=tmp_path / "state", models=Models(), source_reader=reader)
    builder = ContextBuilder(repository_knowledge=knowledge, hybrid_retriever=runtime,
        artifact_store=run.artifacts, runtime_store=run.store, repository_file_reader=reader)
    for handler in run.handlers.values():
        handler._context_builder = builder
    step(run)
    step(run)
    assert all(result.succeeded for result in run.results), run.results
    assert len(provider.calls) == 1 and len(run.adapter.requests) == 2
    assert len(payloads(run, "OUTCOME_PLAN")) == 1
    consumption = run.store.get(run.workflow["id"])["budgetConsumption"]["workflow"]
    assert consumption["modelInvocations"] == 3
    assert consumption["reservedModelInvocations"] == 0
