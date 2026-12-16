"""Hugging Face Transformers models for x86_64. Placeholder: not implemented yet."""

from .base import ModelBackend


class HuggingFaceBackend(ModelBackend):
    name = "huggingface"
    label = "Hugging Face Transformers"
    folder = "huggingface"

    def unavailable_reason(self):
        return "Hugging Face support is not implemented yet"
