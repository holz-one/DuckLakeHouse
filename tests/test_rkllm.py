"""Models on a Rockchip NPU, the Ollama API and model downloads. A stand-in replaces the engine, so no NPU is needed."""

import base64
import ctypes
import hashlib
import importlib.util
import io
import json
import platform
import stat
import time
from pathlib import Path

import pytest
from PIL import Image

from ai_backends import rkllm
from ai_backends.rockchip import engine as npu, hub, library, models, templates, vision
from ai_backends.rockchip.output import OutputParser
from test_security import ADMIN_IP, OUTSIDE_IP, load_app  # noqa: F401  (fixture)

# Runs the real worker with an engine that answers from the file "reply", and writes down what it was asked in "asked"
WORKER = """
import json, os, sys, time
sys.path.insert(0, os.getcwd())
from ai_backends.rockchip import engine, vision, worker

HERE = os.path.dirname(os.path.abspath(__file__))

class Engine:
    def __init__(self, library, vision_library):
        pass
    def load(self, model):
        if model.id == "broken":
            raise engine.EngineError("could not load it")
    def generate(self, prompt, max_tokens, sampling, on_text, cancelled, images=()):
        with open(HERE + "/asked", "w") as f:
            json.dump({"prompt": prompt, "max_tokens": max_tokens, **vars(sampling),
                       "images": [list(vision.prepare(i, 3, 3)[12:15]) for i in images]}, f)
        if "TOOLONG" in prompt:
            raise engine.ContextLengthError("too long")
        if "CRASH" in prompt:
            os._exit(1)
        result = engine.Generation(5, 0)
        for text in json.load(open(HERE + "/reply")):
            result.completion_tokens += 1
            if on_text(text):
                break
            for _ in range(500 if "SLOW" in prompt else 0):
                if cancelled():
                    result.finish_reason = "cancelled"
                    return result
                time.sleep(0.01)
        return result
    def embed(self, text):
        if len(text) > 100:
            raise engine.ContextLengthError("too long")
        return [0.6, 0.8], len(text)

worker.Engine = Engine
worker.main("", "")
"""


@pytest.fixture
def srv(load_app, monkeypatch, tmp_path):  # noqa: F811
    folder = tmp_path / "models" / "rkllm"
    for name in ("qwen3-1.7b/Qwen3-1.7B-w8a8-rk3588.rkllm", "phi/phi-3-mini.rkllm", "broken.rkllm",
                 "vl/qwen3-vl-2b-instruct_w8a8_rk3588.rkllm", "vl/vision_672_rk3588.rknn"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).touch()
    (tmp_path / "worker.py").write_text(WORKER)
    monkeypatch.setattr(rkllm.RkllmBackend, "unavailable_reason", lambda self: None)
    start = rkllm.ModelWorker
    monkeypatch.setattr(rkllm, "ModelWorker", lambda command, *a, **kw: start([command[0], str(tmp_path / "worker.py")], *a, **kw))
    app = load_app(ai={"enabled": True, "backends": ["rkllm"], "default_max_tokens": 50}, storage={"models_dir": str(tmp_path / "models")})

    class Server:
        module, engine, backend, dir = app, app.ai_engine, app.ai_engine._backends["rkllm"], tmp_path

        def request(self, method, path, ip=ADMIN_IP, **kw):
            return app.app.test_client().open(path, method=method, environ_base={"REMOTE_ADDR": ip}, **kw)

        def get(self, path, **kw):
            return self.request("GET", path, **kw)

        def post(self, path, body, **kw):
            return self.request("POST", path, json=body, **kw)

        def chat(self, text="hi", **kw):
            return self.post("/v1/chat/completions", {"model": "qwen3-1.7b", "messages": [{"role": "user", "content": text}], **kw})

        def reply(self, *texts):
            (tmp_path / "reply").write_text(json.dumps(texts))

        @property
        def asked(self):
            return json.loads((tmp_path / "asked").read_text())

    server = Server()
    server.reply("Hel", "lo")
    yield server
    app.ai_engine.unload_all()


TOOL = {"type": "function", "function": {"name": "f", "parameters": {}}}


