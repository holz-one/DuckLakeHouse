"""
AI requests, passed on to the HomeLabAIsrv hub. DuckLakeHouse no longer runs models itself: the hub does, on the lab's
nodes (https://github.com/holz-one/HomeLabAIsrv). These addresses stay, for apps that still point here:

  /v1/models, /v1/chat/completions, /v1/completions, /v1/embeddings      OpenAI's API
  /api/chat, /api/generate, /api/embed, /api/embeddings, /api/show, /api/pull, /api/tags, /api/ps, /api/version  Ollama's

Each request is checked here as before (ai_allowed_cidrs, or Allow Remote AI), then sent to the hub with the app key
in .env (AI_HUB_KEY), streamed replies included. The hub records it under that key. Apps are better pointed at the hub
itself, with keys of their own; this proxy is for the time until they are.

server.yaml:  ai: {enabled: true, hub_url: "http://10.0.2.1:8800"}
.env:         AI_HUB_KEY=hla_...
"""

import logging
import os
import time
from typing import Any, Callable, Dict, Optional

import requests
from flask import Response, jsonify, request, stream_with_context

logger = logging.getLogger("DuckLake-AI")

OPENAI = {"/v1/models": ["GET"], "/v1/chat/completions": ["POST"], "/v1/completions": ["POST"], "/v1/embeddings": ["POST"]}
OLLAMA = {"/api/chat": ["POST"], "/api/generate": ["POST"], "/api/embed": ["POST"], "/api/embeddings": ["POST"],
          "/api/show": ["POST"], "/api/pull": ["POST"], "/api/tags": ["GET"], "/api/ps": ["GET"], "/api/version": ["GET"]}



def endpoint(path: str) -> str:
    """The Flask endpoint name of an address, such as ai_v1_chat_completions."""
    return "ai_" + path.strip("/").replace("/", "_")


ENDPOINTS = {endpoint(p) for p in (*OPENAI, *OLLAMA)}
PASSED_BACK = ("content-type", "retry-after", "x-served-by")
TIMEOUT = (5, 600)  # connect, and between pieces of a reply: a slow board may think for minutes
STATUS_EVERY = 10   # seconds the hub's health is remembered, for the console


class HubProxy:
    def __init__(self, config: Callable[[], Dict[str, Any]]):
        self.config = config
        self.session = requests.Session()
        self._health: Dict[str, Any] = {}
        self._checked = 0.0
        self._models: list = []
        self._models_at = -STATUS_EVERY

    # -- Settings ---------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.config()["ai"].get("enabled", True))

    @property
    def url(self) -> str:
        return str(self.config()["ai"].get("hub_url") or "").rstrip("/")

    @staticmethod
    def key() -> str:
        return os.environ.get("AI_HUB_KEY", "").strip()

    def problem(self) -> Optional[str]:
        """Why requests can't go to the hub, or None."""
        if not self.enabled:
            return "AI is switched off on this server (Settings, or /services/ai)"
        if not self.url:
            return "No hub is set: ai.hub_url in server.yaml, such as http://10.0.2.1:8800"
        if not self.key():
            return "No app key for the hub: AI_HUB_KEY=hla_... in .env (make one on the hub with `python -m homelab_ai app new ducklakehouse`)"
        return None

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.key()}"}

    # -- What the console shows ----------------------------------------------------------
    def health(self) -> Dict[str, Any]:
        """The hub's /health, remembered for a few seconds; {"reachable": False, "error": ...} when it doesn't answer."""
        if time.monotonic() - self._checked < STATUS_EVERY and self._health:
            return self._health
        self._checked = time.monotonic()
        if not self.url:
            self._health = {"reachable": False, "error": "ai.hub_url isn't set"}
            return self._health
        try:
            r = self.session.get(f"{self.url}/health", timeout=3)
            self._health = {"reachable": r.status_code == 200, **(r.json() if r.ok else {"error": f"answered {r.status_code}"})}
        except (requests.RequestException, ValueError) as e:
            self._health = {"reachable": False, "error": str(e) or type(e).__name__}
        return self._health

    def models(self) -> list:
        """The hub's models that this server's key may use, remembered for a few seconds, or [] if it can't say."""
        if self.problem() or not self.health().get("reachable"):
            return []
        if time.monotonic() - self._models_at < STATUS_EVERY:
            return self._models
        try:
            r = self.session.get(f"{self.url}/v1/models", headers=self._headers(), timeout=5)
            self._models = (r.json().get("data") or []) if r.ok else []
        except (requests.RequestException, ValueError):
            self._models = []
        self._models_at = time.monotonic()
        return self._models

    def status(self) -> Dict[str, Any]:
        health = self.health()
        problem = self.problem()
        if not problem and not health.get("reachable"):
            problem = f"The hub at {self.url} doesn't answer: {health.get('error')}"
        return {"enabled": self.enabled, "hub_url": self.url, "key_set": bool(self.key()), "available": problem is None,
                "problem": problem, "hub": health}

    # -- Passing requests on ------------------------------------------------------------------
    def forward(self, path: str, ollama: bool) -> Response:
        problem = self.problem()
        if problem:
            return _error(problem, 503, ollama, "service_unavailable")
        try:
            upstream = self.session.request(
                request.method, f"{self.url}{path}", data=request.get_data() if request.method == "POST" else None,
                headers={**self._headers(), "Content-Type": "application/json"}, params=request.args,
                stream=True, timeout=TIMEOUT)
        except requests.RequestException as e:
            logger.warning(f"The AI hub at {self.url} didn't answer: {e}")
            return _error(f"The AI hub at {self.url} didn't answer: {e}", 502, ollama, "server_error")
        if upstream.status_code == 401:
            logger.error("The AI hub refused AI_HUB_KEY: make a new one on the hub and put it in .env")

        def relay():
            try:
                for piece in upstream.iter_content(chunk_size=None):
                    yield piece
            except requests.RequestException as e:  # the hub stopped in the middle
                logger.warning(f"The AI hub stopped in the middle of a reply: {e}")
            finally:
                upstream.close()  # also when the app left: the hub then stops the node

        headers = {k: v for k, v in upstream.headers.items() if k.lower() in PASSED_BACK}
        if "text/event-stream" in headers.get("Content-Type", headers.get("content-type", "")):
            headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        return Response(stream_with_context(relay()), status=upstream.status_code, headers=headers)


def _error(message: str, status: int, ollama: bool, kind: str) -> Response:
    body = {"error": message} if ollama else {"error": {"message": message, "type": kind, "code": None}}
    return jsonify(body), status


def add_routes(app, proxy: HubProxy, require_ai_network: Callable):
    """The OpenAI and Ollama addresses, each passed on to the hub as it is."""
    for group, ollama in ((OPENAI, False), (OLLAMA, True)):
        for path, methods in group.items():
            def view(path=path, ollama=ollama):
                return proxy.forward(path, ollama)
            app.add_url_rule(path, endpoint(path), require_ai_network(view), methods=methods)
