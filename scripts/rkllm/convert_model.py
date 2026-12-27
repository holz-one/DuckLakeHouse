#!/usr/bin/env python3
"""
Converts a chat model for the `rkllm` backend of the Orange Pi 5 Plus (RK3588).

Runs only on Linux x86_64: Rockchip's converter has no package for ARM. Convert on a PC, then copy the folder
to the board. See docs/11-ai-models.md.

    convert_model.py qwen2.5:7b                          # an Ollama name from the list below
    convert_model.py Qwen/Qwen2.5-0.5B-Instruct          # a Hugging Face model
    convert_model.py ~/downloads/my-model --name mine    # a folder with the original model

It needs the original weights. Ollama's own files are already in 4 bits, which would lose quality twice.
"""

import argparse
import json
import platform
import shutil
import sys
import tempfile
from pathlib import Path

ALIASES = {
    "qwen2.5:0.5b": "Qwen/Qwen2.5-0.5B-Instruct",
    "qwen2.5:1.5b": "Qwen/Qwen2.5-1.5B-Instruct",
    "qwen2.5:3b": "Qwen/Qwen2.5-3B-Instruct",
    "qwen2.5:7b": "Qwen/Qwen2.5-7B-Instruct",
    "llama3.2:1b": "unsloth/Llama-3.2-1B-Instruct",  # Meta's and Google's own copies need an approved account
    "llama3.2:3b": "unsloth/Llama-3.2-3B-Instruct",
    "gemma2:2b": "unsloth/gemma-2-2b-it",
    "gemma2:9b": "unsloth/gemma-2-9b-it",
}
# Chat models that Rockchip's converter knows and the backend has a chat format for
CHAT_MODELS = {"LlamaForCausalLM", "Qwen2ForCausalLM", "Qwen3ForCausalLM", "Gemma2ForCausalLM", "Gemma3ForCausalLM", "Phi3ForCausalLM"}
# Their language part only. The server also needs an .rknn image encoder in the same folder.
VISION_MODELS = {"Qwen2VLForConditionalGeneration", "Qwen2_5_VLForConditionalGeneration", "Qwen3VLForConditionalGeneration"}
NO_CHAT = {"BertModel", "NomicBertModel", "XLMRobertaModel", "MllamaForConditionalGeneration"}
MODELS_DIR = Path(__file__).resolve().parents[2] / "models" / "rkllm" / "converted"
FILES = ["*.safetensors", "*.json", "*.txt", "*.jinja", "tokenizer.model"]

