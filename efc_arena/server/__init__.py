"""Arena's match host and spectator services."""

from importlib import import_module

__all__ = ["MatchHost", "MatchConfig"]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(".app", __name__), name)
    globals()[name] = value
    return value
