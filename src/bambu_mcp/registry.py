"""Small registry for the application's callable tools."""

from pathlib import Path
from typing import Callable

TOOLS: dict[str, Callable] = {}


def tool():
    def register(function):
        TOOLS[function.__name__] = function
        return function
    return register


class Image:
    def __init__(self, data: bytes | None = None, format: str | None = None, path: str | Path | None = None):
        self.path = Path(path) if path is not None else None
        if path is not None:
            path = self.path
            data = path.read_bytes()
            format = format or path.suffix.lstrip(".")
        if data is None or format is None:
            raise ValueError("Image requires data and format, or a path")
        self.data = data
        self.format = format
