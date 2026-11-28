"""Automatic discovery of the original source media file for Audacity projects."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .aup import AudacityProjectInfo
from .ffmpeg import FFmpegError, probe_media

MEDIA_EXTENSIONS = frozenset(
    {
        ".mp3",
        ".m4a",
        ".aac",
        ".opus",
        ".ogg",
        ".oga",
        ".flac",
        ".wav",
        ".wave",
        ".aif",
        ".aiff",
        ".mp2",
        ".wma",
        ".ac3",
        ".wv",
        ".mka",
        ".mp4",
        ".m4v",
        ".mkv",
        ".mov",
        ".webm",
        ".avi",
        ".ts",
    }
)

PROJECT_EXTENSIONS = frozenset({".aup", ".aup3", ".aup4", ".txt", ".tsv", ".labels"})
DURATION_MATCH_TOLERANCE_SEC = 0.5
_TRAILING_STREAM_NUM_RE = re.compile(r"^(?P<base>.+?)\s+\d+$")
_RECENT_KEY_RE = re.compile(r"^file(?P<num>\d+)$", re.IGNORECASE)


class MediaDiscoveryError(FileNotFoundError):
    """Raised when the original media file cannot be resolved automatically."""


@dataclass
class AudacityConfig:
    recent_files: list[Path] = field(default_factory=list)  # newest first
    search_dirs: list[Path] = field(default_factory=list)


@dataclass(frozen=True)
class DiscoveryResult:
    path: Path
    reason: str


def default_audacity_cfg_paths() -> list[Path]:
    """Return platform-standard candidate locations for Audacity's audacity.cfg."""
    home = Path.home()
    candidates: list[Path] = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "audacity" / "audacity.cfg")
    elif sys.platform == "darwin":
        candidates.append(home / "Library" / "Application Support" / "audacity" / "audacity.cfg")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            candidates.append(Path(xdg) / "audacity" / "audacity.cfg")
        candidates.append(home / ".config" / "audacity" / "audacity.cfg")
        candidates.append(home / ".audacity-data" / "audacity.cfg")
    return candidates


def parse_audacity_cfg(cfg_path: Path) -> AudacityConfig:
    """Parse [RecentFiles] and [Directories/*] entries from an Audacity audacity.cfg file."""
    if not cfg_path.is_file():
        return AudacityConfig()

    section = ""
    numbered_recent: list[tuple[int, Path]] = []
    dir_map: dict[str, Path] = {}

    with cfg_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
                continue
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not value:
                continue

            sec_lower = section.lower()
            if sec_lower == "recentfiles":
                match = _RECENT_KEY_RE.match(key)
                if match:
                    numbered_recent.append((int(match.group("num")), Path(value)))
            elif sec_lower in ("directories/import", "directories/open"):
                key_lower = key.lower()
                if key_lower in ("lastused", "default"):
                    dir_map[f"{sec_lower}/{key_lower}"] = Path(value)
            elif sec_lower == "directories" and key.lower() in (
                "defaultopenpath",
                "open",
                "import",
            ):
                dir_map[f"directories/{key.lower()}"] = Path(value)

    # Audacity stores RecentFiles in reverse order: highest fileNN is the most recent.
    numbered_recent.sort(key=lambda item: item[0], reverse=True)
    recent_files = [path for _, path in numbered_recent]

    dir_priority = (
        "directories/import/lastused",
        "directories/open/lastused",
        "directories/import/default",
        "directories/open/default",
        "directories/import",
        "directories/open",
        "directories/defaultopenpath",
    )
    search_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for dkey in dir_priority:
        path = dir_map.get(dkey)
        if path is not None and path not in seen_dirs:
            seen_dirs.add(path)
            search_dirs.append(path)

    return AudacityConfig(recent_files=recent_files, search_dirs=search_dirs)


