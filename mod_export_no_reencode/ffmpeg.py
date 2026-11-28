"""FFprobe inspection and FFmpeg stream-copy execution helpers."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .planner import Segment

# Mapping matching Audacity's au3/modules/import-export/mod-ffmpeg/FFmpegMetadata.cpp
AUDACITY_TO_FFMPEG_TAGS = {
    "TITLE": "title",
    "ARTIST": "artist",
    "ALBUM": "album",
    "TRACKNUMBER": "track",
    "YEAR": "date",
    "GENRE": "genre",
    "COMMENTS": "comment",
    "COPYRIGHT": "copyright",
}

END_EPSILON_SEC = 1e-4


class FFmpegError(RuntimeError):
    """Raised when ffprobe or ffmpeg fails or is unavailable."""


@dataclass
class StreamInfo:
    index: int
    codec_type: str
    codec_name: str
    bit_rate: int | None = None
    sample_rate: int | None = None
    channels: int | None = None
    attached_pic: bool = False


@dataclass
class MediaInfo:
    path: Path
    duration: float | None
    format_name: str
    streams: list[StreamInfo] = field(default_factory=list)

    @property
    def audio_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.codec_type == "audio"]

    @property
    def video_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.codec_type == "video" and not s.attached_pic]

    @property
    def has_attached_pic(self) -> bool:
        return any(s.attached_pic for s in self.streams)


def _ensure_tool(name: str) -> str:
    resolved = shutil.which(name)
    if resolved is None:
        raise FFmpegError(f"Required executable {name!r} was not found in PATH.")
    return resolved


def probe_media(media_path: Path, *, ffprobe_bin: str = "ffprobe") -> MediaInfo:
    """Inspect an input media file using ffprobe."""
    if not media_path.exists():
        raise FileNotFoundError(f"Media file not found: {media_path}")

    exe = _ensure_tool(ffprobe_bin)
    cmd = [
        exe,
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(media_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise FFmpegError(f"ffprobe failed on {media_path}: {proc.stderr.strip()}")

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise FFmpegError(f"Failed to parse ffprobe JSON output: {exc}") from exc

    fmt = payload.get("format") or {}
    duration_raw = fmt.get("duration")
    duration = float(duration_raw) if duration_raw not in (None, "N/A", "") else None

    streams: list[StreamInfo] = []
    for raw in payload.get("streams") or []:
        disp = raw.get("disposition") or {}
        br = raw.get("bit_rate")
        sr = raw.get("sample_rate")
        streams.append(
            StreamInfo(
                index=int(raw.get("index", 0)),
                codec_type=str(raw.get("codec_type", "")),
                codec_name=str(raw.get("codec_name", "")),
                bit_rate=int(br) if br not in (None, "N/A", "") else None,
                sample_rate=int(sr) if sr not in (None, "N/A", "") else None,
                channels=int(raw["channels"]) if raw.get("channels") is not None else None,
                attached_pic=bool(disp.get("attached_pic", 0)),
            )
        )

    return MediaInfo(
        path=media_path,
        duration=duration,
        format_name=str(fmt.get("format_name", "")),
        streams=streams,
    )


def map_project_tags(tags: dict[str, str]) -> list[tuple[str, str]]:
    """Map Audacity project metadata tags into FFmpeg -metadata key/value pairs."""
    mapped: list[tuple[str, str]] = []
    for key, value in tags.items():
        if not value:
            continue
        ff_key = AUDACITY_TO_FFMPEG_TAGS.get(key.upper(), key)
        mapped.append((ff_key, value))
    return mapped


def _stream_map_args(media_info: MediaInfo, stream_selection: str) -> list[str]:
    if stream_selection == "audio":
        return ["-map", "0:a"]
    if stream_selection == "all":
        return ["-map", "0"]
    # "auto": include real video + audio, but exclude attached cover art pictures
    # because single-frame MJPEG cover streams often break concat/trim muxing.
    if media_info.video_streams:
        return ["-map", "0:v", "-map", "0:a"]
    return ["-map", "0:a"]


def _format_ts(seconds: float) -> str:
    return f"{max(0.0, seconds):.6f}"


def _escape_ffconcat_path(path: Path) -> str:
    # FFmpeg concat demuxer single-quote escaping: ' -> '\''
    return str(path.resolve()).replace("'", r"'\''")


def sanitize_filename(name: str, max_length: int = 80) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(" .")
    return cleaned


def _build_extract_cmd(
    ffmpeg_exe: str,
    media_info: MediaInfo,
    segment: Segment,
    output_path: Path,
    *,
    stream_selection: str,
    overwrite: bool,
    extra_metadata: list[tuple[str, str]] | None = None,
    preserve_metadata: bool = True,
) -> list[str]:
    cmd: list[str] = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-y" if overwrite else "-n",
    ]
    if segment.start > END_EPSILON_SEC:
        cmd.extend(["-ss", _format_ts(segment.start)])
    if media_info.duration is None or segment.end < media_info.duration - END_EPSILON_SEC:
        cmd.extend(["-to", _format_ts(segment.end)])

    cmd.extend(["-i", str(media_info.path)])
    cmd.extend(_stream_map_args(media_info, stream_selection))
    if preserve_metadata:
        cmd.extend(["-map_metadata", "0"])
    for key, value in extra_metadata or []:
        cmd.extend(["-metadata", f"{key}={value}"])
    cmd.extend(["-c", "copy", "-avoid_negative_ts", "make_zero", str(output_path)])
    return cmd


def _run_cmd(cmd: list[str], *, dry_run: bool, verbose: bool) -> None:
    if dry_run or verbose:
        print(" ", shlex.join(cmd))
    if dry_run:
        return
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise FFmpegError(f"ffmpeg failed: {detail}")


def export_concat(
    media_info: MediaInfo,
    segments: list[Segment],
    output_path: Path,
    *,
    stream_selection: str = "auto",
    overwrite: bool = False,
    extra_metadata: list[tuple[str, str]] | None = None,
    dry_run: bool = False,
    verbose: bool = False,
    ffmpeg_bin: str = "ffmpeg",
) -> list[list[str]]:
    """Export one or more segments without re-encoding into a single output file."""
    if not segments:
        raise ValueError("segments must not be empty")

    if not dry_run and output_path.resolve() == media_info.path.resolve():
        raise FFmpegError(
            "Output path must differ from input media path (in-place overwrite is unsafe)."
        )
    if not dry_run and output_path.exists() and not overwrite:
        raise FFmpegError(
            f"Output file already exists: {output_path} (pass -y / --overwrite to replace)."
        )

    ffmpeg_exe = ffmpeg_bin if dry_run else _ensure_tool(ffmpeg_bin)
    commands: list[list[str]] = []

    if not dry_run:
        output_path.parent.mkdir(parents=True, exist_ok=True)

    # Single segment: direct stream copy with no temporary files.
    if len(segments) == 1:
        cmd = _build_extract_cmd(
            ffmpeg_exe,
            media_info,
            segments[0],
            output_path,
            stream_selection=stream_selection,
            overwrite=overwrite,
            extra_metadata=extra_metadata,
        )
        commands.append(cmd)
        _run_cmd(cmd, dry_run=dry_run, verbose=verbose)
        return commands

    # Multiple segments: extract each segment with stream copy, then concatenate with -f concat -c copy.
    ext = output_path.suffix or media_info.path.suffix
    if dry_run:
        tmp_dir = Path("<temp_dir>")
        seg_paths: list[Path] = []
        for idx, seg in enumerate(segments, start=1):
            seg_path = tmp_dir / f"seg_{idx:04d}{ext}"
            seg_paths.append(seg_path)
            cmd = _build_extract_cmd(
                ffmpeg_exe,
                media_info,
                seg,
                seg_path,
                stream_selection=stream_selection,
                overwrite=True,
                preserve_metadata=True,
            )
            commands.append(cmd)
            _run_cmd(cmd, dry_run=True, verbose=verbose)

        concat_cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y" if overwrite else "-n",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(tmp_dir / "concat.txt"),
            "-i",
            str(media_info.path),
            "-map",
            "0",
            "-map_metadata",
            "1",
        ]
        for key, value in extra_metadata or []:
            concat_cmd.extend(["-metadata", f"{key}={value}"])
        concat_cmd.extend(["-c", "copy", str(output_path)])
        commands.append(concat_cmd)
        _run_cmd(concat_cmd, dry_run=True, verbose=verbose)
        return commands

    with tempfile.TemporaryDirectory(prefix="aup_no_reencode_") as tmp_str:
        tmp_dir = Path(tmp_str)
        seg_paths = []
        for idx, seg in enumerate(segments, start=1):
            seg_path = tmp_dir / f"seg_{idx:04d}{ext}"
            seg_paths.append(seg_path)
            cmd = _build_extract_cmd(
                ffmpeg_exe,
                media_info,
                seg,
                seg_path,
                stream_selection=stream_selection,
                overwrite=True,
                preserve_metadata=True,
            )
            commands.append(cmd)
            _run_cmd(cmd, dry_run=False, verbose=verbose)

        concat_list = tmp_dir / "concat.txt"
        concat_list.write_text(
            "".join(f"file '{_escape_ffconcat_path(p)}'\n" for p in seg_paths),
            encoding="utf-8",
        )

        concat_cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y" if overwrite else "-n",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-i",
            str(media_info.path),
            "-map",
            "0",
            "-map_metadata",
            "1",
        ]
        for key, value in extra_metadata or []:
            concat_cmd.extend(["-metadata", f"{key}={value}"])
        concat_cmd.extend(["-c", "copy", str(output_path)])
        commands.append(concat_cmd)
        _run_cmd(concat_cmd, dry_run=False, verbose=verbose)

    return commands


def export_split(
    media_info: MediaInfo,
    segments: list[Segment],
    output_dir: Path,
    *,
    stream_selection: str = "auto",
    overwrite: bool = False,
    extra_metadata: list[tuple[str, str]] | None = None,
    dry_run: bool = False,
    verbose: bool = False,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[list[Path], list[list[str]]]:
    """Export each segment without re-encoding as a separate file inside output_dir."""
    if not segments:
        raise ValueError("segments must not be empty")

    ffmpeg_exe = ffmpeg_bin if dry_run else _ensure_tool(ffmpeg_bin)
    if not dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)

    ext = media_info.path.suffix
    width = max(2, len(str(len(segments))))
    used_names: set[str] = set()
    outputs: list[Path] = []
    commands: list[list[str]] = []

    for idx, seg in enumerate(segments, start=1):
        safe = sanitize_filename(seg.label)
        base = f"{idx:0{width}d}_{safe}" if safe else f"{media_info.path.stem}_{idx:0{width}d}"
        candidate = f"{base}{ext}"
        suffix_n = 2
        while candidate.lower() in used_names:
            candidate = f"{base}_{suffix_n}{ext}"
            suffix_n += 1
        used_names.add(candidate.lower())

        out_file = output_dir / candidate
        if not dry_run and out_file.resolve() == media_info.path.resolve():
            raise FFmpegError(f"Output path matches input media path: {out_file}")
        if not dry_run and out_file.exists() and not overwrite:
            raise FFmpegError(
                f"Output file already exists: {out_file} (pass -y / --overwrite to replace)."
            )

        seg_meta = list(extra_metadata or [])
        if seg.label:
            seg_meta.append(("title", seg.label))
        seg_meta.append(("track", f"{idx}/{len(segments)}"))

        cmd = _build_extract_cmd(
            ffmpeg_exe,
            media_info,
            seg,
            out_file,
            stream_selection=stream_selection,
            overwrite=overwrite,
            extra_metadata=seg_meta,
        )
        outputs.append(out_file)
        commands.append(cmd)
        _run_cmd(cmd, dry_run=dry_run, verbose=verbose)

    return outputs, commands
