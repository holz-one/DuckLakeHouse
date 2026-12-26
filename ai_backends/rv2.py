"""ONNX Runtime GenAI models, built for the Orange Pi RV2 (SpacemiT K1 / Ky X1, riscv64)."""

import gc
import json
import logging
import os
import threading
import time
from pathlib import Path

import numpy as np

from .base import ModelBackend

# Optional: only installed where ONNX models are used
try:
    import onnxruntime_genai as og
except ImportError:
    og = None
try:
    import onnxruntime as ort
    import tokenizers
except ImportError:
    ort = tokenizers = None

logger = logging.getLogger("aisrv")

# An embedding model gives its vector where a chat model gives a score for each word it knows, so its
# "vocab_size" is the size of the vector. Vectors are far smaller than the vocabulary of any chat model.
MAX_VECTOR_SIZE = 8192
# A request may keep a server thread this long, also when its client has stopped waiting
EMBED_SECONDS = 120


def embedding_settings(model):
    """The model section of genai_config.json if this model makes embeddings, else None."""
    try:
        settings = json.loads((Path(model["directory_path"]) / "genai_config.json").read_text())["model"]
        return settings if 0 < settings["vocab_size"] <= MAX_VECTOR_SIZE else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def end_tokens(model):
    """The tokens that end a reply, and aren't part of its text."""
    try:
        end = json.loads((Path(model["directory_path"]) / "genai_config.json").read_text())["model"]["eos_token_id"]
        return set(end) if isinstance(end, list) else {end}
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def build_chatml_prompt(messages):
    """Builds a ChatML prompt from an OpenAI message array."""
    prompt = ""
    for msg in messages:
        role = msg.get("role", "user")
        if role in {"system", "user", "assistant"}:
            prompt += f"<|im_start|>{role}\n{msg.get('content', '')}<|im_end|>\n"
    return prompt + "<|im_start|>assistant\n"


def build_llama3_prompt(messages):
    """Builds a Llama 3 prompt from an OpenAI message array. The tokenizer adds <|begin_of_text|>."""
    prompt = ""
    for msg in messages:
        role = msg.get("role", "user")
        if role in {"system", "user", "assistant"}:
            prompt += f"<|start_header_id|>{role}<|end_header_id|>\n\n{str(msg.get('content', '')).strip()}<|eot_id|>"
    return prompt + "<|start_header_id|>assistant<|end_header_id|>\n\n"


def prompt_builder(model):
    """The function that writes prompts the way this model was trained to read them."""
    try:
        llama3 = "<|start_header_id|>" in (Path(model["directory_path"]) / "tokenizer_config.json").read_text(encoding="utf-8")
    except (OSError, ValueError):
        llama3 = False
    return build_llama3_prompt if llama3 else build_chatml_prompt


