"""Runs one model at a time on the NPU. Not thread-safe: call from one thread."""
import ctypes as C
import hashlib
import logging
from collections import OrderedDict
from dataclasses import dataclass

import numpy as np

from . import library as rkllm
from . import vision

log = logging.getLogger("aisrv")


class EngineError(Exception):
    pass


class ContextLengthError(EngineError):
    pass


@dataclass
class Sampling:
    temperature: float = 0.7
    top_p: float = 0.9
    top_k: int = 40
    repeat_penalty: float = 1.1
    frequency_penalty: float = 0.0
    presence_penalty: float = 0.0

    def to_c(self):
        greedy = self.temperature <= 0
        return rkllm.SamplingParam(
            1 if greedy else self.top_k, self.top_p, 1.0 if greedy else self.temperature,
            self.repeat_penalty, self.frequency_penalty, self.presence_penalty, 0, 5.0, 0.1)


@dataclass
class Generation:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    finish_reason: str = "stop"  # stop | length | cancelled


IMAGE_CACHE = 8  # encoded images kept; a chat resends its images every turn


class Engine:
    def __init__(self, library, vision_library):
        self.vision_library, self.encoder, self.images = vision_library, None, OrderedDict()
        self.lib = rkllm.load_library(library)
        self.handle = None
        self.model = None
        self._on_result = None
        self._callback = rkllm.ResultCallback(self._dispatch)  # must outlive the handle
        self._callbacks = rkllm.Callbacks(result=self._callback)

    def _dispatch(self, result, _userdata, state):
        # An exception must not cross into C.
        try:
            if self._on_result:
                self._on_result(result.contents if result else None, state)
        except Exception as e:
            log.exception("error in the result callback")
            self._callback_error = e
            self.lib.rkllm_abort(self.handle)
        return 0

    def load(self, model):
        if self.model and self.model.id == model.id and self.model.path == model.path:
            return
        self.unload()
        log.info("loading %s", model.id)
        p = rkllm.Param(
            model_path=str(model.path).encode(), max_context_len=model.context_length,
            max_new_tokens=model.context_length, top_k=40, n_keep=-1, top_p=0.9, temperature=0.7,
            repeat_penalty=1.1, mirostat_tau=5.0, mirostat_eta=0.1, skip_special_token=True)
        p.extend_param = rkllm.ExtendParam(
            # A separate NPU address space, so an image encoder fits alongside.
            base_domain_id=1 if model.encoder else 0,
            embed_flash=1, enabled_cpus_num=4, enabled_cpus_mask=0xF0, n_batch=1)  # big cores
        handle = C.c_void_p()
        if self.lib.rkllm_init(C.byref(handle), C.byref(p), C.byref(self._callbacks)) != 0:
            raise EngineError(
                f"The NPU runtime could not load '{model.id}'. It may be damaged, built for another "
                "chip, too old for RKLLM 1.3, or have a smaller context than configured.")
        self.handle, self.model = handle, model
        # We render the chat template ourselves, so turn the built-in one off.
        self.lib.rkllm_set_chat_template(handle, b"", b"", b"")

    def unload(self):
        if self.handle:
            log.info("unloading %s", self.model.id)
            self.lib.rkllm_destroy(self.handle)
        if self.encoder:
            self.encoder.close()
        self.encoder = None
        self.images.clear()
        self.handle = self.model = None

    def _encode(self, data):
        key = hashlib.sha256(data).digest()
        if key not in self.images:
            try:
                if self.encoder is None:
                    log.info("loading %s", self.model.encoder.name)
                    self.encoder = vision.Encoder(self.vision_library, self.model.encoder)
                self.images[key] = self.encoder.encode(data)
            except (OSError, RuntimeError) as e:
                raise EngineError(f"The image could not be processed: {e}") from None
            while len(self.images) > IMAGE_CACHE:
                self.images.popitem(last=False)
        self.images.move_to_end(key)
        return self.images[key]

    def _cache_size(self):
        n = C.c_int()
        self.lib.rkllm_get_kv_cache_size(self.handle, C.byref(n))
        return n.value

    def _run(self, text, on_result, mode, max_new, sampling=None, embeds=()):
        inp = rkllm.Input(role=b"user", input_type=rkllm.INPUT_PROMPT)
        text = text.encode("utf-8", "replace")
        if embeds:
            joined = b"".join(embeds)  # must stay alive during the run
            start, end, token = (t.encode() for t in self.model.image_tokens)
            inp.input_type = rkllm.INPUT_MULTIMODAL
            inp.data.multimodal = rkllm.MultiModal(
                prompt=text, image_embed=C.cast(C.c_char_p(joined), C.c_void_p), n_image=len(embeds),
                n_image_tokens=self.encoder.tokens, image_start=start, image_end=end, image_content=token,
                image_width=self.encoder.width, image_height=self.encoder.height)
        else:
            inp.data.prompt = text
        # keep_history stays 0: it leaks one conversation into the next. The
        # runtime still reuses a matching prefix, so follow-up turns are fast.
        params = rkllm.InferParam(mode=mode, keep_history=0, max_new_tokens=max_new)
        if sampling:
            c_sampling = sampling.to_c()
            params.sampling_params = C.pointer(c_sampling)
        self._on_result, self._callback_error = on_result, None
        try:
            ret = self.lib.rkllm_run(self.handle, C.byref(inp), C.byref(params), None)
        finally:
            self._on_result = None
        if self._callback_error:
            raise EngineError(f"Generation failed: {self._callback_error}")
        return ret

    def generate(self, prompt, max_tokens, sampling, on_text, cancelled, images=()):
        """Generate text. on_text(str) returns True to stop early. images holds
        the image files for each "<image>" in the prompt, in order.

        RKLLM 1.3.0 wrongly treats token 11 as end-of-text; in Qwen-style
        vocabularies that is a plain comma. A real end token has empty text, so
        when a run ends on visible text we carry on from what was generated.
        (ignore_eos_token is no use: it stops the model producing commas.)
        """
        gen = Generation()
        ctx = self.model.context_length
        embeds = [self._encode(d) for d in images]
        image_tokens = len(embeds) * self.encoder.tokens if embeds else 0
        raw = []
        ended = failed = False

        def on_result(result, state):
            nonlocal ended, failed
            if state == rkllm.RUN_ERROR:
                failed = True
            if ended or state not in (rkllm.RUN_NORMAL, rkllm.RUN_WAITING):
                return
            if not gen.prompt_tokens:
                gen.prompt_tokens = self._cache_size()
            text = (result.text or b"") if result else b""
            if state == rkllm.RUN_NORMAL and not text:
                ended = True
            else:
                gen.completion_tokens += 1
                if state == rkllm.RUN_NORMAL:
                    piece = text.decode("utf-8", "replace")
                    raw.append(piece)
                    ended = bool(on_text(piece))
                if not ended and cancelled():
                    ended, gen.finish_reason = True, "cancelled"
                elif not ended and gen.prompt_tokens + gen.completion_tokens >= ctx - 1:
                    ended, gen.finish_reason = True, "length"
            if ended:
                self.lib.rkllm_abort(self.handle)

        while not ended:
            if cancelled():
                gen.finish_reason = "cancelled"
                break
            before = gen.completion_tokens
            ret = self._run(prompt + "".join(raw), on_result, rkllm.MODE_GENERATE,
                            max_tokens - before, sampling, embeds)
            if ended:
                break
            if ret != 0 or failed:
                # The runtime reports an over-long prompt only as a bare failure.
                if not gen.prompt_tokens and len(prompt.encode()) + image_tokens >= ctx:
                    raise ContextLengthError(
                        f"The prompt does not fit this model's context of {ctx} tokens.")
                raise EngineError("The NPU runtime reported an error during generation.")
            if gen.completion_tokens >= max_tokens:
                gen.finish_reason = "length"
                break
            if gen.completion_tokens == before:
                break
        return gen

    def embed(self, text):
        """Mean-pooled, L2-normalised last hidden layer. Returns (vector, tokens)."""
        vectors = []

        def on_result(result, state):
            h = result.hidden if result else None
            if state == rkllm.RUN_NORMAL and h and h.states and h.num_tokens:
                states = np.ctypeslib.as_array(h.states, (h.num_tokens, h.embd_size))
                vectors.append((states.mean(axis=0, dtype=np.float64), h.num_tokens))

        # With a cached prefix we would only get states for the new tokens.
        self.lib.rkllm_clear_kv_cache(self.handle, 0, None, None)
        ret = self._run(text, on_result, rkllm.MODE_HIDDEN, 1)
        self.lib.rkllm_clear_kv_cache(self.handle, 0, None, None)
        if ret != 0 or not vectors:
            if len(text.encode()) >= self.model.context_length:
                raise ContextLengthError("The input is too long for this model.")
            raise EngineError("The NPU runtime returned no embedding.")
        vec, n = vectors[0]
        return (vec / (np.linalg.norm(vec) or 1.0)).tolist(), n
