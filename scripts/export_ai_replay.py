#!/usr/bin/env python3
"""Bundle a referee analysis.json.gz and the Workbench viewer into one offline HTML file."""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import re
import zlib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode


ROOT = Path(__file__).resolve().parents[1]
MATCH = ROOT / "workbench/match"
UI = ROOT / "workbench/ui"
VENDOR = MATCH / "vendor"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{b64(data)}"


def scene_imports() -> str:
    # A data URL cannot resolve a relative import. Map the small, fixed module
    # graph once so Arena and the overlay share one copy of Three.js.
    files = {
        "./analysis-3d.js": MATCH / "analysis-3d.js",
        "./analysis-field.js": MATCH / "analysis-field.js",
        "./analysis-heat.js": MATCH / "analysis-heat.js",
        "/arena.js": UI / "arena.js",
        "./stadium.js": UI / "stadium.js",
        "./tactical-turf.js": UI / "tactical-turf.js",
        "./timeline.js": UI / "timeline.js",
        "/vendor/three/three.module.js": VENDOR / "three/build/three.module.js",
        "./three.core.js": VENDOR / "three/build/three.core.js",
    }
    # Only include the model dependencies used by archived replays, not the
    # live worker or controls. Relative imports cannot resolve from data URLs.
    tactics = ROOT / "workbench/tactics"
    pending = [MATCH / "analysis-heat.js", MATCH / "analysis-field.js"]
    while pending:
        path = pending.pop()
        for spec in re.findall(r"""from\s+["']([^"']+\.js)["']""", path.read_text(encoding="utf-8")):
            if spec in files:
                continue
            dependency = (ROOT / "workbench" / spec.lstrip("/") if spec.startswith("/")
                          else path.parent / spec).resolve()
            if not dependency.is_relative_to(tactics):
                raise ValueError(f"Unexpected heat model dependency: {spec}")
            files[spec] = dependency
            pending.append(dependency)
    imports = {}
    for path in files.values():
        source = path.read_text(encoding="utf-8")
        for dependency, file in files.items():
            for quote in ('"', "'"):
                source = source.replace(f"from {quote}{dependency}{quote}", f'from "{file.name}"')
        imports[path.name] = data_url("text/javascript", source.encode())
    return json.dumps({"imports": imports}, separators=(",", ":"))


def scene_assets() -> str:
    assets = ROOT / "assets"
    images = {"/" + name: data_url("image/png", (assets / "pitch" / name).read_bytes())
              for name in ("arena.png", "football.png")}
    for name in ("head", "head_orm", "torso", "torso_orm"):
        images[f"/t2/{name}.png"] = data_url("image/png", (assets / "t2" / f"{name}.png").read_bytes())
    return json.dumps({"images": images, "rig": b64((assets / "t2/game-full.json.gz").read_bytes())})


def viewer_assets() -> dict[str, str]:
    module = (MATCH / "analysis.js").read_text(encoding="utf-8")
    dependency = '"./analysis-field.js"'
    if module.count(dependency) != 1:
        raise ValueError("Expected one import of analysis-field.js in the viewer")
    module = module.replace(dependency, '"analysis-field.js"')
    module = module.replace('"./analysis-heat.js"', '"analysis-heat.js"')
    module = module.replace('import("./analysis-3d.js")', 'import("analysis-3d.js")')
    return {
        "/analysis.js": data_url("text/javascript", module.encode()),
        "/analysis.css": data_url("text/css", (MATCH / "analysis.css").read_bytes()),
        "/score.css": data_url("text/css", (UI / "score.css").read_bytes()),
        "/mark.svg": data_url("image/svg+xml", (UI / "mark.svg").read_bytes()),
        "/turf.png": data_url("image/png", (ROOT / "assets/pitch/turf.png").read_bytes()),
        "/referee": "#",
    }


