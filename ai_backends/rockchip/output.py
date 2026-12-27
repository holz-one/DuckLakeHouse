"""Splits raw model text into reasoning, content and tool calls as it streams."""
import json
import uuid

THINK, THINK_END = "<think>", "</think>"
TOOL, TOOL_END = "<tool_call>", "</tool_call>"


def _held_back(text, markers):
    """Length of the longest tail of text that could be the start of a marker."""
    longest = min(len(text), max((len(m) for m in markers), default=1) - 1)
    for n in range(longest, 0, -1):
        if any(m.startswith(text[-n:]) for m in markers):
            return n
    return 0


def parse_tool_call(text):
    try:
        call = json.loads(text)
        name, args = call["name"], call.get("arguments", {})
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if not isinstance(name, str):
        return None
    if not isinstance(args, str):
        args = json.dumps(args, ensure_ascii=False)
    return {"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
            "function": {"name": name, "arguments": args}}


class OutputParser:
    """feed() and finish() return lists of ("reasoning"|"content"|"tool", value)."""

    def __init__(self, stops=(), tools=False, thinking=False, chat=True):
        self.stops = [s for s in stops if s]
        self.tools, self.chat = tools, chat
        self.state = "think" if thinking else "content"
        self.buf = ""
        self.started = not chat   # chat replies have leading whitespace removed
        self.stopped = False

    def feed(self, text):
        if self.stopped:
            return []
        self.buf += text
        events = []
        while self._step(events):
            pass
        return events

    def _emit(self, events, kind, text):
        if kind == "content" and not self.started:
            text = text.lstrip()
        if text:
            if kind == "content":
                self.started = True
            events.append((kind, text))

    def _step(self, events):
        if self.state == "think":
            markers = [THINK_END]
        elif self.state == "tool":
            markers = [TOOL_END]
        else:
            markers = list(self.stops)
            if self.tools:
                markers.append(TOOL)
            if self.chat and not self.started:
                markers.append(THINK)
        hits = [(self.buf.find(m), m) for m in markers if m in self.buf]
        if not hits:
            if self.state != "tool":
                cut = len(self.buf) - _held_back(self.buf, markers)
                self._emit(events, "reasoning" if self.state == "think" else "content", self.buf[:cut])
                self.buf = self.buf[cut:]
            return False
        pos, marker = min(hits)
        before, self.buf = self.buf[:pos], self.buf[pos + len(marker):]
        if self.state == "think":
            self._emit(events, "reasoning", before)
            self.state = "content"
        elif self.state == "tool":
            self._tool(events, before, TOOL + before + TOOL_END)
            self.state = "content"
        else:
            self._emit(events, "content", before)
            if marker in self.stops:
                self.stopped, self.buf = True, ""
                return False
            self.state = "think" if marker == THINK else "tool"
        return bool(self.buf)

    def _tool(self, events, body, raw):
        call = parse_tool_call(body)
        if call:
            events.append(("tool", call))
        else:  # not valid JSON: show it rather than lose it
            self._emit(events, "content", raw)

    def finish(self):
        events, text = [], self.buf
        self.buf = ""
        if self.stopped:
            return events
        if self.state == "tool":
            self._tool(events, text, TOOL + text)
        else:
            self._emit(events, "reasoning" if self.state == "think" else "content", text)
        return events
