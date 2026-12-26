"""
Runs one chat model for rv2.py, in a process of its own.

GenAI stops every other thread of its process while it loads a model or reads a prompt, which can take minutes.
Requests come in on stdin and replies go out on stdout, as lines of JSON. It ends when the server closes stdin.
"""

import json
import os
import sys


def main(model_dir):
    # GenAI prints messages of its own on stdout, so those go to stderr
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
        import onnxruntime_genai as og
        model = og.Model(model_dir)
        tokenizer = og.Tokenizer(model)
    except Exception as e:
        send(error=str(e))
        return
    send(ready=True)

    for line in sys.stdin:
        request = json.loads(line)
        try:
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
        except BrokenPipeError:
            return
        except Exception as e:
            send(error=str(e))


if __name__ == "__main__":
    main(sys.argv[1])
