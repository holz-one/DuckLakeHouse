"""Models served by an Ollama web service, on this machine or another one."""

import json
import time
import urllib.error
import urllib.request

from .base import ModelBackend

DEFAULT_URL = "http://127.0.0.1:11434"
STATUS_CACHE_SECONDS = 10


class OllamaBackend(ModelBackend):
    name = "ollama"
    label = "Ollama"

    def __init__(self, config):
        super().__init__(config)
        self._status = (0.0, "", None)  # checked at, address, reason

    @property
    def location(self):
        return str((self.config.get("ai") or {}).get("ollama_url") or DEFAULT_URL).rstrip("/")

    def _request(self, path, body=None, timeout=3):
        if not self.location.startswith(("http://", "https://")):
            raise ValueError("ai.ollama_url must start with http:// or https://")
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.location + path, data=data, headers={"Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=timeout)

    def unavailable_reason(self):
        checked_at, location, reason = self._status
        if location != self.location or time.monotonic() - checked_at > STATUS_CACHE_SECONDS:
            try:
                self._request("/api/version").close()
                reason = None
            except (OSError, ValueError) as e:
                reason = f"No Ollama service at {self.location} ({getattr(e, 'reason', e)})"
            self._status = (time.monotonic(), self.location, reason)
        return reason

    def list_models(self):
        if self.unavailable_reason():
            return []
        with self._request("/api/tags") as resp:
            models = json.load(resp).get("models", [])
        return [{
            "id": f"ollama/{m['name']}",
            "variant_name": m["name"],
            "directory_path": self.location,
            "model_type": (m.get("details") or {}).get("family") or "ollama",
            "disk_size_mb": round(m.get("size", 0) / (1024 * 1024), 1),
        } for m in models]

    def chat(self, model, messages, options, usage):
        try:
            resp = self._request("/api/chat", {
                "model": model["variant_name"],
                "messages": messages,
                "stream": True,
                "options": {
                    "num_predict": options["max_tokens"],
                    "num_ctx": options["context_length"],
                    "temperature": options["temperature"],
                    "repeat_penalty": options["repetition_penalty"],
                },
            }, timeout=300)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Ollama could not run {model['variant_name']}: {e.read().decode('utf-8', 'replace')[:300]}")
        except OSError as e:
            raise RuntimeError(f"Could not reach Ollama at {self.location}: {getattr(e, 'reason', e)}")

        def generate():
            with resp:
                for line in resp:
                    part = json.loads(line)
                    if part.get("error"):
                        raise RuntimeError(f"Ollama: {part['error']}")
                    text = (part.get("message") or {}).get("content")
                    if text:
                        yield text
                    if part.get("done"):
                        usage["prompt_tokens"] = part.get("prompt_eval_count", 0)
                        usage["completion_tokens"] = part.get("eval_count", 0)

        return generate()

    def embed(self, model, texts, usage):
        try:
            with self._request("/api/embed", {"model": model["variant_name"], "input": texts}, timeout=300) as resp:
                result = json.load(resp)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Ollama could not run {model['variant_name']}: {e.read().decode('utf-8', 'replace')[:300]}")
        except OSError as e:
            raise RuntimeError(f"Could not reach Ollama at {self.location}: {getattr(e, 'reason', e)}")
        usage["prompt_tokens"] = result.get("prompt_eval_count", 0)
        return result["embeddings"]