# Shows the converter what usual texts look like inside the model, so that 8 bits are enough. Real answers
# matter more than their number, and other languages and formats than English prose have to be among them.
CALIBRATION = [
    ("What is the capital of France?", "The capital of France is Paris."),
    ("Explain in two sentences why the sky is blue.", "Sunlight is scattered by the molecules of the air, and short blue waves are scattered far more than long red ones. That scattered blue light reaches your eyes from every direction, so the whole sky looks blue."),
    ("Summarize this email in one sentence: Hi team, the delivery has moved from Tuesday to Friday because of the storm. Please tell the customers in Halifax and move the installation to next week. Thanks, Dana",
     "The delivery has moved from Tuesday to Friday because of the storm, so customers in Halifax need to be told and the installation moves to next week."),
    ("Return JSON with the fields name, date and amount: Invoice from Northwind Ltd, 14 March 2026, total $1,280.50",
     '{"name": "Northwind Ltd", "date": "2026-03-14", "amount": 1280.50}'),
    ("Classify this message as spam or not spam and give a short reason: You have won a prize! Click here within 24 hours.",
     "Spam. It promises an unexpected prize, puts you under time pressure and asks you to click an unknown link."),
    ("Write a Python function that returns the even numbers of a list.", "```python\ndef even_numbers(values):\n    \"\"\"Return the even numbers in the order they appear.\"\"\"\n    return [v for v in values if v % 2 == 0]\n```\n\nFor example, `even_numbers([1, 2, 3, 4])` returns `[2, 4]`."),
    ("Write an SQL query for the ten customers with the highest total orders.", "```sql\nSELECT c.id, c.name, SUM(o.total) AS total\nFROM customers c\nJOIN orders o ON o.customer_id = c.id\nGROUP BY c.id, c.name\nORDER BY total DESC\nLIMIT 10;\n```"),
    ("ما هي عاصمة مصر؟ أجب في جملة واحدة.", "عاصمة مصر هي القاهرة، وهي أكبر مدنها وتقع على نهر النيل."),
    ("اشرح باختصار ما هي قاعدة البيانات.", "قاعدة البيانات هي مجموعة منظمة من المعلومات تُخزَّن في الحاسوب بحيث يسهل البحث فيها وتحديثها. ومن أمثلتها سجلات العملاء والكتب في مكتبة."),
    ("Translate to French: The library is open every day except Monday.", "La bibliothèque est ouverte tous les jours sauf le lundi."),
    ("Übersetze ins Englische: Der Server startet nach dem Stromausfall von selbst neu.", "The server restarts by itself after the power cut."),
    ("请用一句话解释什么是操作系统。", "操作系统是管理计算机硬件和软件资源，并为应用程序提供运行环境的系统软件。"),
    ("¿Cuáles son tres ventajas de hacer copias de seguridad?", "1. Puedes recuperar los archivos si falla un disco.\n2. Te protegen de borrados accidentales y de programas maliciosos.\n3. Facilitan pasar tus datos a un equipo nuevo."),
    ("If a train travels 180 km in 2.5 hours, what is its average speed? Show the steps.", "Average speed is distance divided by time.\n\n180 km / 2.5 h = 72 km/h\n\nThe train's average speed is **72 km/h**."),
    ("Give me five tags for an article about growing tomatoes on a balcony.", "gardening, tomatoes, balcony, container growing, vegetables"),
    ("What did people use to tell the time before mechanical clocks?", "They used sundials, which follow the sun's shadow, and water clocks, which measure a steady flow of water. Candles marked with hours and hourglasses filled with sand were also common, especially at night or on ships."),
    ("Rewrite politely: Send me the report now.", "Could you please send me the report when you have a moment? Thank you."),
    ("List the steps to change a bicycle tube.", "1. Open the brake and take out the wheel.\n2. Lift one side of the tire off the rim with tire levers.\n3. Pull out the old tube and check the inside of the tire for anything sharp.\n4. Inflate the new tube slightly and put it in, valve first.\n5. Press the tire back onto the rim by hand.\n6. Inflate it fully and put the wheel back."),
    ("Write a short product description for a ceramic mug.", "Start your morning with a mug made to last. Its thick ceramic walls keep coffee warm for longer, the wide handle is easy to hold, and the matte glaze is safe in the dishwasher and the microwave."),
    ("What are the main risks of this contract clause? 'The supplier may change the prices at any time without notice.'", "The supplier can raise prices whenever it likes, and you would have no warning and no right to object. That makes your costs impossible to plan. Ask for a notice period, a limit on increases, and the right to cancel if you don't accept a new price."),
]


def machine_problem(system=None, machine=None, version=None):
    """Why this machine can't convert models, or None."""
    system, machine, version = system or platform.system(), machine or platform.machine(), version or sys.version_info[:2]
    if (system, machine) != ("Linux", "x86_64"):
        return (f"This script only runs on Linux x86_64, and this is {system} {machine}. "
                "Convert the model on a PC, then copy its folder to the Orange Pi 5 Plus.")
    if not (3, 9) <= tuple(version) <= (3, 12):
        return f"Rockchip's converter needs Python 3.9 to 3.12, and this is {version[0]}.{version[1]}."
    return None


