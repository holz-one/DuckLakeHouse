"""
Runs models on the NPU for ../rkllm.py, in a process of its own: python -m ai_backends.rockchip.worker <rkllm library> <rknn library>

The NPU holds one model at a time, so a request for another model switches to it. See ../worker.py for the messages.
"""

import base64
import json
import logging
import os
import queue
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

from .engine import ContextLengthError, Engine, Sampling
from .output import OutputParser
from .vision import ImageError


def answer(engine, request, send, cancelled):
    model = SimpleNamespace(**request["model"])
    model.path, model.encoder = Path(model.path), model.encoder and Path(model.encoder)
    engine.load(model)
    send(loaded=model.id)

    if request["do"] == "load":
        send(done=True)
    elif request["do"] == "embed":
        text = request["text"]
        while True:
            try:
                vector, tokens = engine.embed(text)
                break
            except ContextLengthError:
                text = text[:len(text) * 4 // 5]
        send(done=True, vector=vector, prompt_tokens=tokens)
    elif request["do"] == "generate":
        parser = OutputParser(**request["parser"])

        def write(events):
            for kind, value in events:
                send(kind=kind, value=value)

        def on_text(text):
            write(parser.feed(text))
            return parser.stopped

        forced = request["forced"]  # how the reply has to begin
        images = [base64.b64decode(image) for image in request["images"]]
        if forced:
            write(parser.feed(forced))
        result = engine.generate(request["prompt"] + forced, request["max_tokens"], Sampling(**request["sampling"]),
                                 on_text, cancelled, images)
        write(parser.finish())
        send(done=True, prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
             finish_reason=result.finish_reason)


def main(library, vision_library):
    # The libraries print messages of their own on stdout, so those go to stderr
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    def send(**message):
        out.write(json.dumps(message) + "\n")
        out.flush()

    os.nice(5)  # the website goes first
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("500")  # and if memory runs out, this process ends rather than the server or PostgreSQL
    except OSError:
        pass

    try:
        engine = Engine(library, vision_library)
    except Exception as e:
        send(error=str(e))
        return
    send(ready=True)

    requests, cancel = queue.Queue(), threading.Event()

    def read():
        for line in sys.stdin:
            message = json.loads(line)
            if message.get("cancel"):
                cancel.set()
            else:
                cancel.clear()
                requests.put(message)
        os._exit(0)  # the server is gone, and the system frees the NPU

    threading.Thread(target=read, daemon=True).start()
    while True:
        request = requests.get()
        try:
            answer(engine, request, send, cancel.is_set)
        except BrokenPipeError:
            return
        except ContextLengthError as e:
            send(error=str(e), bad_request="context_length_exceeded")
        except ImageError as e:
            send(error=str(e), bad_request="invalid_image")
        except Exception as e:
            send(error=str(e))


if __name__ == "__main__":
    main(*sys.argv[1:])
