"""Lossless compressed-bitstream helpers: Opus output_gain, MP3 global_gain, ReplayGain, chapters."""

from __future__ import annotations

import math
import re
import struct
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

# One step of MPEG Layer III global_gain equals 2^(1/4) ≈ 1.50515 dB.
MP3_GAIN_STEP_DB = 20.0 * math.log10(2.0**0.25)
MIN_AUDIBLE_LINEAR_GAIN = 1e-5
MIN_GAIN_DB = -96.0


@dataclass(frozen=True)
class Chapter:
    """A chapter marker on the exported output timeline (seconds)."""

    start: float
    end: float
    title: str = ""

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


def linear_gain_to_db(gain: float) -> float:
    """Convert a linear amplitude multiplier to decibels (clamped for 0/near-0)."""
    if gain <= MIN_AUDIBLE_LINEAR_GAIN:
        return MIN_GAIN_DB
    return 20.0 * math.log10(gain)


def evaluate_envelope_gain(
    points: Sequence[tuple[float, float]],
    t: float,
    default_val: float = 1.0,
) -> float:
    """Evaluate Audacity-style clip envelope gain at clip-relative time ``t`` (seconds)."""
    if not points:
        return default_val
    if t <= points[0][0]:
        return points[0][1]
    if t >= points[-1][0]:
        return points[-1][1]

    # Binary search for surrounding control points
    lo = 0
    hi = len(points) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if points[mid][0] <= t:
            lo = mid
        else:
            hi = mid

    t0, v0 = points[lo]
    t1, v1 = points[hi]
    span = t1 - t0
    if span <= 1e-12:
        return v1
    frac = (t - t0) / span
    if v0 > 0.0 and v1 > 0.0:
        # Audacity interpolates envelopes exponentially (linear in dB).
        return float(v0 * ((v1 / v0) ** frac))
    return v0 + (v1 - v0) * frac


_REPLAYGAIN_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)")


def parse_replaygain_db(tags: dict[str, str]) -> float:
    """Return existing REPLAYGAIN_TRACK_GAIN value in dB from container tags, or 0.0."""
    for key, value in tags.items():
        if key.strip().upper() == "REPLAYGAIN_TRACK_GAIN":
            match = _REPLAYGAIN_RE.search(value)
            if match:
                return float(match.group(1))
    return 0.0


def _escape_ffmetadata_value(value: str) -> str:
    """Escape characters with special meaning in FFmpeg ffmetadata files."""
    out: list[str] = []
    for ch in value:
        if ch in ("\\", "=", ";", "#"):
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\\n")
        elif ch == "\r":
            continue
        else:
            out.append(ch)
    return "".join(out)


def format_ffmetadata_chapters(chapters: Sequence[Chapter]) -> str:
    """Format chapters in FFmpeg's ``;FFMETADATA1`` syntax."""
    lines = [";FFMETADATA1"]
    for idx, ch in enumerate(chapters, start=1):
        start_ms = max(0, round(ch.start * 1000.0))
        end_ms = max(start_ms + 1, round(ch.end * 1000.0))
        title = ch.title.strip() or f"Chapter {idx}"
        lines.extend(
            [
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={start_ms}",
                f"END={end_ms}",
                f"title={_escape_ffmetadata_value(title)}",
            ]
        )
    return "\n".join(lines) + "\n"


def _format_vorbis_chapter_ts(seconds: float) -> str:
    total_ms = max(0, round(seconds * 1000.0))
    ms = total_ms % 1000
    total_sec = total_ms // 1000
    sec = total_sec % 60
    total_min = total_sec // 60
    mins = total_min % 60
    hours = total_min // 60
    return f"{hours:02d}:{mins:02d}:{sec:02d}.{ms:03d}"


def vorbis_comment_chapter_tags(chapters: Sequence[Chapter]) -> list[tuple[str, str]]:
    """Build Vorbis Comment ``CHAPTER###`` / ``CHAPTER###NAME`` tag pairs (Ogg Vorbis / FLAC)."""
    tags: list[tuple[str, str]] = []
    for idx, ch in enumerate(chapters, start=1):
        title = ch.title.strip() or f"Chapter {idx}"
        tags.append((f"CHAPTER{idx:03d}", _format_vorbis_chapter_ts(ch.start)))
        tags.append((f"CHAPTER{idx:03d}NAME", title))
    return tags


# --- Ogg CRC-32 & OpusHead output_gain (RFC 7845 §5.1) ---


def _build_ogg_crc_table() -> tuple[int, ...]:
    table: list[int] = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) if (r & 0x80000000) else (r << 1)
            r &= 0xFFFFFFFF
        table.append(r)
    return tuple(table)