class Rv2Backend(ModelBackend):
    name = "rv2"
    label = "ONNX Runtime GenAI"
    folder = "rv2"

    def __init__(self, config):
        super().__init__(config)
        self._loaded = {}
        self._lock = threading.Lock()
        self._embedding = threading.Lock()  # one text at a time: each uses every core

    @property
    def location(self):
        # Before models/rv2 existed, storage.models_dir pointed straight at the ONNX models
        path = Path(super().location)
        return str(path if path.is_dir() else path.parent)

    def unavailable_reason(self):
        return None if og else "onnxruntime-genai is not installed"

    def _write_genai_config(self, model_dir: Path, files, dirs):
        """Creates a minimal genai_config.json for an ONNX model that only has config.json."""
        if not any(f.endswith(".onnx") for f in files) and "onnx" not in dirs:
            return
        config = {
            "model_type": "llama",
            "vocab_size": 32000,
            "hidden_size": 2048,
            "num_attention_heads": 32,
            "num_hidden_layers": 22,
            "context_length": self.config.get("ai", {}).get("default_context_length", 2048),
            "provider": "cpu",
        }
        try:
            config["model_type"] = json.loads((model_dir / "config.json").read_text()).get("model_type", "llama")
            (model_dir / "genai_config.json").write_text(json.dumps(config, indent=2))
        except (OSError, ValueError) as e:
            logger.debug(f"Skipping config generation for {model_dir}: {e}")

    def list_models(self):
        base = Path(self.location)
        models = []
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in {".cache", ".git"})
            model_dir = Path(root)
            if "genai_config.json" not in files and "config.json" in files:
                self._write_genai_config(model_dir, files, dirs)
            if not (model_dir / "genai_config.json").is_file():
                continue
            size = sum(f.stat().st_size for f in model_dir.rglob("*") if f.is_file())
            models.append({
                "id": model_dir.relative_to(base).as_posix(),
                "variant_name": model_dir.name,
                "directory_path": str(model_dir),
                "model_type": "genai_onnx",
                "disk_size_mb": round(size / (1024 * 1024), 1),
            })
        return models

    def _load(self, model):
        with self._lock:
            if model["id"] not in self._loaded:
                logger.info(f"Loading ONNX model into memory: {model['id']} from {model['directory_path']}...")
                try:
                    if embedding_settings(model):
                        # Not with GenAI: it stops every other thread of the server while it computes, up to a minute
                        # for a long text, and it can't read the WordPiece tokenizer of nomic-embed-text
                        if not ort or not tokenizers:
                            raise RuntimeError("embedding models need the onnxruntime and tokenizers packages")
                        folder = Path(model["directory_path"])
                        tokenizer = tokenizers.Tokenizer.from_file(str(folder / "tokenizer.json"))
                        tokenizer.no_padding()
                        tokenizer.no_truncation()
                        if hasattr(tokenizer, "compile"):  # from version 1.0, only the compiled copy encodes
                            tokenizer = tokenizer.compile()
                        loaded = ort.InferenceSession(str(folder / "model.onnx"), providers=["CPUExecutionProvider"])
                    else:
                        loaded = og.Model(model["directory_path"])
                        tokenizer = og.Tokenizer(loaded)
                    self._loaded[model["id"]] = (loaded, tokenizer)
                except Exception as e:
                    logger.error(f"Failed to load ONNX model {model['id']}: {e}")
                    raise RuntimeError(f"Model '{model['id']}' could not be loaded: {e}")
            return self._loaded[model["id"]]

    def chat(self, model, messages, options, usage):
        if embedding_settings(model):
            raise ValueError(f"Model '{model['id']}' makes embeddings and can't chat")
        loaded, tokenizer = self._load(model)
        tokens = tokenizer.encode(prompt_builder(model)(messages))
        params = og.GeneratorParams(loaded)
        params.set_search_options(
            max_length=min(len(tokens) + options["max_tokens"], options["context_length"]),
            temperature=options["temperature"],
            repetition_penalty=options["repetition_penalty"],
        )
        params.input_ids = tokens
        usage["prompt_tokens"] = len(tokens)

        def generate():
            generator = og.Generator(loaded, params)
            stream = tokenizer.create_stream()  # keeps the bytes of a letter that is split over several tokens
            end = end_tokens(model)
            while not generator.is_done():
                generator.compute_logits()
                generator.generate_next_token()
                usage["completion_tokens"] = usage.get("completion_tokens", 0) + 1
                token = generator.get_next_tokens()[0]
                if token in end:
                    break
                text = stream.decode(token)
                if text:
                    yield text

        return generate()

    def embed(self, model, texts, usage):
        settings = embedding_settings(model)
        if not settings:
            raise ValueError(f"Model '{model['id']}' is a chat model and can't make embeddings")
        session, tokenizer = self._load(model)
        # The empty cache that the model takes because GenAI needs one
        cache = {i.name: np.zeros([1] + [d if isinstance(d, int) else 0 for d in i.shape[1:]], np.float32)
                 for i in session.get_inputs() if i.name.startswith("past_key_values.")}
        limit = min(settings.get("context_length", 2048), self.config.get("ai", {}).get("default_context_length", 2048))
        deadline = time.monotonic() + EMBED_SECONDS
        vectors = []
        for text in texts:
            ids = tokenizer.encode(text).ids
            if len(ids) > limit:
                ids = ids[:limit - 1] + [settings["eos_token_id"]]  # without its end marker a text gets another vector
            tokens = np.array([ids], np.int64)
            left = deadline - time.monotonic()
            if (vectors and left <= 0) or not self._embedding.acquire(timeout=max(0, left)):
                raise RuntimeError(f"Only {len(vectors)} of {len(texts)} texts were done in {EMBED_SECONDS} seconds. Send fewer at once.")
            try:
                output = session.run(["logits"], {"input_ids": tokens, "attention_mask": np.ones_like(tokens), **cache})[0]
            except Exception as e:
                logger.error(f"Embedding with {model['id']} failed: {e}")
                raise RuntimeError(f"Model '{model['id']}' could not make an embedding: {e}")
            finally:
                self._embedding.release()
            vectors.append(output[0, -1].tolist())
            usage["prompt_tokens"] = usage.get("prompt_tokens", 0) + tokens.size
        return vectors

    def loaded_models(self):
        with self._lock:
            return list(self._loaded)

    def unload_all(self):
        with self._lock:
            count = len(self._loaded)
            self._loaded.clear()
        gc.collect()
        return count
