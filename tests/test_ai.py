"""AI backends and the chat route, with stand-ins for the model runtimes."""

import io
import json
import platform
import types

import pytest

from ai_backends import BACKENDS, backend_names, rv2
from test_security import ADMIN_IP, OUTSIDE_IP, load_app  # noqa: F401  (fixture)


class _Tokenizer:
    def __init__(self, model):
        pass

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
def chat(load_app, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(rv2, "og", types.SimpleNamespace(
        Model=lambda path: path, Tokenizer=_Tokenizer, GeneratorParams=_Params, Generator=_Generator))
    model_dir = tmp_path / "models" / "rv2" / "Org" / "tiny"
    model_dir.mkdir(parents=True)
    (model_dir / "genai_config.json").write_text("{}")
    app = load_app(ai={"enabled": True, "backends": ["rv2"]}, storage={"models_dir": str(tmp_path / "models")})

    def _post(ip=ADMIN_IP, **body):
        body.setdefault("messages", [{"role": "user", "content": "hi"}])
        return app.app.test_client().post("/v1/chat/completions", json=body, environ_base={"REMOTE_ADDR": ip})

    _post.app = app
    return _post


def test_chat_completion(chat):
    for model in ("Org/tiny", "tiny"):
        r = chat(model=model)
        assert r.status_code == 200
        assert r.get_json()["choices"][0]["message"]["content"] == "hello"
        assert r.get_json()["usage"]["completion_tokens"] == 5
    assert chat.app.ai_engine.get_loaded_models() == ["Org/tiny"]
    assert chat.app.ai_engine.unload_all() == 1


def test_chat_completion_streams(chat):
    r = chat(model="tiny", stream=True)
    assert r.mimetype == "text/event-stream"
    assert r.text.count("data: {") == 5
    assert r.text.endswith("data: [DONE]\n\n")


def test_chat_errors(chat):
    assert chat().status_code == 400
    assert chat(model="missing").status_code == 404
    assert chat(model="tiny", ip=OUTSIDE_IP).status_code == 403


@pytest.mark.parametrize("machine,ai,expected", [
    ("riscv64", {}, ["rv2"]),
    ("aarch64", {"backends": "auto"}, ["rkllm"]),
    ("aarch64", {"ollama_url": "http://10.0.2.30:11434"}, ["rkllm", "ollama"]),
    ("x86_64", {}, ["huggingface", "ollama"]),
    ("x86_64", {"backends": ["rv2", "nope"]}, ["rv2"]),
])
def test_backend_selection(monkeypatch, machine, ai, expected):
    monkeypatch.setattr(platform, "machine", lambda: machine)
    assert backend_names({"ai": ai}) == expected


@pytest.mark.parametrize("name", ["rkllm", "huggingface"])
def test_placeholders_say_so(load_app, tmp_path, name):  # noqa: F811
    app = load_app(ai={"enabled": True, "backends": [name]}, storage={"models_dir": str(tmp_path / "models")})
    client = app.app.test_client()
    status = client.get("/services/ai").get_json()["backends"][0]
    assert not status["available"] and "not implemented" in status["reason"]
    assert status["location"].endswith(f"models/{name}")
    r = client.post("/v1/chat/completions", json={"model": "x"}, environ_base={"REMOTE_ADDR": ADMIN_IP})
    assert r.status_code == 503


def test_models_dir_from_before_rv2_folder(tmp_path):
    (tmp_path / "Org" / "tiny").mkdir(parents=True)
    (tmp_path / "Org" / "tiny" / "genai_config.json").write_text("{}")
    models = BACKENDS["rv2"]({"storage": {"models_dir": str(tmp_path)}}).list_models()
    assert [m["id"] for m in models] == ["Org/tiny"]


def test_ollama(monkeypatch):
    sent = {}

    def fake_urlopen(req, timeout):
        path = req.full_url.removeprefix("http://ollama.test:11434")
        if path == "/api/chat":
            sent.update(json.loads(req.data))
            lines = [{"message": {"content": "he"}}, {"message": {"content": "llo"}},
                     {"message": {"content": ""}, "done": True, "prompt_eval_count": 3, "eval_count": 2}]
            return io.BytesIO(b"\n".join(json.dumps(x).encode() for x in lines))
        return io.BytesIO(json.dumps({"/api/version": {}, "/api/tags": {"models": [{"name": "tiny:1b", "size": 1048576}]}}[path]).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    backend = BACKENDS["ollama"]({"ai": {"ollama_url": "http://ollama.test:11434/"}})
    model = backend.list_models()[0]
    assert (model["id"], model["disk_size_mb"]) == ("ollama/tiny:1b", 1.0)
    usage = {}
    options = {"max_tokens": 8, "temperature": 0, "repetition_penalty": 1, "context_length": 64}
    assert list(backend.chat(model, [{"role": "user", "content": "hi"}], options, usage)) == ["he", "llo"]
    assert sent["model"] == "tiny:1b" and sent["options"]["num_predict"] == 8
    assert usage == {"prompt_tokens": 3, "completion_tokens": 2}