_OGG_CRC_TABLE = _build_ogg_crc_table()


def ogg_crc32(page: bytes | bytearray) -> int:
    """Compute Ogg CRC-32 (polynomial 0x04C11DB7, MSB-first, init 0, no final XOR)."""
    crc = 0
    for byte in page:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _OGG_CRC_TABLE[((crc >> 24) ^ byte) & 0xFF]
    return crc


def apply_opus_output_gain(path: Path, gain_db: float) -> float:
    """Losslessly adjust Ogg Opus ``OpusHead`` ``output_gain`` in place.

    Adds ``gain_db`` (in Q7.8 fixed-point, 1/256 dB precision) to the existing
    ``output_gain`` field on the first Ogg page and recomputes the Ogg page CRC.
    Returns the exact applied delta in dB.
    """
    delta_q78 = round(gain_db * 256.0)
    if delta_q78 == 0:
        return 0.0

    with path.open("r+b") as fh:
        hdr = fh.read(27)
        if len(hdr) < 27 or hdr[:4] != b"OggS":
            raise ValueError(f"Not a valid Ogg file (missing OggS magic): {path}")

        n_segs = hdr[26]
        seg_table = fh.read(n_segs)
        if len(seg_table) < n_segs:
            raise ValueError(f"Truncated Ogg segment table in {path}")

        body_len = sum(seg_table)
        body = fh.read(body_len)
        if len(body) < body_len or len(body) < 19 or body[:8] != b"OpusHead":
            raise ValueError(f"First Ogg page does not contain an OpusHead header: {path}")

        page = bytearray(hdr + seg_table + body)
        gain_offset = 27 + n_segs + 16
        old_q78 = int(struct.unpack_from("<h", page, gain_offset)[0])
        new_q78 = max(-32768, min(32767, old_q78 + delta_q78))
        actual_delta = new_q78 - old_q78
        if actual_delta == 0:
            return 0.0

        struct.pack_into("<h", page, gain_offset, new_q78)
        # Zero CRC field before recomputing page checksum
        page[22:26] = b"\x00\x00\x00\x00"
        crc = ogg_crc32(page)
        struct.pack_into("<I", page, 22, crc)

        fh.seek(0)
        fh.write(page)

    return actual_delta / 256.0


# --- MPEG-1 / MPEG-2 / MPEG-2.5 Layer III global_gain (1.5 dB steps) ---

_MP3_BITRATES_V1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MP3_BITRATES_V2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_MP3_SAMPLE_RATES = {
    3: (44100, 48000, 32000),  # MPEG-1
    2: (22050, 24000, 16000),  # MPEG-2
    0: (11025, 12000, 8000),  # MPEG-2.5
}


def _read_bits(buf: bytearray, bit_offset: int, width: int) -> int:
    val = 0
    for i in range(width):
        pos = bit_offset + i
        byte_val = buf[pos >> 3]
        bit = (byte_val >> (7 - (pos & 7))) & 1
        val = (val << 1) | bit
    return val


def _write_bits(buf: bytearray, bit_offset: int, width: int, value: int) -> None:
    for i in range(width):
        pos = bit_offset + i
        shift = 7 - (pos & 7)
        bit = (value >> (width - 1 - i)) & 1
        if bit:
            buf[pos >> 3] |= 1 << shift
        else:
            buf[pos >> 3] &= ~(1 << shift)


def _mp3_crc16(header_tail: bytes | bytearray, side_info: bytes | bytearray) -> int:
    """Compute ISO/IEC 11172-3 CRC-16 (poly 0x8005, init 0xFFFF) over header[2:4] + side_info."""
    crc = 0xFFFF
    for chunk in (header_tail, side_info):
        for byte in chunk:
            crc ^= byte << 8
            for _ in range(8):
                crc = ((crc << 1) ^ 0x8005) if (crc & 0x8000) else (crc << 1)
                crc &= 0xFFFF
    return crc


def _skip_id3v2(data: bytes | bytearray) -> int:
    pos = 0
    while pos + 10 <= len(data) and data[pos : pos + 3] == b"ID3":
        flags = data[pos + 5]
        size = (
            ((data[pos + 6] & 0x7F) << 21)
            | ((data[pos + 7] & 0x7F) << 14)
            | ((data[pos + 8] & 0x7F) << 7)
            | (data[pos + 9] & 0x7F)
        )
        footer = 10 if (flags & 0x10) else 0
        pos += 10 + size + footer
    return pos


