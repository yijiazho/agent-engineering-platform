"""Local service adapters for the AEP MVP topology."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from threading import Thread
from types import MappingProxyType
from typing import Any, Final
from urllib.request import urlopen

from aep.execution_checkout import local_checkout_registry
from aep.github_webhook import (
    DEFAULT_MAX_BODY_BYTES,
    WEBHOOK_PATH,
    GitHubWebhookIngress,
)
from aep.resource_loader import ResourceCollection, ResourceLoader, format_ref
from aep.webhook_dispatch import SQLiteReconciliationDispatcher


MVP_SERVICE_PORTS: Final = MappingProxyType(
    {
        "event-controller": 8081,
        "resource-controller": 8082,
        "workflow-runtime": 8083,
        "agent-resolver": 8084,
        "context-builder": 8085,
        "tool-runtime": 8086,
        "evaluation-engine": 8087,
    }
)
_RESOURCE_GIT_TIMEOUT_SECONDS: Final = 60


class LocalServiceConfigurationError(ValueError):
    """Raised when a local service is not bound to one valid MVP environment."""


@dataclass(frozen=True)
class LocalServiceConfig:
    """Explicit identity, network, and persistence configuration for one adapter."""

    service_name: str
    port: int
    repository_root: Path
    resource_schema_root: Path
    repository_provider: str
    repository_owner: str
    repository_name: str
    workspace_name: str
    workspace_version: str
    execution_environment: str
    state_root: Path
    github_webhook_secret: bytes | None = field(default=None, repr=False)
    github_webhook_max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    resource_revision: str | None = None
    resource_git_autocrlf: str | None = None
    emergency_disable_file: Path | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "LocalServiceConfig":
        values = os.environ if environ is None else environ

        def required(name: str) -> str:
            value = values.get(name, "").strip()
            if not value:
                raise LocalServiceConfigurationError(f"{name} must be configured")
            return value

        service_name = required("AEP_SERVICE_NAME")
        if service_name not in MVP_SERVICE_PORTS:
            raise LocalServiceConfigurationError(
                f"AEP_SERVICE_NAME must be one of {sorted(MVP_SERVICE_PORTS)}"
            )
        try:
            port = int(required("AEP_SERVICE_PORT"))
        except ValueError as error:
            raise LocalServiceConfigurationError("AEP_SERVICE_PORT must be an integer") from error
        if not 0 <= port <= 65535:
            raise LocalServiceConfigurationError("AEP_SERVICE_PORT must be between 0 and 65535")

        webhook_secret: bytes | None = None
        max_body_bytes = DEFAULT_MAX_BODY_BYTES
        if service_name == "event-controller":
            inline_secret = values.get("AEP_GITHUB_WEBHOOK_SECRET", "")
            secret_file = values.get("AEP_GITHUB_WEBHOOK_SECRET_FILE", "").strip()
            if inline_secret and secret_file:
                raise LocalServiceConfigurationError(
                    "configure only one of AEP_GITHUB_WEBHOOK_SECRET or "
                    "AEP_GITHUB_WEBHOOK_SECRET_FILE"
                )
            if secret_file:
                try:
                    webhook_secret = Path(secret_file).read_bytes().rstrip(b"\r\n")
                except OSError as error:
                    raise LocalServiceConfigurationError(
                        "AEP_GITHUB_WEBHOOK_SECRET_FILE could not be read"
                    ) from error
            elif inline_secret:
                webhook_secret = inline_secret.encode("utf-8")
            if not webhook_secret:
                raise LocalServiceConfigurationError(
                    "GitHub webhook secret must be configured through "
                    "AEP_GITHUB_WEBHOOK_SECRET_FILE or AEP_GITHUB_WEBHOOK_SECRET"
                )
            try:
                max_body_bytes = int(
                    values.get(
                        "AEP_GITHUB_WEBHOOK_MAX_BODY_BYTES",
                        str(DEFAULT_MAX_BODY_BYTES),
                    )
                )
            except ValueError as error:
                raise LocalServiceConfigurationError(
                    "AEP_GITHUB_WEBHOOK_MAX_BODY_BYTES must be an integer"
                ) from error
            if max_body_bytes <= 0:
                raise LocalServiceConfigurationError(
                    "AEP_GITHUB_WEBHOOK_MAX_BODY_BYTES must be positive"
                )

        resource_git_autocrlf = (
            values.get("AEP_RESOURCE_GIT_AUTOCRLF", "").strip().lower() or None
        )
        if resource_git_autocrlf not in {None, "false", "input", "true"}:
            raise LocalServiceConfigurationError(
                "AEP_RESOURCE_GIT_AUTOCRLF must be false, input, or true"
            )

        return cls(
            service_name=service_name,
            port=port,
            repository_root=Path(required("AEP_REPOSITORY_ROOT")).resolve(),
            resource_schema_root=Path(required("AEP_RESOURCE_SCHEMA_ROOT")).resolve(),
            repository_provider=required("AEP_REPOSITORY_PROVIDER"),
            repository_owner=required("AEP_REPOSITORY_OWNER"),
            repository_name=required("AEP_REPOSITORY_NAME"),
            workspace_name=required("AEP_WORKSPACE_NAME"),
            workspace_version=required("AEP_WORKSPACE_VERSION"),
            execution_environment=required("AEP_EXECUTION_ENVIRONMENT"),
            state_root=Path(required("AEP_STATE_ROOT")).resolve(),
            github_webhook_secret=webhook_secret,
            github_webhook_max_body_bytes=max_body_bytes,
            resource_revision=(
                values.get("AEP_RESOURCE_REVISION", "").strip() or None
            ),
            resource_git_autocrlf=resource_git_autocrlf,
            emergency_disable_file=(
                Path(values["AEP_EMERGENCY_DISABLE_FILE"]).resolve()
                if values.get("AEP_EMERGENCY_DISABLE_FILE", "").strip()
                else None
            ),
        )


@dataclass(frozen=True)
class LocalServiceRuntime:
    config: LocalServiceConfig
    resources: ResourceCollection
    github_webhook_ingress: GitHubWebhookIngress | None = None

    @classmethod
    def load_verified_resources(cls, config: LocalServiceConfig) -> ResourceCollection:
        """Verify checkout and load Resources without publishing readiness."""
        if config.service_name == "event-controller" and not config.github_webhook_secret:
            raise LocalServiceConfigurationError(
                "event-controller requires a GitHub webhook secret"
            )
        if config.resource_revision is not None:
            verify_resource_checkout(
                config.repository_root,
                config.resource_revision,
                require_detached=config.execution_environment == "dogfood",
                autocrlf=config.resource_git_autocrlf,
            )
        resources = ResourceLoader(
            config.repository_root,
            schema_root=config.resource_schema_root,
        ).load()
        if config.service_name in {"workflow-runtime", "agent-resolver"}:
            from aep.model_selection import validate_selection_providers
            from aep.model_providers import SUPPORTED_MODEL_PROVIDERS

            validate_selection_providers(resources, SUPPORTED_MODEL_PROVIDERS)
        return resources

    @classmethod
    def initialize(cls, config: LocalServiceConfig) -> "LocalServiceRuntime":
        return cls._initialize_from_verified_resources(config, cls.load_verified_resources(config))

    @classmethod
    def _initialize_from_verified_resources(
        cls, config: LocalServiceConfig, resources: ResourceCollection
    ) -> "LocalServiceRuntime":
        """Finish startup with the exact bundle from load_verified_resources."""
        workspace = resources.workspace
        repository = workspace.data["spec"]["repository"]
        expected = (
            config.repository_provider,
            config.repository_owner,
            config.repository_name,
        )
        actual = (repository["provider"], repository["owner"], repository["name"])
        if actual != expected:
            raise LocalServiceConfigurationError(
                "configured repository does not match the Workspace repository: "
                f"configured={expected!r}, workspace={actual!r}"
            )
        if (workspace.name, workspace.version) != (
            config.workspace_name,
            config.workspace_version,
        ):
            raise LocalServiceConfigurationError(
                "configured Workspace does not match the loaded Workspace: "
                f"configured={config.workspace_name}:{config.workspace_version}, "
                f"loaded={workspace.name}:{workspace.version}"
            )

        service_state = config.state_root / config.service_name
        service_state.mkdir(parents=True, exist_ok=True)
        if config.service_name == "workflow-runtime":
            # The shared aep-state volume carries checkout ownership across
            # adapter restarts. Source objects and mutable worktrees remain in
            # separate directories under that same durable boundary.
            local_checkout_registry(config.state_root)
            (config.state_root / "repository-cache").mkdir(
                parents=True, exist_ok=True
            )
            (config.state_root / "execution-worktrees").mkdir(
                parents=True, exist_ok=True
            )
        marker = service_state / "ready.json"
        marker.write_text(
            json.dumps(
                {
                    "service": config.service_name,
                    "workspace": f"{workspace.name}:{workspace.version}",
                    "environment": config.execution_environment,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        ingress = None
        if config.service_name == "event-controller":
            ingress = GitHubWebhookIngress(
                secret=config.github_webhook_secret,
                repository_owner=config.repository_owner,
                repository_name=config.repository_name,
                dispatcher=SQLiteReconciliationDispatcher(
                    config.state_root / "shared" / "github-webhook.sqlite3"
                ),
                evidence_sink=_write_ingress_evidence,
                max_body_bytes=config.github_webhook_max_body_bytes,
            )
        return cls(config=config, resources=resources, github_webhook_ingress=ingress)

    def health(self) -> dict[str, Any]:
        workspace = self.resources.workspace
        health = {
            "status": (
                "disabled" if self.emergency_disabled() else "ready"
            ),
            "service": self.config.service_name,
            "environment": self.config.execution_environment,
            "repository": (
                f"{self.config.repository_provider}:"
                f"{self.config.repository_owner}/{self.config.repository_name}"
            ),
            "workspace": f"{workspace.name}:{workspace.version}",
            "persistence": "local-directory",
        }
        if self.config.resource_revision is not None:
            health["resourceRevision"] = self.config.resource_revision
        return health

    def emergency_disabled(self) -> bool:
        marker = self.config.emergency_disable_file
        return marker is not None and marker.exists()

    def resolved_configuration(self) -> dict[str, Any]:
        return {
            "workspace": format_ref(self.resources.workspace.ref),
            "resources": [format_ref(resource.ref) for resource in self.resources.resources],
        }


class LocalServiceServer(ThreadingHTTPServer):
    runtime: LocalServiceRuntime


class LocalServiceHandler(BaseHTTPRequestHandler):
    """Small read-only API shared by the local service adapters."""

    server: LocalServiceServer

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        if self.path == "/healthz":
            health = self.server.runtime.health()
            self._send_json(503 if health["status"] != "ready" else 200, health)
            return
        if (
            self.path == "/v1/resources"
            and self.server.runtime.config.service_name == "resource-controller"
        ):
            self._send_json(200, self.server.runtime.resolved_configuration())
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        ingress = self.server.runtime.github_webhook_ingress
        if self.path != WEBHOOK_PATH or ingress is None:
            self._send_json(404, {"error": "not_found"})
            return
        if self.server.runtime.emergency_disabled():
            self._send_json(
                503, {"status": "rejected", "code": "emergency_disabled"}
            )
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(
                400, {"status": "rejected", "code": "invalid_content_length"}
            )
            return
        if content_length < 0:
            self._send_json(
                400, {"status": "rejected", "code": "invalid_content_length"}
            )
            return
        if content_length > ingress.max_body_bytes:
            response = ingress.handle(
                headers=dict(self.headers.items()),
                raw_body=b"\0" * (ingress.max_body_bytes + 1),
            )
            self._send_json(response.status_code, response.body)
            return
        read_length = min(content_length, ingress.max_body_bytes + 1)
        raw_body = self.rfile.read(read_length)
        response = ingress.handle(headers=dict(self.headers.items()), raw_body=raw_body)
        self._send_json(response.status_code, response.body)

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, status: int, value: Mapping[str, Any]) -> None:
        body = json.dumps(value, sort_keys=True).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # A cancelled/timed-out probe can disconnect during headers or body.
            # End this request without treating the peer's departure as a fault
            # in the service or retrying any completed webhook dispatch.
            self.close_connection = True


def create_server(config: LocalServiceConfig) -> LocalServiceServer:
    runtime = LocalServiceRuntime.initialize(config)
    server = LocalServiceServer(("0.0.0.0", config.port), LocalServiceHandler)
    server.runtime = runtime
    return server


def _write_ingress_evidence(evidence: Mapping[str, Any]) -> None:
    print(json.dumps(evidence, sort_keys=True), flush=True)


def verify_resource_checkout(
    repository_root: Path,
    expected: str,
    *,
    require_detached: bool,
    autocrlf: str | None = None,
) -> None:
    if autocrlf not in {None, "false", "input", "true"}:
        raise LocalServiceConfigurationError(
            "AEP_RESOURCE_GIT_AUTOCRLF must be false, input, or true"
        )
    if len(expected) != 40 or any(
        character not in "0123456789abcdef" for character in expected
    ):
        raise LocalServiceConfigurationError(
            "AEP_RESOURCE_REVISION must be a lowercase 40-character Git commit"
        )
    try:
        command = [
            "git",
            "--no-optional-locks",
            "-c",
            f"safe.directory={repository_root}",
            *(["-c", f"core.autocrlf={autocrlf}"] if autocrlf else []),
            "-C",
            str(repository_root),
        ]
        completed = subprocess.run(
            [*command, "rev-parse", "HEAD"], check=True,
            capture_output=True, text=True, timeout=_RESOURCE_GIT_TIMEOUT_SECONDS,
        )
        status = subprocess.run(
            [*command, "status", "--porcelain=v1", "--untracked-files=all"],
            check=True, capture_output=True, text=True,
            timeout=_RESOURCE_GIT_TIMEOUT_SECONDS,
        )
        symbolic = subprocess.run(
            [*command, "symbolic-ref", "-q", "HEAD"],
            check=False, capture_output=True, text=True,
            timeout=_RESOURCE_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        raise LocalServiceConfigurationError(
            "the Resource checkout revision could not be verified"
        ) from None
    actual = completed.stdout.strip().lower()
    if actual != expected:
        raise LocalServiceConfigurationError(
            "the Resource checkout does not match AEP_RESOURCE_REVISION: "
            f"configured={expected}, loaded={actual}"
        )
    if status.stdout:
        raise LocalServiceConfigurationError(
            "the Resource checkout must be clean before Resources are loaded; "
            "if host Git reports a clean Windows CRLF checkout, set "
            "AEP_RESOURCE_GIT_AUTOCRLF=true to match its line-ending policy "
            "and recreate the containers; actual edits and untracked files "
            "must still be resolved"
        )
    if require_detached and symbolic.returncode == 0:
        raise LocalServiceConfigurationError(
            "the dogfood Resource checkout must be detached at its pinned revision"
        )
    if symbolic.returncode not in {0, 1}:
        raise LocalServiceConfigurationError(
            "the Resource checkout attachment state could not be verified"
        )


class LocalMvpComposition:
    """Thread-backed composition used by the local smoke test."""

    def __init__(self, configs: Sequence[LocalServiceConfig]) -> None:
        names = [config.service_name for config in configs]
        if set(names) != set(MVP_SERVICE_PORTS) or len(names) != len(MVP_SERVICE_PORTS):
            raise LocalServiceConfigurationError(
                "local composition requires exactly one configuration for every MVP service"
            )
        self._configs = tuple(configs)
        self._servers: list[LocalServiceServer] = []
        self._threads: list[Thread] = []

    def __enter__(self) -> "LocalMvpComposition":
        try:
            for config in self._configs:
                server = create_server(config)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                self._servers.append(server)
                self._threads.append(thread)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_: object) -> None:
        for server in self._servers:
            server.shutdown()
            server.server_close()
        for thread in self._threads:
            thread.join(timeout=5)
        self._servers.clear()
        self._threads.clear()

    @property
    def addresses(self) -> Mapping[str, str]:
        return MappingProxyType(
            {
                server.runtime.config.service_name: (
                    f"http://127.0.0.1:{server.server_address[1]}"
                )
                for server in self._servers
            }
        )


def _serve() -> None:
    server = create_server(LocalServiceConfig.from_env())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _check_health(url: str) -> None:
    with urlopen(url, timeout=2) as response:  # noqa: S310 - explicit local health URL
        if response.status != 200:
            raise SystemExit(1)
        value = json.load(response)
        if value.get("status") != "ready":
            raise SystemExit(1)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("serve", help="start the configured local service adapter")
    health_parser = subparsers.add_parser("check-health", help="verify a health endpoint")
    health_parser.add_argument("--url", required=True)
    args = parser.parse_args(argv)
    if args.command == "serve":
        _serve()
    else:
        _check_health(args.url)


if __name__ == "__main__":
    main()