def model_problem(config):
    """Why a model with this config.json can't be converted, or None."""
    kinds = set(config.get("architectures") or [])
    if kinds & (CHAT_MODELS | VISION_MODELS):
        return None
    kind = ", ".join(sorted(kinds)) or "unknown"
    if kinds & NO_CHAT:
        return f"RKLLM has no support for this kind of model ({kind})."
    return f"This kind of model ({kind}) is not one this script knows. Use --force to try it anyway."


def calibration(tokenizer):
    """The texts in the model's own chat format, split where its answer begins."""
    rows = []
    for question, answer in CALIBRATION:
        ask = [{"role": "user", "content": question}]
        prompt = tokenizer.apply_chat_template(ask, tokenize=False, add_generation_prompt=True)
        whole = tokenizer.apply_chat_template([*ask, {"role": "assistant", "content": answer}], tokenize=False)
        rows.append({"input": prompt, "target": whole[len(prompt):] if whole.startswith(prompt) else answer})
    return rows


def with_current_settings(folder, tmp):
    """The same model with config.json as today's transformers writes it. Rockchip's converter fails on vision models with the older layout."""
    from transformers import AutoConfig
    copy = Path(tmp) / "model"
    copy.mkdir()
    AutoConfig.from_pretrained(folder).save_pretrained(copy)
    for file in folder.iterdir():
        if file.name != "config.json":
            (copy / file.name).symlink_to(file.resolve())
    return copy


def memory_problem(weights_gb, dtype, free_gb, disk=False):
    """Why the model doesn't fit in this computer's memory, or None. The converter works in 32 bits, whatever the model has."""
    full = weights_gb * (1 if dtype == "float32" else 2)
    needed = full * (1.1 if disk else 1.4) + 2  # the last step holds the weights and the finished model
    if needed <= free_gb:
        return None
    return (f"This model needs about {needed:.0f} GB of free memory for the conversion, and {free_gb:.0f} GB are free."
            + ("" if disk else f" With --disk it needs about {full * 1.1 + 2:.0f} GB."))


def disk_problem(weights_gb, dtype, free_gb):
    """Why --disk doesn't have enough space, or None."""
    needed = weights_gb * (1 if dtype == "float32" else 2) * 1.55  # the weights, sometimes with the word list twice, and the finished model
    if needed > free_gb:
        return f"--disk needs about {needed:.0f} GB of free space in the output folder, and {free_gb:.0f} GB are free."
    return None


def weights_to_disk(folder):
    """Moves the loaded model's weights to a file, which Linux can drop from memory and read again when needed."""
    import ctypes
    import gc

    import torch
    found = [o for o in gc.get_objects() if isinstance(o, torch.nn.Module)]
    weights = {id(p): p for module in found for p in module.parameters(recurse=False) if p.dtype == torch.float32}
    if not weights:
        sys.exit("The model's weights were not found, so --disk can't be used with this version of the converter")
    for i, weight in enumerate(weights.values()):
        file = Path(folder) / f"{i}.bin"
        copy = torch.from_file(str(file), shared=True, size=weight.numel(), dtype=torch.float32).reshape(weight.shape)
        copy.copy_(weight.data)
        weight.data = copy
        file.unlink()  # its space is given back when the converter ends, however it ends
    gc.collect()
    ctypes.CDLL(None).malloc_trim(0)


