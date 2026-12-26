"""Load installed robot releases without importing or executing contributor code."""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
from typing import TYPE_CHECKING, Callable, Iterator
import xml.etree.ElementTree as ET

import numpy as np
import yaml

from ..actuators import TorqueSpeedEnvelope
from ..profile import CameraContract, PoseLandmark, RobotProfile
from ..release_manifest import ReleaseManifest, load_manifest_document, parse_release_manifest
from ..ros_driver import RosDriver, parse_driver
from .registry import AssetRegistry, RobotAsset

if TYPE_CHECKING:
    from .appearance import RobotAppearance

_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_PRODUCT = re.compile(r"[a-z0-9][a-z0-9_.-]*(?:\+[a-z0-9-]+(?:\.[a-z0-9-]+)*)?")
_VERSION = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-([a-z0-9-]+(?:\.[a-z0-9-]+)*))?(?:\+[a-z0-9-]+(?:\.[a-z0-9-]+)*)?"
)
_SHA256 = re.compile(r'[a-f0-9]{64}')
_REVISION = re.compile(r'[a-f0-9]{40}')
_GITHUB = re.compile(r'https://github\.com/[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_.-]{1,100}')
_RECEIPT_FIELDS = {'kind', 'id', 'name', 'version', 'revision', 'repository', 'license', 'path', 'sha256'}
_PATH_PART = re.compile(r'[a-zA-Z0-9_.-]+')
_DATA_FILE = re.compile(r'\.(?:xml|stl|obj|msh|skn|png|jpe?g|bmp|md|txt|json\.gz)$', re.IGNORECASE)
_NOTICE = re.compile(r'(?:licen[cs]e|notice|copying)(?:\.(?:md|txt))?', re.IGNORECASE)
_DRIVER_SOURCE = re.compile(r'\.(?:py|cpp|cc|cxx|c|h|hpp|hh|hxx|cmake|msg|srv|action|yaml|yml|xml|md|txt|json)$',
                            re.IGNORECASE)
_ROS_BUILD_NAMES = {'package.xml', 'cmakelists.txt'}
_LOG = logging.getLogger(__name__)
_NONFINITE = re.compile(r'(?i)[+-]?(?:nan(?:\([^)]*\))?|inf(?:inity)?)')
_DECIMAL = re.compile(r'[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
_MESH_TYPES = {'.stl': 'model/stl', '.obj': 'model/obj', '.msh': 'model/vnd.mujoco.msh'}
_LEGACY_KEYS = {'t2/v1p2': 't2/v1p2-games-2026'}
_READ_ERRORS = (OSError, KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError, yaml.YAMLError)


def _valid_path_part(part: str) -> bool:
    return bool(_PATH_PART.fullmatch(part)) and part.lower() not in ('.', '..', '.git')


def _inside(root: Path, relative: str, *, check_links: bool = True) -> Path:
    """MJCF is consumed by native code: check every path before handing it off."""
    path = root
    if relative == '.':
        return path
    if not isinstance(relative, str):
        raise ValueError('Expected a package-relative path')
    for part in relative.split('/'):
        if not _valid_path_part(part):
            raise ValueError(f'Invalid robot package path: {relative!r}')
        path = path / part
        if check_links and path.is_symlink():
            raise ValueError(f'Symbolic links are not allowed in robot packages: {relative!r}')
    return path


def _read(path: Path, limit: int) -> bytes:
    with path.open('rb') as file:
        content = file.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f'{path.name} is too large')
    return content


def _unlinked(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f'Symbolic links are not allowed in robot packages: {path}')
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise ValueError(f'Hard links are not allowed in robot packages: {path}')
    return info


def _libraries(root_dir: Path, assets_dir: Path | None) -> Iterator[Path]:
    project = assets_dir if assets_dir is not None else os.environ.get('EFC_PROJECT_ROBOT_ASSETS')
    shared = os.environ.get('EFC_ROBOT_ASSETS')
    visited = set()
    for library in (project, shared, _inside(Path(root_dir).resolve(), '.efc/assets')):
        if library:
            library = Path(library).absolute()
            if library.is_symlink():
                raise ValueError(f'Expected a robot asset directory, got a symbolic link: {library}')
            identity = library.resolve()
            if identity not in visited:
                visited.add(identity)
                yield identity


