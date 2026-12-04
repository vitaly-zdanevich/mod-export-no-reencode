"""Unit and E2E tests for lossless volume (Opus/MP3/ReplayGain) and chapter embedding."""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from mod_export_no_reencode.aup import BinXmlNode, encode_binary_xml
from mod_export_no_reencode.bitstream import (
    Chapter,
    _mp3_crc16,
    apply_mp3_global_gain,
    apply_opus_output_gain,
    evaluate_envelope_gain,
    format_ffmetadata_chapters,
    linear_gain_to_db,
    parse_replaygain_db,
)
from mod_export_no_reencode.cli import main
from mod_export_no_reencode.ffmpeg import probe_media

FIXTURE_MP3 = Path(__file__).resolve().parent / "fixtures" / "audio.mp3"


def _write_aup3(path: Path, project_node: BinXmlNode) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("CREATE TABLE project (id INTEGER PRIMARY KEY, dict BLOB, doc BLOB)")
        dict_blob, doc_blob = encode_binary_xml(project_node, char_size=1)
        con.execute("INSERT INTO project (id, dict, doc) VALUES (1, ?, ?)", (dict_blob, doc_blob))
        con.commit()
    finally:
        con.close()


def _make_clip_node(
    *,
    name: str,
    offset: float,
    trim_left: float,
    trim_right: float,
    num_samples: int,
    envelope: list[tuple[float, float]] | None = None,
) -> BinXmlNode:
    children: list[BinXmlNode] = [BinXmlNode("sequence", {"numsamples": str(num_samples)})]
    if envelope:
        env_children = [
            BinXmlNode("controlpoint", {"t": f"{t:.6f}", "val": f"{val:.6f}"})
            for t, val in envelope
        ]
        children.append(
            BinXmlNode("envelope", {"numpoints": str(len(envelope))}, children=env_children)
        )
    return BinXmlNode(
        "waveclip",
        {
            "offset": f"{offset:.6f}",
            "trimLeft": f"{trim_left:.6f}",
            "trimRight": f"{trim_right:.6f}",
            "name": name,
        },
        children=children,
    )


def _rms_db(path: Path, ss: float = 0.0, duration: float | None = None) -> float:
    cmd = ["ffmpeg", "-v", "error", "-i", str(path)]
    if ss > 0.0:
        cmd.extend(["-ss", f"{ss:.3f}"])
    if duration is not None:
        cmd.extend(["-t", f"{duration:.3f}"])
    cmd.extend(["-ac", "1", "-ar", "44100", "-f", "s16le", "-"])
    pcm = subprocess.check_output(cmd)
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    rms = math.sqrt(sum(s * s for s in samples) / max(1, len(samples)))
    return 20.0 * math.log10(max(rms, 1e-6) / 32768.0)


def _probe_chapters(path: Path) -> list[tuple[float, float, str]]:
    raw = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_chapters", "-show_format", "-of", "json", str(path)],
        text=True,
    )
    payload = json.loads(raw)
    fmt_tags = payload.get("format", {}).get("tags") or {}
    result: list[tuple[float, float, str]] = []
    for idx, ch in enumerate(payload.get("chapters") or [], start=1):
        title = str((ch.get("tags") or {}).get("title", ""))
        if not title:
            # FFmpeg's FLAC demuxer leaves the final CHAPTERnnnNAME in format.tags when no
            # subsequent tag follows it in the Vorbis Comment block.
            title = str(fmt_tags.get(f"CHAPTER{idx:03d}NAME", ""))
        result.append((float(ch["start_time"]), float(ch["end_time"]), title))
    return result


