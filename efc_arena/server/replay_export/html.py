"""Bundle a recorded match and its viewer into one offline HTML file."""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import json
import re
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode


from efc_arena.core.robot.assets.appearance import MAX_PNG_BYTES, RIG_ID, TEXTURE_NAME, validate_png
from efc_arena.web.robot_assets import HISTORICAL_RIG_ID, legacy_rig, published_rigs

PACKAGE = Path(__file__).resolve().parents[2]
WEB = PACKAGE / "web"
MATCH = WEB / "match"
UI = WEB / "ui"
PITCH_MATERIALS = PACKAGE / "assets/pitch/materials"
VENDOR = MATCH / "vendor"
ENTRY_TAG = '<script type="module" src="/analysis.js"></script>'
MODULE_REFERENCE = re.compile(r"""(?:\bfrom\s+|\bimport\s*\(\s*)["']([^"'\r\n]+\.js)["']""")

BOOT = """(async () => {
  const byId = id => document.getElementById(id);
  const decode = text => Uint8Array.fromBase64 ? Uint8Array.fromBase64(text)
    : Uint8Array.from(atob(text), c => c.charCodeAt(0));
  const encode = bytes => bytes.toBase64 ? bytes.toBase64() : btoa(
    Array.from({length: Math.ceil(bytes.length / 8192)}, (_, i) =>
      String.fromCharCode(...bytes.subarray(i * 8192, (i + 1) * 8192))).join(""));
  const unzip = text => new Response(
    new Blob([decode(text)]).stream().pipeThrough(new DecompressionStream("gzip")));

  const archive = byId("offline-archive");
  window.analysisArchive = archive.textContent;
  window.readOfflineArchive = async () => {
    const unpacked = unzip(window.analysisArchive);
    const stride = Number(archive.dataset.stride);
    if (!stride) return unpacked.json();
    const packed = new Uint8Array(await unpacked.arrayBuffer());
    const size = new DataView(packed.buffer).getUint32(0, true);
    const data = JSON.parse(new TextDecoder().decode(packed.subarray(4, 4 + size)));
    const columns = packed.subarray(4 + size), ticks = columns.length / stride;
    const poses = new Uint8Array(columns.length);
    for (let byte = 0; byte < stride; byte++) {
      for (let tick = 0; tick < ticks; tick++) poses[tick * stride + byte] = columns[byte * ticks + tick];
    }
    let offset = 0;
    for (const frame of data.frames) {
      const end = offset + frame.motion;
      frame.motion = encode(poses.subarray(offset, end));
      offset = end;
    }
    return data;
  };
  window.analysisAssets.images["/turf.png"] = byId("turf").src;
  const modules = await unzip(byId("offline-modules").textContent).json();
  const urls = new Map();
  for (const [name, parts] of modules) {
    const source = parts.map((part, i) => i % 2 ? urls.get(part) : part).join("");
    urls.set(name, URL.createObjectURL(new Blob([source], {type: "text/javascript"})));
  }
  await import(urls.get("analysis.js"));
})().catch(error => {
  const status = document.getElementById("status");
  status.hidden = false;
  status.textContent = `无法载入回放查看器：${error.message}`;
});"""


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{b64(data)}"


def packed_modules() -> bytes:
    # Pack the resolved module graph in dependency order. The browser can give
    # each source a local URL and share a single copy of Three.js.
    aliases = {
        "/arena.js": UI / "arena.js",
        "/robot-rig.js": UI / "robot-rig.js",
        "/vendor/three/three.module.js": VENDOR / "three/build/three.module.js",
    }
    allowed = (MATCH, UI, WEB / "layers", WEB / "field-markings.js")
    modules: dict[str, list[str]] = {}
    visiting: set[str] = set()
    entry = MATCH / "analysis.js"
    archive_reader = """const bytes = bytes64(window.analysisArchive);
      recording = await readArchive(new Blob([bytes]));"""

    def visit(path: Path) -> str:
        key = path.name if path == entry else path.relative_to(PACKAGE.parent).as_posix()
        if key in modules:
            return key
        if key in visiting:
            raise ValueError(f"Circular offline module dependency: {key}")
        visiting.add(key)
        source = path.read_text(encoding="utf-8")
        if path == entry:
            if source.count(archive_reader) != 1:
                raise ValueError("Expected one embedded archive reader in the viewer")
            source = source.replace(archive_reader, "recording = await window.readOfflineArchive();")
        parts = []
        start = 0
        for match in MODULE_REFERENCE.finditer(source):
            spec = match[1]
            if spec in aliases:
                dependency = aliases[spec]
            elif spec.startswith(("./", "../")):
                dependency = (path.parent / spec).resolve()
            else:
                raise ValueError(f"Unbundled viewer module: {spec}")
            if not any(dependency.is_relative_to(directory) for directory in allowed):
                raise ValueError(f"Unbundled viewer module: {spec}")
            first, last = match.span(1)
            parts.extend([source[start:first], visit(dependency)])
            start = last
        parts.append(source[start:])
        modules[key] = parts
        visiting.remove(key)
        return key

    visit(entry)
    return gzip.compress(json.dumps(list(modules.items()), separators=(",", ":")).encode(), mtime=0)