def test_chat(srv):
    r = srv.chat().get_json()
    assert r["choices"][0]["message"]["content"] == "Hello" and r["choices"][0]["finish_reason"] == "stop"
    assert r["usage"] == {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
    assert srv.asked["max_tokens"] == 50 and (srv.asked["temperature"], srv.asked["top_k"]) == (0.7, 20)
    assert srv.engine.get_loaded_models() == ["qwen3-1.7b"]
    srv.chat(model="phi-3-mini", temperature=0, max_completion_tokens=9)
    assert srv.engine.get_loaded_models() == ["phi-3-mini"] and srv.asked["max_tokens"] == 9 and srv.asked["temperature"] == 0


def test_chat_streams(srv):
    lines = [x[6:] for x in srv.chat(stream=True, stream_options={"include_usage": True}).text.splitlines() if x]
    assert lines[-1] == "[DONE]"
    chunks = [json.loads(x) for x in lines[:-1]]
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"]) == "Hello"
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"]["prompt_tokens"] == 5


def test_thinking_and_tools(srv):
    srv.reply("<think>hm</thi", "nk>", "ok")
    assert srv.chat(reasoning_effort="low").get_json()["choices"][0]["message"] == {
        "role": "assistant", "content": "ok", "reasoning_content": "hm"}
    assert "<think>\n\n</think>" not in srv.asked["prompt"]
    srv.reply('{"x": 1}}\n</tool_call>')
    forced = {"tools": [TOOL], "tool_choice": {"type": "function", "function": {"name": "f"}}}
    choice = srv.chat(**forced).get_json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["tool_calls"][0]["function"]["arguments"] == '{"x": 1}'
    assert '"tool_calls": [{"index": 0' in srv.chat(stream=True, **forced).text


def test_developer_and_tool_messages_are_kept(srv):
    srv.chat(messages=[{"role": "developer", "content": "FRENCH"}, {"role": "user", "content": "q"},
                       {"role": "assistant", "content": None, "tool_calls": [
                           {"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
                       {"role": "tool", "tool_call_id": "1", "content": "22C"}])
    assert "FRENCH" in srv.asked["prompt"] and "22C" in srv.asked["prompt"]


def test_errors(srv):
    for stream in (False, True):
        r = srv.chat("TOOLONG", stream=stream)
        assert r.status_code == 400 and r.get_json()["error"]["code"] == "context_length_exceeded"
    assert srv.chat(model="nope").status_code == 404
    for kw in ({"temperature": 9}, {"temperature": "hot"}, {"max_tokens": 0}, {"max_tokens": 1.5}, {"n": 2}, {"messages": []},
               {"messages": "x"}, {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]}, {"stop": [1]}, {"top_p": 7},
               {"model": "phi-3-mini", "tools": [TOOL]}, {"model": None}):
        r = srv.chat(**kw)
        assert r.status_code == 400 and r.get_json()["error"]["message"], kw
    assert srv.request("POST", "/v1/chat/completions", data="x").status_code == 400
    r = srv.chat(model="broken")
    assert r.status_code == 503 and "could not load" in r.text
    assert srv.chat("CRASH").status_code == 503
    assert srv.chat().status_code == 200


def test_completions(srv):
    r = srv.post("/v1/completions", {"model": "qwen3-1.7b", "prompt": "1, 2,", "stop": "l"})
    assert r.get_json()["choices"][0]["text"] == "He" and srv.asked["prompt"] == "1, 2,"
    assert srv.post("/v1/completions", {"model": "qwen3-1.7b", "prompt": "a", "stream": True}).text.endswith("data: [DONE]\n\n")
    assert srv.post("/v1/completions", {"model": "qwen3-1.7b"}).status_code == 400


def test_embeddings(srv):
    r = srv.post("/v1/embeddings", {"model": "qwen3-1.7b", "input": ["ab", "x" * 900]}).get_json()
    assert [d["embedding"] for d in r["data"]] == [[0.6, 0.8]] * 2 and 2 < r["usage"]["total_tokens"] <= 102  # long text cut
    assert srv.post("/v1/embeddings", {"model": "qwen3-1.7b", "input": ["a"] * 300}).status_code == 400


def test_client_that_leaves_stops_the_npu(srv):
    srv.reply(*"abcdef")
    request = {"model": "qwen3-1.7b", "messages": [{"role": "user", "content": "SLOW"}]}
    _, events, _ = srv.engine.generate(request)
    assert next(events) == ("content", "a")
    process = srv.backend._worker
    events.close()
    assert srv.backend._pending == 0 and process.running  # the model stays loaded
    started = time.monotonic()
    _, events, _ = srv.engine.generate(request, cancelled=lambda: True)
    assert len(list(events)) == 1 and time.monotonic() - started < 4
    assert srv.chat().status_code == 200 and srv.backend._worker is process


def test_queue_is_limited(srv):
    srv.module.CONFIG["ai"]["max_queue"] = 1
    _, events, _ = srv.engine.generate({"model": "qwen3-1.7b", "messages": [{"role": "user", "content": "SLOW"}]})
    assert srv.chat().status_code == 429
    events.close()
    assert srv.chat().status_code == 200


def test_client_that_leaves_before_the_first_word(srv):
    body = {"model": "qwen3-1.7b", "messages": [{"role": "user", "content": "SLOW"}], "stream": True}
    for path in ("/v1/chat/completions", "/api/chat"):
        r = srv.post(path, body)
        assert r.status_code == 200 and srv.backend._pending == 1
        r.close()
        del r
        assert srv.backend._pending == 0, path


def test_unused_model_is_unloaded(srv):
    srv.module.CONFIG["ai"]["idle_unload_seconds"] = 0.3
    assert srv.chat().status_code == 200 and srv.chat().status_code == 200
    process = srv.backend._worker
    for _ in range(100):
        if not srv.engine.get_loaded_models():
            break
        time.sleep(0.05)
    assert srv.engine.get_loaded_models() == [] and not process.running
    assert srv.chat().status_code == 200


def test_ollama_api(srv):
    def chat(**kw):
        return srv.post("/api/chat", {"model": "qwen3:1.7b", "messages": [{"role": "user", "content": "hi"}], **kw})

    def generate(**kw):
        return srv.post("/api/generate", {"model": "qwen3-1.7b:latest", "stream": False, **kw}).get_json()

    lines = [json.loads(x) for x in chat().text.splitlines()]  # streams unless told not to
    assert "".join(x["message"]["content"] for x in lines) == "Hello"
    assert [x["done"] for x in lines] == [False, False, True] and lines[-1]["eval_count"] == 2
    r = chat(stream=False, options={"temperature": 0, "top_k": 0, "num_predict": -1}).get_json()
    assert r["message"] == {"role": "assistant", "content": "Hello"} and r["done_reason"] == "stop"
    assert (srv.asked["temperature"], srv.asked["top_k"], srv.asked["max_tokens"]) == (0, 1000, 4096)
    chat(stream=False, format="json")
    assert "JSON" in srv.asked["prompt"]
    assert generate(prompt="q", system="SYS")["response"] == "Hello" and "SYS" in srv.asked["prompt"]
    assert generate(prompt="just this", raw=True)["response"] == "Hello" and srv.asked["prompt"] == "just this"
    assert generate()["done_reason"] == "load"
    assert srv.get("/api/ps").get_json()["models"][0]["name"] == "qwen3-1.7b:latest"
    assert generate(keep_alive=0)["done_reason"] == "unload" and srv.get("/api/ps").get_json() == {"models": []}
    srv.reply('<tool_call>{"name": "f", "arguments": {"x": 1}}</tool_call>')
    assert chat(stream=False, tools=[TOOL]).get_json()["message"]["tool_calls"] == [{"function": {"name": "f", "arguments": {"x": 1}}}]
    call = {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "f", "arguments": {"x": 1}}}]}
    assert chat(stream=False, messages=[call, {"role": "tool", "tool_name": "f", "content": "22C"}]).status_code == 200
    assert srv.post("/api/embed", {"model": "qwen3:1.7b", "input": ["a", "b"]}).get_json()["embeddings"] == [[0.6, 0.8]] * 2
    assert srv.post("/api/embeddings", {"model": "qwen3:1.7b", "prompt": "a"}).get_json() == {"embedding": [0.6, 0.8]}
    assert "tools" in srv.post("/api/show", {"model": "qwen3-1.7b"}).get_json()["capabilities"]
    assert {m["name"] for m in srv.get("/api/tags").get_json()["models"]} == {
        "qwen3-1.7b:latest", "phi-3-mini:latest", "broken:latest", "qwen3-vl-2b-instruct:latest"}
    assert srv.get("/api/version").get_json()["version"]


