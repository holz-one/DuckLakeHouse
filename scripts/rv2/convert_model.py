#!/usr/bin/env python3
"""
Converts a model for the `rv2` backend of the Orange Pi RV2, in the folder layout of Orange Pi's own models.

Runs only on Linux x86_64: the converter (onnxruntime-genai 0.4.0) has no Linux package for ARM or RISC-V.
Convert on a PC, then copy the folder to the RV2. See docs/11-ai-models.md.

    convert_model.py qwen2.5:1.5b                        # an Ollama name from the list below
    convert_model.py Qwen/Qwen2.5-0.5B-Instruct          # a Hugging Face model
    convert_model.py ~/downloads/my-model --name mine    # a folder with the original model
"""

import argparse
import json
import os
import platform
import shutil
import sys
import tempfile
from pathlib import Path

ALIASES = {
    "qwen2.5:0.5b": "Qwen/Qwen2.5-0.5B-Instruct",
    "qwen2.5:1.5b": "Qwen/Qwen2.5-1.5B-Instruct",
    "llama3.2:1b": "unsloth/Llama-3.2-1B-Instruct",  # Meta's own copies need an approved account
    "llama3.2:3b": "unsloth/Llama-3.2-3B-Instruct",
    "nomic-embed-text": "nomic-ai/nomic-embed-text-v1.5",
    "embeddinggemma-2": "onnx-community/embeddinggemma-2-ONNX",
}
# What both the converter and Orange Pi's library know
CHAT_MODELS = {"LlamaForCausalLM", "Qwen2ForCausalLM", "MistralForCausalLM", "GemmaForCausalLM", "Gemma2ForCausalLM", "Phi3ForCausalLM"}
TOKENIZER_FILES = ("tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "added_tokens.json",
                   "merges.txt", "vocab.json", "tokenizer.model")
MAX_MB = 2600  # the RV2 has 3.7 GB of memory for everything
FOUR_BIT_SHARE = 0.37  # size of the result, compared with 16-bit weights
MODELS_DIR = Path(__file__).resolve().parents[2] / "models" / "rv2" / "converted"


def machine_problem(system=None, machine=None, version=None):
    """Why this machine can't convert models, or None."""
    system, machine, version = system or platform.system(), machine or platform.machine(), version or sys.version_info[:2]
    if (system, machine) != ("Linux", "x86_64"):
        return (f"This script only runs on Linux x86_64, and this is {system} {machine}. "
                "Convert the model on a PC, then copy its folder to the RV2.")
    if not (3, 10) <= tuple(version) <= (3, 12):
        return f"The converter needs Python 3.10 to 3.12, and this is {version[0]}.{version[1]}."
    return None


def size_problem(weights_mb, dtype):
    """Why the 4-bit result won't fit on the RV2, or None. weights_mb: size of the original weights."""
    expected = weights_mb * FOUR_BIT_SHARE * (0.5 if dtype == "float32" else 1)
    if expected > MAX_MB:
        return (f"In 4 bits this model would still take about {expected / 1000:.1f} GB, and the RV2 has room for about "
                f"{MAX_MB / 1000:.1f} GB. Use a smaller model, or --force to convert it anyway.")
    return None


def fetch(repo, patterns):
    from huggingface_hub import snapshot_download
    return Path(snapshot_download(repo, allow_patterns=patterns))


def weights_mb(source):
    """Size of the original weights, without downloading them."""
    if Path(source).is_dir():
        return sum(f.stat().st_size for f in Path(source).glob("*.safetensors")) / 1e6
    from huggingface_hub import HfApi
    files = HfApi().model_info(source, files_metadata=True).siblings
    return sum(f.size or 0 for f in files if f.rfilename.endswith(".safetensors") and "/" not in f.rfilename) / 1e6


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")


