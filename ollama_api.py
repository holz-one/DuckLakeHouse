"""
Ollama's own API (/api/chat, /api/generate, /api/tags, ...), for apps written for Ollama. It answers with the models of
this server, through the same code as the OpenAI-compatible addresses. /api/embed is in app.py, next to /v1/embeddings.
"""

import hashlib
import json
import re
import time
from datetime import datetime, timezone

from flask import Response, jsonify, request, stream_with_context

from ai_backends import BadRequest, Reply

VERSION = "0.12.0"  # clients check this to see what is supported


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _details(m):
    size = re.search(r"(?:^|[-_:])(\d+(?:\.\d+)?)b(?:[-_]|$)", m["id"].lower())
    quant = re.search(r"w\d+a\d+", m["variant_name"].lower())
    family = m.get("family") or m["model_type"]
    return {"parent_model": "", "format": m["backend"], "family": family, "families": [family],
            "parameter_size": f"{size.group(1)}B" if size else "", "quantization_level": quant.group(0).upper() if quant else ""}


def _name(m):
    return m["id"] if ":" in m["id"] else f"{m['id']}:latest"


def _entry(m):
    created = m.get("created", 0)
    return {"name": _name(m), "model": _name(m), "size": int(m["disk_size_mb"] * 1024 * 1024),
            "digest": hashlib.sha256(f"{m['directory_path']}/{m['variant_name']}:{created}".encode()).hexdigest(),
            "modified_at": datetime.fromtimestamp(created, timezone.utc).isoformat(), "details": _details(m)}


def _openai_request(body):
    """The settings that /api/chat and /api/generate share, in OpenAI's format."""
    options = body.get("options") or {}
    if not isinstance(options, dict):
        raise BadRequest("'options' must be an object")
    out = {k: options[k] for k in ("temperature", "top_p", "top_k", "repeat_penalty", "presence_penalty", "frequency_penalty", "stop")
           if options.get(k) is not None}
    if out.get("top_k") == 0:  # Ollama: no limit
        out["top_k"] = 1000
    limit = options.get("num_predict")
    if limit is not None:  # negative means "until the context is full"
        out["max_tokens"] = 10**7 if isinstance(limit, int) and limit < 0 else limit
    if body.get("think") is not None:
        out["enable_thinking"] = bool(body["think"])
    fmt = body.get("format")
    if fmt == "json":
        out["response_format"] = {"type": "json_object"}
    elif isinstance(fmt, dict):
        out["response_format"] = {"type": "json_schema", "json_schema": {"schema": fmt}}
    elif fmt:
        raise BadRequest("'format' must be \"json\" or a JSON schema")
    return {**out, "model": body["model"]}


def _with_images(text, images):
    """Ollama's list of base64 images as parts of a message in OpenAI's format."""
    if not images:
        return text
    if not isinstance(images, list) or not all(isinstance(i, str) for i in images):
        raise BadRequest("'images' must be a list of base64 texts")
    return ([{"type": "image_url", "image_url": {"url": f"data:image;base64,{i.split(';base64,')[-1]}"}} for i in images]
            + [{"type": "text", "text": text or ""}])


def _tool_call(call):
    fn = call["function"]
    try:
        args = json.loads(fn["arguments"])
    except ValueError:
        args = None
    return {"function": {"name": fn["name"], "arguments": args if isinstance(args, dict) else {"value": fn["arguments"]}}}


def _chat_piece(kind, value):
    message = {"role": "assistant", "content": ""}
    if kind == "tool":
        message["tool_calls"] = [_tool_call(value)]
    else:
        message["thinking" if kind == "reasoning" else "content"] = value
    return {"message": message}


def _text_piece(kind, value):
    return {"response": "", "thinking": value} if kind == "reasoning" else {"response": value if isinstance(value, str) else json.dumps(value)}


