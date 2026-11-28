"""Tests for automatic original media discovery and Audacity 3 mod-script-pipe --live mode."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from mod_export_no_reencode.aup import load_project
from mod_export_no_reencode.cli import main
from mod_export_no_reencode.discover import (
    MediaDiscoveryError,
    discover_media_file,
    parse_audacity_cfg,
    running_audacity_media_args,
)
from mod_export_no_reencode.ffmpeg import probe_media
from mod_export_no_reencode.pipe import AudacityPipeClient, load_live_project

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
AUDIO_MP3 = FIXTURES_DIR / "audio.mp3"
EDIT_AUP3 = FIXTURES_DIR / "edit.aup3"


class MediaDiscoveryTests(unittest.TestCase):
    def test_parse_audacity_cfg_reverse_order_and_directories(self) -> None:
        cfg_text = """\
[RecentFiles]
file01=/music/older.mp3
file02=/music/newer.mp3
file10=/music/newest.opus

[Directories/Open]
LastUsed=/music/open_dir
Default=/music/open_default

[Directories/Import]
LastUsed=/music/import_dir
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "audacity.cfg"
            cfg_path.write_text(cfg_text, encoding="utf-8")
            parsed = parse_audacity_cfg(cfg_path)
            self.assertEqual(
                parsed.recent_files,
                [Path("/music/newest.opus"), Path("/music/newer.mp3"), Path("/music/older.mp3")],
            )
            self.assertEqual(
                parsed.search_dirs,
                [
                    Path("/music/import_dir"),
                    Path("/music/open_dir"),
                    Path("/music/open_default"),
                ],
            )

    def test_auto_discover_from_audacity_cfg_recent_files_and_duration_disambiguation(self) -> None:
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("ffmpeg/ffprobe required")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "projects"
            media_dir = root / "recordings"
            other_dir = root / "other"
            proj_dir.mkdir()
            media_dir.mkdir()
            other_dir.mkdir()

            # Copy edit.aup3 into an isolated folder with NO media beside it
            aup3_copy = proj_dir / "session.aup3"
            shutil.copyfile(EDIT_AUP3, aup3_copy)

            # Put real 6s audio.mp3 in media_dir, and a decoy 2s audio.m4a in other_dir (newer!)
            real_mp3 = media_dir / "audio.mp3"
            shutil.copyfile(AUDIO_MP3, real_mp3)
            decoy_m4a = other_dir / "audio.m4a"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=2",
                    "-c:a",
                    "aac",
                    str(decoy_m4a),
                ],
                check=True,
            )

            cfg = root / "audacity.cfg"
            cfg.write_text(
                f"[RecentFiles]\nfile01={real_mp3}\nfile02={decoy_m4a}\nfile03={aup3_copy}\n",
                encoding="utf-8",
            )

            proj = load_project(aup3_copy)
            found = discover_media_file(proj, audacity_cfg=cfg, proc_root=root / "no_proc")
            # Even though decoy_m4a is newer, duration check picks the 6s real_mp3
            self.assertEqual(found.path, real_mp3.resolve())
            self.assertIn("duration match", found.reason)

            # End-to-end CLI with NO media positional argument at all!
            out_mp3 = root / "auto_out.mp3"
            rc = main(
                [
                    str(aup3_copy),
                    "--mode",
                    "clips",
                    "--audacity-cfg",
                    str(cfg),
                    "-o",
                    str(out_mp3),
                    "--strict",
                ]
            )
            self.assertEqual(rc, 0)
            info = probe_media(out_mp3)
            self.assertEqual(info.audio_streams[0].codec_name, "mp3")
            assert info.duration is not None
            self.assertAlmostEqual(info.duration, 4.0, delta=0.15)

    def test_auto_discover_when_track_was_renamed_falls_back_to_duration(self) -> None:
        if not shutil.which("ffprobe"):
            self.skipTest("ffprobe required")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            aup3_copy = root / "renamed.aup3"
            shutil.copyfile(EDIT_AUP3, aup3_copy)
            renamed_mp3 = root / "completely_different_name.mp3"
            shutil.copyfile(AUDIO_MP3, renamed_mp3)

            cfg = root / "audacity.cfg"
            cfg.write_text(f"[RecentFiles]\nfile01={renamed_mp3}\n", encoding="utf-8")

            proj = load_project(aup3_copy)
            found = discover_media_file(proj, audacity_cfg=cfg, proc_root=root / "no_proc")
            self.assertEqual(found.path, renamed_mp3.resolve())
            self.assertIn("duration match", found.reason)

    def test_running_audacity_proc_cmdline_detection(self) -> None:
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux /proc only")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "audio.mp3"
            shutil.copyfile(AUDIO_MP3, media)
            fake_proc = root / "proc"
            pid_dir = fake_proc / "12345"
            pid_dir.mkdir(parents=True)
            (pid_dir / "cmdline").write_bytes(
                b"/usr/bin/audacity\x00" + str(media).encode("utf-8") + b"\x00"
            )
            args = running_audacity_media_args(proc_root=fake_proc)
            self.assertEqual(args, [media.resolve()])

    def test_discovery_raises_clean_error_when_nothing_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            aup3_copy = root / "orphan.aup3"
            shutil.copyfile(EDIT_AUP3, aup3_copy)
            empty_cfg = root / "audacity.cfg"
            empty_cfg.write_text("[RecentFiles]\n", encoding="utf-8")

            proj = load_project(aup3_copy)
            with self.assertRaises(MediaDiscoveryError):
                discover_media_file(proj, audacity_cfg=empty_cfg, proc_root=root / "no_proc")


