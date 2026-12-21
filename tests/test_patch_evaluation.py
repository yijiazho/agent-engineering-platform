from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256
import os
from pathlib import Path
import subprocess

import pytest

from aep.git_tool import (
    _decode_patch_path,
    GitSandboxCommandResult,
    GitSandboxTimeout,
    GitToolAdapter,
    GitToolContractError,
    InMemoryGitCommandLogStore,
    git_tool_validator,
)
from aep.patch_evaluation import PatchEvaluationContractError, evaluate_patch
from aep.runtime_store import (
    InMemoryRuntimeObjectStore,
    RuntimeObjectAlreadyExistsError,
)
from aep.tool_runtime import ToolCaller, ToolRequest, ToolResultStatus, invoke_tool


FIXTURES = Path(__file__).parents[1] / "fixtures" / "patch-evaluation"


def git(root: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ("git", "-c", "safe.bareRepository=all", *arguments),
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return completed.stdout.decode().strip()


class LocalGitSandbox:
    disabled_hooks_path = os.devnull
    null_device_path = os.devnull

    def run(
        self,
        *,
        repository: Path,
        arguments: Sequence[str],
        environment: Mapping[str, str],
        timeout_ms: int,
        stdin: bytes | None = None,
    ) -> GitSandboxCommandResult:
        process_environment = dict(environment)
        if os.name == "nt":
            process_environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        try:
            completed = subprocess.run(
                ("git", *arguments),
                cwd=repository,
                env=process_environment,
                stdin=subprocess.DEVNULL if stdin is None else None,
                input=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_ms / 1000,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise GitSandboxTimeout(
                stdout=error.stdout or b"", stderr=error.stderr or b""
            ) from error
        return GitSandboxCommandResult(
            exit_code=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, str, GitToolAdapter]:
    root = tmp_path / "repository"
    root.mkdir()
    git(root, "init")
    git(root, "config", "user.name", "AEP Test")
    git(root, "config", "user.email", "aep@example.test")
    git(root, "config", "core.autocrlf", "false")
    (root / "tracked.txt").write_bytes(b"original\n")
    (root / "obsolete.txt").write_bytes(
        "".join(f"obsolete {index}\n" for index in range(25)).encode("utf-8")
    )
    (root / "caf\N{LATIN SMALL LETTER E WITH ACUTE}.txt").write_bytes(b"unicode\n")
    git(root, "add", "tracked.txt", "obsolete.txt", "caf\N{LATIN SMALL LETTER E WITH ACUTE}.txt")
    git(root, "commit", "-m", "fixture")
    revision = git(root, "rev-parse", "HEAD")
    adapter = GitToolAdapter(
        repository=root,
        repository_id="example/repository",
        expected_revision=revision,
        working_branch="agent/work",
        log_store=InMemoryGitCommandLogStore(),
        sandbox=LocalGitSandbox(),
    )
    branch_result = invoke_tool(
        ToolRequest(
            tool_ref={"kind": "Tool", "name": "git", "version": "1.0.0"},
            input={
                "operation": "create_branch",
                "expectedRevision": revision,
                "branch": "agent/work",
            },
            caller=ToolCaller(kind="TaskExecution", id="taskexecution-123456789abc"),
            capabilities=("git.read",),
            timeout_ms=5_000,
            correlation={
                "traceId": "trace-patch-evaluation",
                "workflowExecutionId": "workflowexecution-123456789abc",
                "taskExecutionId": "taskexecution-123456789abc",
            },
        ),
        validator=git_tool_validator(),
        authorize=lambda _request: True,
        adapter=adapter,
    )
    assert branch_result.status is ToolResultStatus.SUCCEEDED
    return root, revision, adapter


def artifact(content: bytes, revision: str) -> dict[str, str]:
    return {
        "kind": "GeneratedArtifact",
        "id": "generatedartifact-123456789abc",
        "artifactType": "PATCH",
        "contentAddress": f"sha256:{sha256(content).hexdigest()}",
        "repositoryRevision": revision,
    }


def evaluate(
    repository: tuple[Path, str, GitToolAdapter],
    fixture: str | None,
    *,
    allowed_paths: tuple[str, ...] = ("tracked.txt",),
    artifact_revision: str | None = None,
    store: InMemoryRuntimeObjectStore | None = None,
    required_insertions: tuple[dict[str, str], ...] = (),
    deletion_authorized_paths: tuple[str, ...] = (),
    evaluator_requirements: tuple[dict[str, str], ...] = (),
):
    _root, revision, adapter = repository
    content = b"" if fixture is None else (FIXTURES / fixture).read_bytes()
    metadata = artifact(content, artifact_revision or revision)
    runtime_store = store or InMemoryRuntimeObjectStore()
    result = evaluate_patch(
        store=runtime_store,
        git_adapter=adapter,
        authorize_git=lambda _request: True,
        result_id="evaluationresult-123456789abc",
        task_execution_id="taskexecution-123456789abc",
        evaluation_ref={
            "kind": "Evaluation",
            "name": "patch-safety",
            "version": "1.0.0",
        },
        patch_artifact=metadata,
        patch_content=content,
        expected_revision=revision,
        allowed_paths=allowed_paths,
        required_insertions=required_insertions,
        deletion_authorized_paths=deletion_authorized_paths,
        evaluator_requirements=evaluator_requirements,
        working_branch="agent/work",
        correlation={
            "traceId": "trace-patch-evaluation",
            "workflowExecutionId": "workflowexecution-123456789abc",
            "taskExecutionId": "taskexecution-123456789abc",
        },
        timestamp="2026-08-04T00:00:00Z",
        provenance={
            "actor": "patch-evaluator",
            "workflowExecutionId": "workflowexecution-123456789abc",
            "taskExecutionId": "taskexecution-123456789abc",
            "resourceRefs": [],
        },
    )
    return runtime_store, result


def error_codes(result) -> set[str]:
    return {error["code"] for error in result["evidence"]["errors"]}


def test_clean_patch_passes_without_mutating_repository(repository) -> None:
    root, revision, _adapter = repository

    store, result = evaluate(repository, "clean.patch")

    assert result["outcome"] == "PASS"
    assert result["evidence"]["applicable"] is True
    assert result["evidence"]["changedFiles"] == ["tracked.txt"]


def test_git_timeout_leaves_evaluation_incomplete_instead_of_rejecting_patch(repository,monkeypatch):
    _root,_revision,adapter=repository
    def timeout(**kwargs):
        raise GitSandboxTimeout()
    monkeypatch.setattr(adapter._sandbox,'run',timeout)
    _store,result=evaluate(repository,'clean.patch',evaluator_requirements=({
        'selectionId':'planselection-evaluator','criterion':'git diff --check passes',
        'owner':'PATCH_EVALUATION','requirementId':'DIFF_CHECK_PASSES'},))
    assert result['status']=='FAILED' and result['outcome']=='PENDING'
    assert result['failure']['class']=='RECOVERABLE' and result['failure']['retryable'] is True
    assert result['evidence']['git']['status']=='TIMED_OUT'
    assert error_codes(result)=={'GIT_CHECK_FAILED'}
    assert result['evidence']['evaluatorRequirements'][0]['result']=='UNKNOWN'


def test_git_timeout_does_not_hide_an_independent_patch_rejection(repository,monkeypatch):
    def timeout(**kwargs):
        raise GitSandboxTimeout()
    monkeypatch.setattr(repository[2]._sandbox,'run',timeout)
    _store,result=evaluate(repository,'clean.patch',required_insertions=({'path':'tracked.txt','value':'missing text'},))
    assert result['status']=='SUCCEEDED' and result['outcome']=='FAIL'
    assert 'REQUIRED_INSERTION_MISSING' in error_codes(result)
    assert 'failure' not in result


def test_typed_diff_check_binding_is_persisted_with_its_result(repository) -> None:
    root, revision, _adapter = repository
    store, result = evaluate(
        repository, "clean.patch",
        evaluator_requirements=({
            "selectionId": "planselection-evaluator", "criterion": "git diff --check passes",
            "owner": "PATCH_EVALUATION", "requirementId": "DIFF_CHECK_PASSES",
        },),
    )

    assert result["outcome"] == "PASS"
    assert result["evidence"]["evaluatorRequirements"] == [{
        "selectionId": "planselection-evaluator", "criterion": "git diff --check passes",
        "owner": "PATCH_EVALUATION", "requirementId": "DIFF_CHECK_PASSES", "result": "PASS",
    }]
    assert result["evidence"]["boundaryChecks"] == [
        {"path": "tracked.txt", "allowed": True, "rule": "tracked.txt"},
    ]
    assert result["target"]["id"] == "generatedartifact-123456789abc"
    assert result["evidence"]["git"]["logsRef"].startswith("memory://git-logs/")
    assert store.get(result["id"]) == result
    assert git(root, "rev-parse", "HEAD") == revision
    assert git(root, "status", "--porcelain") == ""
    assert (root / "tracked.txt").read_text(encoding="utf-8") == "original\n"
    with pytest.raises(TypeError):
        result["outcome"] = "FAIL"


def test_required_insertions_are_checked_before_patch_pass(repository) -> None:
    _, result = evaluate(repository, "clean.patch", required_insertions=({"path": "tracked.txt", "value": "updated"},))
    assert result["outcome"] == "PASS"
    _, missing = evaluate(repository, "clean.patch", required_insertions=({"path": "tracked.txt", "value": "deploy/"},), deletion_authorized_paths=("tracked.txt",))
    assert missing["outcome"] == "FAIL"
    assert "REQUIRED_INSERTION_MISSING" in error_codes(missing)


def test_trailing_whitespace_fails_explicit_diff_check(repository) -> None:
    patch = """diff --git a/tracked.txt b/tracked.txt
index 4b48dee..0000000 100644
--- a/tracked.txt
+++ b/tracked.txt
@@ -1 +1 @@
-original
+updated""" + "   \n"
    root, revision, adapter = repository
    result = evaluate_patch(
        store=InMemoryRuntimeObjectStore(),
        git_adapter=adapter,
        authorize_git=lambda _request: True,
        result_id="evaluationresult-aabbccddeeff",
        task_execution_id="taskexecution-123456789abc",
        evaluation_ref={"kind": "Evaluation", "name": "patch-safety", "version": "1.1.0"},
        patch_artifact=artifact(patch.encode(), revision),
        patch_content=patch,
        expected_revision=revision,
        allowed_paths=("tracked.txt",),
        required_paths=("tracked.txt",),
        working_branch="agent/work",
        correlation={"traceId": "trace-whitespace", "workflowExecutionId": "workflowexecution-123456789abc", "taskExecutionId": "taskexecution-123456789abc"},
        timestamp="2026-08-04T00:00:00Z",
        provenance={"actor": "patch-evaluator", "workflowExecutionId": "workflowexecution-123456789abc", "taskExecutionId": "taskexecution-123456789abc", "resourceRefs": []},
    )

    assert result["outcome"] == "FAIL"
    assert "PATCH_NOT_APPLICABLE" in error_codes(result)
    assert any("trailing whitespace" in value.lower() for value in result["evidence"]["diagnostics"])
    assert not git(root, "diff", "--cached")


def test_large_deletion_requires_and_honors_explicit_authorization(repository) -> None:
    root, revision, adapter = repository
    content = (FIXTURES / "large-deletion.patch").read_bytes()

    def run(result_id: str, authorized: tuple[str, ...]):
        return evaluate_patch(
            store=InMemoryRuntimeObjectStore(),
            git_adapter=adapter,
            authorize_git=lambda _request: True,
            result_id=result_id,
            task_execution_id="taskexecution-123456789abc",
            evaluation_ref={"kind": "Evaluation", "name": "patch-safety", "version": "1.1.0"},
            patch_artifact=artifact(content, revision),
            patch_content=content,
            expected_revision=revision,
            allowed_paths=("obsolete.txt",),
            required_paths=("obsolete.txt",),
            deletion_authorized_paths=authorized,
            working_branch="agent/work",
            correlation={
                "traceId": "trace-patch-evaluation",
                "workflowExecutionId": "workflowexecution-123456789abc",
                "taskExecutionId": "taskexecution-123456789abc",
            },
            timestamp="2026-08-04T00:00:00Z",
            provenance={
                "actor": "patch-evaluator",
                "workflowExecutionId": "workflowexecution-123456789abc",
                "taskExecutionId": "taskexecution-123456789abc",
                "resourceRefs": [],
            },
        )

    allowed = run("evaluationresult-deadbeef0002", ("obsolete.txt",))
    denied = run("evaluationresult-deadbeef0001", ())

    assert denied["outcome"] == "FAIL"
    assert "DESTRUCTIVE_REWRITE" in error_codes(denied)
    assert allowed["evidence"]["errors"] == []
    assert allowed["outcome"] == "PASS"
    assert allowed["evidence"]["changeStatistics"]["deletionAuthorized"] is True
    assert (root / "obsolete.txt").exists()


def test_balanced_whole_file_rewrite_requires_preserved_context(repository) -> None:
    _, result = evaluate(
        repository,
        "balanced-rewrite.patch",
        allowed_paths=("obsolete.txt",),
    )

    assert result["outcome"] == "FAIL"
    assert "SURROUNDING_CONTENT_NOT_PRESERVED" in error_codes(result)
    assert result["evidence"]["checks"]["surroundingContentPreservation"] is False


def test_near_total_balanced_rewrite_with_one_context_line_is_unpreserved() -> None:
    from aep.patch_evaluation import _unpreserved_hunks

    deleted = "".join(f"-old {value}\n" for value in range(9))
    added = "".join(f"+new {value}\n" for value in range(9))
    patch = (
        "--- a/tracked.txt\n+++ b/tracked.txt\n@@ -1,10 +1,10 @@\n"
        + deleted + added + " retained\n"
    ).encode()

    assert _unpreserved_hunks(patch) == [{
        "path": "tracked.txt",
        "deletedLines": 9,
        "addedLines": 9,
        "contextLines": 1,
        "sourceLines": 10,
    }]


def test_multiline_added_text_preserves_order_for_required_insertions() -> None:
    from aep.patch_evaluation import _added_blocks_by_path

    patch = b"""--- a/tracked.txt
+++ b/tracked.txt
@@ -1 +1,2 @@
-original
+first line
+second line
"""

    added = _added_blocks_by_path(patch)
    assert added["tracked.txt"] == ("first line\nsecond line",)


def test_required_block_is_checked_against_changed_hunk_postimage() -> None:
    from aep.patch_evaluation import _postimage_blocks_by_path

    patch = b"""--- a/README.md
+++ b/README.md
@@ -1,2 +1,3 @@
 deploy/
+  local/
 retained
"""

    assert _postimage_blocks_by_path(patch) == {
        "README.md": ("deploy/\n  local/\nretained",)
    }


@pytest.mark.parametrize("required", ["updated\n", "updated\r\n"])
def test_multiline_insertions_normalize_line_endings_and_final_newline(repository, required) -> None:
    _, result = evaluate(repository, "clean.patch", required_insertions=({"path": "tracked.txt", "value": required},))
    assert result["outcome"] == "PASS"


def test_required_insertion_newline_does_not_match_a_prefix() -> None:
    from aep.patch_evaluation import _insertion_matches

    assert _insertion_matches("admin=false\n", "admin=false")
    assert not _insertion_matches("admin=false\n", "admin=falsehood")
    assert not _insertion_matches("admin=false\n", "notadmin=false")


@pytest.mark.parametrize(
    ("required", "block"),
    [
        ("deploy/\n  local/\n", "deploy/\n  local/\n"),
        ("deploy/\r\n  local/\r\n", "deploy/\n  local/\n"),
        ("deploy/\n  local/\n", "deploy/\r\n  local/\r\n"),
        ("deploy/\n  local/", "deploy/\n  local/\n"),
    ],
)
def test_required_tree_insertions_share_canonical_line_matching(required: str, block: str) -> None:
    from aep.patch_evaluation import _insertion_matches

    assert _insertion_matches(required, block)


@pytest.mark.parametrize("block", ["review-aep-pr/deploy/\n", "  deploy/\n"])
def test_required_tree_insertions_do_not_match_embedded_or_indented_text(block: str) -> None:
    from aep.patch_evaluation import _insertion_matches

    assert not _insertion_matches("deploy/", block)


def test_multiline_added_blocks_do_not_cross_hunk_boundaries() -> None:
    from aep.patch_evaluation import _added_blocks_by_path

    patch = b"""+++ b/tracked.txt
@@ -1 +1 @@
-old
+foo
@@ -10 +10 @@
-other
+bar
"""
    assert _added_blocks_by_path(patch)["tracked.txt"] == ("foo", "bar")


def test_diff_helpers_preserve_paths_with_spaces() -> None:
    from aep.patch_evaluation import _added_text_by_path, _deleted_paths, _replaced_paths

    patch = b"""diff --git a/src/file name.txt b/src/file name.txt
--- a/src/file name.txt
+++ b/src/file name.txt
@@ -1,2 +1,2 @@
-old one
-old two
+new one
+new two
"""

    assert _added_text_by_path(patch) == {"src/file name.txt": ("new one", "new two")}
    assert _replaced_paths(patch) == {"src/file name.txt"}
    assert _deleted_paths(patch) == []


def test_conflicting_patch_fails_with_git_diagnostics(repository) -> None:
    _, result = evaluate(repository, "conflicting.patch")

    assert result["outcome"] == "FAIL"
    assert "PATCH_NOT_APPLICABLE" in error_codes(result)
    assert result["evidence"]["changedFiles"] == ["tracked.txt"]
    assert any("patch failed" in item.lower() for item in result["evidence"]["diagnostics"])


def test_clean_patch_outside_allowed_paths_fails(repository) -> None:
    _, result = evaluate(
        repository,
        "out-of-scope.patch",
        allowed_paths=("src", "tests"),
    )

    assert result["evidence"]["applicable"] is True
    assert result["evidence"]["changedFiles"] == ["private/secret.txt"]
    assert "DISALLOWED_PATH" in error_codes(result)
    assert result["outcome"] == "FAIL"


@pytest.mark.parametrize("fixture", ["malformed.patch", None])
def test_malformed_and_empty_patches_fail_before_validation(repository, fixture) -> None:
    _, result = evaluate(repository, fixture)

    assert result["outcome"] == "FAIL"
    assert result["evidence"]["changedFiles"] == []
    assert error_codes(result) & {"PATCH_NOT_APPLICABLE", "EMPTY_PATCH"}


def test_revision_mismatch_fails_without_running_git(repository) -> None:
    _, result = evaluate(repository, "clean.patch", artifact_revision="a" * 40)

    assert result["outcome"] == "FAIL"
    assert "REVISION_MISMATCH" in error_codes(result)
    assert result["evidence"]["git"]["status"] == "NOT_RUN"


def test_allowed_directory_rule_includes_descendants(repository) -> None:
    _, result = evaluate(
        repository,
        "out-of-scope.patch",
        allowed_paths=("private",),
    )

    assert result["outcome"] == "PASS"


def test_rename_checks_source_and_destination_paths(repository) -> None:
    _, result = evaluate(
        repository,
        "rename.patch",
        allowed_paths=("private",),
    )

    assert result["evidence"]["applicable"] is True
    assert result["evidence"]["changedFiles"] == [
        "private/tracked.txt",
        "tracked.txt",
    ]
    assert "DISALLOWED_PATH" in error_codes(result)


def test_git_octal_quoted_unicode_rename_checks_both_paths(repository) -> None:
    _, result = evaluate(
        repository,
        "unicode-rename.patch",
        allowed_paths=("caf\N{LATIN SMALL LETTER E WITH ACUTE}.txt", "private"),
    )

    assert result["outcome"] == "PASS"
    assert result["evidence"]["applicable"] is True
    assert result["evidence"]["changedFiles"] == [
        "caf\N{LATIN SMALL LETTER E WITH ACUTE}.txt",
        "private/caf\N{LATIN SMALL LETTER E WITH ACUTE}.txt",
    ]


def test_git_octal_quoted_unicode_rename_rejects_disallowed_source(repository) -> None:
    _, result = evaluate(
        repository,
        "unicode-rename.patch",
        allowed_paths=("private",),
    )

    assert result["evidence"]["applicable"] is True
    assert "DISALLOWED_PATH" in error_codes(result)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (b'"caf\\303.txt"', "not valid UTF-8"),
        (b'"bad\\q.txt"', "unsupported quoted path escape"),
        (b'"unterminated', "malformed quoted path"),
        (b'"nul\\000.txt"', "must not contain NUL"),
    ],
)
def test_invalid_git_quoted_paths_fail_safely(value: bytes, message: str) -> None:
    with pytest.raises(GitToolContractError, match=message):
        _decode_patch_path(value)


@pytest.mark.parametrize("rule", ["../src", "/src", "src\\outside"])
def test_unsafe_allowed_path_rule_is_rejected(repository, rule: str) -> None:
    with pytest.raises(PatchEvaluationContractError, match="allowed path rules"):
        evaluate(repository, "clean.patch", allowed_paths=(rule,))


def test_result_id_cannot_be_reused_for_different_evidence(repository) -> None:
    store = InMemoryRuntimeObjectStore()
    evaluate(repository, "clean.patch", store=store)

    with pytest.raises(RuntimeObjectAlreadyExistsError):
        evaluate(
            repository,
            "out-of-scope.patch",
            allowed_paths=("private",),
            store=store,
        )
