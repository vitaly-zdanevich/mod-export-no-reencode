"""Unit and end-to-end FFmpeg tests for mod-export-no-reencode."""

from __future__ import annotations

import itertools
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from mod_export_no_reencode.aup import (
    FT_CHAR_SIZE,
    FT_END_TAG,
    FT_NAME,
    FT_POP,
    FT_PUSH,
    FT_START_TAG,
    FT_STRING,
    BinXmlNode,
    decode_binary_xml,
    encode_binary_xml,
    load_project,
)
from mod_export_no_reencode.cli import main
from mod_export_no_reencode.ffmpeg import MediaInfo, StreamInfo, _build_extract_cmd, probe_media
from mod_export_no_reencode.planner import PlanningError, Segment, build_export_plan


def _write_aup3(
    path: Path,
    project_node: BinXmlNode | None,
    *,
    autosave_node: BinXmlNode | None = None,
    char_size: int = 1,
) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("CREATE TABLE project (id INTEGER PRIMARY KEY, dict BLOB, doc BLOB)")
        con.execute("CREATE TABLE autosave (id INTEGER PRIMARY KEY, dict BLOB, doc BLOB)")
        if project_node is not None:
            d, doc = encode_binary_xml(project_node, char_size=char_size)
            con.execute("INSERT INTO project (id, dict, doc) VALUES (1, ?, ?)", (d, doc))
        if autosave_node is not None:
            d, doc = encode_binary_xml(autosave_node, char_size=char_size)
            con.execute("INSERT INTO autosave (id, dict, doc) VALUES (1, ?, ?)", (d, doc))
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
    cent_shift: int = 0,
    stretch_ratio: float = 1.0,
    envelope_points: list[tuple[float, float]] | None = None,
) -> BinXmlNode:
    env_children = [
        BinXmlNode("controlpoint", {"t": t, "val": v}) for t, v in (envelope_points or [])
    ]
    return BinXmlNode(
        "waveclip",
        {
            "offset": offset,
            "trimLeft": trim_left,
            "trimRight": trim_right,
            "centShift": cent_shift,
            "clipStretchRatio": stretch_ratio,
            "name": name,
        },
        children=[
            BinXmlNode("sequence", {"numsamples": num_samples}),
            BinXmlNode("envelope", {"numpoints": len(env_children)}, children=env_children),
        ],
    )


def _make_wavetrack_nodes(
    *,
    name: str,
    rate: float,
    clips: list[BinXmlNode],
    stereo: bool = True,
    mute: bool = False,
    solo: bool = False,
    gain: float = 1.0,
    pan: float = 0.0,
    active_effects: list[str] | None = None,
) -> list[BinXmlNode]:
    effect_children = [
        BinXmlNode("effect", {"active": True, "id": eff_id}) for eff_id in (active_effects or [])
    ]
    effects_node = BinXmlNode("effects", {"active": True}, children=effect_children)

    left = BinXmlNode(
        "wavetrack",
        {
            "name": name,
            "channel": 0,
            "linked": 1 if stereo else 0,
            "mute": mute,
            "solo": solo,
            "rate": rate,
            "gain": gain,
            "pan": pan,
        },
        children=[effects_node, *clips],
    )
    if not stereo:
        return [left]

    right = BinXmlNode(
        "wavetrack",
        {
            "name": name,
            "channel": 1,
            "linked": 0,
            "mute": mute,
            "solo": solo,
            "rate": rate,
            "gain": gain,
            "pan": pan,
        },
        children=list(clips),
    )
    return [left, right]


