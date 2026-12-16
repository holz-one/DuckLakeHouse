"""Rockchip NPU models (.rkllm) for the Orange Pi 5 Plus. Placeholder: not implemented yet."""

from .base import ModelBackend


class RkllmBackend(ModelBackend):
    name = "rkllm"
    label = "RKLLM (Rockchip NPU)"
    folder = "rkllm"

    def unavailable_reason(self):
        return "RKLLM support is not implemented yet"
