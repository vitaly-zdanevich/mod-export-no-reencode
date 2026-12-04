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

from .bitstream import (
    Chapter,
    apply_mp3_global_gain,
    apply_opus_output_gain,
    evaluate_envelope_gain,
    format_ffmetadata_chapters,
    linear_gain_to_db,
    parse_replaygain_db,
    vorbis_comment_chapter_tags,
)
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
    sample_fmt: str | None = None
    attached_pic: bool = False


@dataclass
class MediaInfo:
    path: Path
    duration: float | None
    format_name: str
    streams: list[StreamInfo] = field(default_factory=list)
    bit_rate: int | None = None
    tags: dict[str, str] = field(default_factory=dict)

    @property
    def audio_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.codec_type == "audio"]

    @property
    def primary_audio_codec(self) -> str:
        return self.audio_streams[0].codec_name.lower() if self.audio_streams else ""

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
    fmt_br_raw = fmt.get("bit_rate")
    fmt_bit_rate = int(fmt_br_raw) if fmt_br_raw not in (None, "N/A", "") else None

    tags: dict[str, str] = {}
    for k, v in (fmt.get("tags") or {}).items():
        tags[str(k)] = str(v)

    streams: list[StreamInfo] = []
    for raw in payload.get("streams") or []:
        disp = raw.get("disposition") or {}
        br = raw.get("bit_rate")
        sr = raw.get("sample_rate")
        sf = raw.get("sample_fmt")
        ctype = str(raw.get("codec_type", ""))
        if ctype == "audio":
            for k, v in (raw.get("tags") or {}).items():
                tags.setdefault(str(k), str(v))
        streams.append(
            StreamInfo(
                index=int(raw.get("index", 0)),
                codec_type=ctype,
                codec_name=str(raw.get("codec_name", "")),
                bit_rate=int(br) if br not in (None, "N/A", "") else None,
                sample_rate=int(sr) if sr not in (None, "N/A", "") else None,
                channels=int(raw["channels"]) if raw.get("channels") is not None else None,
                sample_fmt=str(sf) if sf not in (None, "N/A", "") else None,
                attached_pic=bool(disp.get("attached_pic", 0)),
            )
        )

    return MediaInfo(
        path=media_path,
        duration=duration,
        format_name=str(fmt.get("format_name", "")),
        streams=streams,
        bit_rate=fmt_bit_rate,
        tags=tags,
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


def _use_output_side_seek(media_info: MediaInfo, stream_selection: str) -> bool:
    """Use packet-accurate output-side -ss/-t for Ogg audio (avoids ~0.5-1s Ogg page snaps)."""
    if media_info.video_streams and stream_selection != "audio":
        return False
    fmt_names = {part.strip().lower() for part in media_info.format_name.split(",") if part.strip()}
    if "ogg" in fmt_names or media_info.path.suffix.lower() in (".ogg", ".oga", ".opus"):
        return True
    if media_info.audio_streams:
        return media_info.audio_streams[0].codec_name.lower() in ("vorbis", "opus")
    return False


def _is_mp4_family(path: Path) -> bool:
    return path.suffix.lower() in (".m4a", ".mp4", ".m4b", ".m4v", ".mov")


def _uses_vorbis_comment_chapters(media_info: MediaInfo) -> bool:
    return media_info.primary_audio_codec in ("vorbis", "flac")


def _build_replaygain_tags(media_info: MediaInfo, gain_db: float) -> list[tuple[str, str]]:
    """Build ReplayGain tag(s) for codecs without mandatory bitstream gain."""
    codec = media_info.primary_audio_codec
    if abs(gain_db) <= 0.01 or codec in ("opus", "mp3", ""):
        return []
    total_db = parse_replaygain_db(media_info.tags) + gain_db
    return [("REPLAYGAIN_TRACK_GAIN", f"{total_db:+.2f} dB")]


def _append_tags_for_output(
    cmd: list[str],
    media_info: MediaInfo,
    output_path: Path,
    tags: list[tuple[str, str]],
    *,
    is_custom_tag: bool = False,
) -> None:
    if not tags:
        return
    if is_custom_tag and _is_mp4_family(output_path):
        cmd.extend(["-movflags", "use_metadata_tags"])
    meta_flag = "-metadata:s:a:0" if media_info.primary_audio_codec == "vorbis" else "-metadata"
    for key, value in tags:
        cmd.extend([meta_flag, f"{key}={value}"])


def _apply_post_export_gain(
    media_info: MediaInfo,
    segments: list[Segment],
    output_path: Path,
    gain_db: float,
    *,
    dry_run: bool,
    verbose: bool,
) -> None:
    """Apply lossless bitstream gain (Opus output_gain or MP3 global_gain + envelopes)."""
    codec = media_info.primary_audio_codec
    has_env = any(bool(seg.envelope_points) for seg in segments if not seg.is_silence)

    if codec == "opus" and abs(gain_db) > 0.005:
        if dry_run or verbose:
            print(f"  [patch OpusHead output_gain: {gain_db:+.2f} dB -> {output_path}]")
        if not dry_run:
            try:
                apply_opus_output_gain(output_path, gain_db)
            except (OSError, ValueError) as exc:
                raise FFmpegError(f"Failed applying Opus output_gain: {exc}") from exc
        return

    if codec == "mp3" and (abs(gain_db) > 0.005 or has_env):
        spans: list[tuple[float, float, Segment]] = []
        cursor = 0.0
        for seg in segments:
            dur = seg.duration
            if dur > 0.0:
                spans.append((cursor, cursor + dur, seg))
                cursor += dur

        def gain_at(t_out: float) -> float:
            for out0, out1, seg in spans:
                if t_out < out1 or seg is spans[-1][2]:
                    if seg.is_silence:
                        return 0.0
                    env_db = 0.0
                    if seg.envelope_points:
                        t_env = seg.envelope_origin + max(0.0, t_out - out0)
                        env_val = evaluate_envelope_gain(
                            seg.envelope_points, t_env, seg.envelope_default
                        )
                        env_db = linear_gain_to_db(env_val)
                    return gain_db + env_db
            return gain_db

        if dry_run or verbose:
            desc = f"{gain_db:+.2f} dB" + (" + envelope" if has_env else "")
            print(f"  [patch MP3 global_gain: {desc} -> {output_path}]")
        if not dry_run:
            try:
                apply_mp3_global_gain(output_path, gain_at)
            except (OSError, ValueError) as exc:
                raise FFmpegError(f"Failed applying MP3 global_gain: {exc}") from exc


def _build_extract_cmd(
    ffmpeg_exe: str,
    media_info: MediaInfo,
    segment: Segment,
    output_path: Path,
    *,
    stream_selection: str,
    overwrite: bool,
    extra_metadata: list[tuple[str, str]] | None = None,
    custom_metadata: list[tuple[str, str]] | None = None,
    chapters_file: Path | None = None,
    preserve_metadata: bool = True,
    is_intermediate: bool = False,
) -> list[str]:
    cmd: list[str] = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-y" if overwrite else "-n",
    ]
    need_start = segment.start > END_EPSILON_SEC
    need_end = media_info.duration is None or segment.end < media_info.duration - END_EPSILON_SEC
    output_seek = _use_output_side_seek(media_info, stream_selection)

    if not output_seek:
        if need_start:
            cmd.extend(["-ss", _format_ts(segment.start)])
        if need_end:
            cmd.extend(["-to", _format_ts(segment.end)])
    cmd.extend(["-i", str(media_info.path)])

    if chapters_file is not None and not is_intermediate:
        cmd.extend(["-f", "ffmetadata", "-i", str(chapters_file)])

    if output_seek:
        # Output-side -ss / -t for Ogg audio gives packet-level precision
        # instead of snapping to coarse Ogg page boundaries (~0.5-1s for Vorbis).
        if need_start:
            cmd.extend(["-ss", _format_ts(segment.start)])
        if need_end:
            cmd.extend(["-t", _format_ts(segment.duration)])

    cmd.extend(_stream_map_args(media_info, stream_selection))
    if preserve_metadata and not is_intermediate:
        cmd.extend(["-map_metadata", "0"])
    if chapters_file is not None and not is_intermediate:
        cmd.extend(["-map_chapters", "1"])
    for key, value in extra_metadata or []:
        cmd.extend(["-metadata", f"{key}={value}"])
    if custom_metadata and not is_intermediate:
        _append_tags_for_output(cmd, media_info, output_path, custom_metadata, is_custom_tag=True)
    cmd.extend(["-c", "copy"])
    if is_intermediate and output_path.suffix.lower() == ".mp3":
        cmd.extend(["-write_xing", "0", "-id3v2_version", "0"])
    cmd.extend(["-avoid_negative_ts", "make_zero", str(output_path)])
    return cmd


