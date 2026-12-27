"""Local AI backends, one module per runtime. `ai.backends` in server.yaml picks which are used."""

import logging
import platform
from typing import Any, Dict, List

from .base import BadRequest, ModelBackend, QueueFull, Reply
from .huggingface import HuggingFaceBackend
from .ollama import OllamaBackend
from .rkllm import RkllmBackend
from .rv2 import Rv2Backend

logger = logging.getLogger("aisrv")

BACKENDS = {b.name: b for b in (Rv2Backend, RkllmBackend, HuggingFaceBackend, OllamaBackend)}

# Used when ai.backends is "auto"
BACKENDS_BY_MACHINE = {
    "riscv64": ["rv2"],                     # Orange Pi RV2
    "aarch64": ["rkllm"],                   # Orange Pi 5 Plus
    "x86_64": ["huggingface", "ollama"],
}


def backend_names(config: Dict[str, Any]) -> List[str]:
    """Names of the backends to use on this machine."""
    ai = config.get("ai") or {}
    wanted = ai.get("backends") or "auto"
    if wanted == "auto":
        names = list(BACKENDS_BY_MACHINE.get(platform.machine(), []))
        if ai.get("ollama_url") and "ollama" not in names:
            names.append("ollama")
        return names
    if isinstance(wanted, str):
        wanted = [wanted]
    for name in wanted:
        if name not in BACKENDS:
            logger.warning(f"Unknown AI backend '{name}' in ai.backends; choose from {', '.join(BACKENDS)}")
    return [name for name in wanted if name in BACKENDS]


__all__ = ["BACKENDS", "BadRequest", "ModelBackend", "QueueFull", "Reply", "backend_names"]