def discover(root_dir: Path, *, assets_dir: Path | None = None) -> AssetRegistry:
    """Discover installed Workshop bodies, with a project library taking precedence."""
    registry = AssetRegistry(root_dir)
    for library in _libraries(root_dir, assets_dir):
        register_installed(registry, library)
    return registry


@dataclass(frozen=True, slots=True)
class _InstalledBody:
    folder: Path
    root: Path
    receipt: dict
    receipt_sha256: str
    document: dict

    @property
    def key(self) -> str:
        return f"{self.receipt['id']}/{self.document['product_version']}"

    @property
    def install_key(self) -> str:
        return f"{self.receipt['id']}/{self.receipt['version']}"


def _unique_object(items: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f'duplicate receipt field {key!r}')
        result[key] = value
    return result


def _valid_semver(version: object) -> bool:
    parsed = _VERSION.fullmatch(version) if isinstance(version, str) and len(version) <= 64 else None
    return bool(parsed and not any(re.fullmatch(r'0[0-9]+', p) for p in (parsed[1] or '').split('.')))


def _valid_origin(repository: object, revision: object) -> bool:
    if repository == revision == 'local':
        return True
    return bool(
        isinstance(repository, str) and _GITHUB.fullmatch(repository)
        and not re.search(r'(?:\.git|/\.{1,2})$', repository, re.IGNORECASE)
        and isinstance(revision, str) and _REVISION.fullmatch(revision)
    )


def _read_receipt(folder: Path) -> tuple[dict, str] | None:
    if folder.is_symlink():
        raise ValueError(f'Symbolic links are not allowed in robot packages: {folder}')
    receipt = _inside(folder, 'install.json')
    if not receipt.exists():
        return None
    if not stat.S_ISREG(_unlinked(receipt).st_mode):
        raise ValueError('install.json must be a regular file')
    content = _read(receipt, 512 * 1024)
    entry = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(entry, dict):
        raise ValueError('expected a receipt object')
    if entry.get('kind') != 'robot':
        return None
    sha = entry.get('sha256')
    if (entry.keys() != _RECEIPT_FIELDS or entry.get('id') != folder.name
            or not _valid_semver(entry.get('version')) or not isinstance(sha, str) or not _SHA256.fullmatch(sha)
            or not _valid_origin(entry.get('repository'), entry.get('revision'))):
        raise ValueError('invalid robot identity or robot.yaml sha256 in install.json')
    for field, limit in (('name', 100), ('license', 120), ('path', 300)):
        value = _text(entry[field], f'receipt {field}')
        if value.strip() != value or len(value) > limit:
            raise ValueError(f'invalid receipt {field}')
    return entry, hashlib.sha256(content).hexdigest()


def _read_installed_body(folder: Path, entry: dict, receipt_sha256: str) -> _InstalledBody:
    root = _inside(_inside(folder, 'source'), entry.get('path'))
    path = _inside(root, 'robot.yaml')
    if not path.exists():
        raise ValueError('robot.yaml is missing')
    if not stat.S_ISREG(_unlinked(path).st_mode):
        raise ValueError('robot.yaml must be a regular file')
    content = _read(path, 1024 * 1024)
    if hashlib.sha256(content).hexdigest() != entry['sha256']:
        raise ValueError('robot.yaml sha256 mismatch')
    document = load_manifest_document(content)
    allowed = {
        'schema_version', 'status', 'robot', 'product_version', 'package_version', 'repositories',
        'artifacts', 'profile', 'motor_envelope', 'appearance', 'driver',
    }
    product = document.get('product_version') if isinstance(document, dict) else None
    if (not isinstance(document, dict) or document.keys() - allowed or document.get('robot') != entry['id']
            or not isinstance(product, str) or len(product) > 64 or not _PRODUCT.fullmatch(product)
            or document.get('package_version', product) != entry['version']
            or type(document.get('schema_version')) not in (int, float) or document['schema_version'] != 1
            or document.get('status') != 'ready' or not isinstance(document.get('profile'), dict)):
        raise ValueError('unsupported or mismatched robot manifest')
    return _InstalledBody(folder, root, entry, receipt_sha256, document)


