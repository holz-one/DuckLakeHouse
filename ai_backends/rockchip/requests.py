"""Turns a request in OpenAI's format into what the NPU's process needs."""

import base64
import binascii
import json

from ..base import BadRequest
from . import templates
from .output import TOOL

SAMPLING = {"temperature": 0.7, "top_p": 0.9, "top_k": 40, "repeat_penalty": 1.1}


def number(body, name, lo, hi, default=None, kind=float):
    v = body.get(name)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi or kind(v) != v:
        what = "a whole number" if kind is int else "a number"
        raise BadRequest(f"'{name}' must be {what} between {lo} and {hi}")
    return kind(v)


def _image(url):
    if not isinstance(url, str) or not url.startswith("data:") or ";base64," not in url:
        raise BadRequest("Images must be sent as base64 data URLs; links are not fetched")
    data = url.split(";base64,", 1)[1]
    try:
        base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise BadRequest("The image is not valid base64", "invalid_image") from None
    return data


def _text(content, images):
    """The text of a message. Its images are added to images, and marked in the text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content.replace(templates.IMAGE, "")
    if not isinstance(content, list):
        raise BadRequest("The content of a message must be a text or a list of parts")
    out, after_text = "", False
    for part in content:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "image_url":
            url = part.get("image_url")
            images.append(_image(url.get("url") if isinstance(url, dict) else url))
            out, after_text = out + templates.IMAGE, False
        elif kind in ("text", "refusal") and isinstance(part.get(kind), str):
            out += ("\n" if after_text else "") + part[kind].replace(templates.IMAGE, "")
            after_text = True
        else:
            raise BadRequest(f"Content of type '{kind}' is not supported; only text and image_url are")
    return out


def _messages(raw):
    """(messages, base64 images in the order they appear)"""
    out, images = [], []
    for i, m in enumerate(raw):
        role = m.get("role") if isinstance(m, dict) else None
        role = {"developer": "system", "function": "tool"}.get(role, role)
        if role not in ("system", "user", "assistant", "tool"):
            raise BadRequest(f"messages[{i}] has an unknown role")
        message = {"role": role, "content": _text(m.get("content"), images)}
        if role == "assistant":
            # Models expect earlier reasoning to be left out
            if "</think>" in message["content"]:
                message["content"] = message["content"].split("</think>")[-1].lstrip()
            calls = []
            for c in m.get("tool_calls") or []:
                try:
                    fn = c["function"]
                    args = fn.get("arguments") or "{}"
                    calls.append({"id": c.get("id", ""), "type": "function", "function": {
                        "name": fn["name"], "arguments": json.loads(args) if isinstance(args, str) else args}})
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise BadRequest(f"messages[{i}] has an invalid tool call") from None
            if calls:
                message["tool_calls"] = calls
        out.append(message)
    return out, images


def _stops(body):
    stop = body.get("stop") or []
    stop = [stop] if isinstance(stop, str) else stop
    if not isinstance(stop, list) or len(stop) > 16 or not all(isinstance(s, str) and s for s in stop):
        raise BadRequest("'stop' must be a text or up to 16 texts")
    return stop


def _tools(body, model):
    """(tools, text the reply is made to begin with)"""
    tools, choice = body.get("tools") or [], body.get("tool_choice") or "auto"
    if not tools or choice == "none":
        return [], ""
    try:
        names = [t["function"]["name"] for t in tools]
    except (KeyError, TypeError):
        raise BadRequest("Each tool must have a function with a name") from None
    if not templates.supports_tools(model):
        raise BadRequest(f"'{model.id}' can't call tools")
    if choice == "auto":
        return tools, ""
    if choice == "required":
        return tools, TOOL + "\n"
    name = (choice.get("function") or {}).get("name") if isinstance(choice, dict) else None
    if name not in names:
        raise BadRequest("'tool_choice' names an unknown tool")
    return tools, f'{TOOL}\n{{"name": {json.dumps(name)}, "arguments": '


def _json_instruction(body):
    """The NPU library can't hold a model to a format, so JSON is only asked for."""
    fmt = body.get("response_format") or {}
    kind = fmt.get("type", "text") if isinstance(fmt, dict) else None
    if kind == "text":
        return ""
    if kind == "json_object":
        return "Reply with only a valid JSON object, without code fences or other text."
    if kind == "json_schema":
        schema = (fmt.get("json_schema") or {}).get("schema") or {}
        return ("Reply with only a JSON value matching this JSON Schema, without code fences or other text:\n"
                + json.dumps(schema, ensure_ascii=False))
    raise BadRequest("This 'response_format' is not supported")


def _thinking(body, default):
    kwargs = body.get("chat_template_kwargs")
    for v in (kwargs.get("enable_thinking") if isinstance(kwargs, dict) else None, body.get("enable_thinking")):
        if isinstance(v, bool):
            return v
    effort = body.get("reasoning_effort")
    return default if effort is None else effort != "none"


def _sampling(body, model, repetition_penalty):
    s = {**SAMPLING, "repeat_penalty": repetition_penalty, **templates.SAMPLING.get(model.family, {})}
    return {
        "temperature": number(body, "temperature", 0, 2, s["temperature"]),
        "top_p": max(number(body, "top_p", 0, 1, s["top_p"]), 0.01),
        "top_k": number(body, "top_k", 1, 1000, s["top_k"], int),
        "repeat_penalty": number(body, "repeat_penalty", 0.1, 10, s["repeat_penalty"]),
        "frequency_penalty": number(body, "frequency_penalty", -2, 2, 0.0),
        "presence_penalty": number(body, "presence_penalty", -2, 2, 0.0),
    }


def generation(model, body, options):
    """What is the same for chats and for completions."""
    if body.get("n") not in (None, 1):
        raise BadRequest("Only n=1 is supported")
    if body.get("logprobs"):
        raise BadRequest("'logprobs' is not supported")
    return {
        "do": "generate", "forced": "", "images": [],
        "max_tokens": min(options["max_tokens"], model.context_length),
        "sampling": _sampling(body, model, options["repetition_penalty"]),
        "parser": {"stops": _stops(body), "chat": False},
    }


def completion(model, prompt, body, options):
    return {**generation(model, body, options), "prompt": prompt}


def chat(model, raw_messages, body, options, thinking):
    request = generation(model, body, options)
    messages, images = _messages(raw_messages)
    if images and not model.encoder:
        raise BadRequest(f"'{model.id}' can't read images. Use a vision model")
    tools, forced = _tools(body, model)
    instruction = _json_instruction(body)
    if instruction:
        messages.insert(0, {"role": "system", "content": instruction})
    try:
        prompt, in_think = templates.render(model, messages, tools, _thinking(body, thinking) and not forced)
    except Exception as e:  # the template can come from a downloaded model
        raise BadRequest(f"This model's chat template refused the conversation: {e}") from None
    if forced and in_think:
        forced = "\n</think>\n\n" + forced
    stops = request["parser"]["stops"] + templates.STOPS.get(model.family, [])
    return {**request, "prompt": prompt, "forced": forced, "images": images,
            "parser": {"stops": stops, "tools": bool(tools), "thinking": in_think}}