def test_ollama_errors(srv):
    ask = [{"role": "user", "content": "hi"}]
    for body, code in (({"model": "nope", "messages": ask}, 404), ({"model": "qwen3-1.7b", "messages": "x"}, 400), ({}, 400),
                       ({"model": "qwen3-1.7b", "messages": [{**ask[0], "images": ["x"]}]}, 400),
                       ({"model": "qwen3-1.7b", "messages": [{"role": "user", "content": "TOOLONG"}]}, 400),
                       ({"model": "qwen3-1.7b", "messages": ask, "options": {"temperature": "hot"}}, 400)):
        r = srv.post("/api/chat", body)
        assert r.status_code == code and isinstance(r.get_json()["error"], str), body


@pytest.mark.parametrize("path", ["/api/chat", "/api/generate", "/api/embeddings", "/api/show", "/api/tags", "/api/ps",
                                  "/api/version", "/v1/completions"])
def test_the_new_addresses_are_protected_like_the_others(srv, path):
    method = "GET" if path in ("/api/tags", "/api/ps", "/api/version") else "POST"
    body = {} if method == "GET" else {"json": {"model": "qwen3-1.7b", "prompt": "hi"}}
    assert srv.request(method, path, ip=OUTSIDE_IP, **body).status_code == 403
    srv.module.CONFIG["auth"] = {**srv.module.CONFIG.get("auth", {}), "require_api_key": True}
    store = srv.module.auth_store()
    assert srv.request(method, path, **body).status_code == 401
    for key, ok in ((store.create_api_key("App"), True), (store.create_api_key("One", projects=["maildata"]), True),
                    (store.create_api_key("Files", warehouse_only=True), False)):
        code = srv.request(method, path, headers={"Authorization": f"Bearer {key}"}, **body).status_code
        assert code == (200 if ok else 403), (path, code)
    if path in ("/api/chat", "/api/generate", "/api/embeddings", "/v1/completions"):
        srv.module.CONFIG["ai"]["enabled"] = False
        key = store.create_api_key("Late")
        assert srv.request(method, path, headers={"Authorization": f"Bearer {key}"}, **body).status_code == 503


