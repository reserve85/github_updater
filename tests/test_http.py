"""Redirects must not hand the GitHub token to another host."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request

import pytest

from github_updater.http import auth_headers, urlopen


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - name given by http.server
        target = self.server.redirect_to
        if target and self.path == "/start":
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()
            return
        body = (self.headers.get("Authorization") or "none").encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def servers():
    running = [HTTPServer(("127.0.0.1", 0), _Handler) for _ in range(2)]
    for server in running:
        server.redirect_to = ""
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield running
    for server in running:
        server.shutdown()
        server.server_close()


def _get(server) -> str:
    url = f"http://127.0.0.1:{server.server_port}/start"
    with urlopen(Request(url, headers=auth_headers("secret")), timeout=5) as response:
        return response.read().decode()


def test_token_is_dropped_on_another_host(servers):
    api, storage = servers
    api.redirect_to = f"http://127.0.0.1:{storage.server_port}/file"
    assert _get(api) == "none"


def test_token_is_kept_on_the_same_host(servers):
    api, _ = servers
    api.redirect_to = f"http://127.0.0.1:{api.server_port}/file"
    assert _get(api) == "token secret"


def test_auth_header_schemes():
    assert auth_headers("") == {}
    assert auth_headers("ghp_x") == {"Authorization": "token ghp_x"}
    assert auth_headers("github_pat_x") == {"Authorization": "Bearer github_pat_x"}
