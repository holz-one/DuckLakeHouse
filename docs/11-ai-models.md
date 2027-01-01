# AI models

DuckLakeHouse no longer runs AI models itself. The [HomeLabAIsrv](https://github.com/holz-one/HomeLabAIsrv) hub does, on
the lab's machines: the RV2's ONNX models, the Orange Pi 5 Plus's NPU, Ollama and cloud vendors, with keys, usage records,
a queue and batches. Models, downloads and the scripts for converting them are set up there.

This server still answers the AI addresses, for apps that point here, and passes each request on to the hub:

| Here | Format |
|---|---|
| `GET /v1/models`, `POST /v1/chat/completions`, `/v1/completions`, `/v1/embeddings` | OpenAI |
| `POST /api/chat`, `/api/generate`, `/api/embed`, `/api/embeddings`, `/api/show`, `/api/pull`; `GET /api/tags`, `/api/ps`, `/api/version` | Ollama |

Replies, streamed ones included, come back as the hub sends them, with its errors (such as `429` when its queue is full).
Model names are the hub's, such as `local/qwen2.5:0.5b` or `claude/claude-haiku-4-5`: see `GET /v1/models`.

## Setting it up

1. On the hub, make an app key for this server, in your own terminal there (it prints the key once):

   ```
   .venv/bin/python -m homelab_ai app new ducklakehouse
   ```

   Add `--model 'local/*'`, `--rpm` or `--usd-per-month` to limit it (see the hub's `docs/hub.md`). Those limits hold for
   every app that comes through here. The hub's console can make the key too.
2. Put the key in this server's `.env`, not in `server.yaml`:

   ```
   AI_HUB_KEY=hla_...
   ```
3. Set the hub's address in `server.yaml` and restart:

   ```yaml
   ai:
     enabled: true
     hub_url: "http://10.0.2.1:8800"
   ```

The **AI** tab shows the hub's state and models, and lets you chat. **Settings** switches passing requests on, and
**Allow Remote AI**, as before: requests from outside `security.ai_allowed_cidrs` are refused here before they reach the hub.

## Moving apps to the hub

The hub records every request under the key that sent it, so everything through this server counts as `ducklakehouse`.
Point each app at the hub itself (`http://10.0.2.1:8800/v1` or its Ollama addresses), with a key of its own, to see what
each one uses and give each its own limits. Once none are left, this proxy will be removed.

## What happened to the old parts

- `aisrv.py`, `ai_backends/`, `ollama_api.py`, `model_downloads.py`, `bin/hf-dl.sh` and `scripts/rv2/` are gone; the
  hub's repository has their successors.
- `GET /ai/models` now lists the hub's models; `POST /ai/models/sync` and the model download pages are gone.
- The `models/` folder stays: HomeLabAIsrv nodes on the same machine can keep their models there (`models_dir` in the
  node's `config.yaml`).
- The `ai` schema in PostgreSQL (`ai.models`, `ai.chat_logs`) is no longer created or used. Tables that exist are kept as
  they are; drop them when you no longer need the old chat logs: `DROP SCHEMA ai CASCADE;`.