def _is_media_file(path: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix in PROJECT_EXTENSIONS:
        return False
    return suffix in MEDIA_EXTENSIONS and path.is_file()


def running_audacity_media_args(proc_root: Path = Path("/proc")) -> list[Path]:
    """Return existing media file arguments from running Audacity processes on Linux."""
    if not sys.platform.startswith("linux") or not proc_root.is_dir():
        return []

    found: list[Path] = []
    seen: set[Path] = set()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []

    for entry in entries:
        if not entry.name.isdigit():
            continue
        cmdline_path = entry / "cmdline"
        try:
            raw = cmdline_path.read_bytes()
        except OSError:
            continue
        parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
        if not parts:
            continue
        exe_name = Path(parts[0]).name.lower()
        if "audacity" not in exe_name:
            continue
        cwd: Path | None = None
        try:
            cwd = (entry / "cwd").resolve()
        except OSError:
            cwd = None
        for arg in parts[1:]:
            if arg.startswith("-"):
                continue
            cand = Path(arg)
            if not cand.is_absolute() and cwd is not None:
                cand = cwd / cand
            if _is_media_file(cand):
                resolved = cand.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
    return found


def _collect_expected_stems(project: AudacityProjectInfo) -> list[str]:
    stems: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        cleaned = name.strip()
        if not cleaned:
            return
        for candidate in (cleaned, Path(cleaned).stem):
            low = candidate.lower()
            if low and low not in seen:
                seen.add(low)
                stems.append(candidate)
        match = _TRAILING_STREAM_NUM_RE.match(cleaned)
        if match:
            base = match.group("base").strip()
            if base and base.lower() not in seen:
                seen.add(base.lower())
                stems.append(base)

    for track in project.wave_tracks:
        add(track.name)
        for clip in track.clips:
            add(clip.name)

    if project.source_kind == "labels_txt":
        add(project.path.stem)

    return stems


def _expected_sequence_duration(project: AudacityProjectInfo) -> float | None:
    durations = [
        clip.sequence_duration
        for track in project.wave_tracks
        for clip in track.clips
        if clip.has_sequence_info and clip.sequence_duration > 0
    ]
    return max(durations) if durations else None


def _matches_duration(path: Path, expected_duration: float, ffprobe_bin: str) -> bool:
    try:
        info = probe_media(path, ffprobe_bin=ffprobe_bin)
    except (FileNotFoundError, FFmpegError):
        return False
    if info.duration is None:
        return False
    return abs(info.duration - expected_duration) <= DURATION_MATCH_TOLERANCE_SEC


def _find_matching_in_dir(directory: Path, stem_lowers: set[str]) -> list[Path]:
    if not directory.is_dir():
        return []
    matches: list[Path] = []
    try:
        for item in sorted(directory.iterdir()):
            if _is_media_file(item) and item.stem.lower() in stem_lowers:
                matches.append(item.resolve())
    except OSError:
        return []
    return matches


def discover_media_file(
    project: AudacityProjectInfo,
    *,
    extra_recent_files: Sequence[Path] = (),
    extra_dirs: Sequence[Path] = (),
    audacity_cfg: Path | None = None,
    proc_root: Path = Path("/proc"),
    ffprobe_bin: str = "ffprobe",
) -> DiscoveryResult:
    """Resolve the original source media file without prompting the user."""
    stems = _collect_expected_stems(project)
    stem_lowers = {s.lower() for s in stems}
    expected_dur = _expected_sequence_duration(project)

    cfg_paths = [audacity_cfg] if audacity_cfg is not None else default_audacity_cfg_paths()
    recent_files: list[Path] = []
    search_dirs: list[Path] = []
    seen_recent: set[Path] = set()
    seen_dirs: set[Path] = set()

    def add_recent(path: Path) -> None:
        if _is_media_file(path):
            resolved = path.resolve()
            if resolved not in seen_recent:
                seen_recent.add(resolved)
                recent_files.append(resolved)

    def add_dir(path: Path) -> None:
        if path.is_dir():
            resolved = path.resolve()
            if resolved not in seen_dirs:
                seen_dirs.add(resolved)
                search_dirs.append(resolved)

    for p in extra_recent_files:
        add_recent(p)
    for d in extra_dirs:
        add_dir(d)

    for cfg_path in cfg_paths:
        cfg = parse_audacity_cfg(cfg_path)
        for p in cfg.recent_files:
            add_recent(p)
        for d in cfg.search_dirs:
            add_dir(d)

    if project.source_kind != "live_pipe":
        add_dir(project.path.parent)

    proc_candidates = running_audacity_media_args(proc_root=proc_root)

    # Ordered (candidate_path, source_label) pairs whose stem matches the track/clip name
    stem_candidates: list[tuple[Path, str]] = []
    seen_candidates: set[Path] = set()

    def add_stem_candidate(path: Path, source_label: str) -> None:
        resolved = path.resolve()
        if resolved not in seen_candidates:
            seen_candidates.add(resolved)
            stem_candidates.append((resolved, source_label))

    for p in proc_candidates:
        if not stem_lowers or p.stem.lower() in stem_lowers:
            add_stem_candidate(p, "running Audacity command line")

    for p in recent_files:
        if stem_lowers and p.stem.lower() in stem_lowers:
            add_stem_candidate(p, "Audacity RecentFiles")

    for directory in search_dirs:
        if stem_lowers:
            for match in _find_matching_in_dir(directory, stem_lowers):
                add_stem_candidate(match, f"directory {directory}")

    # Pass 1: if sequence duration is known, prefer a stem match whose duration also matches
    if expected_dur is not None:
        for path, source_label in stem_candidates:
            if _matches_duration(path, expected_dur, ffprobe_bin):
                return DiscoveryResult(
                    path=path,
                    reason=f"from {source_label} (stem + duration match)",
                )

    # Pass 2: best stem match (most recent / highest priority source)
    if stem_candidates:
        path, source_label = stem_candidates[0]
        return DiscoveryResult(path=path, reason=f"from {source_label} (stem match)")

    # Pass 3: user renamed the track — match by exact duration against running cmdline / RecentFiles
    if expected_dur is not None:
        duration_matches: list[tuple[Path, str]] = []
        for p in proc_candidates:
            if _matches_duration(p, expected_dur, ffprobe_bin):
                duration_matches.append((p, "running Audacity command line"))
        for p in recent_files:
            if p not in {m[0] for m in duration_matches} and _matches_duration(
                p, expected_dur, ffprobe_bin
            ):
                duration_matches.append((p, "Audacity RecentFiles"))
        if len(duration_matches) == 1:
            path, source_label = duration_matches[0]
            return DiscoveryResult(path=path, reason=f"from {source_label} (duration match)")

    hint = ""
    if recent_files:
        preview = ", ".join(str(p) for p in recent_files[:3])
        hint = f" Recent Audacity media files: {preview}."
    raise MediaDiscoveryError(
        "Could not automatically determine the original media file "
        f"(looked for stems {stems!r}). Pass the original media file path explicitly.{hint}"
    )