def fix_tokenizer(out):
    """Orange Pi's library is stricter than others: no null for a token, and merges as "a b" instead of ["a", "b"]."""
    config = json.loads((out / "tokenizer_config.json").read_text(encoding="utf-8"))
    for name in ("bos_token", "eos_token", "unk_token", "pad_token"):
        config[name] = config.get(name) or ""
    write_json(out / "tokenizer_config.json", config)
    tokenizer = json.loads((out / "tokenizer.json").read_text(encoding="utf-8"))
    merges = tokenizer["model"].get("merges")
    if merges and isinstance(merges[0], list):
        if any(" " in part for pair in merges for part in pair):
            sys.exit("This tokenizer has merges with spaces, which Orange Pi's library can't read.")
        tokenizer["model"]["merges"] = [" ".join(pair) for pair in merges]
        (out / "tokenizer.json").write_text(json.dumps(tokenizer, ensure_ascii=False), encoding="utf-8")


# ------------------------------------------------------------------------------------------------------ chat
def convert_chat(source, out, tmp):
    """4 bits, symmetric, blocks of 32 and accuracy level 4, like Orange Pi's own models; the word table is in 4 bits too."""
    import numpy as np
    import onnx
    from onnx import TensorProto, helper
    from onnx.external_data_helper import load_external_data_for_tensor
    from onnxruntime_genai.models.builder import create_model

    raw, block = tmp / "raw", 32
    create_model(None, str(source), str(raw), "int4", "cpu", str(tmp / "cache"), int4_block_size=str(block), int4_accuracy_level="4")
    model = onnx.load(raw / "model.onnx", load_external_data=False)
    graph = model.graph
    gather = next(n for n in graph.node if n.op_type == "Gather" and n.input[0] == "model.embed_tokens.weight")
    table = next(t for t in graph.initializer if t.name == gather.input[0])
    rows, width = table.dims
    if width % block or table.data_type != TensorProto.FLOAT:
        sys.exit(f"Unexpected word table: {rows} x {width}, type {table.data_type}")
    place = {e.key: e.value for e in table.external_data}
    words = np.memmap(raw / place["location"], np.float32, "r", int(place["offset"]), (rows, width))
    packed, scales = np.empty((rows, width // 2), np.uint8), np.empty((rows, width // block), np.float32)
    for at in range(0, rows, 8192):
        part = np.array(words[at:at + 8192]).reshape(-1, width // block, block)
        scale = np.take_along_axis(part, np.abs(part).argmax(2)[..., None], 2) / -8
        scale[scale == 0] = 1
        values = np.clip(np.rint(part / scale), -8, 7).astype(np.int8).reshape(-1, width).astype(np.uint8) & 15
        packed[at:at + 8192], scales[at:at + 8192] = values[:, ::2] | (values[:, 1::2] << 4), scale[..., 0]

    # Tensor by tensor, so that the model needn't fit in memory
    keep = []
    with open(out / "model.onnx.data", "wb") as data:
        def put(name, kind, dims, content):
            data.write(b"\0" * (-data.tell() % 4096))
            tensor = TensorProto(name=name, data_type=kind, dims=dims, data_location=TensorProto.EXTERNAL)
            for key, value in (("location", "model.onnx.data"), ("offset", data.tell()), ("length", len(content))):
                tensor.external_data.add(key=key, value=str(value))
            data.write(content)
            keep.append(tensor)

        for tensor in graph.initializer:
            if tensor.name == table.name:
                continue
            if tensor.data_location == TensorProto.EXTERNAL:
                load_external_data_for_tensor(tensor, str(raw))
                put(tensor.name, tensor.data_type, list(tensor.dims), tensor.raw_data)
            else:
                keep.append(tensor)
        put("model.embed_tokens.weight_Q4", TensorProto.INT4, [rows, width], packed.tobytes())
        put("model.embed_tokens.weight_scales", TensorProto.FLOAT, [rows, width // block], scales.tobytes())
    del graph.initializer[:]
    graph.initializer.extend(keep)
    at = list(graph.node).index(gather)
    smaller = helper.make_node(
        "GatherBlockQuantized", ["model.embed_tokens.weight_Q4", gather.input[1], "model.embed_tokens.weight_scales"],
        list(gather.output), gather.name + "_Q4", domain="com.microsoft", block_size=block, gather_axis=0, quantize_axis=1)
    graph.node.remove(gather)
    graph.node.insert(at, smaller)
    onnx.save(model, out / "model.onnx")

    for name in TOKENIZER_FILES:
        if (raw / name).is_file():
            shutil.copyfile(raw / name, out / name)
    fix_tokenizer(out)
    config = json.loads((raw / "genai_config.json").read_text())
    config["search"]["max_length"] = min(config["search"]["max_length"], 4096)  # memory is reserved for all of it
    write_json(out / "genai_config.json", config)


# ------------------------------------------------------------------------------------------------ embeddings
def add_genai_shape(graph, vector, size):
    """GenAI wants a chat model: an output for each token, here the vector of the text, and a cache, here zeros that nothing reads."""
    import numpy as np
    from onnx import TensorProto, helper, numpy_helper

    def node(kind, inputs, outputs, **attributes):
        graph.node.append(helper.make_node(kind, inputs, outputs, "rv2_" + outputs[0].removeprefix("rv2_") + "_node", **attributes))

    for name, value in (("rv2_one", np.array([1], np.int64)), ("rv2_size", np.array([size], np.int64)),
                        ("rv2_zero", np.zeros((1, 1, 1, 1), np.float32))):
        graph.initializer.append(numpy_helper.from_array(value, name))
    node("Shape", ["input_ids"], ["rv2_ids_shape"])
    node("Concat", ["rv2_ids_shape", "rv2_size"], ["rv2_shape_out"], axis=0)
    node("Expand", [vector, "rv2_shape_out"], ["logits"])
    node("Shape", ["attention_mask"], ["rv2_mask_shape"])
    graph.initializer.append(numpy_helper.from_array(np.array([0], np.int64), "rv2_first"))
    node("Gather", ["rv2_mask_shape", "rv2_first"], ["rv2_batch"])
    node("Gather", ["rv2_mask_shape", "rv2_one"], ["rv2_total"])
    node("Concat", ["rv2_batch", "rv2_one", "rv2_total", "rv2_one"], ["rv2_cache_shape"], axis=0)
    del graph.output[:]
    graph.output.append(helper.make_tensor_value_info("logits", TensorProto.FLOAT, ["batch_size", "sequence_length", size]))
    for kind in ("key", "value"):
        graph.input.append(helper.make_tensor_value_info(
            f"past_key_values.0.{kind}", TensorProto.FLOAT, ["batch_size", 1, "past_sequence_length", 1]))
        graph.output.append(helper.make_tensor_value_info(
            f"present.0.{kind}", TensorProto.FLOAT, ["batch_size", 1, "total_sequence_length", 1]))
        node("Expand", ["rv2_zero", "rv2_cache_shape"], [f"present.0.{kind}"])


def write_embedding_config(out, size, context_length, bos, eos):
    cache = {"past_key_names": "past_key_values.%d.key", "past_value_names": "past_key_values.%d.value"}
    write_json(out / "genai_config.json", {
        "model": {
            "bos_token_id": bos, "context_length": context_length,
            "decoder": {
                "session_options": {"log_id": "onnxruntime-genai", "provider_options": []}, "filename": "model.onnx",
                "head_size": 1, "hidden_size": size,
                "inputs": {"input_ids": "input_ids", "attention_mask": "attention_mask", **cache},
                "outputs": {"logits": "logits", "present_key_names": "present.%d.key", "present_value_names": "present.%d.value"},
                "num_attention_heads": 1, "num_hidden_layers": 1, "num_key_value_heads": 1,
            },
            "eos_token_id": eos, "pad_token_id": 0, "type": "gemma2",
            "vocab_size": size,  # by this the rv2 backend knows that it is an embedding model
        },
        "search": {
            "do_sample": False, "max_length": context_length, "min_length": 0, "num_beams": 1, "num_return_sequences": 1,
            "past_present_share_buffer": False, "temperature": 1.0, "top_k": 1, "top_p": 1.0, "repetition_penalty": 1.0,
            "length_penalty": 1.0, "no_repeat_ngram_size": 0, "diversity_penalty": 0.0, "early_stopping": True,
        },
    })


def convert_nomic(source, out, tmp):
    """In full precision, which gives the same vectors as Ollama. In 4 bits they are only 0.9 similar."""
    import numpy as np
    import onnx
    from onnx import TensorProto, helper, numpy_helper

    model = onnx.load(source / "onnx" / "model.onnx")
    graph = model.graph
    graph.input.remove(next(i for i in graph.input if i.name == "token_type_ids"))
    graph.node.insert(0, helper.make_node("Sub", ["input_ids", "input_ids"], ["token_type_ids"], "rv2_token_types"))
    graph.initializer.append(numpy_helper.from_array(np.array([2], np.int64), "rv2_two"))
    graph.initializer.append(numpy_helper.from_array(np.array([1], np.int64), "rv2_tokens_axis"))
    graph.node.extend([  # the mean over the text, scaled to length 1
        helper.make_node("Cast", ["attention_mask"], ["rv2_mask"], "rv2_cast", to=TensorProto.FLOAT),
        helper.make_node("Unsqueeze", ["rv2_mask", "rv2_two"], ["rv2_mask3"], "rv2_unsqueeze"),
        helper.make_node("Mul", ["last_hidden_state", "rv2_mask3"], ["rv2_masked"], "rv2_mul"),
        helper.make_node("ReduceSum", ["rv2_masked", "rv2_tokens_axis"], ["rv2_sum"], "rv2_reduce", keepdims=1),
        helper.make_node("LpNormalization", ["rv2_sum"], ["rv2_vector"], "rv2_normalize", axis=-1, p=2),
    ])
    add_genai_shape(graph, "rv2_vector", 768)
    onnx.save(model, out / "model.onnx", save_as_external_data=True, all_tensors_to_one_file=True,
              location="model.onnx.data", size_threshold=1024)
    for name in ("tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "vocab.txt"):
        shutil.copyfile(source / name, out / name)
    write_embedding_config(out, 768, 2048, bos=101, eos=102)


def convert_embeddinggemma(source, out, tmp):
    """From the published 4-bit model, for text only."""
    import numpy as np
    import onnx
    from onnx import TensorProto, helper, numpy_helper

    model = onnx.load(source / "onnx" / "model_q4.onnx", load_external_data=False)
    graph = model.graph
    tensors = {t.name: t for t in graph.initializer}
    for node in graph.node:
        if node.op_type == "GatherBlockQuantized":  # the RV2 has an older version of it, that takes real 4-bit numbers
            for tensor in (tensors[node.input[0]], tensors[node.input[3]]):
                assert tensor.data_type == TensorProto.UINT8
                tensor.data_type = TensorProto.UINT4
                tensor.dims[-1] *= 2
            for attribute in [a for a in node.attribute if a.name == "bits"]:
                assert attribute.i == 4
                node.attribute.remove(attribute)
    for name in ("image_features", "video_features", "audio_features"):
        graph.input.remove(next(i for i in graph.input if i.name == name))
        graph.initializer.append(numpy_helper.from_array(np.zeros((0, 512), np.float32), name))
    graph.initializer.append(numpy_helper.from_array(np.array([1], np.int64), "rv2_tokens_axis"))
    graph.node.append(helper.make_node("Unsqueeze", ["sentence_embedding", "rv2_tokens_axis"], ["rv2_vector"], "rv2_unsqueeze"))
    add_genai_shape(graph, "rv2_vector", 768)
    for tensor in graph.initializer:
        for entry in tensor.external_data:
            if entry.key == "location":
                entry.value = "model.onnx.data"
    onnx.save(model, out / "model.onnx")
    shutil.copyfile(source / "onnx" / "model_q4.onnx_data", out / "model.onnx.data")
    for name in ("tokenizer.json", "tokenizer_config.json"):
        shutil.copyfile(source / name, out / name)
    if not (source / "tokenizer.model").is_file():  # only in Google's own copy
        source = fetch("google/embeddinggemma-2", ["tokenizer.model"])
    shutil.copyfile(source / "tokenizer.model", out / "tokenizer.model")
    fix_tokenizer(out)
    config = json.loads((out / "tokenizer_config.json").read_text(encoding="utf-8"))
    added = {t["content"]: t for t in json.loads((out / "tokenizer.json").read_text(encoding="utf-8"))["added_tokens"]}
    write_json(out / "special_tokens_map.json", {
        name: {key: added[config[name]][key] for key in ("content", "lstrip", "normalized", "rstrip", "single_word")}
        for name in ("bos_token", "eos_token", "mask_token", "pad_token", "unk_token")})
    write_embedding_config(out, 768, 8192, bos=2, eos=1)


# ------------------------------------------------------------------------------------------------------ main
def choose(config):
    """The converter for a model's config.json, and the files it needs."""
    kind, architecture = config.get("model_type"), (config.get("architectures") or ["?"])[0]
    if kind == "nomic_bert":
        return convert_nomic, ["*.json", "vocab.txt", "onnx/model.onnx"]
    if kind == "embedding_gemma2":
        return convert_embeddinggemma, ["*.json", "onnx/model_q4.onnx", "onnx/model_q4.onnx_data"]
    if architecture in CHAT_MODELS:
        return convert_chat, ["*.json", "merges.txt", "tokenizer.model", "*.safetensors"]
    sys.exit(f"{architecture} models can't be converted for the RV2. Supported: nomic-embed-text, embeddinggemma-2, "
             f"and chat models of type {', '.join(sorted(CHAT_MODELS))}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog="Ollama names: " + ", ".join(ALIASES))
    parser.add_argument("model", help="Ollama name, Hugging Face model, or folder")
    parser.add_argument("--name", help="name of the new folder")
    parser.add_argument("--output", type=Path, default=MODELS_DIR, help="where to make it (default: models/rv2/converted)")
    parser.add_argument("--force", action="store_true", help="also convert a model that is probably too big for the RV2")
    args = parser.parse_args()

    problem = machine_problem()
    if problem:
        sys.exit(problem)
    try:
        import huggingface_hub  # noqa: F401
        import onnx  # noqa: F401
        import onnxruntime_genai  # noqa: F401
        import torch  # noqa: F401
        import transformers  # noqa: F401
    except ImportError as e:
        sys.exit(f"{e}. Install the converter first, in a virtual environment of its own:\n"
                 f"  pip install -r {Path(__file__).with_name('requirements-convert.txt')}")

    source = ALIASES.get(args.model.removesuffix(":latest"), args.model)
    local = Path(source).expanduser()
    name = args.name or (local.resolve().name if local.is_dir() else args.model.split("/")[-1].removesuffix(":latest")).replace(":", "-").lower()
    if name != Path(name).name or name.startswith("."):
        sys.exit(f"'{name}' can't be the name of a folder")
    out = args.output.expanduser().resolve() / name
    if out.exists():
        sys.exit(f"{out} exists already. Delete it first, or choose another --name.")

    folder = local if local.is_dir() else fetch(source, ["config.json"])
    config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    convert, patterns = choose(config)
    if convert is convert_chat and not args.force:
        problem = size_problem(weights_mb(local if local.is_dir() else source), config.get("torch_dtype"))
        if problem:
            sys.exit(problem)
    if not local.is_dir():
        print(f"Downloading {source}...")
        folder = fetch(source, patterns)

    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".converting-", dir=out.parent) as tmp:  # an unfinished model is never listed
        made = Path(tmp) / "made"
        made.mkdir()
        print(f"Converting {name}...")
        convert(folder, made, Path(tmp))
        os.rename(made, out)
    size = sum(f.stat().st_size for f in out.iterdir()) / 1e6
    print(f"\nDone: {out} ({size:.0f} MB)\nCopy it to the models/rv2 folder of the RV2, for example:\n"
          f"  scp -r {out} orangepi@10.0.2.1:/cluster/models/rv2/")


if __name__ == "__main__":
    main()
