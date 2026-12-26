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
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union

from ai_backends import BACKENDS, ModelBackend, backend_names

logger = logging.getLogger("aisrv")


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
                "context_length": ai.get("default_context_length", 2048),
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
        """Finds a model by id, or by the last part of its id."""
        models = self.list_models()
        for match in (lambda m: m["id"] == model_id, lambda m: m["id"].endswith(f"/{model_id}")):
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

    def chat_completion(
        self,
        model_id: str,
        messages: List[Dict[str, str]],
        max_tokens: int = 256,
        temperature: float = 0.7,
        stream: bool = False,
        client_ip: str = "127.0.0.1",
    ) -> Union[Dict[str, Any], Iterator[str]]:
        """
        Answers a chat. Returns an OpenAI response dict, or an iterator of SSE lines when streaming.
        Raises ValueError if there is no such model, RuntimeError if it cannot be run.
        """
        model, backend = self._runnable(model_id)
        ai = self.config.get("ai", {})
        usage: Dict[str, int] = {}
        pieces = backend.chat(model, messages, {
            "max_tokens": max_tokens,
            "temperature": temperature,
            "repetition_penalty": ai.get("repetition_penalty", 1.1),
            "context_length": ai.get("default_context_length", 2048),
        }, usage)
        for msg in messages:
            if msg.get("role") in {"system", "user"}:
                self._log_chat(model["id"], msg["role"], msg.get("content", ""), client_ip)

        if stream:
            def events():
                text = ""
                for piece in pieces:
                    text += piece
                    chunk = {"choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
                    yield f"data: {json.dumps(chunk)}\n\n"
                self._log_chat(model["id"], "assistant", text, client_ip, usage)
                yield "data: [DONE]\n\n"
            return events()

        text = "".join(pieces)
        self._log_chat(model["id"], "assistant", text, client_ip, usage)
        prompt_tokens, completion_tokens = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        return {
            "id": "chatcmpl-local",
            "object": "chat.completion",
            "model": model["id"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }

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
