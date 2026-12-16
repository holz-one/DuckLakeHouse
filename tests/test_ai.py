"""AI chat route tests, with a stand-in for onnxruntime-genai (no model needed)."""

import types

import pytest

import aisrv
from test_security import ADMIN_IP, OUTSIDE_IP, load_app  # noqa: F401  (fixture)


class _Tokenizer:
    def encode(self, text):
        return [ord(c) for c in text]

    def decode(self, token):
        return chr(token)


class _Params:
    def __init__(self, model):
        pass

    def set_search_options(self, **options):
        pass


class _Generator:
    def __init__(self, model, params):
        self.pending = [ord(c) for c in "hello"]

    def is_done(self):
        return not self.pending

    def compute_logits(self):
        pass

    def generate_next_token(self):
        self.token = self.pending.pop(0)

    def get_next_tokens(self):
        return [self.token]


@pytest.fixture
def chat(load_app, monkeypatch):  # noqa: F811
    app = load_app(ai={"enabled": True})
    monkeypatch.setattr(app, "OG_AVAILABLE", True)
    monkeypatch.setattr(aisrv, "OG_AVAILABLE", True)
    monkeypatch.setattr(aisrv, "og", types.SimpleNamespace(GeneratorParams=_Params, Generator=_Generator))
    monkeypatch.setattr(aisrv, "loaded_models", {"tiny": {"model": object(), "tokenizer": _Tokenizer()}})
    monkeypatch.setattr(aisrv, "get_model_path", lambda *args: None)
    monkeypatch.setattr(aisrv, "log_chat_interaction", lambda *args, **kwargs: None)

    def _post(ip=ADMIN_IP, **body):
        body.setdefault("messages", [{"role": "user", "content": "hi"}])
        return app.app.test_client().post("/v1/chat/completions", json=body, environ_base={"REMOTE_ADDR": ip})

    return _post


def test_chat_completion(chat):
    r = chat(model="tiny")
    assert r.status_code == 200
    assert r.get_json()["choices"][0]["message"]["content"] == "hello"


def test_chat_completion_streams(chat):
    r = chat(model="tiny", stream=True)
    assert r.mimetype == "text/event-stream"
    assert r.text.count("data: {") == 5
    assert r.text.endswith("data: [DONE]\n\n")


def test_chat_errors(chat):
    assert chat().status_code == 400
    assert chat(model="missing").status_code == 404
    assert chat(model="tiny", ip=OUTSIDE_IP).status_code == 403