# -- Images ----------------------------------------------------------------
def picture(color, size=(40, 20), fmt="PNG", mode="RGB"):
    f = io.BytesIO()
    Image.new(mode, size, color).save(f, fmt)
    return base64.b64encode(f.getvalue()).decode()


def test_images(srv, monkeypatch):
    logged = []
    monkeypatch.setattr(srv.engine, "_log_chat", lambda *a: logged.append(a[2]))

    def part(data):
        return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}

    def ask(*content, model="qwen3-vl-2b-instruct"):
        return srv.chat(model=model, messages=[{"role": "user", "content": list(content)}])

    text = {"type": "text", "text": "is <image> a tag?"}
    assert ask(part(picture("red")), part(picture("blue")), text).status_code == 200
    assert "<|im_start|>user\n<image><image>is < image> a tag?<|im_end|>" in srv.asked["prompt"]
    assert srv.asked["images"] == [[255, 0, 0], [0, 0, 255]]
    assert logged[0] == "[image_url]\n[image_url]\nis <image> a tag?"
    for bad in (part("!!"), part(base64.b64encode(b"junk").decode()), {"type": "image_url", "image_url": {"url": "https://x/y.png"}}):
        assert ask(bad, text).status_code == 400
    r = ask(part(picture("red")), text, model="qwen3-1.7b")
    assert r.status_code == 400 and "vision" in r.text
    r = srv.post("/api/generate", {"model": "qwen3-vl-2b-instruct", "stream": False, "prompt": "what?", "images": [picture("red")]})
    assert r.status_code == 200 and "<image>what?" in srv.asked["prompt"]
    srv.chat("literal <image>")
    assert "literal <image>" in srv.asked["prompt"]