class OfflineViewer(HTMLParser):
    """Only rewrite references from our trusted template, never from the match data."""

    def __init__(self):
        super().__init__()
        self.page = (MATCH / "analysis.html").read_text(encoding="utf-8")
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

    def render(self, compressed: bytes, study=None, focus: tuple[str, float] | None = None) -> str:
        self.feed(self.page)
        self.close()
        # Base64 cannot close a script tag, even for attacker-controlled seat names.
        init = f'window.analysisArchive = "{b64(compressed)}";'
        if focus:
            query = urlencode({"seat": focus[0], "t": focus[1]})
            init += f'window.analysisFocus="{query}";'
        if study:
            encoded = b64(json.dumps(study, allow_nan=False).encode())
            init += f'window.touchStudy=JSON.parse(atob("{encoded}"));'
        init += f'window.analysisAssets={scene_assets()};'
        init += 'window.analysisAssets.images["/turf.png"]=document.getElementById("turf").src;'
        imports = scene_imports()
        hashes = " ".join(f"'sha256-{b64(hashlib.sha256(text.encode()).digest())}'" for text in (init, imports))
        policy = (
            "default-src 'none'; base-uri 'none'; form-action 'none'; "
            "img-src data:; style-src data: 'unsafe-inline'; connect-src data: blob:; "
            f"script-src data: {hashes}"
        )
        head = f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
        for group in ("three", "lucide"):
            head += f'\n<!-- {(VENDOR / group / "LICENSE").read_text(encoding="utf-8")} -->'
        head += f'\n<script type="importmap">{imports}</script>'
        return self.page.replace("<head>", f"<head>\n  {head}", 1).replace(
            '<script type="module"', f'<script>{init}</script>\n  <script type="module"', 1,
        )


def export(archive: Path, output: Path, touch_study: Path | None = None, *,
           focus: tuple[str, float] | None = None) -> None:
    if archive.resolve() == output.resolve():
        raise ValueError("Choose an HTML output separate from the source archive")
    compressed = archive.read_bytes()
    study = None
    if touch_study:
        if touch_study.resolve() == output.resolve():
            raise ValueError("Choose an HTML output separate from the touch study")
        study = json.loads(touch_study.read_text(encoding="utf-8"))
        if not isinstance(study, dict) or study.get("archive_sha256") != hashlib.sha256(compressed).hexdigest():
            raise ValueError("Touch study belongs to a different replay")
    data = json.loads(gzip.decompress(compressed))
    if (not isinstance(data, dict) or data.get("version") != 1
            or not isinstance(data.get("frames"), list) or not data["frames"]):
        raise ValueError("Expected a non-empty version 1 decision replay")
    teams, numbers, field = (data.get(key) for key in ("teams", "numbers", "field"))
    if (not isinstance(teams, dict) or not teams or not isinstance(numbers, dict)
            or not teams.keys() <= numbers.keys() or not isinstance(field, dict)
            or not field.get("length") or not field.get("width")):
        raise ValueError("Missing replay field or roster")
    for index, frame in enumerate(data["frames"]):
        if (not isinstance(frame, dict) or not isinstance(frame.get("t"), (int, float))
                or not isinstance(frame.get("generation"), int)
                or not isinstance(frame.get("score"), list) or len(frame["score"]) != 2
                or not isinstance(frame.get("players"), dict)):
            raise ValueError(f"Missing time, score or players in frame {index}")
        for seat in teams:
            player = frame["players"].get(seat)
            if (not isinstance(player, dict) or not all(isinstance(player.get(k), list)
                                                       for k in ("pose", "vision", "visible"))
                    or len(player["pose"]) != 3):
                raise ValueError(f"Missing player observation in frame {index}")
            decision = player.get("decision")
            if decision is not None and (not isinstance(decision, dict)
                                         or not isinstance(decision.get("candidates"), list)):
                raise ValueError(f"Missing decision candidates in frame {index}")
    del data
    page = OfflineViewer().render(compressed, study, focus)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="path to replay/analysis.json.gz")
    parser.add_argument("--output", type=Path, required=True, help="standalone HTML destination")
    parser.add_argument("--touch-study", type=Path, help="optional next-touch predictions for this archive")
    args = parser.parse_args()
    try:
        export(args.archive, args.output, args.touch_study)
    except (OSError, ValueError, EOFError, zlib.error) as error:
        parser.error(str(error))
    print(args.output)


if __name__ == "__main__":
    main()