def add_routes(app, engine, guard, ai_off, ai_error, client_ip, client_left, config):
    """
    guard: decorator for the routes. ai_off(): why no model can run now, or None. ai_error(exception): (OpenAI error, status).
    client_left(): a function that tells whether the client of this request is gone.
    """
    def respond(body, chat_request, piece, prompt=None):
        started = time.perf_counter_ns()
        model, events, usage = engine.generate(chat_request, client_ip(), prompt, client_left())
        first_at = time.perf_counter_ns()

        def line(kind, value, **extra):
            return {"model": body["model"], "created_at": _now(), **piece(kind, value), "done": False, **extra}

        def ending():
            now = time.perf_counter_ns()
            return {"done": True, "done_reason": "length" if usage.get("finish_reason") == "length" else "stop",
                    "total_duration": now - started, "load_duration": 0,
                    "prompt_eval_count": usage.get("prompt_tokens", 0), "prompt_eval_duration": first_at - started,
                    "eval_count": usage.get("completion_tokens", 0), "eval_duration": now - first_at}

        if body.get("stream", True):
            def lines():
                try:
                    for event in events:
                        yield json.dumps(line(*event), ensure_ascii=False) + "\n"
                    yield json.dumps(line("content", "", **ending()), ensure_ascii=False) + "\n"
                except (RuntimeError, ValueError) as e:  # too late for an HTTP status
                    yield json.dumps({"error": str(e)}) + "\n"
            return Response(stream_with_context(Reply(lines(), events)), content_type="application/x-ndjson")

        parts = {"content": [], "reasoning": [], "tool": []}
        for kind, value in events:
            parts[kind].append(value)
        reply = line("content", "".join(parts["content"]), **ending())
        target = reply.get("message", reply)
        if parts["reasoning"]:
            target["thinking"] = "".join(parts["reasoning"]).strip()
        if parts["tool"]:
            target["tool_calls"] = [_tool_call(c) for c in parts["tool"]]
        return jsonify(reply)

    def load_only(body, piece):
        """A request without a question loads the model, or unloads all if keep_alive is 0."""
        reason = "load"
        if body.get("keep_alive") in (0, "0", "0s", "0m"):
            reason, model = "unload", engine.find_model(body["model"])
            if model and model["id"] in engine.get_loaded_models():
                engine.unload_all()
        else:
            engine.load(body["model"])
        return jsonify({"model": body["model"], "created_at": _now(), **piece("content", ""), "done": True, "done_reason": reason})

    def route(path, needs_model=True, **options):
        """Adds an address with Ollama's kind of errors. Its function gets the JSON of the request."""
        def add(f):
            def view():
                body = {}
                if needs_model:
                    body = request.get_json(force=True, silent=True)  # Ollama's own examples send no content type
                    if not isinstance(body, dict):
                        return jsonify({"error": "The request must be a JSON object"}), 400
                    body["model"] = body.get("model") or body.get("name")
                    if not isinstance(body["model"], str) or not body["model"]:
                        return jsonify({"error": "model is required"}), 400
                try:
                    return f(body)
                except (RuntimeError, ValueError) as e:
                    error, status = ai_error(e)
                    return jsonify({"error": error["message"]}), status
            view.__name__ = f.__name__
            app.add_url_rule(path, f.__name__, guard(view), **options)
            return f
        return add

    def check_on():
        off = ai_off()
        if off:
            raise RuntimeError(off["message"])

    @route("/api/chat", methods=["POST"])
    def ollama_chat(body):
        check_on()
        messages = body.get("messages")
        if not messages:
            return load_only(body, _chat_piece)
        if isinstance(messages, list):
            messages = [{**m, "content": _with_images(m.get("content"), m["images"])} if isinstance(m, dict) and m.get("images") else m
                        for m in messages]
        return respond(body, {**_openai_request(body), "messages": messages, "tools": body.get("tools")}, _chat_piece)

    @route("/api/generate", methods=["POST"])
    def ollama_generate(body):
        check_on()
        prompt = body.get("prompt")
        if not prompt:
            return load_only(body, _text_piece)
        if not isinstance(prompt, str):
            raise BadRequest("'prompt' must be a text")
        for name in ("suffix", "template"):
            if body.get(name):
                raise BadRequest(f"'{name}' is not supported")
        if body.get("raw"):
            if body.get("images"):
                raise BadRequest("'raw' can't be combined with images")
            return respond(body, _openai_request(body), _text_piece, prompt)
        messages = [{"role": "user", "content": _with_images(prompt, body.get("images"))}]
        if body.get("system"):
            messages.insert(0, {"role": "system", "content": body["system"]})
        return respond(body, {**_openai_request(body), "messages": messages}, _text_piece)

    @route("/api/embeddings", methods=["POST"])
    def ollama_embeddings(body):  # the older form of /api/embed
        check_on()
        if not isinstance(body.get("prompt"), str) or not body["prompt"]:
            raise BadRequest("'prompt' must be a text")
        return jsonify({"embedding": engine.embeddings(body["model"], [body["prompt"]])[0][0]})

    @route("/api/tags", needs_model=False)
    def ollama_tags(_body):
        models = engine.list_models() if config()["ai"].get("enabled", True) else []
        return jsonify({"models": [_entry(m) for m in models if m["status"] == "ready"]})

    @route("/api/ps", needs_model=False)
    def ollama_ps(_body):
        loaded = engine.get_loaded_models()
        entries = [{**_entry(m), "context_length": m["context_length"]} for m in engine.list_models() if m["id"] in loaded]
        return jsonify({"models": [{**e, "size_vram": e["size"], "expires_at": _now()} for e in entries]})

    @route("/api/show", methods=["POST"])
    def ollama_show(body):
        m = engine.find_model(body["model"])
        if not m:
            raise ValueError(f"Model '{body['model']}' not found")
        details = _details(m)
        return jsonify({"modelfile": "", "parameters": "", "template": "", "details": details, "modified_at": _entry(m)["modified_at"],
                        "model_info": {"general.architecture": details["family"],
                                       f"{details['family']}.context_length": m["context_length"]},
                        "capabilities": m.get("capabilities", ["completion"])})

    @route("/api/version", needs_model=False)
    def ollama_version(_body):
        return jsonify({"version": VERSION})

    @route("/api/pull", needs_model=False, methods=["POST"])
    def ollama_pull(_body):
        return jsonify({"error": "Ollama's models can't be downloaded here. See docs/11-ai-models.md for how to add models."}), 501