def scene_assets(scene, recorded_rigs, recorded_textures=None) -> dict:
    images = {"/" + name: data_url("image/png", (PITCH_MATERIALS / name).read_bytes())
              for name in ("arena.png", "football.png")}
    assets = {"images": images}
    if not isinstance(scene, dict):
        return assets
    def add_textures(published, alias=None):
        images.update({url: data_url("image/png", data)
                       for url, data in published.texture_assets(alias=alias).items()})

    if "rigs" in scene:
        seats = scene["rigs"]
        if not isinstance(seats, dict) or any(
                not isinstance(value, str) or not RIG_ID.fullmatch(value) for value in seats.values()):
            raise ValueError("Invalid recorded rig assignments")
        rigs = {}
        installed = None
        recorded_rigs = recorded_rigs if isinstance(recorded_rigs, dict) else {}

        def installed_rig(rig_id):
            nonlocal installed
            if installed is None:
                installed = published_rigs(PACKAGE.parent)
            return installed.get(rig_id)

        for rig_id in dict.fromkeys(seats.values()):
            encoded = recorded_rigs.get(rig_id)
            if encoded is None:
                published = installed_rig(rig_id)
                if published is None:
                    raise ValueError(f"Missing model for recorded rig {rig_id!r}; use the completed analysis.json.gz "
                                     "or set EFC_ROBOT_ASSETS to the library with the recorded appearance")
                add_textures(published, rig_id)
                rigs[rig_id] = b64(published.model("full", alias=rig_id))
                continue
            try:
                if not base64.b64decode(encoded, validate=True).startswith(b"\x1f\x8b"):
                    raise ValueError("Not a gzip asset")
            except (binascii.Error, TypeError, ValueError) as error:
                raise ValueError(f"Invalid recorded rig: {rig_id!r}") from error
            rigs[rig_id] = encoded
            # Older archives embedded T2 geometry but fetched its four maps
            # separately, even when no T2 was in the active match.
            if rig_id == HISTORICAL_RIG_ID and (published := installed_rig(rig_id)):
                add_textures(published, rig_id)
        assets["rigs"] = rigs
        if isinstance(recorded_textures, dict):
            for url, encoded in recorded_textures.items():
                prefix, _, name = url.rpartition("/")
                if not prefix.startswith("/rig-textures/") or prefix.removeprefix("/rig-textures/") not in rigs:
                    continue
                try:
                    if (not TEXTURE_NAME.fullmatch(name) or not isinstance(encoded, str)
                            or len(encoded) > 4 * ((MAX_PNG_BYTES + 2) // 3)):
                        raise ValueError("Invalid texture path or size")
                    validate_png(base64.b64decode(encoded, validate=True))
                except (ValueError, binascii.Error) as error:
                    raise ValueError(f"Invalid recorded texture: {url!r}") from error
                images[url] = "data:image/png;base64," + encoded
    else:
        published = legacy_rig(published_rigs(PACKAGE.parent))
        if published is None:
            raise ValueError("The appearance package required for this legacy replay is not installed; "
                             "set EFC_ROBOT_ASSETS to its installation library")
        assets["rig"] = b64(published.model("full", alias=published.legacy_id))
        add_textures(published, published.legacy_id)
    return assets


def viewer_assets() -> dict[str, str]:
    return {
        "/layer-panel.css": data_url("text/css", (MATCH / "layer-panel.css").read_bytes()),
        "/analysis.css": data_url("text/css", (MATCH / "analysis.css").read_bytes()),
        "/score.css": data_url("text/css", (UI / "score.css").read_bytes()),
        "/mark.svg": data_url("image/svg+xml", (UI / "mark.svg").read_bytes()),
        "/turf.png": data_url("image/png", (PITCH_MATERIALS / "turf.png").read_bytes()),
        "/referee": "#",
    }


class OfflineViewer(HTMLParser):
    """Only rewrite references from our trusted template, never from the match data."""

    def __init__(self):
        super().__init__()
        self.page = (MATCH / "analysis.html").read_text(encoding="utf-8")
        if self.page.count(ENTRY_TAG) != 1:
            raise ValueError("Expected one analysis viewer entry point")
        self.page = self.page.replace(ENTRY_TAG, "<!-- offline-entry -->")
        self.assets = viewer_assets()

    def handle_starttag(self, tag, attrs):
        for key, url in attrs:
            if key not in ("href", "src"):
                continue
            if url.startswith("/icons/"):
                icon = MATCH / "vendor/lucide/icons" / Path(url).name
                self.assets[url] = data_url("image/svg+xml", icon.read_bytes())
            if url not in self.assets:
                raise ValueError(f"Unbundled viewer reference: {url}")
            original = self.get_starttag_text()
            self.page = self.page.replace(original, original.replace(url, self.assets[url]))

    def render(self, compressed: bytes, assets: dict, focus: tuple[str, float] | None = None, *,
               stride: int = 0) -> str:
        self.feed(self.page)
        self.close()
        # Base64 cannot close a script tag, even for attacker-controlled seat names.
        init = ""
        if focus:
            query = urlencode({"robot_id": focus[0], "t": focus[1]})
            init += f'window.analysisFocus="{query}";'
        # Rig IDs come from the archive; escape markup and parse as JSON data.
        encoded_assets = json.dumps(json.dumps(assets, separators=(",", ":"))).replace("<", "\\u003c")
        init += f'window.analysisAssets=JSON.parse({encoded_assets});'
        # The opaque sandbox inherits this CSP. Trust only the viewer's fixed
        # bootstrap here; no archive-supplied script gets a page script hash.
        client = (WEB / "layers/client.js").read_text(encoding="utf-8")
        bootstrap = re.search(r"const FRAME_SCRIPT = String\.raw`([^`]*)`;", client)
        if not bootstrap:
            raise ValueError("Missing analysis sandbox bootstrap")
        hashes = " ".join(f"'sha256-{b64(hashlib.sha256(text.encode()).digest())}'"
                          for text in (init, BOOT, bootstrap[1]))
        policy = (
            "default-src 'none'; base-uri 'none'; form-action 'none'; "
            "img-src data:; style-src data: 'unsafe-inline'; connect-src data: blob:; "
            f"worker-src blob:; script-src blob: {hashes}"
        )
        head = f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
        for group in ("three", "lucide"):
            head += f'\n<!-- {(VENDOR / group / "LICENSE").read_text(encoding="utf-8")} -->'
        scripts = (
            f'<script type="application/octet-stream" id="offline-archive" data-stride="{stride}">'
            f'{b64(compressed)}</script>\n'
            f'<script type="application/octet-stream" id="offline-modules">{b64(packed_modules())}</script>\n'
            f'<script>{init}</script>\n<script>{BOOT}</script>'
        )
        return self.page.replace("<head>", f"<head>\n  {head}", 1).replace(
            "<!-- offline-entry -->", scripts, 1,
        )


def pack_motion(data: dict) -> tuple[bytes, int] | None:
    # The recorder stores little-endian float32 poses at the physics cadence.
    # Put each byte of the same pose component in its own column so deflate
    # sees repeated values across ticks. The viewer gets the original bytes back.
    scene = data.get("scene")
    seats = scene.get("robot_ids", scene.get("seats")) if isinstance(scene, dict) else None
    if not isinstance(seats, list) or not seats:
        return None
    if "pose_widths" in scene:
        widths = scene["pose_widths"]
        if not isinstance(widths, dict) or any(not isinstance(seat, str) for seat in seats):
            return None
        widths = [widths.get(seat) for seat in seats]
        if any(type(width) is not int or width < 7 for width in widths):
            return None
        width = sum(widths)
    else:
        width = len(seats) * 38  # Legacy T2: free root and 31 joints.
    stride = (width + 7) * 4
    lengths = []
    rows = bytearray()
    for frame in data["frames"]:
        motion = frame.get("motion")
        if not isinstance(motion, str):
            return None
        try:
            block = base64.b64decode(motion, validate=True)
        except (binascii.Error, ValueError):
            return None
        if not block or len(block) % stride or b64(block) != motion:
            return None
        rows.extend(block)
        lengths.append(len(block))
    packed = dict(data, frames=[dict(frame, motion=size) for frame, size in zip(data["frames"], lengths)])
    header = json.dumps(packed, ensure_ascii=True, separators=(",", ":")).encode()
    columns = b"".join(rows[byte::stride] for byte in range(stride))
    return gzip.compress(len(header).to_bytes(4, "little") + header + columns, mtime=0), stride


def export_html(archive: Path, output: Path, *, focus: tuple[str, float] | None = None,
                include_debug_telemetry: bool = False, analysis_project: Path | None = None) -> None:
    """Render an Arena archive as standalone HTML, replacing the output atomically."""
    if archive.resolve() == output.resolve():
        raise ValueError("Choose an HTML output separate from the source archive")
    compressed = archive.read_bytes()
    data = json.loads(gzip.decompress(compressed))
    if (not isinstance(data, dict) or data.get("version") != 1
            or not isinstance(data.get("frames"), list) or not data["frames"]):
        raise ValueError("Expected a non-empty version 1 match replay")
    teams, numbers, field = (data.get(key) for key in ("teams", "numbers", "field"))
    if (not isinstance(teams, dict) or not teams or not isinstance(numbers, dict)
            or not teams.keys() <= numbers.keys() or not isinstance(field, dict)
            or not field.get("length") or not field.get("width")):
        raise ValueError("Missing replay field or roster")
    if analysis_project is not None:
        from efc_arena.server.analysis_assets import load_analysis_project
        # Preview the author's defaults. Never feed another project's profiles
        # or parameter overrides to replacement code.
        data["analysis_plugin"] = json.loads(load_analysis_project(analysis_project).payload)
    repack = analysis_project is not None or "rig_assets" in data or "rig_textures" in data
    if not include_debug_telemetry:
        for key in data.keys() - {"version", "field", "teams", "numbers", "scene", "frames",
                                  "analysis_plugin", "rig_assets", "rig_textures"}:
            del data[key]
            repack = True
    assets = scene_assets(data.get("scene"), data.pop("rig_assets", None), data.pop("rig_textures", None))
    for index, frame in enumerate(data["frames"]):
        if (not isinstance(frame, dict) or not isinstance(frame.get("t"), (int, float))
                or not isinstance(frame.get("generation"), int)
                or not isinstance(frame.get("score"), list) or len(frame["score"]) != 2
                or not isinstance(frame.get("players"), dict) or frame["players"].keys() != teams.keys()):
            raise ValueError(f"Missing time, score or players in frame {index}")
        for seat in teams:
            player = frame["players"].get(seat)
            if (not isinstance(player, dict) or not isinstance(player.get("pose"), list)
                    or len(player["pose"]) != 3):
                raise ValueError(f"Missing player pose in frame {index}")
        if not include_debug_telemetry:
            # Only competition facts flow to the spectator file. Opting in to
            # private review keeps the original records, including old formats.
            for key in frame.keys() - {"t", "sim_time_s", "generation", "score", "half", "blue_defends",
                                       "clock_s", "ball_touches", "ball", "players", "motion"}:
                del frame[key]
                repack = True
            for player in frame["players"].values():
                for key in player.keys() - {"pose", "upright", "can_act"}:
                    del player[key]
                    repack = True
    if repack:
        compressed = gzip.compress(json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode(), mtime=0)
    stride = 0
    packed_motion = pack_motion(data)
    if packed_motion is not None and len(packed_motion[0]) < len(compressed):
        compressed, stride = packed_motion
    del data
    page = OfflineViewer().render(compressed, assets, focus, stride=stride)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Replace only a completed file. Never truncate a hard link to the source,
    # or reuse the permissions of a previous export for private observations.
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory) / "replay.html"
        staged.touch(mode=0o600 if include_debug_telemetry else 0o666, exist_ok=False)
        staged.write_text(page, encoding="utf-8")
        staged.replace(output)
