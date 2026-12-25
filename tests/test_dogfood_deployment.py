from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

import aep.local_service as local_service
from aep.dogfood_deployment import (
    DogfoodDeploymentConfigurationError,
    emergency_publication_guard,
    verify_dogfood_environment,
)
from aep.local_service import (
    LocalServiceConfig,
    LocalServiceConfigurationError,
    LocalServiceRuntime,
)


ROOT = Path(__file__).parents[1]


@pytest.mark.skipif(
    os.environ.get("AEP_RUN_SERVICE_IMAGE_TESTS") != "1",
    reason="set AEP_RUN_SERVICE_IMAGE_TESTS=1 to build the production service image",
)
def test_service_image_runs_askpass_with_its_absolute_interpreter(
    tmp_path: Path,
) -> None:
    iid_file = tmp_path / "image-id"
    subprocess.run(
        (
            "docker",
            "build",
            "--iidfile",
            str(iid_file),
            "--file",
            str(ROOT / "deploy/local/Dockerfile"),
            str(ROOT),
        ),
        check=True,
    )
    image = iid_file.read_text(encoding="utf-8").strip()
    completed = subprocess.run(
        (
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            image,
            "/usr/local/bin/python",
            "-m",
            "aep.github_app_provider",
            "askpass-readiness",
        ),
        capture_output=True,
        check=True,
        text=True,
    )
    result = json.loads(completed.stdout)
    assert result == {
        "interpreter": "/usr/local/bin/python3.12",
        "status": "READY",
    }


def test_dogfood_environment_binds_pinned_release_resources_and_providers(
    tmp_path: Path,
) -> None:
    environment = dogfood_environment(tmp_path)

    result = verify_dogfood_environment(environment)

    assert result == {
        "emergencyDisabled": False,
        "imageDigest": "sha256:" + "a" * 64,
        "modelProvider": "mixed",
        "repository": "github:yijiazho/agent-engineering-platform",
        "resourceRevision": environment["AEP_RESOURCE_REVISION"],
        "status": "READY",
        "workspace": "agent-engineering-platform:1.0.0",
    }


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("AEP_IMAGE_DIGEST", "latest", "sha256 digest"),
        ("AEP_RESOURCE_REVISION", "main", "Git commit"),
        ("AEP_REPOSITORY_NAME", "another-repository", "must be yijiazho"),
        ("AEP_EXECUTION_ENVIRONMENT", "production", "must be dogfood"),
    ],
)
def test_dogfood_environment_rejects_floating_or_drifted_identity(
    tmp_path: Path, name: str, value: str, message: str
) -> None:
    environment = dogfood_environment(tmp_path)
    environment[name] = value

    with pytest.raises(DogfoodDeploymentConfigurationError, match=message):
        verify_dogfood_environment(environment)


def test_dogfood_environment_requires_only_service_scoped_secrets(
    tmp_path: Path,
) -> None:
    environment = dogfood_environment(tmp_path, service="resource-controller")
    for name in (
        "AEP_GITHUB_WEBHOOK_SECRET_FILE",
        "AEP_GITHUB_APP_PRIVATE_KEY_FILE",
        "AEP_OPENAI_API_KEY_FILE",
        "AEP_OPENROUTER_API_KEY_FILE",
    ):
        environment.pop(name)

    assert verify_dogfood_environment(environment)["status"] == "READY"


def test_emergency_disable_is_dynamic_and_rejects_new_deliveries(tmp_path: Path) -> None:
    environment = dogfood_environment(tmp_path)
    runtime = LocalServiceRuntime.initialize(LocalServiceConfig.from_env(environment))
    marker = Path(environment["AEP_EMERGENCY_DISABLE_FILE"])
    marker.parent.mkdir(parents=True)
    marker.write_text("operator disabled publication\n", encoding="utf-8")

    assert runtime.health()["status"] == "disabled"
    assert verify_dogfood_environment(environment)["status"] == "DISABLED"
    assert emergency_publication_guard(environment) is False


