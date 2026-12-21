"""Peer disconnects must not hide readiness or unrelated server failures."""
import errno
from http.client import RemoteDisconnected
import io
import json
from threading import Thread
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import urlopen

import pytest

from aep.local_service import LocalServiceHandler, LocalServiceServer


class FailingWriter:
    def __init__(self, error, fail_on):
        self.error = error
        self.fail_on = fail_on
        self.writes = []

    def write(self, data):
        self.writes.append(data)
        if len(self.writes) == self.fail_on:
            raise self.error
        return len(data)


def handler(writer):
    value = LocalServiceHandler.__new__(LocalServiceHandler)
    value.request_version = "HTTP/1.1"
    value.requestline = "GET /healthz HTTP/1.1"
    value.command = "GET"
    value.path = "/healthz"
    value.close_connection = False
    value.wfile = writer
    value.server = SimpleNamespace(runtime=SimpleNamespace(health=lambda: {"status": "ready"}))
    return value


@pytest.mark.parametrize("error", [BrokenPipeError, ConnectionResetError, ConnectionAbortedError])
@pytest.mark.parametrize("fail_on", [1, 2], ids=["headers", "body"])
def test_disconnected_health_client_closes_its_request(error, fail_on):
    request = handler(FailingWriter(error(), fail_on))
    request.do_GET()
    assert request.close_connection is True


def test_unrelated_response_write_failure_remains_visible():
    request = handler(FailingWriter(OSError(errno.EIO, "response write failed"), 2))
    with pytest.raises(OSError) as error:
        request.do_GET()
    assert error.value.errno == errno.EIO


@pytest.mark.parametrize("status", [200, 503])
def test_json_response_preserves_status_headers_and_body(status):
    stream = io.BytesIO()
    request = handler(stream)
    payload = {"status": "ready" if status == 200 else "disabled"}
    request._send_json(status, payload)
    headers, body = stream.getvalue().split(b"\r\n\r\n", 1)
    assert headers.startswith(f"HTTP/1.0 {status} ".encode())
    assert b"Content-Type: application/json" in headers
    assert f"Content-Length: {len(body)}".encode() in headers
    assert json.loads(body) == payload


def test_server_serves_next_probe_after_disconnect_without_error_traceback():
    class DisconnectOnce(LocalServiceHandler):
        def setup(self):
            super().setup()
            if self.server.disconnect_next:
                self.server.disconnect_next = False
                stream = self.wfile

                class DisconnectedStream:
                    def write(self, data):
                        raise BrokenPipeError("test client disconnected")

                    def __getattr__(self, name):
                        return getattr(stream, name)

                self.wfile = DisconnectedStream()

    errors = []
    server = LocalServiceServer(("127.0.0.1", 0), DisconnectOnce)
    server.runtime = SimpleNamespace(health=lambda: {"status": "ready"})
    server.disconnect_next = True
    server.handle_error = lambda *args: errors.append(args)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        address = f"http://127.0.0.1:{server.server_port}/healthz"
        with pytest.raises((URLError, RemoteDisconnected)):
            urlopen(address, timeout=2)
        with urlopen(address, timeout=2) as response:
            assert response.status == 200
            assert json.load(response) == {"status": "ready"}
        assert errors == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