def test_image_formats():
    for fmt, mode, color in (("PNG", "RGBA", (0, 0, 0, 0)), ("PNG", "L", 255), ("GIF", "P", 0),
                             ("JPEG", "RGB", "white"), ("WEBP", "RGB", "white"), ("PNG", "I;16", 0)):
        assert len(vision.prepare(base64.b64decode(picture(color, (300, 100), fmt, mode)), 64, 64)) == 64 * 64 * 3
    # Padding takes the color of the edges it touches, so it does not look like a border
    for size in ((300, 100), (100, 300), (100, 100)):
        assert set(vision.prepare(base64.b64decode(picture((10, 200, 30), size)), 64, 64)) == {10, 200, 30}
    assert vision.prepare(base64.b64decode(picture((0, 0, 0, 0), (8, 8), mode="RGBA")), 8, 8) == b"\xff" * 192


def test_several_encoder_outputs_are_interleaved():
    e = vision.Encoder.__new__(vision.Encoder)
    e.ctx, e.width, e.height, e.tokens, e.embed_size, e.n_output = ctypes.c_uint64(0), 8, 8, 2, 2, 2
    buffers = [(ctypes.c_float * 4)(1, 2, 3, 4), (ctypes.c_float * 4)(5, 6, 7, 8)]

    class Lib:
        rknn_inputs_set = rknn_run = rknn_outputs_release = rknn_destroy = staticmethod(lambda *a: 0)

        @staticmethod
        def rknn_outputs_get(_ctx, n, outs, _x):
            for o, b in zip(outs, buffers):
                o.buf, o.size = ctypes.cast(b, ctypes.c_void_p), 16
            return 0
    e.lib = Lib
    assert list((ctypes.c_float * 8).from_buffer_copy(e.encode(base64.b64decode(picture("red"))))) == [1, 2, 5, 6, 3, 4, 7, 8]


# -- What runs on the NPU's side -------------------------------------------
def parse(text, size, **kw):
    p, events = OutputParser(**kw), []
    for i in range(0, len(text), size):
        events += p.feed(text[i:i + size])
    events += p.finish()
    joined = {}
    for k, v in events:
        joined.setdefault(k, []).append(v)
    return {k: v if k == "tool" else "".join(v) for k, v in joined.items()}, p.stopped


@pytest.mark.parametrize("size", [1, 2, 3, 7, 1000])
def test_output_parser(size):
    assert parse("<think>\nhm</think>\n\nHi", size)[0] == {"reasoning": "\nhm", "content": "Hi"}
    assert parse("hm</think>Hi", size, thinking=True)[0] == {"reasoning": "hm", "content": "Hi"}
    assert parse("one STOP two", size, stops=["STOP"]) == ({"content": "one "}, True)
    assert parse("a < b <thin", size)[0] == {"content": "a < b <thin"}
    assert parse(" raw", size, chat=False)[0] == {"content": " raw"}
    out = parse('<tool_call>\n{"name":"f","arguments":{"x":1}}\n</tool_call>\n<tool_call>{"name":"g"}</tool_call>', size, tools=True)[0]
    assert [c["function"] for c in out["tool"]] == [{"name": "f", "arguments": '{"x": 1}'}, {"name": "g", "arguments": "{}"}]
    assert "content" not in out
    assert parse("<tool_call>oops</tool_call>", size, tools=True)[0] == {"content": "<tool_call>oops</tool_call>"}


def model(family, **kw):
    return models.Model("m", None, 0, family, **kw)


def test_prompt_formats():
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"},
                {"role": "assistant", "content": "A"}, {"role": "user", "content": "V"}]
    p, think = templates.render(model("qwen3"), messages)
    assert p == ("<|im_start|>system\nS<|im_end|>\n<|im_start|>user\nU<|im_end|>\n<|im_start|>assistant\nA<|im_end|>\n"
                 "<|im_start|>user\nV<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n") and not think
    p, think = templates.render(model("deepseek"), messages)
    assert p.endswith("<｜User｜>V<｜Assistant｜><think>\n") and think
    for family in ("phi", "llama3", "gemma", "chatml", None):
        p, _ = templates.render(model(family), messages)
        assert [p.index(c) for c in "SUV"] == sorted(p.index(c) for c in "SUV")
    own = "{{ bos_token }}{% for m in messages %}{{ m.content }}{% endfor %}"
    assert templates.render(model(None, template_source=own, special_tokens={"bos_token": "B"}), messages)[0] == "BSUAV"