def test_self_hosting_compose_is_pinned_read_only_durable_and_least_privilege() -> None:
    compose = (ROOT / "deploy/self-hosting/compose.yaml").read_text(encoding="utf-8")

    assert "@sha256:${AEP_IMAGE_DIGEST" in compose
    assert "AEP_RESOURCE_REVISION: ${AEP_RESOURCE_REVISION" in compose
    assert ":/srv/aep/resources:ro" in compose
    assert ":/var/lib/aep" in compose
    assert "read_only: true" in compose
    assert "no-new-privileges:true" in compose
    assert "AEP_EMERGENCY_DISABLE_FILE: /var/lib/aep/control/EMERGENCY_DISABLE" in compose
    assert compose.count("/var/run/docker.sock") == 4
    environment_example = (
        ROOT / "deploy/self-hosting/.env.example"
    ).read_text(encoding="utf-8")
    assert "AEP_DOCKER_SOCKET=/var/run/docker.sock" in environment_example
    assert "//./pipe/docker_engine" not in environment_example
    assert compose.count("github_webhook_secret]") == 1
    import yaml
    config = yaml.safe_load(compose)
    for name in ("workflow-runtime", "agent-resolver"):
        service = config["services"][name]
        assert "openai_api_key" in service["secrets"]
        assert "openrouter_api_key" in service["secrets"]
        assert service["environment"]["AEP_OPENROUTER_API_KEY_FILE"] == "/run/secrets/openrouter_api_key"
        assert service["environment"]["AEP_OPENROUTER_API_URL"] == "${AEP_OPENROUTER_API_URL:-https://openrouter.ai/api/v1}"
    for name, service in config["services"].items():
        if name not in {"workflow-runtime", "agent-resolver"}:
            assert "openrouter_api_key" not in service.get("secrets", [])
    assert config["secrets"]["openrouter_api_key"]["file"] == "${AEP_OPENROUTER_API_KEY_FILE:?set AEP_OPENROUTER_API_KEY_FILE}"
    assert not (ROOT / "deploy/self-hosting/compose.openrouter.yaml").exists()
    assert compose.count("github_app_private_key") >= 3
    for service in (
        "event-controller",
        "resource-controller",
        "workflow-runtime",
        "agent-resolver",
        "context-builder",
        "tool-runtime",
        "evaluation-engine",
    ):
        assert f"  {service}:" in compose
    dockerfile = (ROOT / "deploy/local/Dockerfile").read_text(encoding="utf-8")
    assert "docker-cli git" in dockerfile
    assert "docker --version" in dockerfile
    assert "docker.io" not in dockerfile
    assert "PYTHONPATH=/opt/aep/src" in dockerfile


def test_dogfood_rejects_dirty_resources_before_loading_them(tmp_path: Path) -> None:
    environment = dogfood_environment(tmp_path)
    workspace = Path(environment["AEP_REPOSITORY_ROOT"]) / ".ai/workspace.yaml"
    workspace.write_text("not valid resource data", encoding="utf-8")

    with pytest.raises(
        LocalServiceConfigurationError,
        match="must be clean before Resources are loaded",
    ):
        verify_dogfood_environment(environment)


def test_dogfood_rejects_an_attached_resource_checkout(tmp_path: Path) -> None:
    environment = dogfood_environment(tmp_path)
    repository = Path(environment["AEP_REPOSITORY_ROOT"])
    git(repository, "switch", "main")

    with pytest.raises(LocalServiceConfigurationError, match="must be detached"):
        verify_dogfood_environment(environment)


def test_dogfood_accepts_clean_windows_crlf_resource_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "missing-gitconfig"))
    environment = dogfood_environment(tmp_path, resource_git_autocrlf="true")
    repository = Path(environment["AEP_REPOSITORY_ROOT"])

    assert b"\r\n" in (repository / ".ai/workspace.yaml").read_bytes()

    assert verify_dogfood_environment(environment)["status"] == "READY"

    workspace = repository / ".ai/workspace.yaml"
    workspace.write_bytes(workspace.read_bytes() + b"# actual change\r\n")
    with pytest.raises(
        LocalServiceConfigurationError,
        match="must be clean before Resources are loaded",
    ):
        verify_dogfood_environment(environment)


