"""Zero-dependency Audacity 3 mod-script-pipe client for live export without re-encoding."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Literal, TextIO

from .aup import (
    AudacityProjectInfo,
    LabelInfo,
    LabelTrackInfo,
    WaveClipInfo,
    WaveTrackInfo,
)

DEFAULT_TIMEOUT_SEC = 5.0
LIVE_FALLBACK_RATE = 44100.0


class PipeError(RuntimeError):
    """Raised when communicating with Audacity's mod-script-pipe fails."""


def default_pipe_paths() -> tuple[Path, Path]:
    """Return (to_audacity_pipe, from_audacity_pipe) matching Audacity's PipeServer.cpp."""
    if sys.platform == "win32":
        return Path(r"\\.\pipe\ToSrvPipe"), Path(r"\\.\pipe\FromSrvPipe")
    uid = os.getuid()
    return (
        Path(f"/tmp/audacity_script_pipe.to.{uid}"),
        Path(f"/tmp/audacity_script_pipe.from.{uid}"),
    )


def _open_with_timeout(path: Path, mode: Literal["r", "w"], timeout: float) -> TextIO:
    result: list[TextIO] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            fh = path.open(mode, encoding="utf-8", errors="replace", newline="")
            result.append(fh)
        except BaseException as exc:  # pragma: no cover - OS pipe errors
            errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise PipeError(
            f"Timed out opening Audacity pipe {path}. Make sure Audacity 3 is running with "
            "mod-script-pipe enabled (Preferences > Modules > mod-script-pipe = Enabled, then restart)."
        )
    if errors:
        raise PipeError(f"Failed to open Audacity pipe {path}: {errors[0]}") from errors[0]
    return result[0]