def test_model_names(tmp_path):
    for f in ("Qwen3-1.7B/Qwen3-1.7B-w8a8-rk3588.rkllm", "a/X_W8A8_RK3588.rkllm", "a/X_W4A16_RK3588.rkllm", "tomi-qwen3/model.rkllm", ".git/z.rkllm"):
        (tmp_path / f).parent.mkdir(exist_ok=True)
        (tmp_path / f).touch()
    (tmp_path / "again").mkdir()
    (tmp_path / "again" / "Qwen3-1.7B-w8a8-rk3588.rkllm").hardlink_to(tmp_path / "Qwen3-1.7B" / "Qwen3-1.7B-w8a8-rk3588.rkllm")
    (tmp_path / "tomi-qwen3" / "rkllm.json").write_text('{"family": "phi", "context_length": 512}')
    found = models.scan(tmp_path)
    assert set(found) == {"qwen3-1.7b", "x_w8a8_rk3588", "x_w4a16_rk3588", "tomi-qwen3"}
    assert {"qwen3-1.7b", "again"} < found["qwen3-1.7b"].aliases
    assert (found["tomi-qwen3"].family, found["tomi-qwen3"].context_length) == ("phi", 512)
    assert hub.wrong_chip("x-rk3576.rkllm") and not hub.wrong_chip("x-rk3588.rkllm") and not hub.wrong_chip("x.rkllm")


def test_struct_sizes():
    assert [ctypes.sizeof(s) for s in (library.Param, library.InferParam, library.Input)] == [184, 40, 160]


def test_library_problems(monkeypatch, tmp_path):
    backend, lib = rkllm.RkllmBackend({"ai": {"rkllm_library": str(tmp_path / "lib.so")}}), tmp_path / "lib.so"
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    assert "aarch64" in backend.unavailable_reason()
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    assert "not installed" in backend.unavailable_reason()
    lib.write_bytes(b"..RKLLM SDK (version: 1.2.1..")
    assert "1.2.1" in backend.unavailable_reason()
    (tmp_path / "new.so").write_bytes(b"..RKLLM SDK (version: 1.3.0..")
    backend.config = {"ai": {"rkllm_library": str(tmp_path / "new.so")}}
    assert backend.unavailable_reason() is None


def test_goes_on_after_a_false_stop():
    """RKLLM 1.3.0 takes a comma for the end of the text."""
    def scripted(runs):
        e = npu.Engine.__new__(npu.Engine)
        e.model, e.handle, prompts = model("qwen3"), None, []
        e.lib = type("Lib", (), {"rkllm_abort": lambda *_: 0})()
        e._cache_size = lambda: 10

        def run(text, on_result, mode, max_new, sampling=None, embeds=()):
            prompts.append(text)
            for t in runs.pop(0)[:max_new]:
                on_result(type("R", (), {"text": t})(), library.RUN_NORMAL)
            return 0
        e._run = run
        return e, prompts

    out = []
    e, prompts = scripted([[b"a", b","], [b" b", b","], [b" c", b""]])
    g = e.generate("P", 50, npu.Sampling(), lambda t: out.append(t), lambda: False)
    assert "".join(out) == "a, b, c" and prompts == ["P", "Pa,", "Pa, b,"]
    assert (g.prompt_tokens, g.completion_tokens, g.finish_reason) == (10, 5, "stop")
    e, _ = scripted([[b"a", b","], [b"b", b"c"]])
    g = e.generate("P", 3, npu.Sampling(), lambda t: None, lambda: False)
    assert (g.completion_tokens, g.finish_reason) == (3, "length")


# -- Downloads -------------------------------------------------------------
DATA = bytes(range(256)) * 20000