def _parse_mp3_header(
    data: bytes | bytearray, pos: int
) -> tuple[int, int, int, int, bool, int, int] | None:
    """Parse a 4-byte MPEG Layer III header at ``pos``.

    Returns ``(version_id, sample_rate, spf, nch, has_crc, side_info_len, frame_size)`` or None.
    """
    if pos + 4 > len(data):
        return None
    b0, b1, b2, b3 = data[pos], data[pos + 1], data[pos + 2], data[pos + 3]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None
    version_id = (b1 >> 3) & 0x03
    layer = (b1 >> 1) & 0x03
    if version_id == 1 or layer != 1:
        return None
    br_idx = (b2 >> 4) & 0x0F
    sr_idx = (b2 >> 2) & 0x03
    if br_idx == 0 or br_idx == 15 or sr_idx == 3:
        return None
    padding = (b2 >> 1) & 0x01
    has_crc = (b1 & 0x01) == 0
    nch = 1 if ((b3 >> 6) & 0x03) == 3 else 2

    sr = _MP3_SAMPLE_RATES[version_id][sr_idx]
    if version_id == 3:
        kbps = _MP3_BITRATES_V1[br_idx]
        spf = 1152
        frame_size = (144 * kbps * 1000) // sr + padding
        side_info_len = 17 if nch == 1 else 32
    else:
        kbps = _MP3_BITRATES_V2[br_idx]
        spf = 576
        frame_size = (72 * kbps * 1000) // sr + padding
        side_info_len = 9 if nch == 1 else 17

    if frame_size < 4 + (2 if has_crc else 0) + side_info_len or pos + frame_size > len(data):
        return None
    return (version_id, sr, spf, nch, has_crc, side_info_len, frame_size)


def apply_mp3_global_gain(path: Path, gain_db_at: Callable[[float], float]) -> tuple[int, int]:
    """Losslessly modify MPEG Layer III ``global_gain`` per frame (1.5 dB steps).

    ``gain_db_at(t_sec)`` is evaluated at each audio frame's midpoint time on the
    output timeline. Supports MPEG-1, MPEG-2, and MPEG-2.5 Layer III (mono/stereo,
    with or without CRC-16) and skips Xing/Info/VBRI header frames.

    Returns ``(modified_frames, total_audio_frames)``.
    """
    data = bytearray(path.read_bytes())
    end = len(data)
    if end >= 128 and data[end - 128 : end - 125] == b"TAG":
        end -= 128

    pos = _skip_id3v2(data)
    audio_time = 0.0
    total_frames = 0
    modified_frames = 0
    changed_any = False

    while pos + 4 <= end:
        parsed = _parse_mp3_header(data, pos)
        if parsed is None:
            pos += 1
            continue

        version_id, sr, spf, nch, has_crc, side_info_len, frame_size = parsed
        if pos + frame_size > end:
            break

        side_start = pos + 4 + (2 if has_crc else 0)
        xing_pos = side_start + side_info_len
        is_xing = (
            xing_pos + 4 <= pos + frame_size
            and bytes(data[xing_pos : xing_pos + 4]) in (b"Xing", b"Info")
        ) or (pos + 40 <= pos + frame_size and bytes(data[pos + 36 : pos + 40]) == b"VBRI")

        if is_xing:
            pos += frame_size
            continue

        frame_dur = spf / sr
        t_mid = audio_time + 0.5 * frame_dur
        gain_db = gain_db_at(t_mid)
        delta_steps = round(gain_db / MP3_GAIN_STEP_DB)

        total_frames += 1
        audio_time += frame_dur

        if delta_steps != 0:
            if version_id == 3:
                n_granules = 2
                granule_bits = 59
                base_bits = 18 if nch == 1 else 20
            else:
                n_granules = 1
                granule_bits = 63
                base_bits = 9 if nch == 1 else 10

            frame_changed = False
            for gr in range(n_granules):
                for ch in range(nch):
                    entry_bit = side_start * 8 + base_bits + (gr * nch + ch) * granule_bits
                    part2_3_length = _read_bits(data, entry_bit, 12)
                    if part2_3_length == 0:
                        continue
                    gain_bit = entry_bit + 21
                    old_gain = _read_bits(data, gain_bit, 8)
                    new_gain = max(0, min(255, old_gain + delta_steps))
                    if new_gain != old_gain:
                        _write_bits(data, gain_bit, 8, new_gain)
                        frame_changed = True

            if frame_changed:
                if has_crc:
                    crc = _mp3_crc16(
                        data[pos + 2 : pos + 4], data[side_start : side_start + side_info_len]
                    )
                    struct.pack_into(">H", data, pos + 4, crc)
                modified_frames += 1
                changed_any = True

        pos += frame_size

    if changed_any:
        path.write_bytes(data)

    return (modified_frames, total_frames)
