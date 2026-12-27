"""Finds .rkllm files under the models directory."""
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import templates

log = logging.getLogger("aisrv")
_told = set()  # what was logged already: every request looks for models
_BUILD_SUFFIX = re.compile(
    r"[-_.](w\d+a\d+|g\d+|rkllm|rk\d{4}\w?|rv\d{4}\w?|opt-?\d|hybrid-ratio-[\d.]+|npu\d|v?\d+\.\d+\.\d+)$", re.I)


@dataclass
class Model:
    id: str
    path: Path
    created: int
    family: str = None
    context_length: int = 4096
    aliases: set = field(default_factory=set)
    encoder: Path = None        # .rknn image encoder, for vision models
    image_tokens: tuple = None
    template_source: str = None
    special_tokens: dict = field(default_factory=dict)


def _warn(message, *args):
    if (message, args) not in _told:
        _told.add((message, args))
        log.warning(message, *args)


def short_id(stem):
    name = stem
    while _BUILD_SUFFIX.search(name):
        name = _BUILD_SUFFIX.sub("", name)
    return name.lower().replace(" ", "-")


def _base_name(path):
    generic = path.stem.lower() in ("model", "weights", "rkllm")
    return path.parent.name if generic else path.stem


def scan(models_dir):
    """Return {id: Model}. A folder may hold rkllm.json with
    {"family": ..., "context_length": ...} to override what is detected."""
    files, links = [], {}
    for root, dirs, names in os.walk(models_dir, followlinks=True):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for path in (Path(root, n) for n in sorted(names) if n.lower().endswith(".rkllm")):
            status = path.stat()
            same = links.setdefault((status.st_dev, status.st_ino), [])  # one file can be in several folders
            same.append(path)
            if len(same) == 1:
                files.append(path)
    shorts = [short_id(_base_name(f)) for f in files]
    found = {}
    for f, short in zip(files, shorts):
        full = _base_name(f).lower().replace(" ", "-")
        model_id = short if shorts.count(short) == 1 else full
        if model_id in found:
            _warn("skipping %s: another model is already called %s", f, model_id)
            continue
        siblings = sum(1 for o in files if o.parent == f.parent)
        m = Model(model_id, f, int(f.stat().st_mtime))
        m.aliases = {full} | ({f.parent.name.lower()} if siblings == 1 else set())
        m.aliases |= {other.parent.name.lower() for other in links[f.stat().st_dev, f.stat().st_ino][1:]}
        m.family = templates.detect_family(f.stem) or templates.detect_family(f.parent.name)
        ctx = re.search(r"(?:ctx|[-_])(\d{1,3})k(?:[-_.]|$)", f.stem.lower())
        if ctx:
            m.context_length = int(ctx.group(1)) * 1024
        m.template_source, m.special_tokens = templates.load_custom(f.parent)
        encoders = sorted(f.parent.glob("*.rknn"))
        if encoders and siblings == 1:
            m.encoder = encoders[0]
            m.image_tokens = templates.INTERN_TOKENS if "internvl" in f.stem.lower() else templates.QWEN_TOKENS
            if len(encoders) > 1:
                _warn("%s: several image encoders, using %s", model_id, encoders[0].name)
        override = f.parent / "rkllm.json"
        if override.is_file():
            try:
                cfg = json.loads(override.read_text())
                m.family = cfg.get("family", m.family)
                m.context_length = int(cfg.get("context_length", m.context_length))
                if m.encoder and "encoder" in cfg:
                    m.encoder = next(e for e in encoders if e.name == cfg["encoder"])
                if m.encoder and "image_tokens" in cfg:
                    start, end, token = cfg["image_tokens"]
                    m.image_tokens = (start, end, token)
            except (ValueError, TypeError, StopIteration) as e:
                _warn("ignoring %s: %s", override, e)
        if not m.family and not m.template_source:
            _warn("%s: unknown chat format, assuming ChatML", model_id)
        found[model_id] = m
    return found