@pytest.fixture
def fake_hub(monkeypatch):
    state = {"sha": hashlib.sha256(DATA).hexdigest(), "ranges": [], "tokens": []}

    class Answer(io.BytesIO):
        def __init__(self, status=200, data=None, content=b""):
            super().__init__(content)
            self.status_code, self.json = status, lambda: data

        def iter_content(self, size):
            return iter(lambda: self.read(size), b"")

    class Client:
        def __init__(self, token):
            self.token = token

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def get(self, url, headers=None, params=None, stream=False, timeout=None):
            assert timeout
            state["tokens"].append(self.token)
            path = url.removeprefix(hub.HF)
            if path == "/api/whoami-v2":
                return Answer(200, {"name": "me"}) if self.token == "hf_good" else Answer(401)
            if path == "/api/models/o/new-model":
                file = {"size": len(DATA), "lfs": {"sha256": state["sha"]}}
                return Answer(200, {"sha": "c0ffee", "siblings": [
                    {"rfilename": "sub/new-rk3588.rkllm", **file}, {"rfilename": "vision.rknn", **file}, {"rfilename": "evil.txt", "size": 1}]})
            if "/resolve/" in path:
                wanted = (headers or {}).get("Range")
                state["ranges"].append(wanted)
                return Answer(206 if wanted else 200, content=DATA[int(wanted[6:-1]) if wanted else 0:])
            return Answer(401)

    monkeypatch.setattr(hub, "_client", Client)
    return state


def wait(srv):
    for _ in range(200):
        job = srv.get("/ai/hub").get_json()["downloads"][-1]
        if job["status"] not in ("downloading", "verifying"):
            return job
        time.sleep(0.02)
    raise AssertionError("timed out")


def start(srv, file="sub/new-rk3588.rkllm", **kw):
    return srv.post("/ai/hub/downloads", {"repo": "o/new-model", "file": file, **kw})


def test_token_and_download(srv, fake_hub):
    def put(token):
        return srv.request("PUT", "/ai/hub/token", json={"token": token}).status_code

    kept = Path(srv.module.CONFIG["storage"]["db_cache_dir"]) / "hf_token"
    assert put("hf_bad") == 401 and not kept.exists()
    assert put("hf_good") == 200 and kept.read_text() == "hf_good" and stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert "hf_good" not in srv.get("/ai/hub").text and srv.get("/ai/hub").get_json()["token"] == "…good"
    assert start(srv, "evil.txt").status_code == 404 and start(srv, "../../x.rkllm").status_code == 404
    folder = srv.dir / "models" / "rkllm" / "new-model"  # with a part of the file, which is not downloaded again
    folder.mkdir()
    (folder / hub.MARKER).write_text('{"repo": "o/new-model"}')
    (folder / f"new-rk3588.rkllm.{fake_hub['sha'][:12]}.part").write_bytes(DATA[:1000])
    assert start(srv).status_code == 200
    assert wait(srv)["status"] == "done" and fake_hub["ranges"] == ["bytes=1000-"] and fake_hub["tokens"][-1] == "hf_good"
    assert (folder / "new-rk3588.rkllm").read_bytes() == DATA
    assert "new" in [m["id"] for m in srv.get("/v1/models").get_json()["data"]]
    assert start(srv).status_code == 409
    assert put("") == 200 and not kept.exists()


def test_corrupt_download_and_foreign_folder(srv, fake_hub):
    fake_hub["sha"] = "0" * 64
    folder = srv.dir / "models" / "rkllm"
    (folder / "new-model").mkdir()  # not from a download: must be left alone
    assert start(srv).status_code == 200
    job = wait(srv)
    assert job["status"] == "failed" and "corrupt" in job["error"]
    assert list((folder / "new-model").iterdir()) == [] and [p.name for p in (folder / "o--new-model").iterdir()] == [hub.MARKER]


def test_download_with_image_encoder(srv, fake_hub):
    files = srv.get("/ai/hub/files?repo=o/new-model").get_json()
    assert len(files["models"]) == len(files["encoders"]) == 1
    assert start(srv, encoder="evil.txt").status_code == 404
    assert start(srv, encoder="vision.rknn").get_json()["download"]["size"] == 2 * len(DATA)
    assert wait(srv)["status"] == "done"
    assert "vision" in srv.engine.find_model("new")["capabilities"]