class AudacityPipeClient:
    """Synchronous client for Audacity 3's mod-script-pipe named pipes."""

    def __init__(
        self,
        to_pipe: Path | None = None,
        from_pipe: Path | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        default_to, default_from = default_pipe_paths()
        self.to_pipe_path = to_pipe or default_to
        self.from_pipe_path = from_pipe or default_from
        self.timeout = timeout
        self._eol = "\r\n\0" if sys.platform == "win32" else "\n"
        self._writer: TextIO | None = None
        self._reader: TextIO | None = None

    def connect(self) -> None:
        if sys.platform != "win32" and (
            not self.to_pipe_path.exists() or not self.from_pipe_path.exists()
        ):
            raise PipeError(
                f"Audacity script pipes not found ({self.to_pipe_path}). "
                "Start Audacity 3 with mod-script-pipe enabled "
                "(Preferences > Modules > mod-script-pipe = Enabled, then restart Audacity)."
            )
        # Audacity's PipeServer opens to-pipe first, then from-pipe.
        self._writer = _open_with_timeout(self.to_pipe_path, "w", self.timeout)
        self._reader = _open_with_timeout(self.from_pipe_path, "r", self.timeout)

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self._reader is not None:
            self._reader.close()
            self._reader = None

    def __enter__(self) -> AudacityPipeClient:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def command(self, cmd: str) -> tuple[bool, str]:
        """Send a command and return (succeeded, body_without_status_line)."""
        if self._writer is None or self._reader is None:
            raise PipeError("Pipe client is not connected.")

        try:
            self._writer.write(cmd + self._eol)
            self._writer.flush()
        except OSError as exc:
            raise PipeError(f"Failed writing command {cmd!r} to Audacity: {exc}") from exc

        lines: list[str] = []
        read_error: list[BaseException] = []

        def read_reply() -> None:
            assert self._reader is not None
            try:
                while True:
                    line = self._reader.readline()
                    if line == "":
                        raise PipeError("Audacity closed the script pipe unexpectedly.")
                    if line in ("\n", "\r\n"):
                        break
                    lines.append(line.rstrip("\r\n"))
            except BaseException as exc:
                read_error.append(exc)

        thread = threading.Thread(target=read_reply, daemon=True)
        thread.start()
        thread.join(self.timeout)
        if thread.is_alive():
            raise PipeError(f"Timed out waiting for Audacity reply to {cmd!r}.")
        if read_error:
            err = read_error[0]
            if isinstance(err, PipeError):
                raise err
            raise PipeError(f"Error reading Audacity reply: {err}") from err

        ok = True
        if lines and lines[-1].startswith("BatchCommand finished:"):
            status_line = lines.pop()
            ok = status_line.strip().endswith("OK")

        return ok, "\n".join(lines)

    def get_json_info(self, info_type: str) -> Any:
        ok, body = self.command(f"GetInfo: Type={info_type} Format=JSON")
        if not ok:
            raise PipeError(f"Audacity rejected GetInfo Type={info_type}: {body}")
        text = body.strip()
        if not text:
            return []
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise PipeError(f"Failed to parse JSON from GetInfo Type={info_type}: {exc}") from exc

    def get_preference(self, name: str) -> str | None:
        ok, body = self.command(f'GetPreference: Name="{name}"')
        if not ok:
            return None
        value = body.strip()
        return value if value else None

    def get_recent_files(self, max_slots: int = 24) -> list[Path]:
        """Query RecentFiles/file01..fileNN from Audacity prefs, returned newest first."""
        entries: list[tuple[int, Path]] = []
        consecutive_misses = 0
        for idx in range(1, max_slots + 1):
            val = self.get_preference(f"RecentFiles/file{idx:02d}")
            if val is None:
                consecutive_misses += 1
                if consecutive_misses >= 2:
                    break
                continue
            consecutive_misses = 0
            entries.append((idx, Path(val)))
        entries.sort(key=lambda item: item[0], reverse=True)
        return [path for _, path in entries]

    def get_recent_dirs(self) -> list[Path]:
        keys = (
            "Directories/Import/LastUsed",
            "Directories/Open/LastUsed",
            "Directories/Import/Default",
            "Directories/Open/Default",
        )
        dirs: list[Path] = []
        for key in keys:
            val = self.get_preference(key)
            if val:
                dirs.append(Path(val))
        return dirs


def build_live_project_info(
    tracks_json: list[Any],
    clips_json: list[Any],
    labels_json: list[Any],
) -> AudacityProjectInfo:
    """Convert GetInfo JSON responses into an AudacityProjectInfo."""
    clips_by_track: dict[int, list[dict[str, Any]]] = {}
    for clip in clips_json:
        if not isinstance(clip, dict):
            continue
        track_idx = int(clip.get("track", 0))
        clips_by_track.setdefault(track_idx, []).append(clip)

    labels_by_track: dict[int, list[LabelInfo]] = {}
    for item in labels_json:
        if isinstance(item, list) and len(item) >= 2 and isinstance(item[1], list):
            track_idx = int(item[0])
            lbls: list[LabelInfo] = []
            for raw_lbl in item[1]:
                if isinstance(raw_lbl, list) and len(raw_lbl) >= 2:
                    t0 = float(raw_lbl[0])
                    t1 = float(raw_lbl[1])
                    if t1 < t0:
                        t0, t1 = t1, t0
                    title = str(raw_lbl[2]) if len(raw_lbl) >= 3 else ""
                    lbls.append(LabelInfo(start=t0, end=t1, title=title))
            labels_by_track[track_idx] = lbls

    wave_tracks: list[WaveTrackInfo] = []
    label_tracks: list[LabelTrackInfo] = []
    wave_idx = 0
    label_idx = 0

    for raw_idx, trk in enumerate(tracks_json):
        if not isinstance(trk, dict):
            continue
        kind = str(trk.get("kind", "")).lower()
        name = str(trk.get("name", ""))
        if kind == "wave":
            clips: list[WaveClipInfo] = []
            for raw_clip in clips_by_track.get(raw_idx, []):
                start = float(raw_clip.get("start", 0.0))
                end = float(raw_clip.get("end", start))
                if end < start:
                    start, end = end, start
                clips.append(
                    WaveClipInfo(
                        name=str(raw_clip.get("name", name)),
                        offset=0.0,
                        trim_left=start,
                        trim_right=0.0,
                        num_samples=round(end * LIVE_FALLBACK_RATE),
                        sample_rate=LIVE_FALLBACK_RATE,
                        has_sequence_info=False,
                    )
                )
            wave_tracks.append(
                WaveTrackInfo(
                    index=wave_idx,
                    name=name or f"Track {wave_idx + 1}",
                    rate=LIVE_FALLBACK_RATE,
                    channels=int(trk.get("channels", 1)),
                    mute=bool(trk.get("mute", False)),
                    solo=bool(trk.get("solo", False)),
                    gain=float(trk.get("volume", 1.0)),
                    pan=float(trk.get("pan", 0.0)),
                    clips=clips,
                )
            )
            wave_idx += 1
        elif kind == "label":
            label_tracks.append(
                LabelTrackInfo(
                    index=label_idx,
                    name=name or f"Label Track {label_idx + 1}",
                    labels=labels_by_track.get(raw_idx, []),
                )
            )
            label_idx += 1

    return AudacityProjectInfo(
        path=Path("<live Audacity 3 session>"),
        source_kind="live_pipe",
        wave_tracks=wave_tracks,
        label_tracks=label_tracks,
    )


def load_live_project(
    client: AudacityPipeClient | None = None,
) -> tuple[AudacityProjectInfo, list[Path], list[Path]]:
    """Read tracks, clips, labels, recent files, and recent dirs from a live Audacity 3 session."""
    if client is not None:
        tracks = client.get_json_info("Tracks")
        clips = client.get_json_info("Clips")
        labels = client.get_json_info("Labels")
        recent_files = client.get_recent_files()
        recent_dirs = client.get_recent_dirs()
        return build_live_project_info(tracks, clips, labels), recent_files, recent_dirs

    with AudacityPipeClient() as managed:
        return load_live_project(managed)
