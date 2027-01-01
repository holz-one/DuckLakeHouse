"""The AI addresses, which pass requests on to the HomeLabAIsrv hub. A small HTTP server stands in for the hub."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from test_security import ADMIN_IP, OUTSIDE_IP, load_app  # noqa: F401  (fixture)

KEY = "hla_test_key_for_the_fake_hub"


class FakeHub(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *args):
        pass

    def _reply(self, status, body, content_type="application/json", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        FakeHub.seen.append({"method": self.command, "path": self.path, "auth": self.headers.get("Authorization"),
                             "body": json.loads(body) if body else None})
        return json.loads(body) if body else {}

    def do_GET(self):
        self._record()
        if self.path == "/health":
            return self._reply(200, {"status": "ok", "nodes": 3, "nodes_up": 2})
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            return self._reply(401, {"error": {"message": "bad key", "type": "authentication_error"}})
        if self.path == "/v1/models":
            return self._reply(200, {"object": "list", "data": [
                {"id": "local/qwen2.5:0.5b", "nodes": ["rv2"], "capabilities": ["chat"], "context_length": 4096, "size_mb": 400.4}]})
        if self.path == "/api/tags":
            return self._reply(200, {"models": [{"name": "qwen2.5:0.5b"}]})
        return self._reply(404, {"error": "not found"})

    def do_POST(self):
        body = self._record()
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            return self._reply(401, {"error": {"message": "bad key", "type": "authentication_error"}})
        if body.get("model") == "busy":
            return self._reply(429, {"error": {"message": "queue full", "type": "rate_limit_error"}}, extra={"Retry-After": "3"})
        if body.get("stream"):
            events = b"".join(f"data: {json.dumps({'n': i})}\n\n".encode() for i in range(3)) + b"data: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for line in events.split(b"\n\n"):
                if line:
                    self.wfile.write(line + b"\n\n")
                    self.wfile.flush()
            return
        return self._reply(200, {"path": self.path, "model": body.get("model")}, extra={"X-Served-By": "rv2", "Set-Cookie": "x=1"})


@pytest.fixture
def hub():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    FakeHub.seen = []
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def ai(load_app, hub, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AI_HUB_KEY", KEY)
    app = load_app(ai={"enabled": True, "hub_url": hub},
                   security={"allow_remote_ai": False, "ai_allowed_cidrs": ["10.0.2.0/24", "127.0.0.1/32"]})
    client = app.app.test_client()

    def call(method, path, ip=ADMIN_IP, **kwargs):
        return getattr(client, method)(path, environ_base={"REMOTE_ADDR": ip}, **kwargs)
    call.app = app
    return call


def test_chat_is_passed_on_with_the_hub_key(ai):
    r = ai("post", "/v1/chat/completions", json={"model": "local/qwen2.5:0.5b", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    assert r.get_json() == {"path": "/v1/chat/completions", "model": "local/qwen2.5:0.5b"}
    assert r.headers["X-Served-By"] == "rv2"
    assert "Set-Cookie" not in r.headers  # only a few of the hub's headers come back
    assert FakeHub.seen[-1]["auth"] == f"Bearer {KEY}"
    assert FakeHub.seen[-1]["body"]["messages"][0]["content"] == "hi"


@pytest.mark.parametrize("path", ["/v1/completions", "/v1/embeddings", "/api/chat", "/api/generate", "/api/embed",
                                  "/api/embeddings", "/api/show", "/api/pull"])
def test_every_post_address_is_passed_on(ai, path):
    r = ai("post", path, json={"model": "m"})
    assert (r.status_code, r.get_json()["path"]) == (200, path)


def test_ollama_requests_without_a_content_type(ai):
    r = ai("post", "/api/embed", data=json.dumps({"model": "m", "input": "x"}))
    assert r.status_code == 200 and FakeHub.seen[-1]["body"] == {"model": "m", "input": "x"}


def test_lists(ai):
    assert ai("get", "/v1/models").get_json()["data"][0]["id"] == "local/qwen2.5:0.5b"
    assert ai("get", "/api/tags").get_json() == {"models": [{"name": "qwen2.5:0.5b"}]}


def test_streams_come_through(ai):
    r = ai("post", "/v1/chat/completions", json={"model": "m", "stream": True}, buffered=False)
    assert r.status_code == 200
    assert r.headers["Content-Type"].startswith("text/event-stream")
    assert r.headers["X-Accel-Buffering"] == "no"
    text = b"".join(r.response).decode()
    assert text.count("data: ") == 4 and text.endswith("data: [DONE]\n\n")


def test_hub_errors_come_back_as_they_are(ai):
    r = ai("post", "/v1/chat/completions", json={"model": "busy"})
    assert (r.status_code, r.headers["Retry-After"]) == (429, "3")
    assert r.get_json()["error"]["type"] == "rate_limit_error"


def test_network_rule_still_applies(ai):
    r = ai("post", "/v1/chat/completions", ip=OUTSIDE_IP, json={"model": "m"})
    assert r.status_code == 403 and FakeHub.seen == []
    ai.app.CONFIG["security"]["allow_remote_ai"] = True
    assert ai("post", "/v1/chat/completions", ip=OUTSIDE_IP, json={"model": "m"}).status_code == 200


def test_switched_off_or_not_set_up(ai, monkeypatch):
    ai.app.CONFIG["ai"]["enabled"] = False
    r = ai("post", "/v1/chat/completions", json={"model": "m"})
    assert r.status_code == 503 and "switched off" in r.get_json()["error"]["message"]
    ai.app.CONFIG["ai"]["enabled"] = True
    monkeypatch.delenv("AI_HUB_KEY")
    r = ai("post", "/api/chat", json={"model": "m"})
    assert r.status_code == 503 and "AI_HUB_KEY" in r.get_json()["error"]  # Ollama's form of an error
    assert FakeHub.seen == []


def test_hub_that_does_not_answer(ai):
    ai.app.CONFIG["ai"]["hub_url"] = "http://127.0.0.1:9"
    r = ai("post", "/v1/embeddings", json={"model": "m"})
    assert r.status_code == 502 and r.get_json()["error"]["type"] == "server_error"


def test_wrong_key_is_the_hubs_401(ai, monkeypatch):
    monkeypatch.setenv("AI_HUB_KEY", "hla_wrong")
    assert ai("post", "/v1/chat/completions", json={"model": "m"}).status_code == 401


def test_console_status(ai):
    status = ai("get", "/services/ai").get_json()
    assert status["available"] and status["key_set"] and status["hub"]["nodes_up"] == 2
    assert KEY not in json.dumps(status)
    models = ai("get", "/ai/models").get_json()["models"]
    assert models == [{"id": "local/qwen2.5:0.5b", "status": "ready", "directory_path": "rv2", "model_type": "chat",
                       "context_length": 4096, "disk_size_mb": 400}]


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/embeddings", "/api/embed"])
def test_app_keys_work_for_ai_only_while_it_is_on(ai, path):
    app = ai.app
    app.CONFIG["auth"] = {**app.CONFIG.get("auth", {}), "require_api_key": True}
    key = app.auth_store().create_api_key("MailData")

    def post(headers):
        return ai("post", path, json={"model": "m"}, headers=headers).status_code

    with_key = {"Authorization": f"Bearer {key}"}
    assert (post(with_key), post({})) == (200, 401)
    assert FakeHub.seen[-1]["auth"] == f"Bearer {KEY}"  # the app's own key isn't sent on
    app.CONFIG["ai"]["enabled"] = False
    assert (post(with_key), post({})) == (503, 401)


def test_old_ai_routes_are_gone(ai):
    assert ai("post", "/ai/models/sync").status_code in (404, 405)
    assert not [r for r in ai.app.app.url_map.iter_rules() if r.rule.startswith("/models/")]
