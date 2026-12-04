"""Input checks shared by all public object storage operations."""

from typing import BinaryIO


def _nonempty_string(value: str, parameter: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{parameter} must be a non-empty string")


def validate_object_name(name: str) -> None:
    _nonempty_string(name, "name")


def validate_prefix(prefix: str) -> None:
    if not isinstance(prefix, str):
        raise ValueError("prefix must be a string")


def validate_put_from_bytes(name: str, data: bytes, content_type: str) -> None:
    validate_object_name(name)
    if not isinstance(data, bytes):
        raise ValueError("data must be bytes")
    _nonempty_string(content_type, "content_type")


def validate_put_object(
    name: str, stream: BinaryIO, size: int, content_type: str
) -> None:
    validate_object_name(name)
    if not callable(getattr(stream, "read", None)):
        raise ValueError("stream must be a readable binary stream")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ValueError("size must be a non-negative integer")
    _nonempty_string(content_type, "content_type")


def validate_put_from_file(name: str, file_path: str, content_type: str) -> None:
    validate_object_name(name)
    _nonempty_string(file_path, "file_path")
    _nonempty_string(content_type, "content_type")
