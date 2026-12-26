"""
Runs one model for rv2.py, in a process of its own.

GenAI stops every other thread of its process while it loads a model or reads a prompt, which can take minutes.
Loading an embedding model stops them for some seconds too.
Requests come in on stdin and replies go out on stdout, as lines of JSON. It ends when the server closes stdin.
"""

import json
import os
import sys


def load_chat(model_dir):
    import onnxruntime_genai as og

    model = og.Model(model_dir)
    tokenizer = og.Tokenizer(model)

    def answer(request, send):
        tokens = tokenizer.encode(request["prompt"])
        if len(tokens) >= request["context_length"]:
            raise ValueError(f"The messages have {len(tokens)} tokens, and ai.default_context_length is {request['context_length']}")
        params = og.GeneratorParams(model)
        params.set_search_options(
            max_length=min(len(tokens) + request["max_tokens"], request["context_length"]),
            temperature=request["temperature"],
            repetition_penalty=request["repetition_penalty"],
        )
        params.input_ids = tokens
        generator = og.Generator(model, params)
        stream = tokenizer.create_stream()  # keeps the bytes of a letter that is split over several tokens
        written = 0
        while not generator.is_done():
            generator.compute_logits()
            generator.generate_next_token()
            written += 1
            token = int(generator.get_next_tokens()[0])
            if token in request["end_tokens"]:
                break
            text = stream.decode(token)
            if text:
                send(text=text)
        send(done=True, prompt_tokens=len(tokens), completion_tokens=written)

    return answer


def load_embedding(model_dir):
    # Not with GenAI, which can't read the WordPiece tokenizer of nomic-embed-text
    import numpy as np
    import onnxruntime as ort
    import tokenizers

    tokenizer = tokenizers.Tokenizer.from_file(os.path.join(model_dir, "tokenizer.json"))
    tokenizer.no_padding()
    tokenizer.no_truncation()
    if hasattr(tokenizer, "compile"):  # from version 1.0, only the compiled copy encodes
        tokenizer = tokenizer.compile()
    session = ort.InferenceSession(os.path.join(model_dir, "model.onnx"), providers=["CPUExecutionProvider"])
    # The empty cache that the model takes because GenAI needs one
    cache = {i.name: np.zeros([1] + [d if isinstance(d, int) else 0 for d in i.shape[1:]], np.float32)
             for i in session.get_inputs() if i.name.startswith("past_key_values.")}

    def answer(request, send):
        ids = tokenizer.encode(request["text"]).ids
        if len(ids) > request["limit"]:
            ids = ids[:request["limit"] - 1] + [request["end_token"]]  # without its end marker a text gets another vector
        tokens = np.array([ids], np.int64)
        output = session.run(["logits"], {"input_ids": tokens, "attention_mask": np.ones_like(tokens), **cache})[0]
        send(done=True, vector=output[0, -1].tolist(), prompt_tokens=len(ids))

    return answer


def main(kind, model_dir):
    # The libraries print messages of their own on stdout, so those go to stderr
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)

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
        answer = {"chat": load_chat, "embedding": load_embedding}[kind](model_dir)
    except Exception as e:
        send(error=str(e))
        return
    send(ready=True)

    for line in sys.stdin:
        try:
            answer(json.loads(line), send)
        except BrokenPipeError:
            return
        except Exception as e:
            send(error=str(e))


if __name__ == "__main__":
    main(*sys.argv[1:])