def _driver_file(relative: str, driver: RosDriver) -> bool:
    if relative == f'driver/resource/{driver.package}':
        return True
    path = Path(relative)
    if path.name.lower() == 'package.xml':
        return relative == 'driver/package.xml'
    return bool(relative == 'driver/setup.cfg' or _DRIVER_SOURCE.search(relative) or _NOTICE.fullmatch(path.name))


def _validate_package_tree(body: _InstalledBody, driver: RosDriver | None, pinned: dict[Path, str]) -> None:
    driver_root = body.root / 'driver'
    package_xml = driver_root / 'package.xml'
    if driver is not None and package_xml not in pinned:
        raise ValueError('driver/package.xml must be pinned in artifacts')
    pending = [body.root]
    while pending:
        directory = pending.pop()
        for path in directory.iterdir():
            info = _unlinked(path)
            if not _valid_path_part(path.name):
                raise ValueError(f'Invalid robot package path: {path.relative_to(body.root)}')
            if directory == body.root and path.name.lower() == 'driver':
                if path != driver_root or driver is None or not stat.S_ISDIR(info.st_mode):
                    raise ValueError('robot packages reserve driver/ for a declared ROS driver')
            in_driver = path.is_relative_to(driver_root)
            if not in_driver and path.name.lower() in _ROS_BUILD_NAMES:
                raise ValueError(f'ROS build files must be inside driver/: {path.name}')
            if in_driver and path.name.lower() == 'package.xml' and path != package_xml:
                raise ValueError(f'only driver/package.xml can declare a ROS package: {path.relative_to(body.root)}')
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f'robot package entries must be real files or directories: {path}')
            if in_driver and path not in pinned:
                raise ValueError(f'driver source must be pinned in artifacts: {path.relative_to(body.root)}')
            if not in_driver and path != body.root / 'robot.yaml' and not (
                _DATA_FILE.search(path.name) or _NOTICE.fullmatch(path.name)
            ):
                raise ValueError(f'only robot data files are supported outside driver/: {path.relative_to(body.root)}')
            if info.st_mode & 0o111:
                raise ValueError(f'robot package artifact must not be executable: {path.name}')

    if driver is not None:
        marker = driver_root / 'resource' / driver.package
        if marker in pinned and marker.stat().st_size != 0:
            raise ValueError(f'driver resource marker must be empty: {marker.relative_to(body.root)}')


def _artifact_pins(
    body: _InstalledBody, *, require_files: bool,
) -> tuple[ReleaseManifest, dict[Path, str], RosDriver | None]:
    release = parse_release_manifest(body.document)
    if not release.ready or 'model_xml' not in release.artifacts:
        raise ValueError('robot manifest must pin its model_xml and be ready')
    driver = parse_driver(body.document['driver'], body.receipt['sha256']) if 'driver' in body.document else None
    pinned = {}
    for name, pin in release.artifacts.items():
        raw = body.document['artifacts'][name]
        if (raw.keys() - {'root', 'required', 'path', 'sha256'} or raw.get('root', 'repository') != 'repository'
                or raw.get('required', True) is not True or type(raw.get('path')) is not str or pin.path != raw['path']
                or type(raw.get('sha256')) is not str or not _SHA256.fullmatch(raw['sha256'])):
            raise ValueError(f'artifact {name!r} requires a local data path and sha256')
        artifact = _inside(body.root, pin.path, check_links=require_files)
        first = artifact.relative_to(body.root).parts[:1]
        if first and first[0].lower() == 'driver':
            if first[0] != 'driver' or driver is None or name == 'model_xml' or not _driver_file(pin.path, driver):
                raise ValueError(f'artifact {name!r} has an unsupported ROS driver path: {pin.path}')
        elif (Path(pin.path).name.lower() in _ROS_BUILD_NAMES
              or not (_DATA_FILE.search(pin.path) or _NOTICE.fullmatch(Path(pin.path).name))):
            raise ValueError(f'artifact {name!r} requires a local data path and sha256')
        if require_files:
            if not artifact.exists():
                raise ValueError(f'artifact {name!r} is missing: {artifact}')
            info = _unlinked(artifact)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f'artifact {name!r} must be a regular file: {artifact}')
            if info.st_mode & 0o111:
                raise ValueError(f'robot package artifact must not be executable: {artifact.name}')
        if pinned.setdefault(artifact, pin.sha256) != pin.sha256:
            raise ValueError(f'conflicting sha256 pins for {pin.path}')
    if require_files:
        _validate_package_tree(body, driver, pinned)
    return release, pinned, driver


