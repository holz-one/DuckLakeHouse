"""ctypes bindings for librkllmrt 1.3.x, matching its rkllm.h.

The struct layouts changed between 1.2 and 1.3 and the library cannot detect a
mismatch, so load_library() refuses any other version.
"""
import ctypes as C
import mmap
import re

RUN_NORMAL, RUN_WAITING, RUN_FINISH, RUN_ERROR = range(4)
INPUT_PROMPT, INPUT_MULTIMODAL = 0, 3
MODE_GENERATE, MODE_HIDDEN = 0, 1


def _struct(name, *fields):
    return type(name, (C.Structure,), {"_fields_": list(fields)})


ExtendParam = _struct(
    "ExtendParam", ("base_domain_id", C.c_int32), ("embed_flash", C.c_int8),
    ("enabled_cpus_num", C.c_int8), ("enabled_cpus_mask", C.c_uint32),
    ("n_batch", C.c_uint8), ("use_cross_attn", C.c_int8), ("reserved", C.c_uint8 * 104))

Param = _struct(
    "Param", ("model_path", C.c_char_p), ("max_context_len", C.c_int32),
    ("max_new_tokens", C.c_int32), ("top_k", C.c_int32), ("n_keep", C.c_int32),
    ("top_p", C.c_float), ("temperature", C.c_float), ("repeat_penalty", C.c_float),
    ("frequency_penalty", C.c_float), ("presence_penalty", C.c_float),
    ("mirostat", C.c_int32), ("mirostat_tau", C.c_float), ("mirostat_eta", C.c_float),
    ("skip_special_token", C.c_bool), ("ignore_eos_token", C.c_bool),
    ("is_async", C.c_bool), ("extend_param", ExtendParam))

SamplingParam = _struct(
    "SamplingParam", ("top_k", C.c_int32), ("top_p", C.c_float), ("temperature", C.c_float),
    ("repeat_penalty", C.c_float), ("frequency_penalty", C.c_float),
    ("presence_penalty", C.c_float), ("mirostat", C.c_int32),
    ("mirostat_tau", C.c_float), ("mirostat_eta", C.c_float))

InferParam = _struct(
    "InferParam", ("mode", C.c_int), ("lora_params", C.c_void_p),
    ("prompt_cache_params", C.c_void_p), ("sampling_params", C.POINTER(SamplingParam)),
    ("keep_history", C.c_int), ("max_new_tokens", C.c_int32))


MultiModal = _struct(
    "MultiModal", ("prompt", C.c_char_p),
    ("image_embed", C.c_void_p), ("n_image_tokens", C.c_size_t), ("n_image", C.c_size_t),
    ("image_start", C.c_char_p), ("image_end", C.c_char_p), ("image_content", C.c_char_p),
    ("image_width", C.c_size_t), ("image_height", C.c_size_t),
    ("video_embed", C.c_void_p), ("n_frame_tokens", C.c_size_t), ("n_frame_per_video", C.c_size_t),
    ("n_video", C.c_size_t), ("video_start", C.c_char_p), ("video_end", C.c_char_p),
    ("video_content", C.c_char_p), ("frame_width", C.c_size_t), ("frame_height", C.c_size_t))


class _InputUnion(C.Union):
    _fields_ = [("prompt", C.c_char_p), ("multimodal", MultiModal)]


Input = _struct("Input", ("role", C.c_char_p), ("enable_thinking", C.c_bool),
                ("input_type", C.c_int), ("data", _InputUnion))
Hidden = _struct("Hidden", ("states", C.POINTER(C.c_float)), ("embd_size", C.c_int),
                 ("num_tokens", C.c_int))
Perf = _struct("Perf", ("prefill_ms", C.c_float), ("prefill_tokens", C.c_int),
               ("generate_ms", C.c_float), ("generate_tokens", C.c_int), ("memory_mb", C.c_float))
Result = _struct("Result", ("text", C.c_char_p), ("token_id", C.c_int32), ("hidden", Hidden),
                 ("logits", Hidden), ("perf", Perf))

ResultCallback = C.CFUNCTYPE(C.c_int, C.POINTER(Result), C.c_void_p, C.c_int)
Callbacks = _struct("Callbacks", ("result", ResultCallback), ("result_userdata", C.c_void_p),
                    ("tokenizer", C.c_void_p), ("tokenizer_userdata", C.c_void_p),
                    ("embed", C.c_void_p), ("embed_userdata", C.c_void_p))


def library_version(path):
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        found = re.search(rb"RKLLM SDK \(version: (\d+\.\d+\.\d+)", m)
        return found.group(1).decode() if found else None


def version_problem(path):
    """Why the library can't be used, or None."""
    try:
        version = library_version(path)
    except (OSError, ValueError) as e:
        return f"{path} can't be read: {e}"
    if not version or not version.startswith("1.3."):
        return f"{path} is RKLLM {version or 'of unknown version'}, and 1.3 is needed"
    return None


def load_library(path):
    problem = version_problem(path)
    if problem:
        raise RuntimeError(problem)
    lib = C.CDLL(path)
    handle, i = C.c_void_p, C.c_int
    for name, args in {
        "rkllm_init": [C.POINTER(handle), C.POINTER(Param), C.POINTER(Callbacks)],
        "rkllm_run": [handle, C.POINTER(Input), C.POINTER(InferParam), handle],
        "rkllm_abort": [handle],
        "rkllm_destroy": [handle],
        "rkllm_clear_kv_cache": [handle, i, C.POINTER(i), C.POINTER(i)],
        "rkllm_get_kv_cache_size": [handle, C.POINTER(i)],
        "rkllm_set_chat_template": [handle, C.c_char_p, C.c_char_p, C.c_char_p],
    }.items():
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, i
    return lib
