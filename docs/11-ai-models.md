# AI models

Each AI runtime is a separate module in `ai_backends/` with its own model folder:

| Backend | Runs on | Models | Status |
|---|---|---|---|
| `rv2` | Orange Pi RV2 (`riscv64`) | `models/rv2` (ONNX) | Works |
| `rkllm` | Orange Pi 5 Plus (`aarch64`) | `models/rkllm` | Placeholder |
| `huggingface` | `x86_64` | `models/huggingface` | Placeholder |
| `ollama` | `x86_64`, or anywhere through `ai.ollama_url` | Ollama web service | Works |

`ai.backends: auto` picks by machine type. Set a list, such as `[rv2, ollama]`, to choose yourself. Ollama models are listed as `ollama/<name>`.

Download models with `bin/hf-dl.sh <org/model> [rv2|rkllm|huggingface]`. Scripts for trying ONNX models directly are in `scripts/rv2/`.

## Chat models on the RV2
Each `rv2` chat model runs in a process of its own (`ai_backends/rv2_worker.py`), so that a long prompt doesn't stop the website. It answers one chat at a time; another waits up to 2 minutes for its turn. When the client leaves during a reply, or AI is switched off, the process ends and its memory is free again.

Measured on the RV2:

| Model | Memory | Reads | Writes |
|---|---|---|---|
| `qwen2.5-1.5b` | 1.1 GB | 10 tokens/s | 5 tokens/s |
| `llama3.2-3b` | 2.0 GB | 4 tokens/s | 3 tokens/s |

## Embedding models
The `rv2` and `ollama` backends can also make embeddings, through [`/v1/embeddings` and `/api/embed`](06-rest-api.md#embeddings-post-v1embeddings-post-apiembed). With `rv2`, a model counts as an embedding model when the `vocab_size` in its `genai_config.json` is the size of its vectors (at most 8192). It can't chat. They also need the `tokenizers` package.

- Texts longer than `ai.default_context_length` tokens are cut.
- On the RV2, `embeddinggemma-2` takes 1.7 seconds for a short question and 14 seconds for 500 tokens. A request that isn't done after 2 minutes is refused, so send few texts at once and index large collections on a faster machine.
- Add the model's own prompts yourself. For `embeddinggemma-2`: `task: search result | query: ` before a question, and `title: none | text: ` before a text to find.

## List Models Catalog (`GET /ai/models`)
Returns every model the active backends can see (ID, backend, location, context limit and size). Accessible from any client network:
```bash
curl http://192.168.18.15:5000/ai/models
```

## Rescan Models on Disk (`POST /ai/models/sync`)
Rescans the model folders and records the models in PostgreSQL:
```bash
curl -X POST http://192.168.18.15:5000/ai/models/sync
```
