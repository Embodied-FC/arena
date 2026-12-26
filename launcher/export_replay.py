"""Export one recorded Arena match using the official offline player."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import math
from pathlib import Path
import sys
import tempfile
import zlib


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='run directory, replay directory, analysis.json.gz or standalone HTML for video')
    parser.add_argument('--html', type=Path, help='standalone offline player (.html)')
    parser.add_argument('--replace-html', action='store_true', help='atomically replace an existing HTML output')
    parser.add_argument('--trajectory', type=Path, help='ball and player tracks (.csv or .json)')
    parser.add_argument('--video', type=Path, help='record the Arena 3D player (.mp4)')
    parser.add_argument('--include-debug-telemetry', action='store_true', help='retain private observations and telemetry in HTML')
    parser.add_argument('--analysis-project', type=Path, help='preview a built analysis project in HTML')
    parser.add_argument('--start', type=float, help='video start in simulation seconds')
    parser.add_argument('--end', type=float, help='video end in simulation seconds')
    parser.add_argument('--fps', type=int)
    args = parser.parse_args()
    source = args.source
    if source.is_dir():
        source = next((p for p in (source / 'analysis.json.gz', source / 'replay/analysis.json.gz',
                                   source / 'match/analysis.json.gz')
                       if p.is_file()), source)
    source_is_html = source.suffix.lower() in ('.html', '.htm')
    if source_is_html:
        if not source.is_file():
            parser.error(f'Missing standalone replay HTML: {source}')
        if not args.video or args.html or args.trajectory:
            parser.error('A standalone HTML input supports only --video output')
    elif not source.is_file():
        parser.error('Missing analysis.json.gz; enable record_analysis and finish recording first.')
    if not any((args.html, args.video, args.trajectory)):
        args.html = source.parent / 'replay.html'
    if args.include_debug_telemetry and not args.html:
        parser.error('--include-debug-telemetry requires HTML output')
    if args.analysis_project and not args.html:
        parser.error('--analysis-project requires HTML output')
    if args.replace_html and not args.html:
        parser.error('--replace-html requires HTML output')
    if not args.video and any(v is not None for v in (args.start, args.end, args.fps)):
        parser.error('--start, --end and --fps apply only to --video')
    args.start = 0.0 if args.start is None else args.start
    args.fps = 30 if args.fps is None else args.fps
    if not (math.isfinite(args.start) and args.start >= 0 and 1 <= args.fps <= 120) or (
            args.end is not None and not (math.isfinite(args.end) and args.end > args.start)):
        parser.error('Expected 0 <= start < end and 1 <= fps <= 120')
    outputs = ((args.html, ('.html',), args.replace_html),
               (args.video, ('.mp4',), False),
               (args.trajectory, ('.csv', '.json'), False))
    try:
        for path, extensions, replace in outputs:
            if not path:
                continue
            if path.resolve() == source.resolve():
                parser.error(f'Choose an output separate from the source: {path}')
            if path.suffix.lower() not in extensions:
                parser.error(f'{path}: expected {" or ".join(extensions)}')
            if (path.exists() or path.is_symlink()) and not (replace and path.is_file()):
                parser.error(f'Choose a new output path; already exists: {path}')
        if args.trajectory:
            from efc_arena.server.replay_export.trajectory import export_trajectory

            export_trajectory(source, args.trajectory)
            print(args.trajectory)
        if args.html or args.video:
            with ExitStack() as stack:
                page = source
                if not source_is_html:
                    from efc_arena.server.replay_export.html import export_html

                    page = args.html or Path(stack.enter_context(tempfile.TemporaryDirectory())) / 'player.html'
                    export_html(source, page, include_debug_telemetry=args.include_debug_telemetry,
                                analysis_project=args.analysis_project)
                    if args.html:
                        print(page, flush=True)
                if args.video:
                    from efc_arena.server.replay_export.video import export_video

                    export_video(page, args.video, start=args.start, end=args.end, fps=args.fps)
                    print(args.video)
    except (EOFError, zlib.error, ImportError, OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    main()
