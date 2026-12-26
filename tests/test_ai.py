"""AI backends and the chat route, with stand-ins for the model runtimes."""

import base64
import io
import json
import platform
import struct
import types

import numpy as np
import pytest

from ai_backends import BACKENDS, backend_names, rv2
from test_security import ADMIN_IP, OUTSIDE_IP, load_app  # noqa: F401  (fixture)


class _Tokenizer:
    def __init__(self, model):
        pass

    def encode(self, text):
        return [ord(c) for c in text]

    def create_stream(self):
        return types.SimpleNamespace(decode=lambda token: chr(token) if token > 1 else "\ufffd")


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

class _EmbeddingTokenizer:
    @staticmethod
    def from_file(path):
        assert path.endswith("vectors/tokenizer.json")
        return types.SimpleNamespace(no_padding=lambda: None, no_truncation=lambda: None,
                                     encode=lambda text: types.SimpleNamespace(ids=[ord(c) for c in text] + [1]))


class _Session:
    def __init__(self, path, providers):
        assert path.endswith("vectors/model.onnx")

    def get_inputs(self):
        return [types.SimpleNamespace(name=n, shape=s) for n, s in (
            ("input_ids", ["b", "s"]), ("attention_mask", ["b", "t"]), ("past_key_values.0.key", ["b", 1, "p", 1]))]

    def run(self, outputs, inputs):
        # The vector of a text is (3, 4, how many tokens it has, its last token); earlier rows must not be used
        assert outputs == ["logits"] and inputs["past_key_values.0.key"].shape == (1, 1, 0, 1)
        tokens = inputs["input_ids"]
        assert inputs["attention_mask"].shape == tokens.shape
        output = np.zeros((1, tokens.size, 4), np.float32)
        output[0, -1] = 3, 4, tokens.size, tokens[0, -1]
        return [output]


@pytest.fixture
def chat(load_app, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(rv2, "og", types.SimpleNamespace(
        Model=lambda path: path, Tokenizer=_Tokenizer, GeneratorParams=_Params, Generator=_Generator))
    monkeypatch.setattr(rv2, "ort", types.SimpleNamespace(InferenceSession=_Session))
    monkeypatch.setattr(rv2, "tokenizers", types.SimpleNamespace(Tokenizer=_EmbeddingTokenizer))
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


def test_end_token_is_not_part_of_the_reply(chat, tmp_path):
    config = tmp_path / "models" / "rv2" / "Org" / "tiny" / "genai_config.json"
    for end in (ord("o"), [1, ord("o")]):
        config.write_text(json.dumps({"model": {"eos_token_id": end}}))
        assert chat(model="tiny").get_json()["choices"][0]["message"]["content"] == "hell"


def test_chat_completion_streams(chat):
    r = chat(model="tiny", stream=True)
    assert r.mimetype == "text/event-stream"
    assert r.text.count("data: {") == 5
    assert r.text.endswith("data: [DONE]\n\n")


def test_chat_errors(chat):
    assert chat().status_code == 400
    assert chat(model="missing").status_code == 404
    assert chat(model="tiny", ip=OUTSIDE_IP).status_code == 403


@pytest.fixture
def embed(chat, tmp_path):
    model_dir = tmp_path / "models" / "rv2" / "claude" / "vectors"
    model_dir.mkdir(parents=True)
    (model_dir / "genai_config.json").write_text(json.dumps({"model": {"vocab_size": 4, "eos_token_id": 1, "context_length": 10}}))

    def _post(path="/v1/embeddings", ip=ADMIN_IP, **body):
        return chat.app.app.test_client().post(path, json=body, environ_base={"REMOTE_ADDR": ip})

    _post.app = chat.app
    _post.chat = chat
    return _post


def test_openai_embeddings(embed):
    r = embed(model="vectors", input=["hey", "x" * 50]).get_json()
    assert [(d["index"], d["embedding"]) for d in r["data"]] == [(0, [3, 4, 4, 1]), (1, [3, 4, 10, 1])]  # long text cut, with its end marker
    assert r["usage"] == {"prompt_tokens": 14, "total_tokens": 14}
    r = embed(model="claude/vectors", input="hey", encoding_format="base64").get_json()
    assert struct.unpack("<4f", base64.b64decode(r["data"][0]["embedding"])) == (3, 4, 4, 1)


def test_ollama_embed(embed):
    r = embed("/api/embed", model="vectors", input="hey", dimensions=2).get_json()
    assert r["embeddings"] == [pytest.approx([0.6, 0.8])]
    assert (r["model"], r["prompt_eval_count"]) == ("vectors", 4)
    r = embed.app.app.test_client().post("/api/embed", data='{"model": "vectors", "input": "hey"}', environ_base={"REMOTE_ADDR": ADMIN_IP})
    assert r.status_code == 200


@pytest.mark.parametrize("path", ["/v1/embeddings", "/api/embed"])
def test_embedding_errors(embed, path):
    good = {"model": "vectors", "input": "hey"}
    for wrong in ({"model": None}, {"input": None}, {"input": []}, {"input": ["a", 1]}, {"input": [1, 2]},
                  {"dimensions": 0}, {"dimensions": True}, {"dimensions": "2"}):
        assert embed(path, **{**good, **wrong}).status_code == 400, wrong
    client = embed.app.app.test_client()
    assert client.post(path, json=["vectors"], environ_base={"REMOTE_ADDR": ADMIN_IP}).status_code == 400
    assert embed(path, model="missing", input="hey").status_code == 404
    r = embed(path, model="tiny", input="hey")
    assert r.status_code == 404 and "can't make embeddings" in r.text
    assert embed(path, ip=OUTSIDE_IP, **good).status_code == 403
    embed.app.CONFIG["ai"]["enabled"] = False
    assert embed(path, **good).status_code == 503


def test_embedding_model_cannot_chat(embed):
    r = embed.chat(model="vectors")
    assert r.status_code == 404 and "can't chat" in r.text


def test_embedding_takes_limited_time(embed, monkeypatch):
    monkeypatch.setattr(rv2, "EMBED_SECONDS", 0)
    backend = embed.app.ai_engine._backends["rv2"]
    with backend._embedding:  # another request is at work
        r = embed(model="vectors", input=["a", "b"])
    assert r.status_code == 503 and "0 of 2" in r.text
    assert embed(model="vectors", input="a").status_code == 200


def test_embedding_texts_are_not_logged(embed, monkeypatch):
    monkeypatch.setattr(embed.app.ai_engine, "_get_pg_conn", lambda: pytest.fail("used PostgreSQL"))
    assert embed(model="vectors", input="private").status_code == 200


def test_llama3_models_get_their_own_prompt_format(tmp_path):
    model, messages = {"directory_path": str(tmp_path)}, [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi "}]
    assert rv2.prompt_builder(model) is rv2.build_chatml_prompt
    (tmp_path / "tokenizer_config.json").write_text('{"chat_template": "<|start_header_id|>"}')
    assert rv2.prompt_builder(model)(messages) == (
        "<|start_header_id|>system<|end_header_id|>\n\nBe brief.<|eot_id|>"
        "<|start_header_id|>user<|end_header_id|>\n\nhi<|eot_id|><|start_header_id|>assistant<|end_header_id|>\n\n")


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
        if path == "/api/embed":
            sent.update(json.loads(req.data))
            return io.BytesIO(b'{"embeddings": [[1, 2]], "prompt_eval_count": 4}')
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
    usage = {}
    assert backend.embed(model, ["hi"], usage) == [[1, 2]]
    assert sent["input"] == ["hi"] and usage == {"prompt_tokens": 4}