@pytest.mark.parametrize("configured", [None, "false"])
def test_crlf_checkout_with_missing_or_wrong_mode_explains_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str | None,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "missing-gitconfig"))
    environment = dogfood_environment(tmp_path, resource_git_autocrlf="true")
    repository = Path(environment["AEP_REPOSITORY_ROOT"])
    assert git(repository, "status", "--porcelain") == ""
    # Simulate Linux Git defaults and foreign bind-mount stat data.
    git(repository, "config", "core.autocrlf", "false")
    workspace = repository / ".ai/workspace.yaml"
    stamp = workspace.stat()
    os.utime(workspace, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
    if configured is None:
        environment.pop("AEP_RESOURCE_GIT_AUTOCRLF")
    else:
        environment["AEP_RESOURCE_GIT_AUTOCRLF"] = configured
    with pytest.raises(LocalServiceConfigurationError, match="AEP_RESOURCE_GIT_AUTOCRLF=true"):
        verify_dogfood_environment(environment)
    environment["AEP_RESOURCE_GIT_AUTOCRLF"] = "true"
    assert verify_dogfood_environment(environment)["status"] == "READY"


def test_dogfood_rejects_invalid_resource_git_autocrlf(tmp_path: Path) -> None:
    environment = dogfood_environment(tmp_path)
    environment["AEP_RESOURCE_GIT_AUTOCRLF"] = "sometimes"

    with pytest.raises(
        LocalServiceConfigurationError,
        match="AEP_RESOURCE_GIT_AUTOCRLF must be false, input, or true",
    ):
        verify_dogfood_environment(environment)


def test_resource_verification_disables_optional_git_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment = dogfood_environment(tmp_path)
    commands: list[list[str]] = []
    timeouts: list[object] = []
    real_run = local_service.subprocess.run

    def recording_run(command: list[str], *args: object, **kwargs: object):
        commands.append(command)
        timeouts.append(kwargs.get("timeout"))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(local_service.subprocess, "run", recording_run)

    verify_dogfood_environment(environment)

    assert len(commands) == 3
    assert all(command[:2] == ["git", "--no-optional-locks"] for command in commands)
    assert timeouts == [60, 60, 60]


def dogfood_environment(
    tmp_path: Path,
    *,
    service: str = "event-controller",
    resource_git_autocrlf: str | None = None,
) -> dict[str, str]:
    secret_root = tmp_path / "secrets"
    secret_root.mkdir()
    secrets = {
        "AEP_GITHUB_WEBHOOK_SECRET_FILE": secret_root / "webhook",
        "AEP_GITHUB_APP_PRIVATE_KEY_FILE": secret_root / "github.pem",
        "AEP_OPENAI_API_KEY_FILE": secret_root / "openai",
        "AEP_OPENROUTER_API_KEY_FILE": secret_root / "openrouter",
    }
    for path in secrets.values():
        path.write_text("test-secret", encoding="utf-8")
    resource_root = tmp_path / "resources"
    shutil.copytree(ROOT / ".ai", resource_root / ".ai")
    git(resource_root, "init", "-b", "main")
    git(resource_root, "config", "user.name", "AEP Test")
    git(resource_root, "config", "user.email", "aep@example.test")
    if resource_git_autocrlf is not None:
        git(resource_root, "config", "core.autocrlf", resource_git_autocrlf)
    if resource_git_autocrlf == "true":
        _materialize_crlf_worktree(resource_root / ".ai")
    git(resource_root, "add", ".ai")
    git(resource_root, "commit", "-m", "Pin Resources")
    revision = git_head(resource_root)
    git(resource_root, "checkout", "--detach", revision)
    if resource_git_autocrlf == "true":
        _materialize_crlf_worktree(resource_root / ".ai")
    environment = {
        "AEP_SERVICE_NAME": service,
        "AEP_SERVICE_PORT": "0",
        "AEP_REPOSITORY_ROOT": str(resource_root),
        "AEP_RESOURCE_SCHEMA_ROOT": str(ROOT / "schemas/resources/v1"),
        "AEP_REPOSITORY_PROVIDER": "github",
        "AEP_REPOSITORY_OWNER": "yijiazho",
        "AEP_REPOSITORY_NAME": "agent-engineering-platform",
        "AEP_REPOSITORY_DEFAULT_BRANCH": "main",
        "AEP_WORKSPACE_NAME": "agent-engineering-platform",
        "AEP_WORKSPACE_VERSION": "1.0.0",
        "AEP_EXECUTION_ENVIRONMENT": "dogfood",
        "AEP_STATE_ROOT": str(tmp_path / "state"),
        "AEP_RESOURCE_REVISION": revision,
        "AEP_IMAGE_DIGEST": "a" * 64,
        "AEP_EMERGENCY_DISABLE_FILE": str(
            tmp_path / "state/control/EMERGENCY_DISABLE"
        ),
        "AEP_OPENAI_API_URL": "https://api.openai.com/v1",
        **{name: str(path) for name, path in secrets.items()},
    }
    if resource_git_autocrlf is not None:
        environment["AEP_RESOURCE_GIT_AUTOCRLF"] = resource_git_autocrlf
    return environment


def _materialize_crlf_worktree(root: Path) -> None:
    """Create Windows checkout bytes without relying on the host Git build."""

    for path in root.rglob("*"):
        if not path.is_file():
            continue
        content = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        path.write_bytes(content.replace(b"\n", b"\r\n"))


def git_head(repository: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def git(repository: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class _DockerRunner:
    def __init__(self, *, inspect: int = 0, pull: int = 0) -> None:
        self.inspect = inspect
        self.pull = pull
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        from types import SimpleNamespace

        if argv[1:3] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=self.inspect,
                stdout="sha256:" + "b" * 64 if self.inspect == 0 else "",
                stderr="",
            )
        return SimpleNamespace(returncode=self.pull, stdout="", stderr="unauthorized")


IMAGE = "ghcr.io/example/validation@sha256:" + "a" * 64


def test_validation_image_readiness_accepts_cached_image_without_pull() -> None:
    from aep.dogfood_deployment import verify_validation_image_readiness

    runner = _DockerRunner(inspect=0)

    assert verify_validation_image_readiness((IMAGE,), docker_runner=runner) == (IMAGE,)
    assert [call[:3] for call in runner.calls] == [["docker", "image", "inspect"]]


def test_validation_image_readiness_accepts_pullable_image() -> None:
    from aep.dogfood_deployment import verify_validation_image_readiness

    runner = _DockerRunner(inspect=1, pull=0)

    assert verify_validation_image_readiness((IMAGE,), docker_runner=runner) == (IMAGE,)
    assert [call[:2] for call in runner.calls] == [
        ["docker", "image"], ["docker", "pull"]
    ]


def test_validation_image_readiness_failure_names_image_and_remedy_without_secrets() -> None:
    from types import SimpleNamespace

    from aep.dogfood_deployment import verify_validation_image_readiness

    def runner(argv):
        return SimpleNamespace(returncode=1, stdout="", stderr="unauthorized " + "secret-token-value")

    with pytest.raises(DogfoodDeploymentConfigurationError) as error:
        verify_validation_image_readiness((IMAGE,), docker_runner=runner)

    message = str(error.value)
    assert IMAGE in message
    assert "pre-pull" in message
    assert "secret-token-value" not in message


def test_workflow_runtime_startup_verifies_pinned_validation_image(tmp_path: Path) -> None:
    environment = dogfood_environment(tmp_path, service="workflow-runtime")
    environment["AEP_DOCKER_HOST_STATE_DIRECTORY"] = str(tmp_path / "state")
    runner = _DockerRunner(inspect=0)

    result = verify_dogfood_environment(
        environment, require_secrets=False, docker_runner=runner
    )

    assert result["status"] == "READY"
    assert any(call[:3] == ["docker", "image", "inspect"] for call in runner.calls)

    missing = _DockerRunner(inspect=1, pull=1)
    with pytest.raises(DogfoodDeploymentConfigurationError, match="pre-pull"):
        verify_dogfood_environment(
            environment, require_secrets=False, docker_runner=missing
        )