def _installed_bodies(
    library: Path, *, strict: bool = False, report_error: Callable[[str, Exception], None] | None = None,
) -> Iterator[_InstalledBody]:
    if library.is_symlink() or (library.exists() and not library.is_dir()):
        raise ValueError(f'Expected a robot asset directory: {library}')
    if not library.exists():
        return
    for folder in sorted(library.resolve().iterdir()):
        if not _ID.fullmatch(folder.name) or not (folder.is_dir() or folder.is_symlink()):
            continue
        entry = None
        try:
            receipt = _read_receipt(folder)
            if receipt is not None:
                entry, digest = receipt
                body = _read_installed_body(folder, entry, digest)
                if strict:
                    _artifact_pins(body, require_files=True)
                yield body
        except _READ_ERRORS as exc:
            key = f"{folder.name}/{entry['version']}" if entry is not None else folder.name
            if report_error:
                report_error(key, exc)
            _LOG.warning('Ignoring Workshop receipt or robot manifest in %s: %s', folder, exc)


def register_installed(registry: AssetRegistry, library: Path, *, strict: bool = False) -> None:
    """Read manifest identity eagerly; verify large files and bindings on first use."""
    def report_error(key: str, error: Exception) -> None:
        message = f'{key}: invalid robot package: {error}'
        if strict:
            raise ValueError(message) from error
        registry._record_unavailable(key, message)

    for body in _installed_bodies(library, strict=strict, report_error=report_error):
        if body.key not in registry.keys:
            registry.register_lazy(body.key, partial(_installed_asset, body))
            registry._add_alias(body.install_key, body.key)
    for alias, key in _LEGACY_KEYS.items():
        if key in registry.keys:
            registry._add_alias(alias, key)


def _appearance(body: _InstalledBody, pinned: dict[Path, str]) -> RobotAppearance:
    from .appearance import load_appearance

    return load_appearance(body.document['appearance'], body.root, _physical_files(body.root, pinned))


def _physical_files(root: Path, pinned: dict[Path, str]) -> dict[Path, str]:
    driver_root = root / 'driver'
    return {path: sha256 for path, sha256 in pinned.items() if not path.is_relative_to(driver_root)}


def iter_installed_appearances(root_dir: Path, *, assets_dir: Path | None = None) -> Iterator[RobotAppearance]:
    """Load verified replay appearance data without compiling a MuJoCo model."""
    for library in _libraries(root_dir, assets_dir):
        for body in _installed_bodies(library):
            try:
                if 'appearance' in body.document:
                    _, pinned, _ = _artifact_pins(body, require_files=False)
                    yield _appearance(body, pinned)
            except _READ_ERRORS as exc:
                _LOG.warning('Ignoring Workshop appearance in %s: %s', body.folder, exc)


def _verify_body_files(body: _InstalledBody) -> tuple[ReleaseManifest, dict[Path, str], RosDriver | None]:
    receipt = _read_receipt(body.folder)
    if receipt is None or receipt[1] != body.receipt_sha256:
        raise ValueError('install.json changed since discovery')
    current = _read_installed_body(body.folder, *receipt)
    if current.key != body.key:
        raise ValueError('robot manifest identity changed since discovery')
    release, pinned, driver = _artifact_pins(current, require_files=True)
    release.validate(current.root, require_ready=True, verify_hashes=True)
    if driver is not None:
        _validate_driver_package(current.root / 'driver' / 'package.xml', driver.package)
    return release, pinned, driver