_MP3_SR_PARAMS: dict[int, tuple[int, int, int]] = {
    44100: (3, 0, 1152),
    48000: (3, 1, 1152),
    32000: (3, 2, 1152),
    22050: (2, 0, 576),
    24000: (2, 1, 576),
    16000: (2, 2, 576),
    11025: (0, 0, 576),
    12000: (0, 1, 576),
    8000: (0, 2, 576),
}
_MPEG1_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_MPEG2_BITRATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)


def generate_silent_mp3_bytes(
    duration_sec: float,
    sample_rate: int = 44100,
    channels: int = 2,
    bit_rate: int | None = None,
) -> bytes:
    """Synthesize valid silent MPEG-1/2/2.5 Layer III frames without requiring libmp3lame."""
    sr = sample_rate if sample_rate in _MP3_SR_PARAMS else 44100
    ver, sr_idx, spf = _MP3_SR_PARAMS[sr]
    br_table = _MPEG1_BITRATES if ver == 3 else _MPEG2_BITRATES
    min_idx = 1 if ver == 3 else 2
    target_kbps = (bit_rate // 1000) if (bit_rate and bit_rate > 0) else (128 if ver == 3 else 64)
    br_idx = min(range(min_idx, len(br_table)), key=lambda i: abs(br_table[i] - target_kbps))
    frame_bytes = (spf // 8) * (br_table[br_idx] * 1000) // sr

    header = bytes(
        [
            0xFF,
            0xE0 | (ver << 3) | (1 << 1) | 1,
            (br_idx << 4) | (sr_idx << 2),
            0xC0 if channels == 1 else 0x00,
        ]
    )
    frame = header + bytes(frame_bytes - 4)
    n_frames = max(1, round(max(0.0, duration_sec) * sr / spf))
    return frame * n_frames


def _channel_layout_arg(channels: int | None) -> str:
    if channels == 1:
        return "mono"
    if channels is None or channels <= 0 or channels == 2:
        return "stereo"
    return f"{channels}c"


def _build_silence_cmds(
    ffmpeg_exe: str,
    media_info: MediaInfo,
    duration_sec: float,
    output_path: Path,
    *,
    overwrite: bool,
) -> list[list[str]]:
    audio = media_info.audio_streams[0] if media_info.audio_streams else None
    codec = audio.codec_name.lower() if audio else ""
    sr = (audio.sample_rate if audio and audio.sample_rate else None) or (
        48000 if codec == "opus" else 44100
    )
    ch = audio.channels if audio and audio.channels else 2
    bit_rate = (audio.bit_rate if audio and audio.bit_rate else None) or media_info.bit_rate
    sample_fmt = audio.sample_fmt if audio else None
    src_expr = f"anullsrc=r={sr}:cl={_channel_layout_arg(ch)}"

    candidates: list[tuple[str, bool]]
    if codec == "opus":
        candidates = [("libopus", False), ("opus", True)]
    elif codec == "vorbis":
        candidates = [("libvorbis", False), ("vorbis", True)]
    elif codec:
        candidates = [(codec, False)]
    else:
        raise FFmpegError("Cannot generate silence: unknown source audio codec.")

    cmds: list[list[str]] = []
    for enc, needs_strict in candidates:
        cmd: list[str] = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y" if overwrite else "-n",
            "-f",
            "lavfi",
            "-i",
            src_expr,
            "-t",
            _format_ts(duration_sec),
            "-c:a",
            enc,
        ]
        if needs_strict:
            cmd.extend(["-strict", "-2"])
        if bit_rate and bit_rate > 0 and codec in ("aac", "opus", "ac3", "eac3", "mp2"):
            cmd.extend(["-b:a", str(bit_rate)])
        if sample_fmt and codec == "flac":
            cmd.extend(["-sample_fmt", sample_fmt])
        cmd.append(str(output_path))
        cmds.append(cmd)
    return cmds


def generate_silence_file(
    media_info: MediaInfo,
    duration_sec: float,
    output_path: Path,
    *,
    overwrite: bool = True,
    dry_run: bool = False,
    verbose: bool = False,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Generate a silent audio chunk matching media_info's codec, sample rate, and channels."""
    audio = media_info.audio_streams[0] if media_info.audio_streams else None
    codec = audio.codec_name.lower() if audio else ""
    ffmpeg_exe = ffmpeg_bin if dry_run else _ensure_tool(ffmpeg_bin)

    if codec == "mp3":
        sr = audio.sample_rate if audio and audio.sample_rate else 44100
        ch = audio.channels if audio and audio.channels else 2
        br = (audio.bit_rate if audio and audio.bit_rate else None) or media_info.bit_rate
        if output_path.suffix.lower() == ".mp3":
            pseudo_cmd = [
                "# synthesize silent MP3 frames",
                f"duration={_format_ts(duration_sec)}s",
                f"rate={sr}",
                f"channels={ch}",
                str(output_path),
            ]
            if dry_run or verbose:
                print(
                    f"  [synthesize silent MP3: {_format_ts(duration_sec)}s, {sr}Hz, {ch}ch -> {output_path}]"
                )
            if not dry_run:
                output_path.write_bytes(generate_silent_mp3_bytes(duration_sec, sr, ch, br))
            return pseudo_cmd

        raw_mp3 = output_path.with_name(output_path.name + ".raw.mp3")
        remux_cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y" if overwrite else "-n",
            "-i",
            str(raw_mp3),
            "-c",
            "copy",
            str(output_path),
        ]
        if dry_run:
            _run_cmd(remux_cmd, dry_run=True, verbose=verbose)
            return remux_cmd
        raw_mp3.write_bytes(generate_silent_mp3_bytes(duration_sec, sr, ch, br))
        try:
            _run_cmd(remux_cmd, dry_run=False, verbose=verbose)
        finally:
            raw_mp3.unlink(missing_ok=True)
        return remux_cmd

    candidate_cmds = _build_silence_cmds(
        ffmpeg_exe, media_info, duration_sec, output_path, overwrite=overwrite
    )
    if dry_run:
        _run_cmd(candidate_cmds[0], dry_run=True, verbose=verbose)
        return candidate_cmds[0]

    last_err: FFmpegError | None = None
    for cmd in candidate_cmds:
        try:
            _run_cmd(cmd, dry_run=False, verbose=verbose)
            return cmd
        except FFmpegError as exc:
            last_err = exc
    assert last_err is not None
    raise last_err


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
    chapters: list[Chapter] | None = None,
    gain_db: float = 0.0,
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

    use_vorbis_chapters = bool(chapters) and _uses_vorbis_comment_chapters(media_info)
    use_ffmeta_chapters = bool(chapters) and not use_vorbis_chapters
    custom_tags: list[tuple[str, str]] = _build_replaygain_tags(media_info, gain_db)
    if use_vorbis_chapters and chapters:
        custom_tags.extend(vorbis_comment_chapter_tags(chapters))

    # Single segment: direct stream copy (using a temp file only if ffmetadata chapters are needed).
    if len(segments) == 1:
        if segments[0].is_silence:
            cmd = generate_silence_file(
                media_info,
                segments[0].duration,
                output_path,
                overwrite=overwrite,
                dry_run=dry_run,
                verbose=verbose,
                ffmpeg_bin=ffmpeg_exe,
            )
            commands.append(cmd)
            return commands

        if use_ffmeta_chapters and chapters:
            if dry_run:
                cmd = _build_extract_cmd(
                    ffmpeg_exe,
                    media_info,
                    segments[0],
                    output_path,
                    stream_selection=stream_selection,
                    overwrite=overwrite,
                    extra_metadata=extra_metadata,
                    custom_metadata=custom_tags,
                    chapters_file=Path("<temp_dir>/chapters.ffmeta"),
                )
                commands.append(cmd)
                _run_cmd(cmd, dry_run=True, verbose=verbose)
            else:
                with tempfile.TemporaryDirectory(prefix="aup_no_reencode_ch_") as ch_tmp:
                    ch_file = Path(ch_tmp) / "chapters.ffmeta"
                    ch_file.write_text(format_ffmetadata_chapters(chapters), encoding="utf-8")
                    cmd = _build_extract_cmd(
                        ffmpeg_exe,
                        media_info,
                        segments[0],
                        output_path,
                        stream_selection=stream_selection,
                        overwrite=overwrite,
                        extra_metadata=extra_metadata,
                        custom_metadata=custom_tags,
                        chapters_file=ch_file,
                    )
                    commands.append(cmd)
                    _run_cmd(cmd, dry_run=False, verbose=verbose)
        else:
            cmd = _build_extract_cmd(
                ffmpeg_exe,
                media_info,
                segments[0],
                output_path,
                stream_selection=stream_selection,
                overwrite=overwrite,
                extra_metadata=extra_metadata,
                custom_metadata=custom_tags,
            )
            commands.append(cmd)
            _run_cmd(cmd, dry_run=dry_run, verbose=verbose)

        _apply_post_export_gain(
            media_info, segments, output_path, gain_db, dry_run=dry_run, verbose=verbose
        )
        return commands

    # Multiple segments: extract each clip with -c copy (and generate silence gaps), then concat.
    ext = output_path.suffix or media_info.path.suffix
    if dry_run:
        tmp_dir = Path("<temp_dir>")
        seg_paths: list[Path] = []
        for idx, seg in enumerate(segments, start=1):
            prefix = "gap" if seg.is_silence else "seg"
            seg_path = tmp_dir / f"{prefix}_{idx:04d}{ext}"
            seg_paths.append(seg_path)
            if seg.is_silence:
                cmd = generate_silence_file(
                    media_info,
                    seg.duration,
                    seg_path,
                    overwrite=True,
                    dry_run=True,
                    verbose=verbose,
                    ffmpeg_bin=ffmpeg_exe,
                )
                commands.append(cmd)
            else:
                cmd = _build_extract_cmd(
                    ffmpeg_exe,
                    media_info,
                    seg,
                    seg_path,
                    stream_selection=stream_selection,
                    overwrite=True,
                    preserve_metadata=False,
                    is_intermediate=True,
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
        ]
        if use_ffmeta_chapters:
            concat_cmd.extend(["-f", "ffmetadata", "-i", str(tmp_dir / "chapters.ffmeta")])
        concat_cmd.extend(["-map", "0", "-map_metadata", "1"])
        if use_ffmeta_chapters:
            concat_cmd.extend(["-map_chapters", "2"])
        for key, value in extra_metadata or []:
            concat_cmd.extend(["-metadata", f"{key}={value}"])
        _append_tags_for_output(
            concat_cmd, media_info, output_path, custom_tags, is_custom_tag=True
        )
        concat_cmd.extend(["-c", "copy", str(output_path)])
        commands.append(concat_cmd)
        _run_cmd(concat_cmd, dry_run=True, verbose=verbose)
        _apply_post_export_gain(
            media_info, segments, output_path, gain_db, dry_run=True, verbose=verbose
        )
        return commands

    with tempfile.TemporaryDirectory(prefix="aup_no_reencode_") as tmp_str:
        tmp_dir = Path(tmp_str)
        seg_paths = []
        for idx, seg in enumerate(segments, start=1):
            prefix = "gap" if seg.is_silence else "seg"
            seg_path = tmp_dir / f"{prefix}_{idx:04d}{ext}"
            seg_paths.append(seg_path)
            if seg.is_silence:
                cmd = generate_silence_file(
                    media_info,
                    seg.duration,
                    seg_path,
                    overwrite=True,
                    dry_run=False,
                    verbose=verbose,
                    ffmpeg_bin=ffmpeg_exe,
                )
                commands.append(cmd)
            else:
                cmd = _build_extract_cmd(
                    ffmpeg_exe,
                    media_info,
                    seg,
                    seg_path,
                    stream_selection=stream_selection,
                    overwrite=True,
                    preserve_metadata=False,
                    is_intermediate=True,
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
        ]
        if use_ffmeta_chapters and chapters:
            ch_file = tmp_dir / "chapters.ffmeta"
            ch_file.write_text(format_ffmetadata_chapters(chapters), encoding="utf-8")
            concat_cmd.extend(["-f", "ffmetadata", "-i", str(ch_file)])
        concat_cmd.extend(["-map", "0", "-map_metadata", "1"])
        if use_ffmeta_chapters and chapters:
            concat_cmd.extend(["-map_chapters", "2"])
        for key, value in extra_metadata or []:
            concat_cmd.extend(["-metadata", f"{key}={value}"])
        _append_tags_for_output(
            concat_cmd, media_info, output_path, custom_tags, is_custom_tag=True
        )
        concat_cmd.extend(["-c", "copy", str(output_path)])
        commands.append(concat_cmd)
        _run_cmd(concat_cmd, dry_run=False, verbose=verbose)

    _apply_post_export_gain(
        media_info, segments, output_path, gain_db, dry_run=False, verbose=verbose
    )
    return commands


def export_split(
    media_info: MediaInfo,
    segments: list[Segment],
    output_dir: Path,
    *,
    stream_selection: str = "auto",
    overwrite: bool = False,
    extra_metadata: list[tuple[str, str]] | None = None,
    gain_db: float = 0.0,
    dry_run: bool = False,
    verbose: bool = False,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[list[Path], list[list[str]]]:
    """Export each segment without re-encoding as a separate file inside output_dir."""
    audio_segments = [s for s in segments if not s.is_silence]
    if not audio_segments:
        raise ValueError("segments must not be empty")

    ffmpeg_exe = ffmpeg_bin if dry_run else _ensure_tool(ffmpeg_bin)
    if not dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)

    ext = media_info.path.suffix
    width = max(2, len(str(len(audio_segments))))
    used_names: set[str] = set()
    outputs: list[Path] = []
    commands: list[list[str]] = []
    replaygain_tags = _build_replaygain_tags(media_info, gain_db)

    for idx, seg in enumerate(audio_segments, start=1):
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
        seg_meta.append(("track", f"{idx}/{len(audio_segments)}"))

        cmd = _build_extract_cmd(
            ffmpeg_exe,
            media_info,
            seg,
            out_file,
            stream_selection=stream_selection,
            overwrite=overwrite,
            extra_metadata=seg_meta,
            custom_metadata=replaygain_tags,
        )
        outputs.append(out_file)
        commands.append(cmd)
        _run_cmd(cmd, dry_run=dry_run, verbose=verbose)
        _apply_post_export_gain(
            media_info, [seg], out_file, gain_db, dry_run=dry_run, verbose=verbose
        )

    return outputs, commands