class BitstreamUnitTests(unittest.TestCase):
    def test_envelope_exponential_interpolation_and_bounds(self) -> None:
        pts = [(1.0, 0.25), (3.0, 1.0)]
        self.assertAlmostEqual(evaluate_envelope_gain(pts, 0.0), 0.25, places=6)
        self.assertAlmostEqual(evaluate_envelope_gain(pts, 2.0), 0.5, places=6)
        self.assertAlmostEqual(evaluate_envelope_gain(pts, 5.0), 1.0, places=6)
        self.assertAlmostEqual(evaluate_envelope_gain([], 2.0, default_val=0.8), 0.8, places=6)

    def test_parse_replaygain_and_ffmetadata_escaping(self) -> None:
        self.assertAlmostEqual(
            parse_replaygain_db({"replaygain_track_gain": "-3.25 dB"}), -3.25, places=4
        )
        self.assertAlmostEqual(parse_replaygain_db({"TITLE": "Song"}), 0.0, places=4)
        self.assertLess(linear_gain_to_db(0.0), -90.0)

        meta = format_ffmetadata_chapters([Chapter(0.0, 5.5, "A=B;C#D\\E")])
        self.assertIn("START=0", meta)
        self.assertIn("END=5500", meta)
        self.assertIn(r"title=A\=B\;C\#D\\E", meta)

    def test_mp3_crc16_recomputed_on_protected_frame(self) -> None:
        # Build a synthetic MPEG-1 Layer III mono 128 kbps 44.1 kHz frame WITH protection_bit=0 (CRC)
        frame_size = 417
        frame = bytearray(frame_size)
        # Header: sync 0xFFE, MPEG-1 (11), Layer III (01), protection=0 (CRC present) -> 0xFA
        frame[0] = 0xFF
        frame[1] = 0xFA
        frame[2] = 0x90  # 128 kbps (9), 44.1 kHz (0), padding=0
        frame[3] = 0xC0  # mono
        # Side info starts at offset 6 (4 header + 2 CRC), 17 bytes.
        # Set part2_3_length > 0 and global_gain = 150 at gr=0, ch=0 (bit 18..30 and bit 39..47).
        # bit 18..29 (12 bits): set to 100 (0x064)
        # bit 39..46 (8 bits): set to 150 (0x96)
        side_start = 6
        for bit_i in range(12):
            if (100 >> (11 - bit_i)) & 1:
                pos = side_start * 8 + 18 + bit_i
                frame[pos >> 3] |= 1 << (7 - (pos & 7))
        for bit_i in range(8):
            if (150 >> (7 - bit_i)) & 1:
                pos = side_start * 8 + 39 + bit_i
                frame[pos >> 3] |= 1 << (7 - (pos & 7))
        init_crc = _mp3_crc16(frame[2:4], frame[6:23])
        struct.pack_into(">H", frame, 4, init_crc)

        with tempfile.TemporaryDirectory() as tmp:
            mp3_path = Path(tmp) / "crc.mp3"
            mp3_path.write_bytes(frame)
            mod, total = apply_mp3_global_gain(mp3_path, lambda _t: -6.0)
            self.assertEqual((mod, total), (1, 1))
            patched = mp3_path.read_bytes()
            expected_crc = _mp3_crc16(patched[2:4], patched[6:23])
            actual_crc = struct.unpack_from(">H", patched, 4)[0]
            self.assertEqual(actual_crc, expected_crc)
            self.assertNotEqual(actual_crc, init_crc)


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required for E2E tests"
)
class LosslessGainAndChaptersE2ETests(unittest.TestCase):
    def test_e2e_opus_output_gain_and_stacking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "tone.opus"
            for enc_args in (["-c:a", "libopus"], ["-c:a", "opus", "-strict", "-2"]):
                res = subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:duration=4",
                        "-af",
                        "volume=-12dB",
                        *enc_args,
                        str(src),
                    ],
                    capture_output=True,
                )
                if res.returncode == 0 and src.exists():
                    break
            else:
                self.skipTest("No Opus encoder available in FFmpeg")

            src_info = probe_media(src)
            assert src_info.duration is not None
            orig_rms = _rms_db(src, 0.4, 3.0)

            # Build .aup3 with Audacity track gain = -6.0 dB (linear ~0.501187)
            rate = 48000.0
            total_samples = round(src_info.duration * rate)
            gain_minus_6db = 10.0 ** (-6.0 / 20.0)
            proj = BinXmlNode(
                "project",
                {"rate": f"{rate:.1f}", "audacityversion": "3.7.7"},
                children=[
                    BinXmlNode(
                        "wavetrack",
                        {
                            "name": "tone",
                            "rate": f"{rate:.1f}",
                            "gain": f"{gain_minus_6db:.8f}",
                            "pan": "0.0",
                            "mute": "0",
                            "solo": "0",
                        },
                        children=[
                            _make_clip_node(
                                name="tone",
                                offset=0.0,
                                trim_left=0.0,
                                trim_right=0.0,
                                num_samples=total_samples,
                            )
                        ],
                    )
                ],
            )
            aup3 = root / "gain.aup3"
            _write_aup3(aup3, proj)
            out = root / "quiet.opus"
            # --strict proves Opus track gain is handled cleanly with zero warnings
            rc = main([str(aup3), str(src), "-o", str(out), "--strict"])
            self.assertEqual(rc, 0)

            out_rms = _rms_db(out, 0.4, 3.0)
            self.assertAlmostEqual(out_rms - orig_rms, -6.0, delta=0.15)

            # Stacking another +6 dB directly via OpusHead restores original loudness
            applied = apply_opus_output_gain(out, +6.0)
            self.assertAlmostEqual(applied, 6.0, delta=0.02)
            restored_rms = _rms_db(out, 0.4, 3.0)
            self.assertAlmostEqual(restored_rms, orig_rms, delta=0.15)

    def test_e2e_mp3_global_gain_and_envelope_fade_in(self) -> None:
        self.assertTrue(FIXTURE_MP3.is_file())
        src_info = probe_media(FIXTURE_MP3)
        assert src_info.duration is not None
        orig_rms = _rms_db(FIXTURE_MP3, 0.2, 1.5)
        rate = 44100.0
        total_samples = round(src_info.duration * rate)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Constant track gain -6.0 dB via Audacity project (zero warnings under --strict)
            gain_minus_6db = 10.0 ** (-6.0 / 20.0)
            proj_gain = BinXmlNode(
                "project",
                {"rate": f"{rate:.1f}", "audacityversion": "3.7.7"},
                children=[
                    BinXmlNode(
                        "wavetrack",
                        {
                            "name": "audio",
                            "rate": f"{rate:.1f}",
                            "gain": f"{gain_minus_6db:.8f}",
                            "pan": "0.0",
                            "mute": "0",
                            "solo": "0",
                        },
                        children=[
                            _make_clip_node(
                                name="audio",
                                offset=0.0,
                                trim_left=0.0,
                                trim_right=0.0,
                                num_samples=total_samples,
                            )
                        ],
                    )
                ],
            )
            aup3_gain = root / "mp3_gain.aup3"
            _write_aup3(aup3_gain, proj_gain)
            out_gain = root / "mp3_gain.mp3"
            rc = main([str(aup3_gain), str(FIXTURE_MP3), "-o", str(out_gain), "--strict"])
            self.assertEqual(rc, 0)
            out_rms = _rms_db(out_gain, 0.2, 1.5)
            self.assertAlmostEqual(out_rms - orig_rms, -6.02, delta=0.3)

            # 2. Envelope fade-in on trimmed clip [0..2]: -18 dB at 0s -> 0 dB at 2s
            proj_env = BinXmlNode(
                "project",
                {"rate": f"{rate:.1f}", "audacityversion": "3.7.7"},
                children=[
                    BinXmlNode(
                        "wavetrack",
                        {
                            "name": "audio",
                            "rate": f"{rate:.1f}",
                            "gain": "1.0",
                            "pan": "0.0",
                            "mute": "0",
                            "solo": "0",
                        },
                        children=[
                            _make_clip_node(
                                name="audio",
                                offset=0.0,
                                trim_left=0.0,
                                trim_right=src_info.duration - 2.0,
                                num_samples=total_samples,
                                envelope=[(0.0, 0.125), (2.0, 1.0)],
                            )
                        ],
                    )
                ],
            )
            aup3_env = root / "mp3_env.aup3"
            _write_aup3(aup3_env, proj_env)
            out_env = root / "mp3_env.mp3"
            rc_env = main([str(aup3_env), str(FIXTURE_MP3), "-o", str(out_env), "--strict"])
            self.assertEqual(rc_env, 0)

            dec = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(out_env), "-f", "null", "-"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(dec.returncode, 0)
            self.assertEqual(dec.stderr.strip(), "")

            early = _rms_db(out_env, 0.1, 0.4)
            mid = _rms_db(out_env, 0.8, 0.4)
            late = _rms_db(out_env, 1.5, 0.4)
            self.assertLess(early, mid - 3.0)
            self.assertLess(mid, late - 3.0)

    def test_e2e_replaygain_tag_and_stacking_for_m4a_and_flac(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for ext, enc_args in (("m4a", ["-c:a", "aac"]), ("flac", ["-c:a", "flac"])):
                with self.subTest(fmt=ext):
                    src = root / f"src.{ext}"
                    extra_rg = ["-movflags", "use_metadata_tags"] if ext == "m4a" else []
                    subprocess.run(
                        [
                            "ffmpeg",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-y",
                            "-f",
                            "lavfi",
                            "-i",
                            "sine=frequency=440:duration=4",
                            *extra_rg,
                            "-metadata",
                            "REPLAYGAIN_TRACK_GAIN=-2.00 dB",
                            *enc_args,
                            str(src),
                        ],
                        check=True,
                    )
                    labels = root / f"all_{ext}.txt"
                    labels.write_text("0.0\t4.0\tAll\n", encoding="utf-8")
                    out = root / f"out.{ext}"
                    rc = main([str(labels), str(src), "--gain-db", "-3.5", "-o", str(out)])
                    self.assertEqual(rc, 0)
                    out_info = probe_media(out)
                    self.assertAlmostEqual(parse_replaygain_db(out_info.tags), -5.50, places=2)

    def test_e2e_chapters_across_formats_and_cut_timeline_remapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            labels_txt = root / "chapters.txt"
            labels_txt.write_text(
                "0.0\t0.0\tIntro\n3.0\t3.0\tMain Topic\n",
                encoding="utf-8",
            )

            # 1. Embed point-label chapters from labels.txt onto MP3, M4A, Opus, Vorbis, FLAC
            sources: list[tuple[str, Path]] = [("mp3", FIXTURE_MP3)]
            for name, ext, enc_candidates in (
                ("m4a", ".m4a", (["-c:a", "aac"],)),
                ("opus", ".opus", (["-c:a", "libopus"], ["-c:a", "opus", "-strict", "-2"])),
                (
                    "vorbis",
                    ".ogg",
                    (
                        ["-ac", "2", "-c:a", "libvorbis"],
                        ["-ac", "2", "-c:a", "vorbis", "-strict", "-2"],
                    ),
                ),
                ("flac", ".flac", (["-c:a", "flac"],)),
            ):
                p = root / f"src_{name}{ext}"
                for enc in enc_candidates:
                    r = subprocess.run(
                        [
                            "ffmpeg",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-y",
                            "-f",
                            "lavfi",
                            "-i",
                            "sine=frequency=440:duration=6",
                            *enc,
                            str(p),
                        ],
                        capture_output=True,
                    )
                    if r.returncode == 0 and p.exists():
                        sources.append((name, p))
                        break

            for name, src in sources:
                with self.subTest(chapters_fmt=name):
                    out = root / f"ch_{name}{src.suffix}"
                    rc = main([str(labels_txt), str(src), "--chapters", "-o", str(out), "--strict"])
                    self.assertEqual(rc, 0)
                    chs = _probe_chapters(out)
                    self.assertEqual(len(chs), 2)
                    self.assertAlmostEqual(chs[0][0], 0.0, delta=0.1)
                    self.assertAlmostEqual(chs[0][1], 3.0, delta=0.15)
                    self.assertEqual(chs[0][2], "Intro")
                    self.assertAlmostEqual(chs[1][0], 3.0, delta=0.15)
                    self.assertEqual(chs[1][2], "Main Topic")

            # 2. Cut clips [0..2] + [4..6] with --collapse-gaps + chapters at t=0s and t=4s
            # Chapter 2 at Audacity t=4.0s must remap to output t=2.0s!
            src_info = probe_media(FIXTURE_MP3)
            assert src_info.duration is not None
            rate = 44100.0
            total_samples = round(src_info.duration * rate)
            proj = BinXmlNode(
                "project",
                {"rate": f"{rate:.1f}", "audacityversion": "3.7.7"},
                children=[
                    BinXmlNode(
                        "wavetrack",
                        {
                            "name": "audio",
                            "rate": f"{rate:.1f}",
                            "gain": "1.0",
                            "pan": "0.0",
                            "mute": "0",
                            "solo": "0",
                        },
                        children=[
                            _make_clip_node(
                                name="Part 1",
                                offset=0.0,
                                trim_left=0.0,
                                trim_right=src_info.duration - 2.0,
                                num_samples=total_samples,
                            ),
                            _make_clip_node(
                                name="Part 2",
                                offset=0.0,
                                trim_left=4.0,
                                trim_right=0.0,
                                num_samples=total_samples,
                            ),
                        ],
                    ),
                    BinXmlNode(
                        "labeltrack",
                        {"name": "Chapters"},
                        children=[
                            BinXmlNode("label", {"t": "0.0", "t1": "0.0", "title": "Opening"}),
                            BinXmlNode("label", {"t": "4.0", "t1": "4.0", "title": "Closing"}),
                        ],
                    ),
                ],
            )
            aup3 = root / "cut_chapters.aup3"
            _write_aup3(aup3, proj)
            out_cut = root / "cut_chapters.mp3"
            rc = main(
                [
                    str(aup3),
                    str(FIXTURE_MP3),
                    "--collapse-gaps",
                    "--chapters",
                    "-o",
                    str(out_cut),
                    "--strict",
                ]
            )
            self.assertEqual(rc, 0)
            chs = _probe_chapters(out_cut)
            self.assertEqual(len(chs), 2)
            self.assertEqual(chs[0][2], "Opening")
            self.assertAlmostEqual(chs[0][0], 0.0, delta=0.1)
            self.assertAlmostEqual(chs[0][1], 2.0, delta=0.15)
            self.assertEqual(chs[1][2], "Closing")
            self.assertAlmostEqual(chs[1][0], 2.0, delta=0.15)


if __name__ == "__main__":
    unittest.main()
