"""Acceptance coverage for automatically generated Python definition evidence."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from aep.context_builder import ContextBuilder, ContextBudgetExceededError, ContextInputValidationError
from aep.dogfood_runtime import _pinned_workspace_reader
from aep.python_definitions import (
    DefinitionLimits, DefinitionQuery, extract, issue_identifiers, read_definition,
)
from aep.repository_knowledge import FileQuery, InMemoryRepositoryKnowledgeProvider, MvpRepositoryScanner
from test_repository_knowledge import _commit, _git, _initialize_repository, _write
from test_context_builder import (
    CREATED_AT, artifact_store, event, task, task_execution, workflow_execution,
)


FIXTURE = Path(__file__).parents[1] / "fixtures/python-definitions/example.py"
CONFIG = {"version": "1", "maxIdentifiers": 16, "maxResults": 20,
          "maxDefinitionBytes": 16384, "maxTotalBytes": 65536}


@pytest.fixture
def indexed(tmp_path):
    _initialize_repository(tmp_path)
    _write(tmp_path, "example.py", FIXTURE.read_text())
    _write(tmp_path, "bad.py", "def broken(:\n")
    revision = _commit(tmp_path)
    snapshot = MvpRepositoryScanner().scan(tmp_path, revision=revision)
    return tmp_path, snapshot, InMemoryRepositoryKnowledgeProvider(snapshot)


def build_context(indexed, *, config=None, optional=False, title="Fix Service.target", budget=32000):
    root, snapshot, provider = indexed
    resource = task("analyze-issue", ["task"] + ([] if optional else ["python-definitions"]))
    if optional:
        resource["spec"]["optionalContext"] = ["python-definitions"]
    resource["spec"]["definitionRetrieval"] = CONFIG | (config or {})
    resource["spec"]["inputContextTokenBudget"] = budget
    execution = task_execution(resource)
    execution["provenance"]["repositoryRevision"] = snapshot.repository_revision
    workflow = workflow_execution()
    workflow["repositoryRevision"] = snapshot.repository_revision
    workflow["knowledgeGraphVersion"] = snapshot.snapshot_version
    ev = event()
    ev["issue"]["title"] = title
    return ContextBuilder(repository_knowledge=provider, artifact_store=artifact_store(),
        repository_file_reader=_pinned_workspace_reader(root, snapshot.repository_revision)).build(
            task=resource, task_execution=execution, workflow_execution=workflow,
            event=ev, created_at=CREATED_AT)


def texts(package):
    return [item["content"] for item in package["elements"] if "text" in item["content"]]


def report(package):
    return next(item["content"]["definitionRetrieval"] for item in package["elements"]
                if "definitionRetrieval" in item["content"])


def test_extracts_complete_spans_kinds_parents_and_repeated_names():
    records, errors = extract("example.py", FIXTURE.read_bytes())
    assert not errors
    by_name = {item.qualified_name: item for item in records}
    assert by_name["Service"].kind == "CLASS"
    assert by_name["Service.target"].kind == "ASYNC_METHOD"
    nested = by_name["Service.target.<locals>.nested"]
    assert nested.parent_key == by_name["Service.target"].key
    assert by_name["target"].start_line == by_name["target"].line - 1
    repeated, _ = extract("x.pyi", b"def f(): ...\ndef f(): ...\n")
    assert len({item.identity("snapshot") for item in repeated}) == 2
    assert len({item.key for item in repeated}) == 2


def test_snapshot_repeatability_dirty_tree_and_revision_isolation(indexed):
    root, snapshot, provider = indexed
    first = provider.lookup_definitions(DefinitionQuery(("target",)))
    _write(root, "example.py", "def renamed(): pass\n")
    rebuilt = MvpRepositoryScanner().scan(root, revision=snapshot.repository_revision,
                                        scanned_at="2026-01-01T00:00:00Z")
    assert rebuilt.snapshot_version == snapshot.snapshot_version
    assert rebuilt.definitions == snapshot.definitions
    changed = MvpRepositoryScanner().scan(root, revision=_commit(root))
    assert changed.snapshot_version != snapshot.snapshot_version
    assert not InMemoryRepositoryKnowledgeProvider(changed).lookup_definitions(
        DefinitionQuery((first.results[0].id,), mode="ID")).results
    configured = MvpRepositoryScanner(scanner_version="changed-parser").scan(
        root, revision=snapshot.repository_revision)
    assert configured.snapshot_version != snapshot.snapshot_version
    exclusions = MvpRepositoryScanner(ignored_directories=frozenset({"unpopulated"})).scan(
        root, revision=snapshot.repository_revision)
    assert exclusions.definitions == snapshot.definitions
    assert exclusions.snapshot_version != snapshot.snapshot_version


def test_lookup_modes_ambiguity_truncation_order_and_filter(indexed):
    _, snapshot, provider = indexed
    response = provider.lookup_definitions(DefinitionQuery(("target",)))
    assert len(response.results) == 2
    assert response.ambiguous_identifiers == ("target",)
    assert not response.truncated
    one = provider.lookup_definitions(DefinitionQuery(("Service.target",), mode="QUALIFIED_NAME"))
    assert len(one.results) == 1
    assert provider.lookup_definitions(DefinitionQuery((one.results[0].id,), mode="ID")).results[0].id == one.results[0].id
    assert not provider.lookup_definitions(DefinitionQuery(("target",), path="absent.py")).results
    assert not provider.lookup_definitions(DefinitionQuery(("TARGET",))).results
    limited = provider.lookup_definitions(DefinitionQuery(("target",), limits=DefinitionLimits(max_results=1)))
    assert limited.truncated and limited.ambiguous_identifiers == ("target",)
    assert limited.results == response.results[:1]
    reverse = InMemoryRepositoryKnowledgeProvider(replace(snapshot, definitions=tuple(reversed(snapshot.definitions))))
    assert reverse.lookup_definitions(DefinitionQuery(("target",))) == response
    for result in response.results:
        assert result.provenance.snapshot_version == snapshot.snapshot_version
        assert result.provenance.repository_revision == snapshot.repository_revision


@pytest.mark.parametrize("field,ceiling", [("max_identifiers",64),("max_results",100),
    ("max_definition_bytes",262144),("max_total_bytes",1048576)])
@pytest.mark.parametrize("value", [0, -1, True, None, "2"])
def test_rejects_invalid_bounds(field, ceiling, value):
    with pytest.raises(ValueError):
        DefinitionLimits(**{field:value})
    with pytest.raises(ValueError):
        DefinitionLimits(**{field:ceiling + 1})


def test_identifier_extraction_and_query_bounds():
    assert issue_identifiers("Fix Service.target and Service.target", 2) == (("Fix", "Service.target"), True)
    assert issue_identifiers("target target", 2) == (("target",), False)
    with pytest.raises(ValueError):
        DefinitionQuery(("a", "b"), limits=DefinitionLimits(max_identifiers=1))
    with pytest.raises(ValueError):
        DefinitionQuery(("target",), path="../escape")


def test_parse_and_encoding_diagnostics_and_python_source_encoding():
    assert extract("bad.py", b"def broken(:")[1][0].reason == "PARSE_FAILURE"
    assert extract("bad.py", b"# coding: utf-8\n\xff")[1][0].reason == "DECODE_FAILURE"
    records, errors = extract("encoded.py", b"# coding: latin-1\ndef f():\n    return '\xe9'\n")
    assert len(records) == 1 and not errors


def test_context_materialization_complete_decorated_and_deterministic(indexed):
    package = build_context(indexed, config={"mode":"QUALIFIED_NAME", "identifiers":["target"]})
    content = texts(package)[0]
    assert content["text"].startswith("@decorate\ndef target")
    assert content["text"].endswith("return value + 1\n")
    assert "sha256:" + sha256(content["text"].encode()).hexdigest() == content["attributes"]["source_digest"]
    assert package == build_context(indexed, config={"mode":"QUALIFIED_NAME", "identifiers":["target"]})
    assert report(package)["diagnostics"][0]["path"] == "bad.py"
    assert texts(build_context(indexed))[0]["source"]["symbol"] == "Service.target"


def test_context_overlap_bytes_ambiguity_and_no_match_fallback(indexed):
    package = build_context(indexed, config={"mode":"QUALIFIED_NAME", "identifiers":["Service", "Service.target"]})
    assert len(texts(package)) == 1
    assert [item["reason"] for item in report(package)["outcomes"]] == ["MATERIALIZED", "COVERED"]
    assert tuple(texts(package)[0]["definitionSelectionReasons"]) == ("Service", "Service.target")
    oversized = build_context(indexed, config={"maxDefinitionBytes":1})
    assert not texts(oversized)
    assert report(oversized)["outcomes"][0]["reason"] == "DEFINITION_BYTE_LIMIT"
    total = build_context(indexed, config={"maxTotalBytes":1})
    assert report(total)["outcomes"][0]["reason"] == "TOTAL_BYTE_LIMIT"
    ambiguous = build_context(indexed, config={"mode":"NAME", "identifiers":["target"], "maxResults":1})
    assert tuple(report(ambiguous)["ambiguousIdentifiers"]) == ("target",)
    assert report(ambiguous)["candidateTruncation"]
    assert report(build_context(indexed, title="No matching identifier"))["fallback"] == "BOUNDED_FILE_RETRIEVAL"


def test_reader_rejects_mismatched_digest_revision_and_bounds(indexed):
    root, snapshot, _ = indexed
    definition = snapshot.definitions[0]
    options = dict(max_bytes=16384, blob_digest=definition.blob_digest,
                   source_digest=definition.source_digest)
    args = (root, snapshot.repository_revision, definition.path, definition.start_line, definition.end_line)
    assert read_definition(*args, **options)
    for changed in ({"max_bytes":1},{"blob_digest":"wrong"},{"source_digest":"wrong"}):
        with pytest.raises(ValueError):
            read_definition(*args, **(options | changed))
    with pytest.raises(ValueError):
        read_definition(root, "HEAD", definition.path, 1, 2, **options)


def test_context_rejects_invalid_configuration_and_mixed_snapshot(indexed):
    with pytest.raises(ContextInputValidationError):
        build_context(indexed, config={"maxResults":0})
    root, snapshot, provider = indexed
    original = provider.lookup_definitions
    provider.lookup_definitions = lambda query: replace(original(query), snapshot_version="wrong")
    with pytest.raises(ContextInputValidationError, match="snapshot"):
        build_context((root, snapshot, provider))


@pytest.mark.parametrize("title,required", [("Fix target", "return value + 1"),
    ("Fix Service.target", "return nested()"), ("Fix nested", "return value")])
def test_retrieval_comparison_preserves_required_evidence_with_less_source(indexed, title, required):
    root, snapshot, provider = indexed
    package = build_context(indexed, title=title)
    source = "".join(item["text"] for item in texts(package))
    file_result = provider.lookup_file(FileQuery("example.py"))[0]
    whole_file = _pinned_workspace_reader(root, snapshot.repository_revision)(
        file_result.provenance.source.path, snapshot.repository_revision, 16384)
    assert required in source
    assert "unrelated_one" not in source
    assert len(source.encode()) < len(whole_file.encode())
    assert (len(source.encode()) + 3) // 4 < (len(whole_file.encode()) + 3) // 4


def test_context_token_budget_is_enforced_without_partial_definition(indexed):
    config = {"mode":"QUALIFIED_NAME", "identifiers":["target"]}
    full = build_context(indexed, config=config, optional=True)
    reduced = build_context(indexed, config=config, optional=True, budget=full["tokenCount"] - 20)
    assert not texts(reduced)
    assert reduced["selection"]["discarded"][-1]["reason"] == "TOKEN_BUDGET"
    assert reduced["selection"]["definitionRetrieval"]["outcomes"][0]["reason"] == "TOKEN_BUDGET"
    with pytest.raises(ContextBudgetExceededError):
        build_context(indexed, config=config, budget=1)


def test_stub_indexing_exclusions_and_source_size_diagnostic(tmp_path, monkeypatch):
    _initialize_repository(tmp_path)
    _write(tmp_path, "api.pyi", "class API:\n    def call(self): ...\n")
    _write(tmp_path, "vendor/ignored.py", "def ignored(): pass\n")
    _write(tmp_path, "large.py", "# padding\n" * 100)
    revision = _commit(tmp_path)
    monkeypatch.setattr("aep.repository_knowledge.MAX_SOURCE_BYTES", 100)
    snapshot = MvpRepositoryScanner().scan(tmp_path, revision=revision)
    assert [item.qualified_name for item in snapshot.definitions] == ["API", "API.call"]
    assert [(item.path, item.reason) for item in snapshot.definition_diagnostics] == [("large.py", "SOURCE_SIZE_LIMIT")]


def test_reader_does_not_read_worktree_and_rejects_symlink_mode(indexed):
    root, snapshot, _ = indexed
    definition = snapshot.definitions[0]
    _write(root, definition.path, "unexpected working-tree code")
    options = dict(max_bytes=16384, blob_digest=definition.blob_digest,
                   source_digest=definition.source_digest)
    assert "unexpected" not in read_definition(root, snapshot.repository_revision,
        definition.path, definition.start_line, definition.end_line, **options)
    blob = _git(root, "rev-parse", f"{snapshot.repository_revision}:{definition.path}")
    _git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob},link.py")
    _git(root, "-c", "user.name=AEP Test", "-c", "user.email=aep@example.invalid",
         "commit", "-q", "-m", "symlink fixture")
    revision = _git(root, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="regular"):
        read_definition(root, revision, "link.py", 1, 2, **options)


def test_task_resource_schema_requires_bounded_definition_configuration(tmp_path):
    from aep.resource_loader import ResourceLoader, ResourceValidationError
    from test_resource_loader import write_valid_workspace, write_resource
    write_valid_workspace(tmp_path, default_policies=[])
    resource = task("definition-task", ["python-definitions"])
    resource["spec"]["definitionRetrieval"] = CONFIG
    write_resource(tmp_path, "tasks/definitions.yaml", resource)
    ResourceLoader(tmp_path).load()
    for changes in ({"maxResults":0}, {"maxTotalBytes":True}, {"identifiers":["target"]}):
        resource["spec"]["definitionRetrieval"] = CONFIG | changes
        write_resource(tmp_path, "tasks/definitions.yaml", resource)
        with pytest.raises(ResourceValidationError):
            ResourceLoader(tmp_path).load()
    del resource["spec"]["definitionRetrieval"]
    write_resource(tmp_path, "tasks/definitions.yaml", resource)
    with pytest.raises(ResourceValidationError):
        ResourceLoader(tmp_path).load()


def test_python_physical_lines_preserve_non_newline_unicode_in_source():
    records, errors = extract("unicode.py", 'def target():\r\n    return """one\u0085two\fthree"""\r\n'.encode())
    assert not errors
    definition = records[0]
    assert definition.end_line == 2
    assert definition.byte_count == len('def target():\r\n    return """one\u0085two\fthree"""\r\n'.encode())


@pytest.mark.parametrize("decorators", [
    "@(\n    decorate\n)\n",
    "@\\\n    decorate\n",
    "@(\n    decorate\n)\n# between decorators\n@decorate\n",
    "@(\n    factory(left @ right)\n)\n",
])
@pytest.mark.parametrize("declaration", ["def target():\n    pass\n",
    "async def target():\n    pass\n", "class Target:\n    pass\n"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_multiline_decorator_markers_are_complete_source_evidence(tmp_path, decorators, declaration, newline):
    import ast
    source = (decorators + declaration).replace("\n", newline)
    records, errors = extract("decorated.py", source.encode())
    assert not errors
    definition, = records
    assert definition.start_line == 1
    assert definition.line == decorators.count("\n") + 1
    assert definition.byte_count == len(source.encode())
    assert definition.source_digest == "sha256:" + sha256(source.encode()).hexdigest()
    _initialize_repository(tmp_path)
    (tmp_path / "decorated.py").write_bytes(source.encode())
    revision = _commit(tmp_path)
    # Git may normalize committed line endings; use the scanner's committed metadata.
    snapshot = MvpRepositoryScanner().scan(tmp_path, revision=revision)
    committed, = snapshot.definitions
    materialized = read_definition(tmp_path, revision, committed.path,
        committed.start_line, committed.end_line, max_bytes=16384,
        blob_digest=committed.blob_digest, source_digest=committed.source_digest)
    assert materialized.startswith("@")
    assert ast.parse(materialized).body[0].decorator_list


def test_nested_multiline_decorators_do_not_capture_other_at_tokens():
    source = ('text = "@not_a_decorator"\n'
              'class Service:\n'
              '    @(\n        decorate\n    )\n'
              '    async def target(self):\n'
              '        return left @ right\n')
    records, errors = extract("nested.py", source.encode())
    assert not errors
    method = next(item for item in records if item.qualified_name == "Service.target")
    assert method.start_line == 3
    assert method.line == 6