class BinaryXmlTests(unittest.TestCase):
    def test_roundtrip_all_char_sizes_and_unicode(self) -> None:
        tree = BinXmlNode(
            "project",
            {
                "audacityversion": "3.7.5",
                "rate": 48000.0,
                "count": 42,
                "big": 5_000_000_000,
                "flag": True,
                "title": "Подкаст — Эпизод 1 🎧",
            },
            blobs={"extra": b"\x00\x01\xfe\xff"},
            children=[BinXmlNode("note", {}, text="hello")],
        )
        for char_size in (1, 2, 4):
            with self.subTest(char_size=char_size):
                d, doc = encode_binary_xml(tree, char_size=char_size)
                roots = decode_binary_xml(d + doc)
                self.assertEqual(len(roots), 1)
                root = roots[0]
                self.assertEqual(root.tag, "project")
                self.assertEqual(root.attrs["title"], "Подкаст — Эпизод 1 🎧")
                self.assertEqual(root.attrs["rate"], 48000.0)
                self.assertEqual(root.attrs["big"], 5_000_000_000)
                self.assertTrue(root.attrs["flag"])
                self.assertEqual(root.blobs["extra"], b"\x00\x01\xfe\xff")
                self.assertEqual(root.children[0].text, "hello")

    def test_push_and_pop_dictionary_scopes(self) -> None:
        buf = bytearray()
        buf.extend([FT_CHAR_SIZE, 1])
        # Outer dict: 0 -> "project"
        buf.append(FT_NAME)
        buf.extend(struct.pack("<HH", 0, 7))
        buf.extend(b"project")
        buf.append(FT_START_TAG)
        buf.extend(struct.pack("<H", 0))
        # Push inner scope where 0 -> "inner", 1 -> "k"
        buf.append(FT_PUSH)
        buf.append(FT_NAME)
        buf.extend(struct.pack("<HH", 0, 5))
        buf.extend(b"inner")
        buf.append(FT_NAME)
        buf.extend(struct.pack("<HH", 1, 1))
        buf.extend(b"k")
        buf.append(FT_START_TAG)
        buf.extend(struct.pack("<H", 0))
        buf.append(FT_STRING)
        buf.extend(struct.pack("<Hi", 1, 3))
        buf.extend(b"val")
        buf.append(FT_END_TAG)
        buf.extend(struct.pack("<H", 0))
        buf.append(FT_POP)
        # Close outer "project" using restored id 0
        buf.append(FT_END_TAG)
        buf.extend(struct.pack("<H", 0))

        roots = decode_binary_xml(bytes(buf))
        self.assertEqual(roots[0].tag, "project")
        self.assertEqual(roots[0].children[0].tag, "inner")
        self.assertEqual(roots[0].children[0].attrs["k"], "val")

    def test_parse_real_audacity_repo_aup4_fixture(self) -> None:
        fixture = Path("/home/vitaly/p/audacity/src/project/tests/data/test.aup4")
        if not fixture.exists():
            self.skipTest("Audacity repo test.aup4 fixture not present")
        proj = load_project(fixture)
        self.assertEqual(proj.source_kind, "aup3")
        self.assertEqual(proj.project_rate, 44100.0)
        self.assertEqual(len(proj.wave_tracks), 2)
        self.assertEqual(len(proj.wave_tracks[0].clips), 2)
        self.assertEqual(proj.wave_tracks[0].clips[0].num_samples, 132300)


