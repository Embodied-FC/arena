"""Loading and validation for version-pinned robot assets."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Mapping

import yaml


class _ManifestLoader(yaml.SafeLoader):
    """Use the same YAML 1.2 core schema as the Workshop installer."""

    yaml_implicit_resolvers = {}
    _core_tags = frozenset(f"tag:yaml.org,2002:{name}" for name in ("map", "seq", "str", "null", "bool", "int", "float"))

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError("YAML aliases are not allowed")
        node = super().compose_node(parent, index)
        if node.tag not in self._core_tags:
            raise ValueError(f"unsupported manifest YAML tag: {node.tag}")
        return node

    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                raise ValueError("manifest keys must be strings")
            if key.value in keys:
                raise ValueError(f"duplicate key {key.value!r}")
            keys.add(key.value)
        return super().construct_mapping(node, deep=deep)


_YAML_INT = re.compile(r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$")
_YAML_BOOL = re.compile(r"^(?:[Tt]rue|TRUE|[Ff]alse|FALSE)$")
_YAML_FLOAT = re.compile(
    r"^(?:[-+]?(?:\.[0-9]+|[0-9]+\.[0-9]*)(?:[eE][-+]?[0-9]+)?"
    r"|[-+]?[0-9]+[eE][-+]?[0-9]+|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"
)


def _yaml_int(loader, node) -> int:
    value = loader.construct_scalar(node)
    if not _YAML_INT.fullmatch(value):
        raise ValueError(f"invalid YAML integer in robot manifest: {value!r}")
    if value.startswith("0o"):
        return int(value[2:], 8)
    if value.startswith("0x"):
        return int(value[2:], 16)
    return int(value, 10)


def _yaml_bool(loader, node) -> bool:
    value = loader.construct_scalar(node)
    if not _YAML_BOOL.fullmatch(value):
        raise ValueError(f"invalid YAML boolean in robot manifest: {value!r}")
    return value.lower() == "true"


def _yaml_float(loader, node) -> float:
    value = loader.construct_scalar(node)
    if not _YAML_FLOAT.fullmatch(value):
        raise ValueError(f"invalid YAML float in robot manifest: {value!r}")
    return yaml.SafeLoader.construct_yaml_float(loader, node)


for tag, pattern, first in (
    ("null", re.compile(r"^(?:~|[Nn]ull|NULL)?$"), "~nN"),
    ("bool", _YAML_BOOL, "tTfF"),
    ("int", _YAML_INT, "-+0123456789"),
    ("float", _YAML_FLOAT, "-+.0123456789"),
):
    _ManifestLoader.add_implicit_resolver(f"tag:yaml.org,2002:{tag}", pattern, first)
_ManifestLoader.add_implicit_resolver("tag:yaml.org,2002:null", re.compile(r"^$"), [""])
_ManifestLoader.add_constructor("tag:yaml.org,2002:int", _yaml_int)
_ManifestLoader.add_constructor("tag:yaml.org,2002:bool", _yaml_bool)
_ManifestLoader.add_constructor("tag:yaml.org,2002:float", _yaml_float)


@dataclass(frozen=True, slots=True)
class RepositoryPin:
    url: str
    commit: str | None


@dataclass(frozen=True, slots=True)
class ArtifactPin:
    root: str
    path: str | None
    sha256: str | None
    required: bool = True


@dataclass(frozen=True, slots=True)
class ReleaseManifest:
    schema_version: int
    robot: str
    product_version: str
    status: str
    repositories: Mapping[str, RepositoryPin]
    artifacts: Mapping[str, ArtifactPin]
    raw: Mapping[str, Any]

    @property
    def key(self) -> str:
        return f"{self.robot}/{self.product_version}"

    @property
    def package_version(self) -> str:
        return self.raw.get("package_version", self.product_version)

    @property
    def ready(self) -> bool:
        if self.status != "ready":
            return False
        if any(not pin.commit for pin in self.repositories.values()):
            return False
        return all((not pin.required) or (bool(pin.path) and bool(pin.sha256)) for pin in self.artifacts.values())

    def validate(self, root_dir: Path, *, require_ready: bool = False, verify_hashes: bool = False) -> None:
        if self.schema_version != 1:
            raise ValueError(f"unsupported release manifest schema_version={self.schema_version}")
        if not self.robot or not self.product_version:
            raise ValueError("release manifest robot and product_version are required")
        if self.status not in {"unresolved", "staged", "ready"}:
            raise ValueError("release manifest status must be unresolved, staged, or ready")
        if require_ready and not self.ready:
            raise ValueError(f"release manifest {self.key} is not ready")

        for name, pin in self.artifacts.items():
            if pin.root != "repository" or not pin.path:
                continue
            artifact_path = (root_dir / pin.path).resolve()
            if not artifact_path.is_file():
                if pin.required or require_ready:
                    raise FileNotFoundError(f"artifact {name!r} is missing: {artifact_path}")
                continue
            if verify_hashes and pin.sha256:
                actual = sha256_file(artifact_path)
                if actual.lower() != pin.sha256.lower():
                    raise ValueError(f"artifact {name!r} sha256 mismatch: expected {pin.sha256}, got {actual}")

    def validate_artifact_root(
        self,
        root_name: str,
        root_dir: Path,
        *,
        require_ready: bool = True,
        verify_hashes: bool = True,
    ) -> None:
        normalized_root = root_name.strip().lower()
        pins = {name: pin for name, pin in self.artifacts.items() if pin.root == normalized_root}
        if not pins:
            raise ValueError(f"release manifest has no artifacts for root {normalized_root!r}")
        if require_ready and not self.ready:
            raise ValueError(f"release manifest {self.key} is not ready")
        for name, pin in pins.items():
            if not pin.path:
                if pin.required or require_ready:
                    raise ValueError(f"required artifact {name!r} has no path")
                continue
            artifact_path = (root_dir / pin.path).resolve()
            if not artifact_path.is_file():
                if pin.required or require_ready:
                    raise FileNotFoundError(f"artifact {name!r} is missing: {artifact_path}")
                continue
            if verify_hashes:
                if not pin.sha256:
                    raise ValueError(f"artifact {name!r} has no sha256 pin")
                actual = sha256_file(artifact_path)
                if actual.lower() != pin.sha256.lower():
                    raise ValueError(f"artifact {name!r} sha256 mismatch: expected {pin.sha256}, got {actual}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _mapping(value: object, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"release manifest {field_name} must be a mapping")
    return value


def load_manifest_document(content: bytes) -> object:
    return yaml.load(content.decode("utf-8"), Loader=_ManifestLoader)


def load_release_manifest(path: Path) -> ReleaseManifest:
    return parse_release_manifest(load_manifest_document(path.read_bytes()))


def parse_release_manifest(data: object) -> ReleaseManifest:
    root = _mapping(data, "root")
    repositories: dict[str, RepositoryPin] = {}
    for name, value in _mapping(root.get("repositories", {}), "repositories").items():
        item = _mapping(value, f"repositories.{name}")
        repositories[str(name)] = RepositoryPin(
            url=str(item.get("url", "")).strip(),
            commit=str(item["commit"]).strip() if item.get("commit") else None,
        )
    artifacts: dict[str, ArtifactPin] = {}
    for name, value in _mapping(root.get("artifacts", {}), "artifacts").items():
        item = _mapping(value, f"artifacts.{name}")
        artifacts[str(name)] = ArtifactPin(
            root=str(item.get("root", "repository")).strip().lower(),
            path=str(item["path"]).strip() if item.get("path") else None,
            sha256=str(item["sha256"]).strip() if item.get("sha256") else None,
            required=bool(item.get("required", True)),
        )
    return ReleaseManifest(
        schema_version=int(root.get("schema_version", 0)),
        robot=str(root.get("robot", "")).strip().lower(),
        product_version=str(root.get("product_version", "")).strip().lower(),
        status=str(root.get("status", "unresolved")).strip().lower(),
        repositories=repositories,
        artifacts=artifacts,
        raw=root,
    )
