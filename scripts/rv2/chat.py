#!/usr/bin/env python3
"""Quick command-line check that an ONNX model can answer. Usage: chat.py [model-folder] [prompt]"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from ai_backends.rv2 import Rv2Backend  # noqa: E402

backend = Rv2Backend({"storage": {"models_dir": str(ROOT / "models")}})
wanted = sys.argv[1] if len(sys.argv) > 1 else "qwen2-int4-1.5b"
prompt = sys.argv[2] if len(sys.argv) > 2 else "Hello! Introduce yourself briefly."

if backend.unavailable_reason():
    sys.exit(backend.unavailable_reason())
models = {m["variant_name"]: m for m in backend.list_models()}
if wanted not in models:
    sys.exit(f"No model named '{wanted}' in {backend.location}. Found: {', '.join(models) or 'none'}")

options = {"max_tokens": 256, "temperature": 0.7, "repetition_penalty": 1.1, "context_length": 2048}
for piece in backend.chat(models[wanted], [{"role": "user", "content": prompt}], options, {}):
    print(piece, end="", flush=True)
print()
