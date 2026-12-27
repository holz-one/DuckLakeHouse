# AI models

Each AI runtime is a separate module in `ai_backends/` with its own model folder:

| Backend | Runs on | Models | Status |
|---|---|---|---|
| `rv2` | Orange Pi RV2 (`riscv64`) | `models/rv2` (ONNX) | Works |
| `rkllm` | Orange Pi 5 Plus (`aarch64`) | `models/rkllm` (`.rkllm`) | Works |
| `huggingface` | `x86_64` | `models/huggingface` | Placeholder |
| `ollama` | `x86_64`, or anywhere through `ai.ollama_url` | Ollama web service | Works |

`ai.backends: auto` picks by machine type. Set a list, such as `[rv2, ollama]`, to choose yourself. Ollama models are listed as `ollama/<name>`.

Download models with `bin/hf-dl.sh <org/model> [rv2|rkllm|huggingface]`. Scripts for trying ONNX models directly are in `scripts/rv2/`.

## Models on the RV2
Each `rv2` model runs in a process of its own (`ai_backends/rv2_worker.py`), so that loading a model or reading a long prompt doesn't stop the website. A model answers one request at a time; another chat waits up to 2 minutes for its turn. When the client leaves during a reply, or AI is switched off, the process ends and its memory is free again.

Measured on the RV2:

| Model | Memory | Reads | Writes |
|---|---|---|---|
| `qwen2.5-1.5b` | 1.1 GB | 10 tokens/s | 5 tokens/s |
| `llama3.2-3b` | 2.0 GB | 4 tokens/s | 3 tokens/s |

## Models on the Orange Pi 5 Plus
The `rkllm` backend runs `.rkllm` models on the NPU of the RK3588. It needs Rockchip's `librkllmrt.so` 1.3 in `/usr/lib`, and `librknnrt.so` for images. The code is in `ai_backends/rockchip/`, and runs in a process of its own.

- The NPU holds one model at a time. A request for another one switches to it, which took 9 to 30 seconds. Group the work of a batch job by model.
- Requests run one after another. When `ai.max_queue` of them are waiting or running, others get `429`. Each holds a server thread, so keep it below `install.sh --threads`.
- A model nobody used for `ai.idle_unload_seconds` is unloaded.
- It stops writing when the client leaves, and the model stays loaded.
- Thinking is off for models that can switch it (`ai.thinking`). Turn it on with `"reasoning_effort": "low"` or `"enable_thinking": true`. It is returned as `reasoning_content`.
- Qwen models can call tools. `response_format` only asks the model for JSON, so check the result.
- Vision models read images sent as base64 data URLs; links are not fetched. Not supported: `n` above 1, `logprobs`. `seed` is ignored.

Models are named after their file, without the chip and the format: `Qwen3-1.7B-w8a8-rk3588.rkllm` is `qwen3-1.7b`. A vision model is a folder with one `.rkllm` file and its `.rknn` image encoder. If the chat format or context length is wrong, put a `rkllm.json` in the folder, such as `{"family": "phi", "context_length": 4096}`. Families: `qwen3`, `chatml`, `deepseek`, `phi`, `llama3`, `gemma`. A `chat_template.jinja` is used if there is one. For the image markers of other vision models than Qwen-VL and InternVL, add `"image_tokens": ["<start>", "<end>", "<image token>"]`.

Administrators can search Hugging Face and download models on the console's AI page. Downloads go on where they stopped, and are checked. A token is only needed for private or gated models; it is kept in `database/hf_token`, or comes from `HF_TOKEN` in `.env`.

