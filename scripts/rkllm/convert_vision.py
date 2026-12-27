#!/usr/bin/env python3
"""
Converts the image encoder of Qwen2.5-VL for the NPU of the Orange Pi 5 Plus (RK3588).

convert_model.py converts the language part. A vision model needs both files in one folder. Runs only on Linux
x86_64. Rockchip's two converters need different packages, so each step runs in its own Python environment.
See docs/11-ai-models.md.

    rkllm-env/bin/python convert_vision.py export ~/models/Qwen2.5-VL-7B-Instruct encoder/qwen2.5vl.onnx
    rknn-env/bin/python convert_vision.py build encoder/qwen2.5vl.onnx models/rkllm/converted/qwen2.5vl-7b
"""

import argparse
import sys
from pathlib import Path

from convert_model import machine_problem

MEAN = [0.48145466, 0.4578275, 0.40821073]
STD = [0.26862954, 0.26130258, 0.27577711]
PATCH = 14   # pixels
MERGE = 2    # patches per side that become one token
WINDOW = 4   # tokens per side that see each other in most layers


def size_problem(size):
    """Why the encoder can't be made for square images of this many pixels, or None."""
    step = PATCH * MERGE * WINDOW
    if size % step or not step <= size <= 1344:
        return f"--size must be a multiple of {step}, up to 1344, such as 448 or 672."
    return None