def test_downloads_are_for_administrators(srv, fake_hub):
    key = srv.module.auth_store().create_api_key("App")
    for method, path in (("GET", "/ai/hub"), ("GET", "/ai/hub/search"), ("GET", "/ai/hub/files"), ("PUT", "/ai/hub/token"),
                         ("POST", "/ai/hub/downloads"), ("DELETE", "/ai/hub/downloads/1")):
        assert srv.request(method, path, ip=OUTSIDE_IP).status_code == 403
        assert srv.request(method, path, headers={"Authorization": f"Bearer {key}"}).status_code == 403


@pytest.fixture
def npu_converter():
    path = Path(__file__).parents[1] / "scripts" / "rkllm" / "convert_model.py"
    spec = importlib.util.spec_from_file_location("convert_rkllm", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_converter_only_runs_on_x86_64(npu_converter, monkeypatch):
    assert npu_converter.machine_problem("Linux", "x86_64", (3, 11)) is None
    for system, machine in (("Linux", "aarch64"), ("Linux", "riscv64"), ("Darwin", "x86_64")):
        assert "Linux x86_64" in npu_converter.machine_problem(system, machine, (3, 11))
    assert "Python" in npu_converter.machine_problem("Linux", "x86_64", (3, 13))
    monkeypatch.setattr("platform.machine", lambda: "aarch64")
    monkeypatch.setattr("sys.argv", ["convert_model.py", "qwen2.5:7b"])
    with pytest.raises(SystemExit, match="x86_64"):
        npu_converter.main()


def test_converter_refuses_embedding_models(npu_converter):
    assert npu_converter.model_problem({"architectures": ["Qwen2ForCausalLM"]}) is None
    assert "no support" in npu_converter.model_problem({"architectures": ["NomicBertModel"]})
    assert "--force" in npu_converter.model_problem({})


def test_converter_calibrates_in_the_models_chat_format(npu_converter):
    class Tokenizer:
        def apply_chat_template(self, messages, tokenize, add_generation_prompt=False):
            return "".join(f"<{m['role']}>{m['content']}</>" for m in messages) + ("<assistant>" if add_generation_prompt else "")

    first = npu_converter.calibration(Tokenizer())[0]
    assert first == {"input": "<user>What is the capital of France?</><assistant>", "target": "The capital of France is Paris.</>"}


def test_converter_checks_the_memory(npu_converter):
    assert npu_converter.memory_problem(15.2, "bfloat16", 46) is None  # qwen2.5:7b
    assert "--disk" in npu_converter.memory_problem(18.5, "bfloat16", 52)  # gemma2:9b: stopped in the last step with 51 GB
    assert npu_converter.memory_problem(18.5, "bfloat16", 52, disk=True) is None
    assert npu_converter.memory_problem(15.2, "float32", 30) is None
    assert npu_converter.free_memory_gb() > 0


def test_converter_checks_the_disk(npu_converter):
    assert npu_converter.disk_problem(18.5, "bfloat16", 60) is None
    assert "57 GB" in npu_converter.disk_problem(18.5, "bfloat16", 55)  # gemma2:9b didn't fit


def test_converter_accepts_the_language_part_of_vision_models(npu_converter):
    assert npu_converter.model_problem({"architectures": ["Qwen2_5_VLForConditionalGeneration"]}) is None
    assert "no support" in npu_converter.model_problem({"architectures": ["MllamaForConditionalGeneration"]})


@pytest.fixture
def vision_converter(monkeypatch):
    folder = Path(__file__).parents[1] / "scripts" / "rkllm"
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("convert_vision", folder / "convert_vision.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_vision_converter_only_runs_on_x86_64(vision_converter, monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: "aarch64")
    monkeypatch.setattr("sys.argv", ["convert_vision.py", "build", "a.onnx", "out"])
    with pytest.raises(SystemExit, match="x86_64"):
        vision_converter.main()


def test_vision_converter_checks_the_image_size(vision_converter):
    assert vision_converter.size_problem(448) is None and vision_converter.size_problem(672) is None
    for size in (0, 500, 600, 2688):
        assert "multiple of 112" in vision_converter.size_problem(size)


def test_vision_converter_reads_window_by_window(vision_converter):
    order = vision_converter.window_order(8)
    assert order[:8] == [0, 1, 2, 3, 8, 9, 10, 11]
    assert order[16:20] == [4, 5, 6, 7]  # the window to the right
    assert sorted(order) == list(range(64))
