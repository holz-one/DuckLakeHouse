#!/usr/bin/env python3
"""
aisrv.py - Local AI engine and model registry for DuckLakeHouse
===============================================================
Picks the AI backends for this machine (see ai_backends/), lists their models, answers
OpenAI-compatible chat and embedding requests, and records models and chats in PostgreSQL (schema `ai`).
"""

import json
import logging
import math
import time
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union

from ai_backends import BACKENDS, BadRequest, ModelBackend, Reply, backend_names

logger = logging.getLogger("aisrv")


def _plain_text(content: Any) -> str:
    """The text of a message for the chat log, without its images."""
    if isinstance(content, list):
        return "\n".join(str(p.get("text", f"[{p.get('type')}]")) if isinstance(p, dict) else str(p) for p in content)
    return "" if content is None else str(content)


class AIEngine:
    """Chat, embeddings and model listing across the selected backends."""

    def __init__(self, config: Dict[str, Any], get_pg_conn_fn: Callable[[], Any]):
        self._get_pg_conn = get_pg_conn_fn
        self._backends = {name: cls(config) for name, cls in BACKENDS.items()}
        self.config = config

    @property
    def config(self) -> Dict[str, Any]:
        return self._config

    @config.setter
    def config(self, config: Dict[str, Any]):
        self._config = config
        for backend in self._backends.values():
            backend.config = config

    @property
    def backends(self) -> List[ModelBackend]:
        return [self._backends[name] for name in backend_names(self.config)]

    @property
    def is_available(self) -> bool:
        return any(b.unavailable_reason() is None for b in self.backends)

    def backend_status(self) -> List[Dict[str, Any]]:
        result = []
        for b in self.backends:
            reason = b.unavailable_reason()
            result.append({"name": b.name, "label": b.label, "location": b.location,
                           "available": reason is None, "reason": reason})
        return result

    # -- Models ------------------------------------------------------------
    def list_models(self) -> List[Dict[str, Any]]:
        ai = self.config.get("ai", {})
        models = []
        for backend in self.backends:
            try:
                found = backend.list_models()
            except Exception as e:
                logger.error(f"Failed to list {backend.label} models: {e}")
                continue
            ready = backend.unavailable_reason() is None
            models += [{
                **m,
                "backend": backend.name,
                "owned_by": "local",
                "status": "ready" if ready else "unavailable",
                "context_length": m.get("context_length", ai.get("default_context_length", 2048)),
                "default_max_tokens": ai.get("default_max_tokens", 256),
            } for m in found]
        return models

    def sync_models(self) -> List[Dict[str, Any]]:
        """Rescans models and records the ones on disk in PostgreSQL. Returns every model found."""
        models = self.list_models()
        on_disk = [m for m in models if self._backends[m["backend"]].folder]
        try:
            with self._get_pg_conn() as conn:
                with conn.cursor() as cur:
                    for m in on_disk:
                        cur.execute("""
                            INSERT INTO ai.models (id, owned_by, directory_path, variant_name, updated_at)
                            VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)
                            ON CONFLICT (id) DO UPDATE SET
                                directory_path = EXCLUDED.directory_path,
                                variant_name = EXCLUDED.variant_name,
                                updated_at = CURRENT_TIMESTAMP;
                        """, (m["id"], m["owned_by"], m["directory_path"], m["variant_name"]))
                    cur.execute("DELETE FROM ai.models WHERE id <> ALL(%s);", ([m["id"] for m in on_disk],))
                    conn.commit()
        except Exception as e:
            logger.warning(f"Failed to record models in PostgreSQL: {e}")
        return models

    def find_model(self, model_id: str) -> Optional[Dict[str, Any]]:
        """Finds a model by id, by the last part of its id, or by a name as Ollama writes it, like qwen3:1.7b."""
        models = self.list_models()
        plain = str(model_id).lower().strip().removesuffix(":latest").replace(":", "-")
        for match in (lambda m: m["id"] == model_id, lambda m: m["id"].endswith(f"/{model_id}"),
                      lambda m: plain in {m["id"].lower(), m["id"].lower().rsplit("/", 1)[-1], *m.get("aliases", ())}):
            for m in models:
                if match(m):
                    return m
        return None

    def get_loaded_models(self) -> List[str]:
        return [m for b in self._backends.values() for m in b.loaded_models()]

    def unload_all(self) -> int:
        count = sum(b.unload_all() for b in self._backends.values())
        logger.info(f"AI memory freed: unloaded {count} model(s) from RAM.")
        return count

    # -- Chat --------------------------------------------------------------
    def _log_chat(self, model_id: str, role: str, content: str, client_ip: str, usage: Optional[Dict[str, int]] = None):
        usage = usage or {}
        try:
            with self._get_pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO ai.chat_logs (model_id, role, content, client_ip, prompt_tokens, completion_tokens)
                        VALUES (%s, %s, %s, %s, %s, %s);
                    """, (model_id, role, content, client_ip, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)))
                    conn.commit()
        except Exception as e:
            logger.warning(f"Failed to log chat interaction: {e}")

    def _runnable(self, model_id: str) -> Tuple[Dict[str, Any], ModelBackend]:
        """The model and its backend. Raises ValueError if there is no such model, RuntimeError if it cannot be run."""
        model = self.find_model(model_id)
        if not model:
            raise ValueError(f"Model '{model_id}' not found")
        backend = self._backends[model["backend"]]
        reason = backend.unavailable_reason()
        if reason:
            raise RuntimeError(reason)
        return model, backend

    def _options(self, request: Dict[str, Any]) -> Dict[str, Any]:
        ai = self.config.get("ai", {})
        limit = request.get("max_completion_tokens")
        limit = request.get("max_tokens") if limit is None else limit
        limit = ai.get("default_max_tokens", 256) if limit is None else limit
        if type(limit) is not int or limit < 1:
            raise BadRequest("'max_tokens' must be a whole number above 0")
        temperature = request.get("temperature")
        temperature = ai.get("default_temperature", 0.7) if temperature is None else temperature
        if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
            raise BadRequest("'temperature' must be a number between 0 and 2")
        return {
            "max_tokens": limit,
            "temperature": temperature,
            "repetition_penalty": ai.get("repetition_penalty", 1.1),
            "context_length": ai.get("default_context_length", 2048),
            "request": request,
        }

    def generate(self, request: Dict[str, Any], client_ip: str = "127.0.0.1", prompt: Optional[str] = None,
                 cancelled: Callable[[], bool] = lambda: False) -> Tuple[Dict[str, Any], Iterator[Tuple[str, Any]], Dict[str, Any]]:
        """
        Answers a chat request in OpenAI's format, or continues `prompt`.
        Returns the model, an iterator over ("content" | "reasoning", text) and ("tool", call), and a dictionary that has
        prompt_tokens, completion_tokens and finish_reason once the iterator ends.
        cancelled: tells whether the client is gone, which ends the reply.
        Raises BadRequest, ValueError if there is no such model, RuntimeError if it cannot be run.
        """
        model, backend = self._runnable(request["model"])
        options, messages = self._options(request), request.get("messages")
        usage: Dict[str, Any] = {}
        if prompt is None:
            if not isinstance(messages, list) or not messages or not all(isinstance(m, dict) for m in messages):
                raise BadRequest("'messages' must be a list of messages")
            pieces = backend.chat(model, messages, options, usage)
        else:
            messages = [{"role": "user", "content": prompt}]
            pieces = backend.complete(model, prompt, options, usage)
        for msg in messages:
            if msg.get("role") in {"system", "user"}:
                self._log_chat(model["id"], msg["role"], _plain_text(msg.get("content")), client_ip)

        def events():
            text, calls = "", 0
            for piece in pieces:
                kind, value = piece if isinstance(piece, tuple) else ("content", piece)
                if kind == "content":
                    text += value
                elif kind == "tool":
                    calls += 1
                    text += json.dumps(value["function"], ensure_ascii=False)
                yield kind, value
                if cancelled():
                    logger.info(f"The client left before {model['id']} was done")
                    pieces.close()
                    return
            reason = usage.get("finish_reason") or "stop"
            usage["finish_reason"] = "tool_calls" if calls and reason == "stop" else reason
            self._log_chat(model["id"], "assistant", text, client_ip, usage)

        return model, Reply(events(), pieces), usage

    def chat_completion(self, request: Dict[str, Any], client_ip: str = "127.0.0.1", prompt: Optional[str] = None,
                        cancelled: Callable[[], bool] = lambda: False) -> Union[Dict[str, Any], Iterator[str]]:
        """
        Answers /v1/chat/completions, or /v1/completions if there is a `prompt`: a response, or an iterator of SSE lines
        when streaming. Raises the same as generate().
        """
        model, events, usage = self.generate(request, client_ip, prompt, cancelled)
        chat = prompt is None
        about = {"id": f"{'chatcmpl' if chat else 'cmpl'}-{uuid.uuid4().hex}", "created": int(time.time()), "model": model["id"]}

        def total():
            read, written = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
            return {"prompt_tokens": read, "completion_tokens": written, "total_tokens": read + written}

        if request.get("stream"):
            options = request.get("stream_options")
            with_usage = isinstance(options, dict) and bool(options.get("include_usage"))

            def line(content, reason=None, **extra):
                choices = [] if content is None else [
                    {"index": 0, **({"delta": content} if chat else {"text": content}), "logprobs": None, "finish_reason": reason}]
                kind = "chat.completion.chunk" if chat else "text_completion"
                return f"data: {json.dumps({**about, 'object': kind, 'choices': choices, **extra})}\n\n"

            def stream():
                calls = 0
                try:
                    if chat:
                        yield line({"role": "assistant", "content": ""})
                    for kind, value in events:
                        if not chat:
                            yield line(value)
                        elif kind == "tool":
                            yield line({"tool_calls": [{"index": calls, **value}]})
                            calls += 1
                        else:
                            yield line({"reasoning_content" if kind == "reasoning" else "content": value})
                    yield line({} if chat else "", usage.get("finish_reason", "stop"))
                    if with_usage:
                        yield line(None, usage=total())
                    yield "data: [DONE]\n\n"
                except (RuntimeError, ValueError) as e:  # too late for an HTTP status
                    yield f"data: {json.dumps({'error': {'message': str(e), 'type': 'system_error'}})}\n\n"

            return Reply(stream(), events)

        parts: Dict[str, List[Any]] = {"content": [], "reasoning": [], "tool": []}
        for kind, value in events:
            parts[kind].append(value)
        text, reason = "".join(parts["content"]), usage.get("finish_reason", "stop")
        if not chat:
            return {**about, "object": "text_completion", "usage": total(),
                    "choices": [{"index": 0, "text": text, "logprobs": None, "finish_reason": reason}]}
        message: Dict[str, Any] = {"role": "assistant", "content": text or (None if parts["tool"] else "")}
        if parts["reasoning"]:
            message["reasoning_content"] = "".join(parts["reasoning"]).strip()
        if parts["tool"]:
            message["tool_calls"] = parts["tool"]
        return {**about, "object": "chat.completion", "usage": total(),
                "choices": [{"index": 0, "message": message, "logprobs": None, "finish_reason": reason}]}

    def load(self, model_id: str) -> Dict[str, Any]:
        """Loads a model ahead of its first request."""
        model, backend = self._runnable(model_id)
        backend.load(model)
        return model

    # -- Embeddings --------------------------------------------------------
    def embeddings(self, model_id: str, texts: List[str], dimensions: Optional[int] = None) -> Tuple[List[List[float]], int]:
        """
        Returns a vector for each text, and how many tokens were read. The texts are not logged.
        dimensions: shortens the vectors, and scales them back to length 1.
        Raises ValueError if there is no such embedding model, RuntimeError if it cannot be run.
        """
        model, backend = self._runnable(model_id)
        usage: Dict[str, int] = {}
        vectors = backend.embed(model, texts, usage)
        if dimensions:
            vectors = [v[:dimensions] for v in vectors]
            vectors = [[x / length for x in v] for v in vectors for length in [math.hypot(*v) or 1.0]]
        return vectors, usage.get("prompt_tokens", 0)
