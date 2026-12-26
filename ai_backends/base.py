"""What every AI backend provides."""

from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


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
             usage: Dict[str, int]) -> Iterator[str]:
        """
        Loads the model, then returns an iterator over the reply text.

        options: max_tokens, temperature, repetition_penalty, context_length.
        usage: filled in with prompt_tokens and completion_tokens by the time the iterator ends.
        Raises RuntimeError if the model cannot be loaded.
        """
        raise NotImplementedError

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