def _installed_asset(body: _InstalledBody) -> RobotAsset:
    try:
        release, pinned, driver = _verify_body_files(body)
        root, document = body.root, body.document
        model = _inside(root, release.artifacts['model_xml'].path)
        profile = _profile(document['profile'], release, body.receipt, model.relative_to(root))
        meshes = _inside(root, profile.mesh_relpath.as_posix())
        if meshes.is_relative_to(root / 'driver'):
            raise ValueError('mesh_relpath must be outside driver/')
        _validate_mjcf(model, meshes, _physical_files(root, pinned), profile)
        kwargs = _envelope(document['motor_envelope'], profile) if 'motor_envelope' in document else {}
        appearance = _appearance(body, pinned) if 'appearance' in document else None
        asset = RobotAsset(profile, root, hardware_only=True, appearance=appearance, driver=driver,
                           install_dir=body.folder,
                           installed_files={**pinned, root / 'robot.yaml': body.receipt['sha256'],
                                            body.folder / 'install.json': body.receipt_sha256},
                           verify_files=partial(_verify_body_files, body), **kwargs)
        _validate_binding(asset)
        return asset
    except (*_READ_ERRORS, ET.ParseError) as exc:
        raise ValueError(f'{body.key}: invalid robot package: {exc}') from exc


def _vector(value, size):
    if (not isinstance(value, list) or len(value) != size or
            any(type(x) not in (int, float) or not math.isfinite(x) for x in value)):
        raise ValueError(f'expected {size} finite numbers')
    return tuple(value)


def _profile(data, release, entry, model):
    from ...hardware.rgbd import validate_rgbd_size

    allowed = {
        'display_name', 'root_body_name', 'root_joint_name', 'head_body_name', 'imu_site_name', 'camera',
        'actuator_names', 'default_joint_positions', 'kp', 'kd', 'reset_base_height', 'physics_timestep',
        'pose_landmarks', 'head_limits', 'head_joints', 'mesh_relpath', 'velocity_limits', 'placement_radius_m',
    }
    if not isinstance(data, dict) or data.keys() - allowed:
        raise ValueError('unsupported robot profile fields')
    fields = dict(data)
    for name in ('root_body_name', 'head_body_name', 'imu_site_name'):
        _text(fields[name], name)
    if fields.get('root_joint_name') is not None:
        _text(fields['root_joint_name'], 'root_joint_name')
    fields.setdefault('root_joint_name', None)
    for name in ('reset_base_height', 'physics_timestep'):
        _vector([fields[name]], 1)
    calibration = fields.pop('camera')
    if not isinstance(calibration, dict):
        raise ValueError('camera must be a mapping')
    camera = dict(calibration)
    for name in ('parent_body_name', 'site_name'):
        _text(camera[name], f'camera.{name}')
    for name, length in [('position', 3), ('quaternion_wxyz', 4), ('head_point', 3), ('image_size', 2), ('intrinsics', 4)]:
        camera[name] = _vector(camera[name], length)
    validate_rgbd_size(camera['image_size'])
    if (min(camera['intrinsics'][:2]) <= 0 or len(camera['optical_to_head']) != 4
            or not math.isclose(math.hypot(*camera['quaternion_wxyz']), 1, abs_tol=1e-5)):
        raise ValueError('invalid camera calibration')
    camera['optical_to_head'] = tuple(_vector(row, 4) for row in camera['optical_to_head'])
    transform = np.asarray(camera['optical_to_head'])
    rotation = transform[:3, :3]
    if (not np.allclose(transform[3], [0, 0, 0, 1], atol=1e-5)
            or np.abs(rotation).max() > 1 + 1e-5
            or not np.allclose(rotation @ rotation.T, np.eye(3), atol=1e-5)
            or np.linalg.det(rotation) <= 0):
        raise ValueError('camera optical_to_head must be a rigid transform')
    joints = _names(fields.pop('actuator_names'), 'actuator_names')
    for name in ('default_joint_positions', 'kp', 'kd'):
        fields[name] = _vector(fields[name], len(joints))
    if fields.get('head_joints') is not None:
        head = fields['head_joints'] = _names(fields['head_joints'], 'head_joints')
        if len(head) != 2 or len(set(head)) != 2 or not set(head).issubset(joints):
            raise ValueError('expected two distinct head joints from actuator_names')
    if fields.get('head_limits') is not None:
        fields['head_limits'] = _bounds(fields['head_limits'], 'head_limits')
    fields['velocity_limits'] = {
        _text(name, 'velocity_limits axis'): _bounds(bounds, f'velocity_limits.{name}')
        for name, bounds in fields.get('velocity_limits', {}).items()
    }
    points = {name: PoseLandmark(_text(point['body_name'], 'landmark body_name'),
                                 _vector(point.get('local_offset', [0, 0, 0]), 3),
                                 _names(point.get('occlusion_ancestors', []), 'occlusion_ancestors'))
              for name, point in fields.pop('pose_landmarks', {}).items()}
    mesh = fields.pop('mesh_relpath', model.parent.as_posix())
    _text(mesh, 'mesh_relpath')
    return RobotProfile(key=release.key, family=release.robot, version=release.product_version,
                        display_name=_text(fields.pop('display_name', entry.get('name')), 'display_name'),
                        model_relpath=model,
                        mesh_relpath=Path(mesh), manifest_relpath=Path('robot.yaml'),
                        actuator_names=joints, camera=CameraContract(**camera), pose_landmarks=points,
                        capabilities=frozenset(), policy_joint_names=(), policy_contracts={}, **fields)


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f'{name} must be a non-empty string')
    return value