def window_order(tokens):
    """The order in which the model reads the tokens of an image with `tokens` per side: one window after the other."""
    windows = range(tokens // WINDOW)
    inside = range(WINDOW)
    return [(wy * WINDOW + y) * tokens + wx * WINDOW + x for wy in windows for wx in windows for y in inside for x in inside]


def load_encoder(folder):
    """The image encoder alone, so the language part doesn't have to fit in memory."""
    import torch
    from safetensors import safe_open
    from transformers import AutoConfig
    from transformers.models.qwen2_5_vl.modeling_qwen2_5_vl import Qwen2_5_VisionTransformerPretrainedModel

    config = AutoConfig.from_pretrained(folder)
    if config.model_type != "qwen2_5_vl":
        sys.exit(f"This script knows only Qwen2.5-VL, and this model is '{config.model_type}'.")
    encoder = Qwen2_5_VisionTransformerPretrainedModel._from_config(
        config.vision_config, attn_implementation="eager", dtype=torch.float32).eval()
    weights = {}
    for file in sorted(folder.glob("*.safetensors")):
        with safe_open(file, "pt") as tensors:
            weights |= {name.removeprefix("visual."): tensors.get_tensor(name).float() for name in tensors.keys() if name.startswith("visual.")}
    encoder.load_state_dict(weights)
    return encoder


def fixed_size(encoder, size):
    """The same encoder for one image size. The original works out positions and windows while it runs, which the NPU can't."""
    import torch
    from torch import nn

    patches = size // PATCH
    tokens = patches // MERGE
    count = patches * patches
    width, heads = encoder.config.hidden_size, encoder.config.num_heads
    head = width // heads
    per_window = (WINDOW * MERGE) ** 2

    def groups(order):  # the four patches of a token stay together
        return (torch.tensor(order)[:, None] * MERGE**2 + torch.arange(MERGE**2)).reshape(-1)

    order = window_order(tokens)
    by_token = torch.arange(count).reshape(tokens, MERGE, tokens, MERGE).permute(0, 2, 1, 3).reshape(-1)

    # The rotary positions come from the original code
    rotary = {}
    hook = encoder.blocks[0].register_forward_pre_hook(
        lambda module, args, kwargs: rotary.update(value=kwargs["position_embeddings"]), with_kwargs=True)
    grid = torch.tensor([[1, patches, patches]])
    with torch.no_grad():
        encoder(torch.zeros(count, 2 * 3 * PATCH * PATCH), grid)
    hook.remove()

    def rotate(x):
        return torch.cat((-x[..., head // 2:], x[..., :head // 2]), -1)

    class FixedSize(nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder = encoder
            # A photo is a video of two equal frames, so both frames' weights can be added up
            self.patch = nn.Conv2d(3, width, PATCH, PATCH, bias=False)
            self.patch.weight.data = encoder.patch_embed.proj.weight.data.sum(2).clone()
            self.qkv = nn.ModuleList()
            for block in encoder.blocks:
                parts = nn.ModuleList(nn.Linear(width, width) for _ in range(3))
                for part, w, b in zip(parts, block.attn.qkv.weight.data.chunk(3), block.attn.qkv.bias.data.chunk(3)):
                    part.weight.data, part.bias.data = w.clone(), b.clone()
                self.qkv.append(parts)
            self.register_buffer("order", by_token[groups(order)])
            self.register_buffer("back", groups(torch.argsort(torch.tensor(order)).tolist()))
            self.register_buffer("cos", rotary["value"][0].clone())
            self.register_buffer("sin", rotary["value"][1].clone())

        def attention(self, i, x):
            length = count if i in encoder.fullatt_block_indexes else per_window
            q, k, v = (part(x).reshape(-1, length, heads, head).transpose(1, 2) for part in self.qkv[i])
            cos, sin = (t.reshape(-1, 1, length, head) for t in (self.cos, self.sin))
            q, k = q * cos + rotate(q) * sin, k * cos + rotate(k) * sin
            seen = torch.softmax((q * head**-0.5) @ k.transpose(-1, -2), -1) @ v
            return encoder.blocks[i].attn.proj(seen.transpose(1, 2).reshape(1, count, width))

        def forward(self, pixels):
            x = self.patch(pixels).flatten(2).transpose(1, 2)[:, self.order]
            for i, block in enumerate(encoder.blocks):
                x = x + self.attention(i, block.norm1(x))
                x = x + block.mlp(block.norm2(x))
            # The original puts the tokens back in order at the very end. There, four of them are wider than the
            # 8191 numbers the NPU handles in one step, and Rockchip's converter silently makes most of them wrong.
            x = encoder.merger.ln_q(x[:, self.back])
            return encoder.merger.mlp(x.reshape(1, tokens * tokens, width * MERGE**2)).squeeze(0)

    model = FixedSize().eval()
    pixels = torch.randn(1, 3, size, size)
    flat = pixels.repeat(2, 1, 1, 1).reshape(1, 2, 3, tokens, MERGE, PATCH, tokens, MERGE, PATCH)
    flat = flat.permute(0, 3, 6, 4, 7, 2, 1, 5, 8).reshape(count, -1)
    with torch.no_grad():
        expected = encoder(flat, grid)
        expected = expected if torch.is_tensor(expected) else expected.pooler_output
        similarity = torch.nn.functional.cosine_similarity(model(pixels), expected).min().item()
    if similarity < 0.999:
        sys.exit(f"The encoder for {size} pixels doesn't match the original (similarity {similarity:.3f}). Nothing was saved.")
    return model, pixels


def export(args):
    import torch
    model, pixels = fixed_size(load_encoder(args.model.expanduser()), args.size)
    args.onnx.parent.mkdir(parents=True, exist_ok=True)
    with torch.no_grad():
        torch.onnx.export(model, (pixels,), str(args.onnx), input_names=["pixel"], output_names=["embeds"], opset_version=15, dynamo=False)
    print(f"Done: {args.onnx}. It matches the original. Now run the build step in the environment with rknn-toolkit2.")


def build(args):
    import onnx
    from rknn.api import RKNN
    shape = [d.dim_value for d in onnx.load(str(args.onnx), load_external_data=False).graph.input[0].type.tensor_type.shape.dim]
    args.folder.mkdir(parents=True, exist_ok=True)
    result = args.folder / f"{args.onnx.stem}_vision_{shape[-1]}_rk3588.rknn"
    rknn = RKNN()
    rknn.config(target_platform="rk3588", mean_values=[[m * 255 for m in MEAN]], std_values=[[s * 255 for s in STD]])
    for step in (lambda: rknn.load_onnx(str(args.onnx), inputs=["pixel"], input_size_list=[shape]),
                 lambda: rknn.build(do_quantization=False), lambda: rknn.export_rknn(str(result))):
        if step():
            sys.exit("The encoder could not be converted")
    print(f"Done: {result} ({result.stat().st_size / 1e9:.1f} GB)")


def main():
    parser = argparse.ArgumentParser(description="Converts Qwen2.5-VL's image encoder for the Orange Pi 5 Plus's NPU. Runs only on Linux x86_64.")
    steps = parser.add_subparsers(dest="step", required=True)
    step = steps.add_parser("export", help="step 1, with rkllm-toolkit's environment: write the encoder as ONNX")
    step.add_argument("model", type=Path, help="folder with the original model")
    step.add_argument("onnx", type=Path, help="the .onnx file to write, in a folder of its own")
    step.add_argument("--size", type=int, default=672, help="width and height of the images in pixels. Larger reads smaller text and takes longer.")
    step = steps.add_parser("build", help="step 2, with rknn-toolkit2's environment: convert the ONNX file for the NPU")
    step.add_argument("onnx", type=Path)
    step.add_argument("folder", type=Path, help="the model's folder, next to its .rkllm file")
    args = parser.parse_args()
    problem = machine_problem() or (size_problem(args.size) if args.step == "export" else None)
    if problem:
        sys.exit(problem)
    {"export": export, "build": build}[args.step](args)


if __name__ == "__main__":
    main()
