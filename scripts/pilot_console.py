#!/usr/bin/env python3
"""Run the workbench with an optional YAML match preset.

Start it, open the printed URL, pick a seat and take it over.  This script only
parses arguments and runs the loop; the composition lives in ``workbench.app``.

Usage::

    python scripts/pilot_console.py                 # open the printed URL
    python scripts/pilot_console.py --ai red        # red seat chases automatically
    python scripts/pilot_console.py --exit-after 2  # smoke run
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")


AI_MODES = ("none", "red", "all")
PITCHES = ("none", "compact", "stadium", "beijing2026", "fifa")
RENDERERS = ("auto", "three", "filament")
PRESET_FIELDS = {
    "ai": (str, AI_MODES),
    "robot": (str, ()),
    "seats": (int, ()),
    "enable_3d": (bool, ()),
    "renderer": (str, RENDERERS),
    "duration": (int, ()),
    "pitch": (str, PITCHES),
    "wait_for_pilot": (bool, ()),
    "team_radio": (bool, ()),
    "blue_policy": (str, ()),
    "red_policy": (str, ()),
    "record_analysis": (bool, ()),
    "kickoff_formation": (bool, ()),
    "quick_game": (bool, ()),
    "official_gc": (bool, ()),
}


def _load_preset(path: Path) -> dict:
    import yaml

    try:
        settings = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(settings, dict):
        raise ValueError("expected a mapping of match settings")
    for key, value in settings.items():
        if key not in PRESET_FIELDS:
            raise ValueError(f"unknown match setting {key!r}")
        value_type, choices = PRESET_FIELDS[key]
        if type(value) is not value_type:
            raise ValueError(f"{key}: expected {value_type.__name__}")
        if choices and value not in choices:
            raise ValueError(f"{key}: expected one of {', '.join(choices)}")
    return settings


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    preset = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    preset.add_argument("--config", type=Path, help="YAML match preset; explicit flags override it")
    parser = argparse.ArgumentParser(
        parents=[preset], description="EFC Arena match workbench", allow_abbrev=False,
    )
    parser.set_defaults(quick_game=False)
    parser.add_argument("--official-gc", action=argparse.BooleanOptionalAction, default=False,
                        help="use the official GameController and start in referee-controlled INITIAL")
    parser.add_argument("--gc-bin", type=Path, default=None,
                        help="path to the arena-gc binary (default: gc/target/release/arena-gc)")
    parser.add_argument("--port", type=int, default=0, help="console HTTP port (0 = pick one)")
    parser.add_argument("--ai", choices=AI_MODES, default="none")
    parser.add_argument("--blue-policy", default="", metavar="MODULE:FACTORY",
                        help="external seat pilot factory for blue (empty disables)")
    parser.add_argument("--red-policy", default="", metavar="MODULE:FACTORY",
                        help="external seat pilot factory for red (empty disables)")
    parser.add_argument("--team-radio", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--record-analysis", action=argparse.BooleanOptionalAction, default=False,
                        help="collect private pre-step replay and any pilot decision annotations")
    parser.add_argument("--kickoff-formation", action=argparse.BooleanOptionalAction, default=False,
                        help="use the five-seat center kickoff formation on the stadium pitch")
    parser.add_argument("--robot", default="t2", help="robot plugin alias or profile key")
    parser.add_argument("--seats", type=int, default=2, help="seats per team (2, 5 or 11)")
    parser.add_argument("--duration", type=int, default=600, help="playing time in simulation seconds")
    parser.add_argument("--renderer", choices=RENDERERS, default="auto",
                        help="3D backend (auto: Three.js for T2, Filament for other models)")
    parser.add_argument("--record", type=Path, default=None)
    parser.add_argument("--no-record", action="store_true", help="do not write a match bundle")
    parser.add_argument("--exit-after", type=float, default=None, help="stop after N seconds (smoke)")
    parser.add_argument(
        "--wait-for-pilot", action=argparse.BooleanOptionalAction, default=False,
        help="kick off on the first external seat claim",
    )
    parser.add_argument(
        "--3d", dest="enable_3d", action=argparse.BooleanOptionalAction, default=False,
        help="enable or disable the player 3D view",
    )
    parser.add_argument(
        "--pitch", choices=PITCHES, default="none",
        help="dress the pitch with assets/pitch (stadium/beijing2026 = 22x14m, fifa = 105x68m)",
    )
    parser.add_argument("--no-spectator", action="store_true", help="do not start the read-only spectator stream")
    selected, _ = preset.parse_known_args(argv)
    if selected.config is not None:
        try:
            parser.set_defaults(**_load_preset(selected.config))
        except (OSError, ValueError) as exc:
            parser.error(f"{selected.config}: {exc}")
    args = parser.parse_args(argv)
    if args.seats < 1:
        parser.error("--seats must be positive")
    if args.duration < 1:
        parser.error("--duration must be positive")
    if args.kickoff_formation and (args.seats, args.pitch) != (5, "stadium"):
        parser.error("--kickoff-formation requires --seats 5 --pitch stadium")
    if args.gc_bin is not None and not args.official_gc:
        parser.error("--gc-bin requires --official-gc")
    if args.official_gc and (args.quick_game or args.wait_for_pilot):
        parser.error("--official-gc cannot be used with Quick Game or --wait-for-pilot")
    return args


def main() -> int:
    args = parse_args()
    quick_game = args.quick_game

    from robots import discover
    from workbench import Workbench, WorkbenchConfig
    from workbench.app import QUICK_GAME_SEATS, seats_for_match
    from workbench.official_gc import DEFAULT_GC_BINARY, OfficialGCUnavailable
    from workbench.team_plugins import load_pilot_factory

    try:
        if quick_game and (
            args.seats != 2 or args.ai != "none" or args.pitch != "stadium" or
            not args.enable_3d or args.renderer not in ("auto", "three") or args.kickoff_formation
        ):
            raise ValueError("quick game requires the built-in 2v2 roster and Three.js stadium")
        policies = {team: load_pilot_factory(spec)
                    for team, spec in ((1, args.blue_policy), (2, args.red_policy)) if spec}
        asset = discover(ROOT).get(args.robot)
        record_dir = None
        if not args.no_record:
            record_dir = args.record or (
                ROOT / "logs" / f"pilot_console_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
            )
        seats = (QUICK_GAME_SEATS if quick_game else
                 seats_for_match(args.seats, ai=args.ai, pitch=args.pitch, kickoff_formation=args.kickoff_formation))
        workbench = Workbench(
            asset,
            WorkbenchConfig(
                seats=seats, record=record_dir, port=args.port, pitch=args.pitch,
                ball_position=(0.0, 0.0, 0.11) if args.kickoff_formation or quick_game else None,
                wait_for_pilot=args.wait_for_pilot, duration_s=args.duration, team_radio=args.team_radio,
                team_policies=policies, record_analysis=args.record_analysis, quick_game=quick_game,
                official_gc=args.official_gc, gc_binary=args.gc_bin or DEFAULT_GC_BINARY,
            ),
        )
    except (ValueError, OfficialGCUnavailable) as exc:
        print(f"cannot start workbench: {exc}", file=sys.stderr)
        return 2
    if args.enable_3d:
        renderer = args.renderer
        if renderer == "auto":
            renderer = "three" if asset.family == "t2" else "filament"
        workbench.enable_player_3d(renderer)
    url = workbench.start()
    print(f"console      {url}")
    print(f"player WS    {workbench.console.ws_url}")
    if not args.no_spectator:
        print(f"spectator    {workbench.start_spectator()}api/spectator/state")
    print(f"3d watch     {url}watch")
    if workbench.official_gc is not None:
        print(f"referee      {workbench.console.official_gc_url}")
    elif workbench.config.referee_controls:
        print(f"referee      {workbench.console.referee_url}")
    print(f"record       {record_dir}")
    print(f"ai           {'chase (3 seats)' if quick_game else args.ai}")
    print(f"seats        {len(workbench.seats)} ({args.seats} per team)")

    stop = threading.Event()
    failed = threading.Event()

    def loop() -> None:
        try:
            while not stop.is_set():
                tick_started = time.monotonic()
                workbench.tick()
                stop.wait(max(0, workbench.dt_s - (time.monotonic() - tick_started)))
        except Exception:
            logging.exception("workbench match loop failed")
            failed.set()
            stop.set()

    thread = threading.Thread(target=loop, name="match-loop", daemon=True)
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    thread.start()
    started = time.time()
    try:
        stop.wait(None if args.exit_after is None else max(0.2, args.exit_after))
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        thread.join(timeout=5.0)
        workbench.stop()

    print(
        f"console {'failed' if failed.is_set() else 'ok'}: frames={workbench.runner.frame_count} "
        f"score={list(workbench.engine.score)} wall_s={time.time() - started:.2f}"
    )
    return int(failed.is_set())


if __name__ == "__main__":
    raise SystemExit(main())