def _names(value, name):
    if not isinstance(value, list):
        raise ValueError(f'{name} must be a list of names')
    return tuple(_text(item, name) for item in value)


def _bounds(value, name):
    low, high = _vector(value, 2)
    if low > high:
        raise ValueError(f'{name} bounds are reversed')
    return low, high


def _envelope(data, profile):
    if not isinstance(data, dict) or data.keys() != {'joints', 'contract', 'curve'}:
        raise ValueError('expected motor_envelope joints, contract and curve')
    curves = data['joints']
    if not isinstance(curves, dict) or curves.keys() != set(profile.actuator_names):
        raise ValueError('motor curves must match actuator_names')
    values = [_vector(curves[name], 3) for name in profile.actuator_names]
    limit = TorqueSpeedEnvelope(range(len(values)), *zip(*values))

    def for_order(names):
        if tuple(names) != profile.actuator_names:
            raise ValueError('motor envelope needs the robot profile actuator order')
        return limit

    return dict(motor_envelope_contract=_text(data['contract'], 'motor_envelope.contract'),
                motor_envelope_curve=_text(data['curve'], 'motor_envelope.curve'),
                motor_envelope_factory=for_order)


class _PackageXml(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError('robot package XML document types are not supported')


def _validate_driver_package(package_xml: Path, package: str) -> None:
    try:
        root = ET.fromstring(_read(package_xml, 1024 * 1024), parser=ET.XMLParser(target=_PackageXml()))
    except ET.ParseError as exc:
        raise ValueError(f'driver/package.xml is invalid: {exc}') from exc
    names = root.findall('name')
    if root.tag != 'package' or len(names) != 1 or len(names[0]) or (names[0].text or '').strip() != package:
        raise ValueError('driver/package.xml name must match driver.package')


def _validate_mjcf(model: Path, meshes: Path, pinned: dict[Path, str], profile: RobotProfile) -> None:
    """Check all file access and nonphysical directives before passing XML to MuJoCo."""
    if model.suffix != '.xml' or not meshes.is_dir():
        raise ValueError('expected an MJCF model and a mesh directory')
    root = ET.fromstring(_read(model, 8 * 1024 * 1024), parser=ET.XMLParser(target=_PackageXml()))
    if root.tag != 'mujoco':
        raise ValueError('expected a MuJoCo model')
    world = root.findall('worldbody')
    if (len(world) != 1 or len(world[0]) != 1 or world[0][0].tag != 'body'
            or world[0][0].get('name') != profile.root_body_name):
        raise ValueError('worldbody must contain only the declared robot root body')
    for child in root:
        if child.tag not in {
            'compiler', 'option', 'default', 'asset', 'worldbody', 'actuator', 'sensor', 'contact', 'equality', 'tendon',
        }:
            raise ValueError(f'unsupported MJCF element: {child.tag}')
    for item in root.iter():
        if item.tag in ('include', 'extension', 'plugin', 'attach', 'model', 'composite', 'flexcomp', 'user'):
            raise ValueError(f'unsupported MJCF element: {item.tag}')
        if item.tag == 'compiler':
            if item.attrib.keys() & {'assetdir', 'texturedir', 'strippath'}:
                raise ValueError('only a package-local meshdir is supported')
            meshdir = item.get('meshdir', '.')
            directory = _inside(model.parent, meshdir.removesuffix('/'))
            if directory != meshes:
                raise ValueError('compiler meshdir does not match mesh_relpath')
        if item.tag == 'option' and (len(item) or item.attrib.keys() - {'timestep', 'tolerance', 'impratio', 'solver'}):
            raise ValueError('unsupported global MJCF options in a robot package')
        if item.tag == 'body' and item.get('mocap', 'false') != 'false':
            raise ValueError('a robot package cannot define mocap bodies')
        mesh_suffix = Path(item.get('file', '')).suffix.lower()
        for name, value in item.attrib.items():
            if name in ('plugin', 'instance') or (name == 'content_type'
                    and (item.tag != 'mesh' or value != _MESH_TYPES.get(mesh_suffix))):
                raise ValueError(f'unsupported MJCF attribute: {name}')
            if name.startswith('file') and (item.tag != 'mesh' or name != 'file'
                    or _inside(meshes, value) not in pinned or mesh_suffix not in _MESH_TYPES):
                raise ValueError(f'expected a pinned local mesh, got {value!r}')
            if any(_NONFINITE.fullmatch(token) or (_DECIMAL.fullmatch(token) and not math.isfinite(float(token)))
                   for token in value.split()):
                raise ValueError(f'non-finite MJCF attribute: {item.tag}.{name}')
    if not root.findall('compiler') and meshes != model.parent:
        raise ValueError('compiler meshdir does not match mesh_relpath')
    motors = [motor for group in root.findall('actuator') for motor in group]
    if (len(motors) != profile.dof_count or {m.get('name') for m in motors} != set(profile.actuator_names)
            or any(m.tag != 'motor' or m.get('joint') != m.get('name') for m in motors)):
        raise ValueError('expected one named torque motor per actuator joint')


def _validate_binding(asset: RobotAsset) -> None:
    import mujoco

    from ...backends.mujoco.plant import bind_proprio_sensors, validate_hardware_actuators
    from ...backends.mujoco.scene import SceneRobotSpec
    from ...hardware.virtual import configure_virtual_hardware

    spec = mujoco.MjSpec.from_file(str(asset.model_path))
    configure_virtual_hardware(spec, SceneRobotSpec(robot_id=asset.key, asset=asset))
    model = spec.compile()
    binding = asset.profile.bind_model(model)
    bind_proprio_sensors(model, binding)
    validate_hardware_actuators(model, binding, asset.key)
    for name, value, joint in zip(asset.profile.actuator_names, asset.profile.default_joint_positions, binding.joint_ids):
        if model.jnt_limited[joint] and not model.jnt_range[joint, 0] <= value <= model.jnt_range[joint, 1]:
            raise ValueError(f'default position for {name!r} is outside the MJCF joint range')
    for landmark in asset.profile.pose_landmarks.values():
        for name in (landmark.body_name, *landmark.occlusion_ancestors):
            if model.body_rootid[model.body(name).id] != binding.root_body_id:
                raise ValueError(f'landmark body {name!r} is not in the robot body tree')
