"""What every AI backend provides."""

from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union


class BadRequest(ValueError):
    """A request that can't be answered as it is. code: OpenAI's name for the problem, if it has one."""

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        self.code = code if isinstance(code, str) else None


class QueueFull(RuntimeError):
    """Too many requests are waiting already."""


class Reply:
    """
    A generator with what to close after it. A generator that was never started doesn't run its own cleanup when it is
    closed, and a client can leave that early.
    """

    def __init__(self, generator, source):
        self._generator, self._source = generator, source

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._generator)

    def close(self):
        self._generator.close()
        self._source.close()

    __del__ = close


class ModelBackend:
    name = ""
    label = ""
    folder: Optional[str] = None  # models live in <storage.models_dir>/<folder>

    def __init__(self, config: Dict[str, Any]):
        self.config = config

    @property
    def location(self) -> str:
        """Where the models come from: a folder, or a web address."""
        return str(Path(self.config["storage"]["models_dir"]) / self.folder)

    def unavailable_reason(self) -> Optional[str]:
        """Why this backend cannot run models right now, or None when it can."""
        raise NotImplementedError

    def list_models(self) -> List[Dict[str, Any]]:
        """Models as {id, variant_name, directory_path, model_type, disk_size_mb}."""
        return []

    def chat(self, model: Dict[str, Any], messages: List[Dict[str, str]], options: Dict[str, Any],
             usage: Dict[str, Any]) -> Iterator[Union[str, Tuple[str, Any]]]:
        """
        Loads the model, then returns an iterator over the reply: texts, or ("content", text), ("reasoning", text)
        and ("tool", a tool call in OpenAI's format).

        options: max_tokens, temperature, repetition_penalty, context_length, and in "request" the whole request in
        OpenAI's format, for backends that can do more with it.
        usage: filled in with prompt_tokens, completion_tokens and maybe finish_reason by the time the iterator ends.
        Raises BadRequest for messages the model can't answer, RuntimeError if the model cannot be loaded.
        """
        raise NotImplementedError

    def complete(self, model: Dict[str, Any], prompt: str, options: Dict[str, Any],
                 usage: Dict[str, Any]) -> Iterator[Union[str, Tuple[str, Any]]]:
        """Like chat, but continues a text as it is, without the model's chat format."""
        raise BadRequest(f"{self.label} can only chat here, not continue a text")

    def load(self, model: Dict[str, Any]):
        """Loads a model ahead of its first request, where that is possible."""

    def embed(self, model: Dict[str, Any], texts: List[str], usage: Dict[str, int]) -> List[List[float]]:
        """
        Returns a vector for each text. Texts longer than the context length are cut.

        usage: filled in with prompt_tokens.
        Raises ValueError if the model does not make embeddings, RuntimeError if it cannot be run.
        """
        raise RuntimeError(f"{self.label} can't make embeddings here")

    def loaded_models(self) -> List[str]:
        return []

    def unload_all(self) -> int:
        """Frees the memory models are using. Returns how many were unloaded."""
        return 0