def free_memory_gb():
    line = next(line for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable"))
    return int(line.split()[1]) * 1024 / 1e9


def main():
    parser = argparse.ArgumentParser(description="Converts a chat model for the Orange Pi 5 Plus's NPU. Runs only on Linux x86_64.")
    parser.add_argument("model", help="an Ollama name (" + ", ".join(ALIASES) + "), a Hugging Face name or a folder")
    parser.add_argument("--name", help="name of the model on the server")
    parser.add_argument("--output", type=Path, default=MODELS_DIR, help=f"where the model's folder goes (default: {MODELS_DIR})")
    parser.add_argument("--context", type=int, default=8192, help="longest prompt and answer together, in tokens (at most 16384)")
    parser.add_argument("--cuda", action="store_true", help="use an NVIDIA GPU. The whole model has to fit in its memory.")
    parser.add_argument("--disk", action="store_true", help="move the weights to disk before the last step, for models that nearly fill the memory. Needs free space of about 3.1 times the original model's size in the output folder.")
    parser.add_argument("--force", action="store_true", help="skip the checks of the kind of model and the memory, and replace an old result")
    args = parser.parse_args()

    if problem := machine_problem():
        sys.exit(problem)
    if args.context % 32 or not 256 <= args.context <= 16384:
        sys.exit("--context must be a multiple of 32, from 256 to 16384")
    try:
        from rkllm.api import RKLLM
        from transformers import AutoTokenizer
    except ImportError as e:
        sys.exit(f"{e}\nInstall Rockchip's converter first, as described in docs/11-ai-models.md.")

    folder = Path(args.model).expanduser()
    if not folder.is_dir():
        from huggingface_hub import snapshot_download
        folder = Path(snapshot_download(ALIASES.get(args.model, args.model), allow_patterns=FILES))
    config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    if (problem := model_problem(config)) and not args.force:
        sys.exit(problem)
    name = args.name or args.model.rstrip("/").split("/")[-1].replace(":", "-").lower()
    out = args.output / name
    result = out / f"{name}-w8a8-rk3588.rkllm"
    if result.exists() and not args.force:
        sys.exit(f"{result} exists already. Use --force to replace it.")

    weights = sum(f.stat().st_size for f in folder.glob("*.safetensors")) / 1e9
    dtype = config.get("dtype") or config.get("torch_dtype")
    args.output.mkdir(parents=True, exist_ok=True)
    problem = None if args.cuda else memory_problem(weights, dtype, free_memory_gb(), args.disk)
    if args.disk:
        problem = problem or disk_problem(weights, dtype, shutil.disk_usage(args.output).free / 1e9)
    if problem and not args.force:
        sys.exit(problem)
    print(f"Converting {folder}. This takes about 4 minutes per billion parameters, or longer on a slow PC.", flush=True)
    context = min(args.context, config.get("max_position_embeddings") or args.context)
    llm = RKLLM()
    with tempfile.TemporaryDirectory(dir=args.output, prefix=".unfinished-") as tmp:
        dataset = Path(tmp) / "calibration.json"
        dataset.write_text(json.dumps(calibration(AutoTokenizer.from_pretrained(folder)), ensure_ascii=False), encoding="utf-8")
        if set(config.get("architectures") or []) & VISION_MODELS:
            folder = with_current_settings(folder, tmp)
        if llm.load_huggingface(model=str(folder), device="cuda" if args.cuda else "cpu", dtype="float32"):
            sys.exit("The model could not be loaded")
        if llm.build(do_quantization=True, optimization_level=1, quantized_dtype="w8a8", quantized_algorithm="normal",
                     target_platform="rk3588", num_npu_core=3, extra_qparams=None, dataset=str(dataset), hybrid_rate=0, max_context=context):
            sys.exit("The model could not be converted")
        if args.disk:  # not earlier, because the step before makes new weights
            weights_to_disk(tmp)
        unfinished = Path(tmp) / "model.rkllm"
        if llm.export_rkllm(str(unfinished)):
            sys.exit("The model could not be saved. Is the disk full?")
        out.mkdir(exist_ok=True)
        unfinished.replace(result)
    (out / "rkllm.json").write_text(json.dumps({"context_length": context}) + "\n", encoding="utf-8")
    if set(config.get("architectures") or []) & VISION_MODELS:
        print("This is only the language part. To read images, the folder also needs the model's .rknn image encoder.")
    print(f"Done: {result} ({result.stat().st_size / 1e9:.1f} GB)\n"
          f"Copy it to the board: rsync -a --info=progress2 {out} dietpi@10.0.2.2:/srv/DuckLakeHouse/models/rkllm/")


if __name__ == "__main__":
    main()