@unittest.skipIf(sys.platform == "win32", "POSIX mkfifo test")
class ModScriptPipeTests(unittest.TestCase):
    def _run_fake_pipe_server(
        self,
        to_pipe: Path,
        from_pipe: Path,
        responses: dict[str, str],
    ) -> threading.Thread:
        def server() -> None:
            with (
                to_pipe.open("r", encoding="utf-8", newline="") as reader,
                from_pipe.open("w", encoding="utf-8", newline="") as writer,
            ):
                for raw in reader:
                    cmd = raw.strip()
                    if not cmd:
                        continue
                    reply = responses.get(cmd)
                    if reply is None:
                        writer.write("BatchCommand finished: Failed!\n\n")
                    else:
                        writer.write(f"{reply}\nBatchCommand finished: OK\n\n")
                    writer.flush()

        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        return thread

    def test_live_pipe_split_delete_auto_discovers_mp3_and_exports_zero_args(self) -> None:
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("ffmpeg/ffprobe required")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            to_pipe = root / "to_pipe"
            from_pipe = root / "from_pipe"
            os.mkfifo(to_pipe)
            os.mkfifo(from_pipe)

            src_mp3 = root / "podcast.mp3"
            shutil.copyfile(AUDIO_MP3, src_mp3)

            tracks = [
                {
                    "name": "podcast",
                    "kind": "wave",
                    "channels": 1,
                    "mute": False,
                    "solo": False,
                    "volume": 1.0,
                    "pan": 0.0,
                }
            ]
            # User ran Split Delete (Ctrl+Alt+K) on [2s..4s], leaving [0..2] and [4..6]
            clips = [
                {"track": 0, "start": 0.0, "end": 2.0, "color": 0, "name": "podcast"},
                {"track": 0, "start": 4.0, "end": 6.0, "color": 0, "name": "podcast"},
            ]
            responses = {
                "GetInfo: Type=Tracks Format=JSON": json.dumps(tracks),
                "GetInfo: Type=Clips Format=JSON": json.dumps(clips),
                "GetInfo: Type=Labels Format=JSON": "[]",
                'GetPreference: Name="RecentFiles/file01"': str(src_mp3),
            }
            server_thread = self._run_fake_pipe_server(to_pipe, from_pipe, responses)

            with AudacityPipeClient(to_pipe, from_pipe, timeout=3.0) as client:
                project, recent, dirs = load_live_project(client)
            server_thread.join(timeout=2.0)

            self.assertEqual(project.source_kind, "live_pipe")
            self.assertEqual(recent, [src_mp3])
            self.assertEqual(dirs, [])

            # Run full CLI in --live mode with NO project and NO media arguments!
            # Default preserves the [2s..4s] timeline gap as silence (~6.0s total).
            out_mp3 = root / "live_with_gap.mp3"
            with mock.patch(
                "mod_export_no_reencode.cli.load_live_project",
                return_value=(project, recent, dirs),
            ):
                rc = main(["--live", "-o", str(out_mp3), "--strict"])
            self.assertEqual(rc, 0)

            info = probe_media(out_mp3)
            self.assertEqual(info.audio_streams[0].codec_name, "mp3")
            assert info.duration is not None
            self.assertAlmostEqual(info.duration, 6.0, delta=0.15)

            # Passing --collapse-gaps joins [0..2] and [4..6] back-to-back (~4.0s total).
            out_collapsed = root / "live_collapsed.mp3"
            with mock.patch(
                "mod_export_no_reencode.cli.load_live_project",
                return_value=(project, recent, dirs),
            ):
                rc2 = main(["--live", "--collapse-gaps", "-o", str(out_collapsed), "--strict"])
            self.assertEqual(rc2, 0)
            info2 = probe_media(out_collapsed)
            assert info2.duration is not None
            self.assertAlmostEqual(info2.duration, 4.0, delta=0.15)


if __name__ == "__main__":
    unittest.main()