class ProjectAndPlannerTests(unittest.TestCase):
    def test_stereo_dedup_and_clip_reordering(self) -> None:
        rate = 44100.0
        total_samples = int(10.0 * rate)
        # Clip B placed before Clip A on timeline
        clip_a = _make_clip_node(
            name="Part 2", offset=5.0, trim_left=1.0, trim_right=6.0, num_samples=total_samples
        )
        clip_b = _make_clip_node(
            name="Part 1", offset=-5.0, trim_left=6.0, trim_right=1.0, num_samples=total_samples
        )
        project_node = BinXmlNode(
            "project",
            {"rate": rate, "audacityversion": "3.7.0"},
            children=_make_wavetrack_nodes(
                name="Recording", rate=rate, clips=[clip_a, clip_b], stereo=True
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            aup3 = Path(tmp) / "edit.aup3"
            _write_aup3(aup3, project_node)
            info = load_project(aup3)
            self.assertEqual(len(info.wave_tracks), 1)
            self.assertEqual(info.wave_tracks[0].channels, 2)

            plan = build_export_plan(info, media_duration=10.0, mode="clips")
            self.assertEqual(plan.warnings, [])
            # Clip B plays at [1.0..4.0], Clip A plays at [6.0..9.0] -> 2.0s silence gap between them
            self.assertEqual(len(plan.segments), 3)
            self.assertFalse(plan.segments[0].is_silence)
            self.assertAlmostEqual(plan.segments[0].start, 6.0, places=3)
            self.assertAlmostEqual(plan.segments[0].end, 9.0, places=3)
            self.assertTrue(plan.segments[1].is_silence)
            self.assertAlmostEqual(plan.segments[1].duration, 2.0, places=3)
            self.assertFalse(plan.segments[2].is_silence)
            self.assertAlmostEqual(plan.segments[2].start, 1.0, places=3)
            self.assertAlmostEqual(plan.segments[2].end, 4.0, places=3)

            collapsed = build_export_plan(
                info, media_duration=10.0, mode="clips", preserve_gaps=False
            )
            self.assertEqual(collapsed.warnings, [])
            self.assertEqual(len(collapsed.segments), 2)
            self.assertAlmostEqual(collapsed.segments[0].start, 6.0, places=3)
            self.assertAlmostEqual(collapsed.segments[1].start, 1.0, places=3)

    def test_autosave_selection_and_warnings(self) -> None:
        rate = 44100.0
        saved = BinXmlNode(
            "project",
            {"rate": rate},
            children=_make_wavetrack_nodes(
                name="Audio",
                rate=rate,
                clips=[
                    _make_clip_node(
                        name="Full",
                        offset=0.0,
                        trim_left=0.0,
                        trim_right=0.0,
                        num_samples=int(10 * rate),
                    )
                ],
                stereo=False,
            ),
        )
        unsaved = BinXmlNode(
            "project",
            {"rate": rate},
            children=_make_wavetrack_nodes(
                name="Audio",
                rate=rate,
                clips=[
                    _make_clip_node(
                        name="Trimmed",
                        offset=0.0,
                        trim_left=2.0,
                        trim_right=3.0,
                        num_samples=int(10 * rate),
                    )
                ],
                stereo=False,
                gain=0.5,
                active_effects=["VST3:Compressor"],
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            aup3 = Path(tmp) / "open.aup3"
            _write_aup3(aup3, saved, autosave_node=unsaved)

            info_saved = load_project(aup3, use_autosave=False)
            self.assertTrue(info_saved.has_autosave)
            self.assertFalse(info_saved.used_autosave)
            plan_saved = build_export_plan(info_saved, media_duration=10.0)
            self.assertTrue(any("autosave" in w for w in plan_saved.warnings))

            info_auto = load_project(aup3, use_autosave=True)
            self.assertTrue(info_auto.used_autosave)
            plan_auto = build_export_plan(info_auto, media_duration=10.0)
            self.assertAlmostEqual(plan_auto.segments[0].start, 2.0, places=3)
            self.assertAlmostEqual(plan_auto.segments[0].end, 7.0, places=3)
            self.assertTrue(any("realtime effects" in w for w in plan_auto.warnings))
            self.assertTrue(any("gain" in w for w in plan_auto.warnings))

    def test_destructive_cut_sequence_mismatch_warning(self) -> None:
        rate = 44100.0
        # Underlying sequence shortened from 10s to 6s (destructive Delete)
        proj = BinXmlNode(
            "project",
            {"rate": rate},
            children=_make_wavetrack_nodes(
                name="Audio",
                rate=rate,
                clips=[
                    _make_clip_node(
                        name="Cut",
                        offset=0.0,
                        trim_left=0.0,
                        trim_right=0.0,
                        num_samples=int(6 * rate),
                    )
                ],
                stereo=False,
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            aup3 = Path(tmp) / "destructive.aup3"
            _write_aup3(aup3, proj)
            info = load_project(aup3)
            plan = build_export_plan(info, media_duration=10.0, mode="clips")
            self.assertTrue(plan.has_destructive_edit_warning)
            self.assertTrue(any("destructive Delete/Cut" in w for w in plan.warnings))
            self.assertTrue(any("Delete and leave gap" in w for w in plan.warnings))

    def test_extract_cmd_places_seek_after_input_for_ogg_audio(self) -> None:
        seg = Segment(start=10.0, end=15.0)
        ogg_info = MediaInfo(
            path=Path("/tmp/audio.ogg"),
            duration=30.0,
            format_name="ogg",
            streams=[StreamInfo(index=0, codec_type="audio", codec_name="vorbis")],
        )
        ogg_cmd = _build_extract_cmd(
            "ffmpeg", ogg_info, seg, Path("/tmp/out.ogg"), stream_selection="auto", overwrite=True
        )
        self.assertLess(ogg_cmd.index("-i"), ogg_cmd.index("-ss"))
        self.assertIn("-t", ogg_cmd)
        self.assertLess(ogg_cmd.index("-i"), ogg_cmd.index("-t"))
        self.assertEqual(ogg_cmd[ogg_cmd.index("-t") + 1], "5.000000")

        mp3_info = MediaInfo(
            path=Path("/tmp/audio.mp3"),
            duration=30.0,
            format_name="mp3",
            streams=[StreamInfo(index=0, codec_type="audio", codec_name="mp3")],
        )
        mp3_cmd = _build_extract_cmd(
            "ffmpeg", mp3_info, seg, Path("/tmp/out.mp3"), stream_selection="auto", overwrite=True
        )
        self.assertLess(mp3_cmd.index("-ss"), mp3_cmd.index("-i"))
        self.assertLess(mp3_cmd.index("-to"), mp3_cmd.index("-i"))

    def test_labels_txt_regions_invert_and_points(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            region_txt = Path(tmp) / "regions.txt"
            region_txt.write_text(
                "\ufeff2.000000\t4.000000\tAd 1\n"
                "\\\t100.0\t500.0\n"
                "3.500000\t5.000000\tAd 1 overlap\n"
                "8.000000\t10.000000\tOutro\n",
                encoding="utf-8",
            )
            info = load_project(region_txt)
            plan = build_export_plan(info, media_duration=10.0, mode="auto", invert=True)
            self.assertEqual(plan.mode, "labels")
            self.assertEqual(len(plan.segments), 2)
            self.assertAlmostEqual(plan.segments[0].start, 0.0, places=3)
            self.assertAlmostEqual(plan.segments[0].end, 2.0, places=3)
            self.assertAlmostEqual(plan.segments[1].start, 5.0, places=3)
            self.assertAlmostEqual(plan.segments[1].end, 8.0, places=3)

            points_txt = Path(tmp) / "points.txt"
            points_txt.write_text(
                "0.0\t0.0\tIntro\n3.0\t3.0\tVerse\n7.0\t7.0\tChorus\n",
                encoding="utf-8",
            )
            p_info = load_project(points_txt)
            p_plan = build_export_plan(p_info, media_duration=10.0)
            self.assertEqual(
                [(s.start, s.end, s.label) for s in p_plan.segments],
                [
                    (0.0, 3.0, "Intro"),
                    (3.0, 7.0, "Verse"),
                    (7.0, 10.0, "Chorus"),
                ],
            )
            with self.assertRaises(PlanningError):
                build_export_plan(p_info, media_duration=10.0, invert=True)

    def test_legacy_aup_xml_with_labels_auto_mode(self) -> None:
        aup_xml = """<?xml version="1.0" standalone="no" ?>
<project xmlns="http://audacity.sourceforge.net/xml/" audacityversion="2.4.2" rate="44100">
  <tags>
    <tag name="ARTIST" value="Legacy Artist"/>
  </tags>
  <wavetrack name="Track" channel="2" linked="0" mute="0" solo="0" rate="44100" gain="1.0" pan="0.0">
    <waveclip offset="0.0" trimLeft="0.0" trimRight="0.0" name="Audio">
      <sequence numsamples="441000"/>
    </waveclip>
  </wavetrack>
  <labeltrack name="Labels" numlabels="2">
    <label t="1.0" t1="3.0" title="First"/>
    <label t="6.0" t1="8.0" title="Second"/>
  </labeltrack>
</project>
"""
        with tempfile.TemporaryDirectory() as tmp:
            aup_path = Path(tmp) / "legacy.aup"
            aup_path.write_text(aup_xml, encoding="utf-8")
            info = load_project(aup_path)
            self.assertEqual(info.source_kind, "aup")
            self.assertEqual(info.tags["ARTIST"], "Legacy Artist")
            # Audio clip is untrimmed -> auto mode should pick labels
            plan = build_export_plan(info, media_duration=10.0, mode="auto")
            self.assertEqual(plan.mode, "labels")
            self.assertEqual(len(plan.segments), 2)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
class EndToEndFFmpegTests(unittest.TestCase):
    def _make_audio(self, path: Path, codec_args: list[str], duration: float = 10.0) -> None:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:duration={duration}",
                *codec_args,
                "-metadata",
                "artist=OriginalArtist",
                str(path),
            ],
            check=True,
        )

    def test_e2e_aup3_clips_concat_m4a_and_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "input.m4a"
            self._make_audio(src, ["-c:a", "aac", "-b:a", "128k"], duration=10.0)
            src_info = probe_media(src)
            assert src_info.duration is not None

            rate = 44100.0
            total_samples = round(src_info.duration * rate)
            # Keep [1.0, 3.0] and [6.0, 9.0] -> ~5.0s total
            clip1 = _make_clip_node(
                name="Clip 1",
                offset=0.0,
                trim_left=1.0,
                trim_right=src_info.duration - 3.0,
                num_samples=total_samples,
            )
            clip2 = _make_clip_node(
                name="Clip 2",
                offset=-3.0,
                trim_left=6.0,
                trim_right=src_info.duration - 9.0,
                num_samples=total_samples,
            )
            proj_node = BinXmlNode(
                "project",
                {"rate": rate, "audacityversion": "3.7.5"},
                children=[
                    BinXmlNode(
                        "tags",
                        {},
                        children=[BinXmlNode("tag", {"name": "TITLE", "value": "Edited Episode"})],
                    ),
                    *_make_wavetrack_nodes(
                        name="Main", rate=rate, clips=[clip1, clip2], stereo=True
                    ),
                ],
            )
            aup3 = root / "edit.aup3"
            _write_aup3(aup3, proj_node)

            out = root / "output.m4a"
            rc = main([str(aup3), str(src), "-o", str(out), "--apply-project-tags", "--strict"])
            self.assertEqual(rc, 0)
            self.assertTrue(out.exists())

            out_info = probe_media(out)
            self.assertEqual(out_info.audio_streams[0].codec_name, "aac")
            assert out_info.duration is not None
            self.assertAlmostEqual(out_info.duration, 5.0, delta=0.15)

            tag_json = subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(out)],
                text=True,
            )
            self.assertIn("Edited Episode", tag_json)
            self.assertIn("OriginalArtist", tag_json)

    def test_e2e_aup3_labels_invert_opus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "talk.opus"
            self._make_audio(src, ["-c:a", "libopus", "-b:a", "96k"], duration=10.0)

            proj_node = BinXmlNode(
                "project",
                {"rate": 48000.0, "audacityversion": "3.7.5"},
                children=[
                    BinXmlNode(
                        "labeltrack",
                        {"name": "Cuts", "numlabels": 1},
                        children=[BinXmlNode("label", {"t": 3.0, "t1": 7.0, "title": "Remove me"})],
                    )
                ],
            )
            aup3 = root / "cuts.aup3"
            _write_aup3(aup3, proj_node)

            out = root / "clean.opus"
            rc = main(
                [str(aup3), str(src), "--mode", "labels", "--invert", "-o", str(out), "--strict"]
            )
            self.assertEqual(rc, 0)

            out_info = probe_media(out)
            self.assertEqual(out_info.audio_streams[0].codec_name, "opus")
            assert out_info.duration is not None
            # 10s minus [3s..7s] = ~6.0s
            self.assertAlmostEqual(out_info.duration, 6.0, delta=0.15)

    def test_e2e_labels_txt_split_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "album.m4a"
            self._make_audio(src, ["-c:a", "aac", "-b:a", "128k"], duration=9.0)

            labels = root / "labels.txt"
            labels.write_text(
                "0.0\t3.0\tSong One\n3.0\t6.0\tSong / Two\n6.0\t9.0\tSong Three\n", encoding="utf-8"
            )

            dry_dir = root / "dry_out"
            rc_dry = main([str(labels), str(src), "--split", "-o", str(dry_dir), "--dry-run"])
            self.assertEqual(rc_dry, 0)
            self.assertFalse(dry_dir.exists())

            out_dir = root / "tracks"
            rc = main([str(labels), str(src), "--split", "-o", str(out_dir)])
            self.assertEqual(rc, 0)

            files = sorted(out_dir.glob("*.m4a"))
            self.assertEqual(
                [f.name for f in files],
                [
                    "01_Song One.m4a",
                    "02_Song _ Two.m4a",
                    "03_Song Three.m4a",
                ],
            )
            for f in files:
                info = probe_media(f)
                self.assertEqual(info.audio_streams[0].codec_name, "aac")
                assert info.duration is not None
                self.assertAlmostEqual(info.duration, 3.0, delta=0.15)

    def test_e2e_gap_silence_aac_and_opus(self) -> None:
        for ext, codec, enc_args, rate in (
            ("m4a", "aac", ["-c:a", "aac", "-b:a", "128k"], 44100.0),
            ("opus", "opus", ["-c:a", "libopus", "-b:a", "64k"], 48000.0),
        ):
            with self.subTest(codec=codec), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src = root / f"in.{ext}"
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"sine=frequency=440:sample_rate={int(rate)}:duration=6",
                        *enc_args,
                        str(src),
                    ],
                    check=True,
                )
                src_info = probe_media(src)
                assert src_info.duration is not None
                total_samples = round(src_info.duration * rate)

                # Clip 1 plays [0..2], Clip 2 plays [4..6] -> 2.0s timeline gap preserved as silence
                clip1 = _make_clip_node(
                    name="Part 1",
                    offset=0.0,
                    trim_left=0.0,
                    trim_right=src_info.duration - 2.0,
                    num_samples=total_samples,
                )
                clip2 = _make_clip_node(
                    name="Part 2",
                    offset=0.0,
                    trim_left=4.0,
                    trim_right=0.0,
                    num_samples=total_samples,
                )
                proj_node = BinXmlNode(
                    "project",
                    {"rate": rate, "audacityversion": "3.7.7"},
                    children=_make_wavetrack_nodes(
                        name="Main", rate=rate, clips=[clip1, clip2], stereo=False
                    ),
                )
                aup3 = root / "gap.aup3"
                _write_aup3(aup3, proj_node)

                out = root / f"out.{ext}"
                rc = main([str(aup3), str(src), "-o", str(out), "--strict"])
                self.assertEqual(rc, 0)
                out_info = probe_media(out)
                self.assertEqual(out_info.audio_streams[0].codec_name, codec)
                assert out_info.duration is not None
                self.assertAlmostEqual(out_info.duration, 6.0, delta=0.2)

                # Decode middle of the gap [2.5..3.5] and confirm digital silence
                pcm = subprocess.check_output(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-i",
                        str(out),
                        "-ss",
                        "2.5",
                        "-t",
                        "1.0",
                        "-ac",
                        "1",
                        "-ar",
                        "44100",
                        "-f",
                        "s16le",
                        "-",
                    ]
                )
                samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
                self.assertEqual(max(abs(s) for s in samples), 0)

    def test_e2e_ogg_vorbis_packet_accurate_trim_and_gap_collapse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "tones.ogg"

            # 24s stereo Ogg Vorbis: 0-8s 220Hz, 8-16s 440Hz, 16-24s 880Hz
            created = False
            for enc_args in (["-c:a", "libvorbis"], ["-c:a", "vorbis", "-strict", "-2"]):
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
                        "sine=frequency=220:duration=8",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:duration=8",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=880:duration=8",
                        "-filter_complex",
                        "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]",
                        "-map",
                        "[a]",
                        "-ac",
                        "2",
                        *enc_args,
                        str(src),
                    ],
                    capture_output=True,
                    text=True,
                )
                if res.returncode == 0 and src.exists():
                    created = True
                    break
            if not created:
                self.skipTest("No Vorbis encoder available in FFmpeg")

            src_info = probe_media(src)
            assert src_info.duration is not None
            self.assertEqual(src_info.audio_streams[0].codec_name, "vorbis")
            rate = float(src_info.audio_streams[0].sample_rate or 44100)
            total_samples = round(src_info.duration * rate)

            # 1. Single-segment front + end trim: keep [8..16] (440Hz middle)
            trimmed_proj = BinXmlNode(
                "project",
                {"rate": rate, "audacityversion": "3.7.7"},
                children=_make_wavetrack_nodes(
                    name="tones",
                    rate=rate,
                    clips=[
                        _make_clip_node(
                            name="tones",
                            offset=0.0,
                            trim_left=8.0,
                            trim_right=src_info.duration - 16.0,
                            num_samples=total_samples,
                        )
                    ],
                    stereo=True,
                ),
            )
            aup3_trim = root / "trim.aup3"
            _write_aup3(aup3_trim, trimmed_proj)
            out_trim = root / "trimmed.ogg"
            rc = main([str(aup3_trim), str(src), "-o", str(out_trim), "--strict"])
            self.assertEqual(rc, 0)
            trim_info = probe_media(out_trim)
            assert trim_info.duration is not None
            # Output-side -ss/-t avoids ~0.5-1s Ogg page boundary snaps
            self.assertAlmostEqual(trim_info.duration, 8.0, delta=0.1)

            # Verify decoded start is ~440Hz (not 220Hz from the trimmed intro)
            pcm = subprocess.check_output(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    str(out_trim),
                    "-ac",
                    "1",
                    "-ar",
                    "44100",
                    "-f",
                    "s16le",
                    "-",
                ]
            )
            samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
            first_half_sec = samples[4410 : 4410 + 22050]
            zc_hz = sum(1 for a, b in itertools.pairwise(first_half_sec) if a <= 0 < b) * 2
            self.assertGreater(zc_hz, 380)
            self.assertLess(zc_hz, 500)

            # 2. Two clips with a timeline gap: Vorbis auto-collapses gaps cleanly
            gap_proj = BinXmlNode(
                "project",
                {"rate": rate, "audacityversion": "3.7.7"},
                children=_make_wavetrack_nodes(
                    name="tones",
                    rate=rate,
                    clips=[
                        _make_clip_node(
                            name="Part 1",
                            offset=0.0,
                            trim_left=2.0,
                            trim_right=src_info.duration - 6.0,
                            num_samples=total_samples,
                        ),
                        _make_clip_node(
                            name="Part 2",
                            offset=0.0,
                            trim_left=18.0,
                            trim_right=src_info.duration - 22.0,
                            num_samples=total_samples,
                        ),
                    ],
                    stereo=True,
                ),
            )
            aup3_gap = root / "vorbis_gap.aup3"
            _write_aup3(aup3_gap, gap_proj)
            out_gap = root / "vorbis_gap.ogg"
            rc_gap = main([str(aup3_gap), str(src), "-o", str(out_gap)])
            self.assertEqual(rc_gap, 0)
            gap_info = probe_media(out_gap)
            assert gap_info.duration is not None
            # 4s + 4s = 8s (gap collapsed cleanly instead of generating incompatible Vorbis silence)
            self.assertAlmostEqual(gap_info.duration, 8.0, delta=0.15)
            dec = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(out_gap), "-f", "null", "-"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(dec.returncode, 0)
            self.assertEqual(dec.stderr.strip(), "")


if __name__ == "__main__":
    unittest.main()
