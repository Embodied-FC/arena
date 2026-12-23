"""Loading and validation for version-pinned robot assets and policies."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml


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


def load_release_manifest(path: Path) -> ReleaseManifest:
    root = _mapping(yaml.safe_load(path.read_text(encoding="utf-8")), "root")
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
