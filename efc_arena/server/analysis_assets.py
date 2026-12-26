"""Resolve a match's Workshop analysis assets without executing contributor code."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_KEY = re.compile(r"[a-z][a-z0-9_]{0,47}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_PATH_PART = re.compile(r"[A-Za-z0-9_.-]+")
_JSON_BYTES = 64 * 1024
_MODEL_BYTES = 128 * 1024
_MAX_JSON_DEPTH = 32
_UNSAFE_KEYS = {"__proto__", "constructor", "prototype"}
_MAX_PARAMETERS = 32
ANALYSIS_LIBRARY_ENV = ("EFC_PROJECT_ANALYSIS_ASSETS", "EFC_ANALYSIS_ASSETS")


@dataclass(frozen=True, slots=True)
class AnalysisPlugin:
    asset: str
    payload: bytes


def _fields(value, expected):
    return isinstance(value, dict) and value.keys() == expected


def _number(value):
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _text(value, limit):
    return (
        isinstance(value, str) and 0 < len(value) <= limit
        and value == value.strip() and value.isprintable()
    )


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate JSON fields")
    if _UNSAFE_KEYS & result.keys():
        raise ValueError("Unsafe JSON field name")
    for key in result:
        key.encode("utf-8")
    return result


def _reject_constant(_):
    raise ValueError("Expected finite JSON numbers")


def _validate_json_value(value, depth=0):
    if depth > _MAX_JSON_DEPTH:
        raise ValueError("JSON exceeds maximum depth")
    if isinstance(value, (dict, list)):
        for member in value.values() if isinstance(value, dict) else value:
            _validate_json_value(member, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif type(value) in (int, float) and not _number(value):
        raise ValueError("Expected finite JSON numbers")


def parse_analysis_json(text):
    """Parse JSON that can safely be forwarded to browser analysis models."""
    try:
        data = json.loads(text, object_pairs_hook=_unique, parse_constant=_reject_constant)
        _validate_json_value(data)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid analysis JSON") from exc
    return data


def validate_analysis_config(value, robot_ids):
    if (not isinstance(value, dict) or value.keys() - {"asset", "parameters", "profiles"}
            or not _matches(_SLUG, value.get("asset"))):
        raise ValueError("Expected analysis.asset as a Workshop ID, with optional parameters and profiles")
    parameters = value.get("parameters", {})
    if (not isinstance(parameters, dict) or len(parameters) > _MAX_PARAMETERS
            or any(not _matches(_KEY, key) or not _number(number) for key, number in parameters.items())):
        raise ValueError("Expected analysis.parameters to map at most 32 parameter IDs to finite numbers")
    profiles = value.get("profiles", {})
    if (not isinstance(profiles, dict) or any(
        robot_id not in robot_ids or not _matches(_SLUG, profile) for robot_id, profile in profiles.items()
    )):
        raise ValueError("Expected analysis.profiles to map robot IDs in this match to Workshop IDs")
    return {
        "asset": value["asset"],
        **({"parameters": dict(parameters)} if "parameters" in value else {}),
        **({"profiles": dict(profiles)} if "profiles" in value else {}),
    }


@contextmanager
def _windows_asset(path, *, directory):
    """Pin every path component without sharing delete access or following a reparse point."""
    import _winapi
    import msvcrt

    reserved = os.path.isreserved(path) if hasattr(os.path, "isreserved") else path.is_reserved()
    if reserved or path.name.endswith((".", " ")):
        raise OSError("Invalid Windows asset path")
    # OPEN_REPARSE_POINT | BACKUP_SEMANTICS allow checking junctions and directories.
    flags = 0x00200000 | (0x02000000 if directory else 0)
    share_read = 0x00000001  # FILE_SHARE_READ
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, share_read,
                                _winapi.NULL, _winapi.OPEN_EXISTING, flags, _winapi.NULL)
    try:
        info = path.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or directory != stat.S_ISDIR(info.st_mode):
            raise OSError("Unexpected asset file type")
        if directory:
            yield path
        else:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            handle = None  # fd now owns the handle.
            with os.fdopen(fd, "rb") as stream:
                yield stream
    finally:
        if handle is not None:
            _winapi.CloseHandle(handle)


@contextmanager
def _directory(name, parent=None):
    if os.name == "nt":
        with _windows_asset(parent / name if parent is not None else Path(name), directory=True) as path:
            yield path
        return
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _file(directory, name, limit):
    if os.name == "nt":
        opened = _windows_asset(directory / name, directory=False)
    else:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        opened = os.fdopen(fd, "rb")
    with opened as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError(f"Expected {name} as a regular file up to {limit // 1024} KiB")
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f"{name} exceeds {limit // 1024} KiB")
    return content


def _receipt(item, asset, kind):
    # Workshop uses the same release identity format for all installed kinds.
    from efc_arena.core.robot.assets.package import _RECEIPT_FIELDS, _valid_origin, _valid_semver

    if (not _fields(item, _RECEIPT_FIELDS) or item["id"] != asset or item["kind"] != kind
            or not _valid_semver(item["version"]) or not _valid_origin(item["repository"], item["revision"])
            or not _matches(_SHA256, item["sha256"]) or not _text(item["name"], 100)
            or not _text(item["license"], 120)):
        raise ValueError("Invalid install.json receipt")
    return _asset_path(item["path"])


def _asset_path(value):
    if not _text(value, 300):
        raise ValueError("Expected a source-relative asset path")
    path = () if value == "." else tuple(value.split("/"))
    if any(not _PATH_PART.fullmatch(part) or part.lower() in (".", "..", ".git") for part in path):
        raise ValueError("Expected a source-relative asset path")
    return path


def _libraries(root):
    for env in ANALYSIS_LIBRARY_ENV:
        if custom := os.environ.get(env):
            library = Path(custom).absolute()
            # The configured library is the trust boundary; paths within it and
            # the library directory itself may not be symbolic links.
            yield library.parent.resolve(), (library.name,)
    yield Path(root).resolve(), (".efc", "assets")


def _open_asset(stack, root, asset):
    for base, components in _libraries(root):
        try:
            library = stack.enter_context(_directory(base))
            for name in components:
                if name:
                    library = stack.enter_context(_directory(name, library))
            return stack.enter_context(_directory(asset, library))
        except FileNotFoundError:
            stack.close()
    raise ValueError("Not installed")


def _read_package(directory, asset, kind, version, checksum=None):
    manifest_name = kind + ".json"
    manifest = _file(directory, manifest_name, _JSON_BYTES)
    if checksum is not None and hashlib.sha256(manifest).hexdigest() != checksum:
        raise ValueError(f"{manifest_name} sha256 mismatch")
    data = parse_analysis_json(manifest.decode("utf-8"))
    if (not isinstance(data, dict) or type(data.get("schema_version")) not in (int, float)
            or data["schema_version"] != 1 or data.get("id") != asset or data.get("version") != version
            or not _text(data.get("name"), 100) or not _matches(_SHA256, data.get("model_sha256"))):
        raise ValueError(f"Invalid identity or schema version in {manifest_name}")
    if kind == "profile":
        if not _text(data.get("body_id"), 129):
            raise ValueError("Expected body_id in profile.json")
        return data
    _validate_manifest(data)
    model = _file(directory, "model.js", _MODEL_BYTES)
    if hashlib.sha256(model).hexdigest() != data["model_sha256"]:
        raise ValueError("model.js sha256 mismatch")
    source = model.decode("utf-8")
    if not source.strip():
        raise ValueError("Expected a nonempty model.js")
    return data, source


def _load_asset(root, asset, kind):
    try:
        with ExitStack() as stack:
            folder = _open_asset(stack, root, asset)
            receipt = parse_analysis_json(_file(folder, "install.json", _JSON_BYTES).decode("utf-8"))
            parts = _receipt(receipt, asset, kind)
            directory = stack.enter_context(_directory("source", folder))
            for name in parts:
                directory = stack.enter_context(_directory(name, directory))
            return _read_package(directory, asset, kind, receipt["version"], receipt["sha256"])
    except UnicodeDecodeError:
        raise ValueError(f"{kind} {asset!r}: expected UTF-8 asset files") from None
    except FileNotFoundError:
        raise ValueError(f"{kind} {asset!r}: incomplete installation") from None
    except (OSError, RuntimeError):
        raise ValueError(f"{kind} {asset!r}: expected readable files and directories without symbolic links") from None
    except ValueError as exc:
        raise ValueError(f"{kind} {asset!r}: {exc}") from None


def list_installed_analysis_assets(root):
    """Describe selectable analysis and profile assets using the runtime library order."""
    ids = set()
    for base, components in _libraries(root):
        library = base.joinpath(*components)
        try:
            ids.update(entry.name for entry in library.iterdir() if _SLUG.fullmatch(entry.name))
        except (FileNotFoundError, NotADirectoryError):
            continue
    options = []
    for asset in sorted(ids):
        for kind in ("analysis", "profile"):
            try:
                package = _load_asset(root, asset, kind)
            except ValueError:
                continue
            document = package[0] if kind == "analysis" else package
            option = {"id": asset, "name": document["name"], "kind": kind}
            if kind == "analysis":
                option["parameters"] = [{"name": key, **value} for key, value in document["parameters"].items()]
            options.append(option)
            break
    return options


def _range(item):
    return _number(item["min"]) and _number(item["max"]) and item["min"] < item["max"]


def _valid_layer(layer):
    required = {"id", "label", "explanation"}
    scale = {"unit", "min", "max", "palette"}
    if not isinstance(layer, dict) or not required <= layer.keys() <= required | scale | {"input", "output", "side"}:
        return False
    output = layer.get("output", "heatmap")
    return (
        _matches(_KEY, layer["id"]) and layer["id"] not in _UNSAFE_KEYS
        and _text(layer["label"], 100)
        and (layer["explanation"] == "" or _text(layer["explanation"], 400))
        and layer.get("input", "match") in ("match", "observation", "telemetry")
        and output in ("heatmap", "draw") and (output == "draw" or scale <= layer.keys())
        and type(layer.get("side", False)) is bool
        and ("unit" not in layer or _text(layer["unit"], 24))
        and all(key not in layer or _number(layer[key]) for key in ("min", "max"))
        and (not {"min", "max"} <= layer.keys() or layer["min"] < layer["max"])
        and ("palette" not in layer or layer["palette"] in ("signed", "linear", "log", "sqrt"))
        and (not {"min", "palette"} <= layer.keys() or layer["palette"] == "signed" or layer["min"] >= 0)
    )


def _validate_manifest(data):
    if not _fields(data, {"schema_version", "id", "version", "name", "model_sha256", "layers", "parameters"}):
        raise ValueError("Invalid analysis.json fields")
    layers, parameters = data["layers"], data["parameters"]
    if not isinstance(layers, list) or not 1 <= len(layers) <= 32:
        raise ValueError("Expected 1–32 analysis layers")
    seen = set()
    for layer in layers:
        if not _valid_layer(layer) or layer["id"] in seen:
            raise ValueError("Invalid or duplicate analysis layer")
        seen.add(layer["id"])
    if not isinstance(parameters, dict) or len(parameters) > _MAX_PARAMETERS:
        raise ValueError("Expected up to 32 analysis parameters")
    for name, item in parameters.items():
        if (not _matches(_KEY, name) or not _fields(item, {"label", "min", "max", "default"})
                or not _text(item["label"], 100) or not _range(item)
                or not _number(item["default"]) or not item["min"] <= item["default"] <= item["max"]):
            raise ValueError("Invalid analysis parameter definition")


def _analysis_snapshot(asset, manifest, source, overrides, profiles):
    parameters = {name: item["default"] for name, item in manifest["parameters"].items()}
    parameters.update(overrides)
    payload = json.dumps(
        {"manifest": manifest, "source": source, "parameters": parameters, "profiles": profiles},
        separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    return AnalysisPlugin(asset, payload)


def load_analysis_project(root):
    """Snapshot an author's single analysis package for an offline preview."""
    from efc_arena.core.robot.assets.package import _valid_semver

    expected = {"kind", "id", "version", "name", "license", "path"}
    metadata = {"author", "description", "details", "tags", "cover", "gallery", "repository", "revision"}
    try:
        root = Path(root).absolute()
        parts = tuple(part.lower() for part in root.resolve().parts)
        with ExitStack() as stack:
            directory = stack.enter_context(_directory(root))
            dot_efc = stack.enter_context(_directory(".efc", directory))
            workshop = stack.enter_context(_directory("workshop", dot_efc))
            projects = []
            with os.scandir(workshop) as entries:
                for candidate in entries:
                    if not _matches(_SLUG, candidate.name) or not candidate.is_dir(follow_symlinks=False):
                        continue
                    with _directory(candidate.name, workshop) as entry:
                        data = parse_analysis_json(_file(entry, "asset.json", _JSON_BYTES).decode("utf-8"))
                    if isinstance(data, dict) and data.get("kind") == "analysis":
                        projects.append((candidate.name, data))
            if len(projects) != 1:
                raise ValueError("Expected one analysis entry in .efc/workshop")
            asset, item = projects[0]
            if (not expected <= item.keys() <= expected | metadata
                    or item["id"] != asset or not _valid_semver(item["version"])
                    or not _text(item["name"], 100) or not _text(item["license"], 120)):
                raise ValueError("Invalid analysis project asset.json")
            package = _asset_path(item["path"])
            absolute = parts + tuple(part.lower() for part in package)
            if (".efc", "assets") in zip(absolute, absolute[1:]):
                raise ValueError("Expected analysis project source outside the installed asset library")
            for part in package:
                directory = stack.enter_context(_directory(part, directory))
            manifest, source = _read_package(directory, asset, "analysis", item["version"])
    except UnicodeDecodeError:
        raise ValueError("analysis project: expected UTF-8 asset files") from None
    except FileNotFoundError:
        raise ValueError("analysis project: expected .efc/workshop/<id>/asset.json, analysis.json and model.js") from None
    except (OSError, RuntimeError):
        raise ValueError("analysis project: expected readable files and directories without symbolic links") from None
    except ValueError as exc:
        raise ValueError(f"analysis project: {exc}") from None
    return _analysis_snapshot(asset, manifest, source, {}, {})


def load_analysis_plugin(root, config, bodies):
    """Snapshot only the chosen files and expose their public data by value."""
    config = validate_analysis_config(config, bodies)
    asset = config["asset"]
    manifest, source = _load_asset(root, asset, "analysis")
    overrides = config.get("parameters", {})
    for name, value in overrides.items():
        bounds = manifest["parameters"].get(name)
        if bounds is None:
            raise ValueError(f"analysis {asset!r}: unknown parameter {name!r}")
        if not bounds["min"] <= value <= bounds["max"]:
            raise ValueError(f"analysis {asset!r}: parameter {name!r} is outside its range")
    profiles, loaded_profiles = {}, {}
    for robot_id, profile_id in config.get("profiles", {}).items():
        if profile_id not in loaded_profiles:
            loaded_profiles[profile_id] = _load_asset(root, profile_id, "profile")
        profile = loaded_profiles[profile_id]
        if profile["body_id"] != bodies[robot_id]:
            raise ValueError(f"profile {profile_id!r}: body_id does not match robot {robot_id}")
        profiles[robot_id] = profile
    return _analysis_snapshot(asset, manifest, source, overrides, profiles)
