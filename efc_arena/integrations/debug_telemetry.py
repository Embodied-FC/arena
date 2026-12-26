"""Shared JSON validation and limits for Arena's optional seat debug endpoint."""

import json
import math
import re

MAX_MESSAGE_BYTES = 8192
MAX_CHANNELS = 32
RATE_HZ = 10
_KEY = re.compile(r"[a-z][a-z0-9_.-]*(?:/[a-z0-9][a-z0-9_.-]*)+")


class TelemetryError(ValueError):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


def is_json_number(value) -> bool:
    return (type(value) is int and value.bit_length() <= 53
            or type(value) is float and math.isfinite(value))


def _valid_json(value, budget: list[int], depth=0) -> bool:
    budget[0] -= len(value) + 1 if type(value) is str else 1
    if depth > 8 or budget[0] < 0:
        return False
    if type(value) is str:
        # JSON escapes can decode to lone surrogates, which UTF-8 recordings cannot store.
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if value is None or type(value) is bool or is_json_number(value):
        return True
    if type(value) is list:
        return len(value) <= 1024 and all(_valid_json(item, budget, depth + 1) for item in value)
    if type(value) is dict:
        return len(value) <= 64 and all(
            type(key) is str and _valid_json(key, budget, depth + 1)
            and _valid_json(item, budget, depth + 1) for key, item in value.items()
        )
    return False


def _point(value, lengths) -> bool:
    return (type(value) is list and len(value) in lengths
            and all(is_json_number(coord) and abs(coord) <= 1000 for coord in value))


def _value(kind, value, budget) -> bool:
    if kind == "scalar":
        return is_json_number(value)
    if kind == "text":
        return type(value) is str and len(value) <= 512 and len(value.encode()) <= 512
    if kind == "vector":
        return _point(value, (2, 3))
    if kind in ("arrow", "trajectory"):
        return (type(value) is list and 2 <= len(value) <= (2 if kind == "arrow" else 128)
                and all(_point(point, (2,)) for point in value))
    if kind == "marker":
        if (type(value) is not dict or not {"point"} <= value.keys()
                or value.keys() - {"point", "label"} or not _point(value["point"], (2,))):
            return False
        if "label" not in value:
            return True
        label = value["label"]
        return (type(label) is str and len(label.encode("utf-8")) <= 64
                and all(ord(char) >= 32 and ord(char) != 127 for char in label))
    if kind in ("heatmap", "vector_field"):
        if type(value) is not dict or value.keys() != {"width", "height", "values"}:
            return False
        w, h, cells = value["width"], value["height"], value["values"]
        return (type(w) is int and type(h) is int and 1 <= w <= 64 and 1 <= h <= 64
                and w * h <= (1024 if kind == "heatmap" else 256)
                and type(cells) is list and len(cells) == w * h
                and all(is_json_number(cell) if kind == "heatmap" else _point(cell, (2,)) for cell in cells))
    return kind == "json" and _valid_json(value, budget)


def normalize_channels(payload) -> tuple[dict, int]:
    """Validate the wire representation and detach it from the caller."""
    try:
        if type(payload) is not dict or len(payload) > MAX_CHANNELS:
            raise TelemetryError("invalid_telemetry")
        budget = [MAX_MESSAGE_BYTES]
        for key, item in payload.items():
            if (type(key) is not str or len(key) > 64 or not _KEY.fullmatch(key)
                    or type(item) is not dict or item.keys() != {"type", "value"}
                    or type(item["type"]) is not str or not _value(item["type"], item["value"], budget)):
                raise TelemetryError("invalid_telemetry")
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (UnicodeError, RecursionError):
        raise TelemetryError("invalid_telemetry") from None
    if len(encoded) > MAX_MESSAGE_BYTES:
        raise TelemetryError("telemetry_too_large", 413)
    return json.loads(encoded), len(encoded)


def validate_annotations(data: dict) -> None:
    """Check the clock sequence and bound the private JSON in a seat submission."""
    decision, outcome = data.get("decision"), data.get("outcome")
    if ("decision" in data and (type(decision) is not dict or type(decision.get("seq")) is not int
                                or not 0 <= decision["seq"] < 2**53)
            or ("outcome" in data and type(outcome) is not dict)
            or not _valid_json([decision, outcome], [MAX_MESSAGE_BYTES])):
        raise TelemetryError("invalid_telemetry")
