"""Command-line interface for mod-export-no-reencode."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .aup import AudacityProjectInfo, ProjectParseError, load_project
from .bitstream import linear_gain_to_db
from .discover import MediaDiscoveryError, discover_media_file
from .ffmpeg import (
    FFmpegError,
    export_concat,
    export_split,
    map_project_tags,
    probe_media,
)
from .pipe import PipeError, load_live_project
from .planner import PlanningError, build_export_plan


def _fmt_time(seconds: float) -> str:
    sign = "-" if seconds < 0 else ""
    total_ms = round(abs(seconds) * 1000)
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    if h > 0:
        return f"{sign}{h:02d}:{m:02d}:{s:02d}.{ms:03d}"
    return f"{sign}{m:02d}:{s:02d}.{ms:03d}"


def _print_inspection(project: AudacityProjectInfo) -> None:
    print(f"File: {project.path} ({project.source_kind})")
    if project.audacity_version:
        print(f"Audacity version: {project.audacity_version}")
    if project.project_rate:
        print(f"Project rate: {project.project_rate:g} Hz")
    if project.used_autosave:
        print("Document source: autosave")
    elif project.has_autosave:
        print("Document source: project (note: non-empty autosave also present)")
    if project.master_active_effects:
        print(f"Master active effects: {', '.join(project.master_active_effects)}")

    if project.wave_tracks:
        print(f"\nWave tracks ({len(project.wave_tracks)}):")
        for track in project.wave_tracks:
            flags: list[str] = [f"{track.channels}ch", f"{track.rate:g}Hz"]
            if track.mute:
                flags.append("MUTED")
            if track.solo:
                flags.append("SOLO")
            if abs(track.gain - 1.0) > 1e-4:
                flags.append(f"gain={track.gain:.3f}")
            if abs(track.pan) > 1e-4:
                flags.append(f"pan={track.pan:.3f}")
            if track.active_effects:
                flags.append(f"effects={len(track.active_effects)}")
            print(f"  [{track.index}] {track.name!r} ({', '.join(flags)})")
            for idx, clip in enumerate(track.clips, start=1):
                if clip.has_sequence_info:
                    detail = (
                        f"(seq={clip.sequence_duration:.3f}s, "
                        f"trimL={clip.trim_left:.3f}s, trimR={clip.trim_right:.3f}s)"
                    )
                else:
                    detail = "(live timeline bounds)"
                print(
                    f"      clip {idx}: {clip.name!r} "
                    f"source=[{_fmt_time(clip.source_start)} .. {_fmt_time(clip.source_end)}] "
                    f"timeline=[{_fmt_time(clip.play_start)} .. {_fmt_time(clip.play_end)}] "
                    f"{detail}"
                )

    if project.label_tracks:
        print(f"\nLabel tracks ({len(project.label_tracks)}):")
        for ltrack in project.label_tracks:
            print(f"  [{ltrack.index}] {ltrack.name!r} ({len(ltrack.labels)} label(s))")
            for idx, lbl in enumerate(ltrack.labels, start=1):
                kind = "point" if lbl.is_point else "region"
                title = f" {lbl.title!r}" if lbl.title else ""
                print(
                    f"      label {idx} ({kind}): "
                    f"[{_fmt_time(lbl.start)} .. {_fmt_time(lbl.end)}]{title}"
                )

    if project.tags:
        print(f"\nMetadata tags ({len(project.tags)}):")
        for key, value in project.tags.items():
            print(f"  {key} = {value}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mod-export-no-reencode",
        description=(
            "Export cuts/splits from an Audacity project (.aup3/.aup4/.aup), exported "
            "label file (.txt), or live Audacity 3 session (--live) using FFmpeg stream copy "
            "(-c copy) without re-encoding. Automatically detects the original media file "
            "from Audacity's RecentFiles / config when omitted."
        ),
    )
    parser.add_argument(
        "project",
        type=Path,
        nargs="?",
        help=(
            "Path to Audacity project (.aup3, .aup4, .aup) or exported labels (.txt). "
            "Omit when using --live."
        ),
    )
    parser.add_argument(
        "media",
        type=Path,
        nargs="?",
        help=(
            "Path to the original compressed audio/video file. If omitted, automatically "
            "detected from Audacity's RecentFiles, config directories, and running process."
        ),
    )
    parser.add_argument(
        "-i",
        "--media",
        dest="media_opt",
        type=Path,
        help="Explicitly specify the original media file (useful with --live).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Read tracks, clips, labels, and RecentFiles directly from a running Audacity 3 via mod-script-pipe.",
    )
    parser.add_argument(
        "--audacity-cfg",
        type=Path,
        help="Path to Audacity's audacity.cfg for original-file auto-detection.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help=(
            "Output file path (default: <media_stem>_no_reencode<ext>), or output directory "
            "when --split is used (default: <media_stem>_splits/)."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "clips", "labels"),
        default="auto",
        help="Source of cut intervals: wave clips, label track, or auto-detect (default: auto).",
    )
    parser.add_argument(
        "--track",
        help="Wave track 0-based index or name (used in clips mode).",
    )
    parser.add_argument(
        "--label-track",
        help="Label track 0-based index or name (used in labels mode).",
    )
    parser.add_argument(
        "--invert",
        action="store_true",
        help="Treat clips/labels as regions to REMOVE and keep everything else.",
    )
    parser.add_argument(
        "--split",
        action="store_true",
        help="Export each segment as a separate file instead of concatenating into one file.",
    )
    parser.add_argument(
        "--collapse-gaps",
        action="store_true",
        help="Join clips back-to-back instead of preserving timeline gaps as silence.",
    )
    parser.add_argument(
        "--autosave",
        action="store_true",
        help="Read the .aup3/.aup4 autosave table (for unsaved changes in an open project).",
    )
    parser.add_argument(
        "--apply-project-tags",
        action="store_true",
        help="Overlay metadata tags stored in the Audacity project onto the output file(s).",
    )
    parser.add_argument(
        "--chapters",
        action="store_true",
        help="Embed labels from the Label Track as native chapter markers (MP3/M4A/Opus/Ogg/FLAC).",
    )
    parser.add_argument(
        "--gain-db",
        type=float,
        default=0.0,
        help=(
            "Additional lossless gain adjustment in dB "
            "(Opus output_gain, MP3 1.5 dB global_gain, or ReplayGain tag)."
        ),
    )
    parser.add_argument(
        "--no-gain",
        action="store_true",
        help="Ignore Audacity track volume and clip envelopes during stream-copy export.",
    )

    stream_group = parser.add_mutually_exclusive_group()
    stream_group.add_argument(
        "--audio-only",
        action="store_true",
        help="Map only audio streams (-map 0:a), even if the input contains video.",
    )
    stream_group.add_argument(
        "--all-streams",
        action="store_true",
        help="Map all streams (-map 0), including subtitles and attached cover art.",
    )

    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Print parsed tracks, clips, labels, and tags from the project and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the cut plan and FFmpeg commands without running FFmpeg.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Abort if any warning is detected (e.g. destructive edits, active effects, gain != 1).",
    )
    parser.add_argument(
        "-y",
        "--overwrite",
        action="store_true",
        help="Overwrite existing output file(s).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print FFmpeg commands as they run.",
    )
    parser.add_argument(
        "--ffmpeg",
        default="ffmpeg",
        help="Path to ffmpeg executable (default: ffmpeg).",
    )
    parser.add_argument(
        "--ffprobe",
        default="ffprobe",
        help="Path to ffprobe executable (default: ffprobe).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.live and args.project is not None:
        parser.error(
            "cannot combine --live with a positional project path (use -i/--media to pass a media file)"
        )
    if not args.live and args.project is None:
        parser.error(
            "provide a project/labels file path, or pass --live for a running Audacity 3 session"
        )
    if args.media is not None and args.media_opt is not None:
        parser.error("specify the media file either positionally or with -i/--media, not both")

    extra_recent_files: list[Path] = []
    extra_dirs: list[Path] = []

    try:
        if args.live:
            project, extra_recent_files, extra_dirs = load_live_project()
        else:
            assert args.project is not None
            project = load_project(args.project, use_autosave=args.autosave)
    except (FileNotFoundError, ProjectParseError, PipeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    media_path: Path | None = args.media_opt or args.media
    discovered_reason: str | None = None

    if args.inspect:
        _print_inspection(project)
        if media_path is None:
            try:
                found = discover_media_file(
                    project,
                    extra_recent_files=extra_recent_files,
                    extra_dirs=extra_dirs,
                    audacity_cfg=args.audacity_cfg,
                    ffprobe_bin=args.ffprobe,
                )
                print(f"\nAuto-detected media: {found.path} ({found.reason})")
            except MediaDiscoveryError:
                pass
            return 0
        print()

    if media_path is None:
        try:
            found = discover_media_file(
                project,
                extra_recent_files=extra_recent_files,
                extra_dirs=extra_dirs,
                audacity_cfg=args.audacity_cfg,
                ffprobe_bin=args.ffprobe,
            )
            media_path = found.path
            discovered_reason = found.reason
        except MediaDiscoveryError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    try:
        media_info = probe_media(media_path, ffprobe_bin=args.ffprobe)
    except (FileNotFoundError, FFmpegError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    stream_selection = "auto"
    if args.audio_only:
        stream_selection = "audio"
    elif args.all_streams:
        stream_selection = "all"

    primary_audio_codec = media_info.primary_audio_codec
    is_vorbis = primary_audio_codec == "vorbis"

    preserve_gaps = (
        not args.split
        and not args.collapse_gaps
        and not is_vorbis
        and not (bool(media_info.video_streams) and stream_selection != "audio")
    )
    apply_gain = not args.no_gain

    try:
        plan = build_export_plan(
            project,
            media_duration=media_info.duration,
            mode=args.mode,
            track=args.track,
            label_track=args.label_track,
            invert=args.invert,
            preserve_gaps=preserve_gaps,
            codec=primary_audio_codec,
            apply_gain=apply_gain,
            include_chapters=args.chapters and not args.split,
        )
    except PlanningError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    track_gain_db = (
        linear_gain_to_db(plan.track_gain)
        if (apply_gain and abs(plan.track_gain - 1.0) > 1e-4)
        else 0.0
    )
    total_gain_db = track_gain_db + float(args.gain_db)

    if is_vorbis and not args.collapse_gaps and plan.collapsed_gaps:
        plan.warnings.append(
            "Ogg Vorbis clips cannot reliably concatenate with generated silence due to "
            "encoder-specific codebook headers; collapsing timeline gaps (joining clips directly)."
        )

    if media_info.has_attached_pic and not args.all_streams and not args.audio_only:
        plan.warnings.append(
            "Input contains attached cover art (attached_pic); mapping audio only (-map 0:a) "
            "to avoid concat/trim muxer issues. Pass --all-streams to keep it."
        )

    for warning in plan.warnings:
        print(f"Warning: {warning}", file=sys.stderr)

    if args.strict and plan.warnings:
        print("Error: aborting due to warnings (--strict).", file=sys.stderr)
        return 2

    if discovered_reason is not None:
        print(f"Auto-detected media: {media_info.path} ({discovered_reason})")

    codecs = ", ".join(f"{s.codec_type}:{s.codec_name}" for s in media_info.streams) or "unknown"
    dur_str = _fmt_time(media_info.duration) if media_info.duration is not None else "unknown"
    print(f"Input media: {media_info.path} (duration={dur_str}, streams={codecs})")
    print(
        f"Plan ({plan.mode}{' + invert' if args.invert else ''}): "
        f"{len(plan.segments)} segment(s) from {plan.source_description}, "
        f"total ~{_fmt_time(plan.total_duration)}"
    )
    for idx, seg in enumerate(plan.segments, start=1):
        if seg.is_silence:
            print(f"  {idx:02d}. [silence] ({_fmt_time(seg.duration)})")
        else:
            label_part = f" {seg.label!r}" if seg.label else ""
            print(
                f"  {idx:02d}. [{_fmt_time(seg.start)} .. {_fmt_time(seg.end)}] "
                f"({_fmt_time(seg.duration)}){label_part}"
            )
    if plan.chapters:
        print(f"Chapters ({len(plan.chapters)}):")
        for idx, ch in enumerate(plan.chapters, start=1):
            print(f"  {idx:02d}. [{_fmt_time(ch.start)} .. {_fmt_time(ch.end)}] {ch.title!r}")
    if abs(total_gain_db) > 0.01 or plan.has_envelope_gain:
        if primary_audio_codec == "opus":
            gain_method = "OpusHead output_gain (all players)"
        elif primary_audio_codec == "mp3":
            gain_method = "MP3 global_gain 1.5 dB steps (all players)"
        else:
            gain_method = "REPLAYGAIN_TRACK_GAIN metadata tag"
        env_note = " + clip envelope" if plan.has_envelope_gain else ""
        print(f"Lossless gain: {total_gain_db:+.2f} dB{env_note} via {gain_method}")

    if project.source_kind == "live_pipe" and plan.mode == "clips":
        print(
            "Note: --live clips mode uses timeline [start..end] (accurate with Split Delete / "
            "Ctrl+Alt+K without moving clips; for moved/trimmed clips, save .aup3 and pass it)."
        )

    if args.inspect:
        return 0

    extra_metadata = map_project_tags(project.tags) if args.apply_project_tags else []

    if args.dry_run:
        print("\nPlanned FFmpeg command(s):")

    try:
        if args.split:
            out_dir = args.output or (media_info.path.parent / f"{media_info.path.stem}_splits")
            outputs, _ = export_split(
                media_info,
                plan.segments,
                out_dir,
                stream_selection=stream_selection,
                overwrite=args.overwrite,
                extra_metadata=extra_metadata,
                gain_db=total_gain_db,
                dry_run=args.dry_run,
                verbose=args.verbose,
                ffmpeg_bin=args.ffmpeg,
            )
            action = "Would write" if args.dry_run else "Wrote"
            print(f"\n{action} {len(outputs)} file(s) in {out_dir}")
        else:
            out_file = args.output or (
                media_info.path.parent
                / f"{media_info.path.stem}_no_reencode{media_info.path.suffix}"
            )
            export_concat(
                media_info,
                plan.segments,
                out_file,
                stream_selection=stream_selection,
                overwrite=args.overwrite,
                extra_metadata=extra_metadata,
                chapters=plan.chapters or None,
                gain_db=total_gain_db,
                dry_run=args.dry_run,
                verbose=args.verbose,
                ffmpeg_bin=args.ffmpeg,
            )
            action = "Would write" if args.dry_run else "Wrote"
            print(f"\n{action} {out_file}")
    except FFmpegError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
