"""Chat templates.

RKLLM applies a template only to a single message, so conversations are rendered
here. A model folder can override this with chat_template.jinja, or a
tokenizer_config.json that has a chat_template.
"""
import json
import re
from datetime import datetime

from jinja2.sandbox import ImmutableSandboxedEnvironment

# Stands for an image in message text until the prompt is rendered. RKLLM itself
# looks for "<image>", which people may also type.
IMAGE = "\ue000image\ue000"

# How a prompt marks an image: (start, end, one image token)
QWEN_TOKENS = ("<|vision_start|>", "<|vision_end|>", "<|image_pad|>")
INTERN_TOKENS = ("<img>", "</img>", "<IMG_CONTEXT>")

TOOLS_PROMPT = """# Tools

You may call one or more functions to assist with the user query.

You are provided with function signatures within <tools></tools> XML tags:
<tools>
{tools}
</tools>

For each function call, return a json object with function name and arguments within <tool_call></tool_call> XML tags:
<tool_call>
{{"name": <function-name>, "arguments": <args-json-object>}}
</tool_call>"""


def detect_family(name):
    n = name.lower()
    for pattern, family in (
        (r"qwen.*vl|internvl", "chatml"),  # includes Qwen3-VL Instruct, which does not think
        (r"deepseek.*r1|deepseek.*distill", "deepseek"), (r"phi-?[34]", "phi"),
        (r"llama-?3", "llama3"), (r"gemma", "gemma"),
        (r"qwen-?3", "qwen3"), (r"qwen|smollm|internlm|chatml", "chatml"),
    ):
        if re.search(pattern, n):
            return family
    return None


# family -> default sampling overrides
SAMPLING = {
    "qwen3": {"temperature": 0.7, "top_p": 0.8, "top_k": 20},
    "chatml": {"temperature": 0.7, "top_p": 0.8, "top_k": 20},
    "deepseek": {"temperature": 0.6, "top_p": 0.95, "top_k": 40},
    "gemma": {"temperature": 1.0, "top_p": 0.95, "top_k": 64},
}
# End markers, in case a conversion prints them as ordinary text.
STOPS = {
    "qwen3": ["<|im_end|>", "<|endoftext|>"], "chatml": ["<|im_end|>", "<|endoftext|>"],
    "deepseek": ["<｜end▁of▁sentence｜>"], "phi": ["<|end|>", "<|endoftext|>"],
    "llama3": ["<|eot_id|>"], "gemma": ["<end_of_turn>"],
}
TOOL_FAMILIES = {"qwen3", "chatml"}


def _split_system(messages):
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system" and m["content"])
    return system, [m for m in messages if m["role"] != "system"]


def _chatml(messages, tools, thinking, family):
    system, rest = _split_system(messages)
    if tools:
        listing = "\n".join(json.dumps(t, ensure_ascii=False) for t in tools)
        system = (system + "\n\n" if system else "") + TOOLS_PROMPT.format(tools=listing)
    out = [f"<|im_start|>system\n{system}<|im_end|>\n"] if system else []
    prev = None
    for m in rest:
        role, content = m["role"], m["content"]
        if role == "tool":
            block = f"<tool_response>\n{content}\n</tool_response>"
            if prev == "tool":  # consecutive results share one turn
                out[-1] = out[-1].removesuffix("<|im_end|>\n") + f"\n{block}<|im_end|>\n"
            else:
                out.append(f"<|im_start|>user\n{block}<|im_end|>\n")
        else:
            for call in m.get("tool_calls") or []:
                fn = call["function"]
                body = json.dumps({"name": fn["name"], "arguments": fn["arguments"]}, ensure_ascii=False)
                content += ("\n" if content else "") + f"<tool_call>\n{body}\n</tool_call>"
            out.append(f"<|im_start|>{role}\n{content}<|im_end|>\n")
        prev = role
    out.append("<|im_start|>assistant\n")
    if family == "qwen3" and not thinking:
        out.append("<think>\n\n</think>\n\n")
    return "".join(out)


def _deepseek(messages):
    system, rest = _split_system(messages)
    out = ["<｜begin▁of▁sentence｜>", system]
    for m in rest:
        out.append(f"<｜Assistant｜>{m['content']}<｜end▁of▁sentence｜>" if m["role"] == "assistant"
                   else f"<｜User｜>{m['content']}")
    return "".join(out) + "<｜Assistant｜><think>\n"


def _phi(messages):
    system, rest = _split_system(messages)
    out = [f"<|system|>\n{system}<|end|>\n"] if system else []
    out += [f"<|{m['role']}|>\n{m['content']}<|end|>\n" for m in rest]
    return "<s>" + "".join(out) + "<|assistant|>\n"


def _llama3(messages):
    turn = "<|start_header_id|>{}<|end_header_id|>\n\n{}"
    return ("<|begin_of_text|>"
            + "".join(turn.format(m["role"], m["content"]) + "<|eot_id|>" for m in messages)
            + turn.format("assistant", ""))


def _gemma(messages):
    system, rest = _split_system(messages)
    out = ["<bos>"]
    for m in rest:
        content = m["content"]
        if system and m["role"] == "user":  # Gemma has no system role
            content, system = f"{system}\n\n{content}", ""
        role = "model" if m["role"] == "assistant" else m["role"]
        out.append(f"<start_of_turn>{role}\n{content}<end_of_turn>\n")
    return "".join(out) + "<start_of_turn>model\n"


def _raise(message):
    raise ValueError(message)


def load_custom(folder):
    """Return (template source, special tokens) from a model folder, or (None, {})."""
    source, tokens = None, {}
    cfg_path, jinja_path = folder / "tokenizer_config.json", folder / "chat_template.jinja"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text())
        except ValueError:
            cfg = {}
        for key in ("bos_token", "eos_token"):
            v = cfg.get(key)
            tokens[key] = (v.get("content", "") if isinstance(v, dict) else v) or ""
        source = cfg.get("chat_template")
        if isinstance(source, list):
            source = next((t["template"] for t in source if t.get("name") == "default"), None)
    if jinja_path.is_file():
        source = jinja_path.read_text()
    return source, tokens


def supports_tools(model):
    if model.template_source:
        return "tools" in model.template_source and "<tool_call>" in model.template_source
    return model.family in TOOL_FAMILIES


def render(model, messages, tools=None, thinking=False):
    """Return (prompt, whether the reply starts inside a <think> block)."""
    family = model.family or "chatml"
    if model.template_source:
        env = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True)
        env.globals.update(raise_exception=_raise,
                           strftime_now=lambda f: datetime.now().strftime(f))
        env.filters["tojson"] = lambda v, **kw: json.dumps(
            v, ensure_ascii=False, indent=kw.get("indent"))
        prompt = env.from_string(model.template_source).render(
            messages=messages, tools=tools or None, add_generation_prompt=True,
            enable_thinking=thinking, **{"bos_token": "", "eos_token": "", **model.special_tokens})
    elif family in ("qwen3", "chatml"):
        prompt = _chatml(messages, tools, thinking, family)
    else:
        prompt = {"deepseek": _deepseek, "phi": _phi, "llama3": _llama3, "gemma": _gemma}[family](messages)
    if IMAGE in prompt:
        prompt = prompt.replace("<image>", "< image>").replace(IMAGE, "<image>")
    return prompt, prompt.rstrip().endswith("<think>")
