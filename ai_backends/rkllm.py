"""Rockchip NPU models (.rkllm), for the Orange Pi 5 Plus (RK3588). The NPU's own code is in rockchip/."""

import contextlib
import logging
import os
import platform
import sys
import threading
import time
from pathlib import Path

from .base import BadRequest, ModelBackend, QueueFull, Reply
from .rockchip import library, models, requests, templates
from .worker import ModelWorker

logger = logging.getLogger("aisrv")

# How long a request waits for the ones before it, and how long the NPU gets to stop an answer nobody wants any more
WAIT_SECONDS = 600
CANCEL_SECONDS = 30
MAX_TEXTS = 256


class RkllmBackend(ModelBackend):
    name = "rkllm"
    label = "RKLLM (Rockchip NPU)"
    folder = "rkllm"

    def __init__(self, config):
        super().__init__(config)
        self._lock = threading.Lock()
        self._worker = None
        self._loaded = None     # id of the model on the NPU
        self._pending = 0       # requests that are waiting or running
        self._last_used = 0.0
        self._timer = None
        self._checked = {}      # library -> why it can't be used, or None

    def _setting(self, name, default):
        value = (self.config.get("ai") or {}).get(name)
        return default if value is None else value

    def _libraries(self):
        return str(self._setting("rkllm_library", "/usr/lib/librkllmrt.so")), str(self._setting("rknn_library", "/usr/lib/librknnrt.so"))

    def unavailable_reason(self):
        if platform.machine() != "aarch64":
            return "RKLLM only runs on Rockchip boards (aarch64)"
        path = self._libraries()[0]
        try:
            key = path, os.stat(path).st_mtime
        except OSError:
            return f"The RKLLM library {path} is not installed"
        if key not in self._checked:
            self._checked[key] = library.version_problem(path)
        return self._checked[key]

    # -- Models ------------------------------------------------------------
    def _scan(self):
        return models.scan(self.location)

    def list_models(self):
        result = []
        for m in self._scan().values():
            files = [m.path] + ([m.encoder] if m.encoder else [])
            result.append({
                "id": m.id,
                "variant_name": m.path.stem,
                "directory_path": str(m.path.parent),
                "model_type": "rkllm",
                "disk_size_mb": round(sum(f.stat().st_size for f in files) / (1024 * 1024), 1),
                "context_length": m.context_length,
                "aliases": sorted(m.aliases),
                "created": m.created,
                "family": m.family or "unknown",
                "capabilities": ["completion", "embedding"] + ["tools"] * templates.supports_tools(m)
                + ["thinking"] * (m.family in ("qwen3", "deepseek")) + ["vision"] * bool(m.encoder),
            })
        return result

    def _model(self, model):
        found = self._scan().get(model["id"])
        if not found:
            raise RuntimeError(f"Model '{model['id']}' is gone")
        return found

    # -- The NPU's process -------------------------------------------------
    @contextlib.contextmanager
    def _turn(self):
        """Holds a place in the queue."""
        with self._lock:
            limit = int(self._setting("max_queue", 3))
            if self._pending >= limit:
                raise QueueFull(f"The NPU has {limit} requests to do already. Try again shortly.")
            self._pending += 1
        try:
            yield
        finally:
            with self._lock:
                self._pending -= 1
                self._last_used = time.monotonic()
                self._unload_later()

    def _unload_later(self, wait=None):
        """Looks after a while whether the model is still in use. One timer does for all requests."""
        seconds = float(self._setting("idle_unload_seconds", 900))
        if seconds > 0 and self._worker and not self._timer:
            self._timer = threading.Timer(seconds if wait is None else wait, self._unload_if_idle)
            self._timer.daemon = True
            self._timer.start()

    def _unload_if_idle(self):
        with self._lock:
            self._timer = None
            left = float(self._setting("idle_unload_seconds", 900)) - (time.monotonic() - self._last_used)
            if self._worker and (self._pending or left > 0):
                self._unload_later(max(left, 1))
            elif self._worker:
                logger.info(f"Unloading {self._loaded}, which nobody used for a while")
                self._stop()

    def _stop(self):
        running = bool(self._worker and self._worker.running and self._loaded)
        if self._worker:
            self._worker.stop()
        self._worker = self._loaded = None
        return running

    def _ask(self, model, request):
        """Yields the messages of the answer, without the one that says that the model is loaded."""
        with self._lock:
            if not self._worker or not self._worker.running:
                self._loaded = None
                command = [sys.executable, "-m", f"{__package__}.rockchip.worker", *self._libraries()]
                self._worker = ModelWorker(command, CANCEL_SECONDS, cwd=Path(__file__).parents[1])
            worker = self._worker
        spec = {"id": model.id, "path": str(model.path), "context_length": model.context_length,
                "encoder": str(model.encoder) if model.encoder else None, "image_tokens": model.image_tokens}
        with contextlib.closing(worker.ask({**request, "model": spec}, WAIT_SECONDS)) as answer:
            for message in answer:
                if "loaded" in message:
                    self._loaded = message["loaded"]
                else:
                    yield message

    def _generate(self, model, request, usage):
        """Starts writing before it returns, so that what is wrong with a request shows before the reply begins."""
        def write():
            with self._turn(), contextlib.closing(self._ask(model, request)) as answer:
                for message in answer:
                    if "done" in message:
                        usage.update({k: message[k] for k in ("prompt_tokens", "completion_tokens", "finish_reason")})
                    else:
                        yield message["kind"], message["value"]

        reply = write()
        first = next(reply, None)

        def generate():
            if first:
                yield first
            yield from reply

        return Reply(generate(), reply)

    # -- Requests ----------------------------------------------------------
    def chat(self, model, messages, options, usage):
        found = self._model(model)
        request = requests.chat(found, messages, options.get("request") or {}, options, bool(self._setting("thinking", False)))
        return self._generate(found, request, usage)

    def complete(self, model, prompt, options, usage):
        found = self._model(model)
        return self._generate(found, requests.completion(found, prompt, options.get("request") or {}, options), usage)

    def embed(self, model, texts, usage):
        if len(texts) > MAX_TEXTS:
            raise BadRequest(f"Send at most {MAX_TEXTS} texts at once")
        found, vectors = self._model(model), []
        with self._turn():
            for text in texts:  # one by one, so that a chat gets its turn between the texts of a long request
                if not text:
                    raise BadRequest("A text is empty")
                (message,) = self._ask(found, {"do": "embed", "text": text})
                vectors.append(message["vector"])
                usage["prompt_tokens"] = usage.get("prompt_tokens", 0) + message["prompt_tokens"]
        return vectors

    def load(self, model):
        with self._turn():
            list(self._ask(self._model(model), {"do": "load"}))

    def loaded_models(self):
        worker, loaded = self._worker, self._loaded
        return [loaded] if loaded and worker and worker.running else []

    def unload_all(self):
        with self._lock:
            return int(self._stop())