## Embedding models
All working backends can also make embeddings, through [`/v1/embeddings` and `/api/embed`](06-rest-api.md#embeddings-post-v1embeddings-post-apiembed). With `rv2`, a model counts as an embedding model when the `vocab_size` in its `genai_config.json` is the size of its vectors (at most 8192). It can't chat. They also need the `tokenizers` package. With `rkllm`, every model can make them, but these are chat models, so expect worse search results than from a real embedding model.

- Texts longer than `ai.default_context_length` tokens are cut.
- On the RV2, `embeddinggemma-2` takes 1.7 seconds for a short question and 14 seconds for 500 tokens. A request that isn't done after 2 minutes is refused, so send few texts at once and index large collections on a faster machine.
- Add the model's own prompts yourself. For `embeddinggemma-2`: `task: search result | query: ` before a question, and `title: none | text: ` before a text to find.

## Converting models for the RV2
`scripts/rv2/convert_model.py` makes a model folder for the `rv2` backend, in the layout of Orange Pi's own models.

> **Linux x86_64 only.** The script doesn't run on the RV2 itself, on ARM boards, macOS or Windows, and says so if you try. It needs `onnxruntime-genai` 0.4.0, the version that matches Orange Pi's library, and that has no Linux package for ARM or RISC-V. Convert on a PC and copy the folder to the RV2.

On the PC, with Python 3.10 to 3.12 (once):
```bash
python3.12 -m venv ~/.venv-convert
~/.venv-convert/bin/pip install -r scripts/rv2/requirements-convert.txt
```

Then convert a model by its Ollama name, its Hugging Face name, or from a folder, and copy it:
```bash
~/.venv-convert/bin/python scripts/rv2/convert_model.py qwen2.5:1.5b
scp -r models/rv2/converted/qwen2.5-1.5b orangepi@10.0.2.1:/cluster/models/rv2/
```

| Model | Result |
|---|---|
| `qwen2.5:0.5b`, `qwen2.5:1.5b`, `llama3.2:1b`, `llama3.2:3b` | 4 bits. `qwen2.5:1.5b` and `llama3.2:3b` were tested on the RV2 |
| Other Qwen2, Llama, Mistral, Gemma, Gemma 2 and Phi-3 chat models | 4 bits, not tested. The server only knows the prompt formats of Qwen (ChatML) and Llama 3 |
| `nomic-embed-text` | Full precision: the same vectors as Ollama |
| `embeddinggemma-2` | 4 bits, text only: vectors 0.98 to 0.99 similar to Ollama's |

- The model is made from the original weights, not from Ollama's file, so a chat model's answers differ a little from Ollama's.
- A model that would take more than 2.6 GB is refused, because the RV2 has 3.7 GB for everything. That rules out `qwen2.5:7b` and `gemma2:9b`.
- Requests can name a converted model as Ollama does: `qwen2.5:1.5b` finds `qwen2.5-1.5b`.
- For the conversion, allow free disk space of about twice the size of the original model.

## Converting models for the Orange Pi 5 Plus
`scripts/rkllm/convert_model.py` makes `.rkllm` models for the `rkllm` backend.

> **Linux x86_64 only.** Rockchip's converters don't run on the Orange Pi itself, on other ARM boards, macOS or Windows, and the scripts say so if you try. Convert on a PC and copy the folder to the board.

On the PC, with Python 3.11 (once). The converter's version has to match the board's `librkllmrt.so`, which is 1.3. Models made for 1.3 don't run on RKLLM 2.0, or the other way round.
```bash
python3.11 -m venv ~/.venv-rkllm
git clone --depth 1 --branch release-v1.3.0 https://github.com/airockchip/rknn-llm ~/rknn-llm
export BUILD_CUDA_EXT=0
~/.venv-rkllm/bin/pip install "setuptools<80" torchvision==0.21.0 ~/rknn-llm/rkllm-toolkit/packages/rkllm_toolkit-1.3.0-cp311-cp311-linux_x86_64.whl
```

Then convert a model by its Ollama name, its Hugging Face name, or from a folder, and copy it:
```bash
~/.venv-rkllm/bin/python scripts/rkllm/convert_model.py qwen2.5:7b
rsync -a --info=progress2 models/rkllm/converted/qwen2.5-7b dietpi@10.0.2.2:/srv/DuckLakeHouse/models/rkllm/
```
Afterwards, let the server look for new models on the console's AI page.

Measured on the Orange Pi 5 Plus, in 8 bits, the only size RKLLM 1.3 has for this chip. The questions were 20 short ones, asked to the board and to Ollama's 4-bit model:

| Model | Size | Pieces of words per second | Right answers: board, Ollama |
|---|---|---|---|
| `qwen2.5:1.5b` | 2.1 GB | 9 | Not compared. Weak at arithmetic |
| `llama3.2:3b` | 4.0 GB | 6 | 18, 17 |
| `qwen2.5:7b` | 8.2 GB | 3 | 20, 20 |
| `gemma2:9b` | 11.1 GB | 2 | 20, 20 |
| `qwen2.5vl:7b` | 8.2 GB and 1.6 GB | 3 | 20, 19, and all 10 about images on both |

- **Memory of the PC:** about 3 times the size of the original model, such as 45 GB for `qwen2.5:7b`. With `--disk` it is about 2.3 times, 43 GB for `gemma2:9b`, but the output folder needs 57 GB of free space for a while. The result is the same. The script refuses to start with less. Don't run anything else that is large meanwhile; 7 billion parameters take 25 to 30 minutes.
- The model is made from the original weights, not from Ollama's file, so its answers differ a little from Ollama's.
- Requests can name a converted model as Ollama does: `qwen2.5:7b` finds `qwen2.5-7b`.
- **Not possible with RKLLM:** `llama3.2-vision`, and embedding models such as `nomic-embed-text`, `embeddinggemma-2` and `snowflake-arctic-embed2`. The first two of those three run on the RV2.

### Vision models
A vision model also needs its image encoder as an `.rknn` file. `scripts/rkllm/convert_vision.py` makes it for Qwen2.5-VL. Its second step needs another converter, in an environment of its own:
```bash
python3.11 -m venv ~/.venv-rknn
~/.venv-rknn/bin/pip install "setuptools<80" onnx==1.16.1 rknn-toolkit2==2.3.2

~/.venv-rkllm/bin/python scripts/rkllm/convert_model.py ~/models/Qwen2.5-VL-7B-Instruct --name qwen2.5vl-7b
~/.venv-rkllm/bin/python scripts/rkllm/convert_vision.py export ~/models/Qwen2.5-VL-7B-Instruct /tmp/encoder/qwen2.5vl-7b.onnx
~/.venv-rknn/bin/python scripts/rkllm/convert_vision.py build /tmp/encoder/qwen2.5vl-7b.onnx models/rkllm/converted/qwen2.5vl-7b
```

- `--size` of the `export` step sets the width and height in pixels. An image takes 9 seconds with 672, the default, and 3.4 with 448. Both read a full page of 26-pixel print correctly. Keep only one `.rknn` file in the folder.
- The `build` step takes 4 minutes and 17 GB of memory for 672 pixels.
- Don't use Rockchip's own export script for the 7B model: with version 2.3.2, about half of the image comes out wrong, without an error. The script works around it.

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
