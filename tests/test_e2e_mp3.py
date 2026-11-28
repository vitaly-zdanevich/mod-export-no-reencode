"""Real end-to-end regression tests on checked-in audio.mp3 + edit.aup / edit.aup3 / labels.txt.

Verifies both:
1. Exact stream copy (no re-encoding): every MP3 packet payload hash in the exported output exists
   verbatim in the source audio.mp3 (proving FFmpeg copied frames without re-encoding).
2. Acoustic correctness: the 880 Hz middle segment [2s..4s] is removed while the 440 Hz
   first segment [0s..2s] and 660 Hz final segment [4s..6s] remain intact.
"""

from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar

from mod_export_no_reencode.cli import main
from mod_export_no_reencode.ffmpeg import probe_media

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
AUDIO_MP3 = FIXTURES_DIR / "audio.mp3"
EDIT_AUP = FIXTURES_DIR / "edit.aup"
EDIT_AUP3 = FIXTURES_DIR / "edit.aup3"
LABELS_TXT = FIXTURES_DIR / "labels.txt"


def _packet_hashes(media_path: Path) -> list[str]:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_packets",
            "-show_entries",
            "packet=data_hash",
            "-show_data_hash",
            "md5",
            "-of",
            "json",
            str(media_path),
        ],
        text=True,
    )
    packets = json.loads(out).get("packets") or []
    return [str(pkt["data_hash"]) for pkt in packets if "data_hash" in pkt]


def _dominant_tone_hz(
    media_path: Path,
    start_s: float,
    duration_s: float,
    candidates: tuple[float, ...] = (440.0, 660.0, 880.0),
) -> tuple[float, dict[float, float]]:
    """Decode a slice to mono s16le PCM and return (dominant_freq, magnitudes_by_freq)."""
    rate = 44100
    pcm = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(media_path),
            "-ss",
            f"{start_s:.3f}",
            "-t",
            f"{duration_s:.3f}",
            "-ac",
            "1",
            "-ar",
            str(rate),
            "-f",
            "s16le",
            "-",
        ]
    )
    sample_count = len(pcm) // 2
    samples = struct.unpack(f"<{sample_count}h", pcm[: sample_count * 2])
    mags: dict[float, float] = {}
    for freq in candidates:
        omega = 2.0 * math.pi * freq / rate
        re = sum(s * math.cos(omega * i) for i, s in enumerate(samples))
        im = sum(s * math.sin(omega * i) for i, s in enumerate(samples))
        mags[freq] = math.hypot(re, im) / sample_count
    dominant = max(mags, key=lambda f: mags[f])
    return dominant, mags


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
class RealMp3E2ETests(unittest.TestCase):
    source_hashes: ClassVar[set[str]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.source_hashes = set(_packet_hashes(AUDIO_MP3))
        assert len(cls.source_hashes) > 100

    def _assert_stream_copied_mp3(self, out_mp3: Path) -> None:
        self.assertTrue(out_mp3.is_file())
        info = probe_media(out_mp3)
        self.assertEqual(len(info.audio_streams), 1)
        self.assertEqual(info.audio_streams[0].codec_name, "mp3")
        self.assertEqual(info.audio_streams[0].sample_rate, 44100)
        assert info.duration is not None
        self.assertAlmostEqual(info.duration, 4.0, delta=0.15)

        # Every exported MP3 packet payload must come verbatim from audio.mp3 (zero re-encoding)
        out_hashes = _packet_hashes(out_mp3)
        self.assertGreater(len(out_hashes), 100)
        unmatched = [h for h in out_hashes if h not in self.source_hashes]
        self.assertEqual(unmatched, [], "Exported MP3 contains re-encoded/non-original packets")

        # Acoustic check: first half is 440 Hz, second half is 660 Hz (880 Hz middle removed)
        dom1, mags1 = _dominant_tone_hz(out_mp3, 0.5, 1.0)
        dom2, mags2 = _dominant_tone_hz(out_mp3, 2.5, 1.0)
        self.assertEqual(dom1, 440.0)
        self.assertGreater(mags1[440.0], 5000.0)
        self.assertLess(mags1[880.0], 100.0)
        self.assertEqual(dom2, 660.0)
        self.assertGreater(mags2[660.0], 5000.0)
        self.assertLess(mags2[880.0], 100.0)

    def test_real_mp3_with_legacy_aup_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "from_aup.mp3"
            rc = main([str(EDIT_AUP), str(AUDIO_MP3), "-o", str(out), "--strict"])
            self.assertEqual(rc, 0)
            self._assert_stream_copied_mp3(out)

    def test_real_mp3_with_aup3_clips_and_project_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "from_aup3_clips.mp3"
            rc = main(
                [
                    str(EDIT_AUP3),
                    str(AUDIO_MP3),
                    "--mode",
                    "clips",
                    "--apply-project-tags",
                    "-o",
                    str(out),
                    "--strict",
                ]
            )
            self.assertEqual(rc, 0)
            self._assert_stream_copied_mp3(out)

            tags_raw = subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(out)],
                text=True,
            )
            tags = (json.loads(tags_raw).get("format") or {}).get("tags") or {}
            self.assertEqual(tags.get("title"), "Fixture Edited")
            self.assertEqual(tags.get("artist"), "Fixture Artist")

    def test_real_mp3_with_aup3_labels_invert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "from_aup3_labels.mp3"
            rc = main(
                [
                    str(EDIT_AUP3),
                    str(AUDIO_MP3),
                    "--mode",
                    "labels",
                    "--invert",
                    "-o",
                    str(out),
                    "--strict",
                ]
            )
            self.assertEqual(rc, 0)
            self._assert_stream_copied_mp3(out)

    def test_real_mp3_split_from_labels_txt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "splits"
            rc = main([str(LABELS_TXT), str(AUDIO_MP3), "--split", "-o", str(out_dir), "--strict"])
            self.assertEqual(rc, 0)

            files = sorted(out_dir.glob("*.mp3"))
            self.assertEqual(
                [f.name for f in files], ["01_Part 1 (440Hz).mp3", "02_Part 2 (660Hz).mp3"]
            )

            for path, expected_freq in zip(files, (440.0, 660.0), strict=True):
                info = probe_media(path)
                self.assertEqual(info.audio_streams[0].codec_name, "mp3")
                assert info.duration is not None
                self.assertAlmostEqual(info.duration, 2.0, delta=0.1)
                out_hashes = _packet_hashes(path)
                self.assertTrue(all(h in self.source_hashes for h in out_hashes))
                dom, mags = _dominant_tone_hz(path, 0.5, 1.0)
                self.assertEqual(dom, expected_freq)
                self.assertGreater(mags[expected_freq], 5000.0)


if __name__ == "__main__":
    unittest.main()
