"""Automated tests for Slate Sony card ingest CLI."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from slate.autorun import infer_shoot_date, run_autorun_trigger
from slate.cli import main, slugify_shoot_name
from slate.copier import execute_import_plan
from slate.metadata import format_fps_label, normalize_camera_name, read_arw_camera_model
from slate.scanner import build_import_plan, has_sony_markers


def _make_fake_arw(path: Path, model: str, payload: bytes = b"RAWDATA") -> None:
    """Create a minimal valid little-endian TIFF/ARW file containing EXIF tag 0x0110 (Model)."""
    model_bytes = model.encode("ascii") + b"\x00"
    # Header (8 bytes) + IFD count (2) + 1 entry (12) + next IFD (4) = 26 bytes
    model_offset = 26
    hdr = b"II" + struct.pack("<HI", 42, 8)
    ifd = (
        struct.pack("<H", 1)
        + struct.pack("<HHII", 0x0110, 2, len(model_bytes), model_offset)
        + struct.pack("<I", 0)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(hdr + ifd + model_bytes + payload)


def _make_sony_xml(
    path: Path,
    model: str,
    codec: str,
    gamma: str,
    cap_fps: str,
    fmt_fps: str | None = None,
) -> None:
    fmt_fps = fmt_fps or cap_fps
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<NonRealTimeMeta xmlns="urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.30">
  <VideoFormat>
    <VideoFrame videoCodec="{codec}" captureFps="{cap_fps}" formatFps="{fmt_fps}"/>
  </VideoFormat>
  <Device manufacturer="Sony" modelName="{model}"/>
  <AcquisitionRecord>
    <Group name="CameraUnitMetadataSet">
      <Item name="CaptureGammaEquation" value="{gamma}"/>
    </Group>
  </AcquisitionRecord>
</NonRealTimeMeta>
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(xml, encoding="utf-8")


class TestMetadataHelpers(unittest.TestCase):
    def test_camera_normalization(self) -> None:
        self.assertEqual(normalize_camera_name("ILCE-1M2"), "A1ii")
        self.assertEqual(normalize_camera_name("ILME-FX5"), "FX5")
        self.assertEqual(normalize_camera_name("ILME-FX3"), "FX3")
        self.assertEqual(normalize_camera_name("ILCE-999Z"), "999Z")

    def test_fps_labels(self) -> None:
        self.assertEqual(format_fps_label("23.98p"), "24fps")
        self.assertEqual(format_fps_label("59.94p"), "60fps")
        self.assertEqual(format_fps_label("119.88p"), "120fps")
        self.assertEqual(format_fps_label("23.98p", exact=True), "23.98fps")
        self.assertEqual(format_fps_label("119.88p", exact=True), "119.88fps")

    def test_slugify(self) -> None:
        self.assertEqual(slugify_shoot_name("Lions Rock!", "2026_12_20"), "2026_12_20_lions_rock")
        self.assertEqual(slugify_shoot_name("2026_12_20_lions_rock", "2026_12_21"), "2026_12_20_lions_rock")


class TestEndToEndIngest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.media_dir = self.root / "Media"
        self.media_dir.mkdir()

        # Build simulated FX5 card
        self.fx5 = self.root / "FX5_CARD"
        (self.fx5 / "SONY").mkdir(parents=True)
        # 24p X-OCN RAW clip
        c1 = self.fx5 / "A004CBLC_CINE" / "Clip" / "A004C001_261220AA"
        c1.mkdir(parents=True)
        (c1 / "A004C001_261220AA.mxf").write_bytes(b"MXF24P" * 1000)
        _make_sony_xml(c1 / "A004C001_261220AAM01.xml", "ILME-FX5", "X-OCN_H_C1_5K_3:2", "scene-linear", "23.98p")
        # 60p X-OCN RAW clip
        c2 = self.fx5 / "A004CBLC_CINE" / "Clip" / "A004C002_261220BB"
        c2.mkdir(parents=True)
        (c2 / "A004C002_261220BB.mxf").write_bytes(b"MXF60P" * 1500)
        _make_sony_xml(c2 / "A004C002_261220BBM01.xml", "ILME-FX5", "X-OCN_H_C1_5K_3:2", "scene-linear", "59.94p")
        # 24p & 120p SLOG3 MP4 clips
        m4 = self.fx5 / "M4ROOT" / "CLIP"
        m4.mkdir(parents=True)
        (m4 / "C0001.MP4").write_bytes(b"SLOG24" * 800)
        _make_sony_xml(m4 / "C0001M01.XML", "ILME-FX5", "HEVC_4K", "s-log3-cine", "23.98p")
        (m4 / "C0002.MP4").write_bytes(b"SLOG120" * 900)
        _make_sony_xml(m4 / "C0002M01.XML", "ILME-FX5", "HEVC_4K", "s-log3-cine", "119.88p")

        # Build simulated A1 II card
        self.a1 = self.root / "A1II_CARD"
        (self.a1 / "PRIVATE" / "SONY").mkdir(parents=True)
        a1_m4 = self.a1 / "PRIVATE" / "M4ROOT" / "CLIP"
        a1_m4.mkdir(parents=True)
        (a1_m4 / "C2426.MP4").write_bytes(b"A1SLOG120" * 500)
        _make_sony_xml(a1_m4 / "C2426M01.XML", "ILCE-1M2", "AVC280_3840_2160", "s-log3-cine", "119.88p")
        dcim = self.a1 / "DCIM" / "100MSDCF"
        _make_fake_arw(dcim / "DSC00001.ARW", "ILCE-1M2", b"PHOTO1" * 300)
        _make_fake_arw(dcim / "DSC00002.ARW", "ILCE-1M2", b"PHOTO2" * 300)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_marker_detection_and_arw_exif(self) -> None:
        self.assertTrue(has_sony_markers(self.fx5))
        self.assertTrue(has_sony_markers(self.a1))
        plain = self.root / "PLAIN_SSD"
        plain.mkdir()
        (plain / "2026_12_11_viperactive").mkdir()
        self.assertFalse(has_sony_markers(plain))
        self.assertEqual(read_arw_camera_model(self.a1 / "DCIM/100MSDCF/DSC00001.ARW"), "ILCE-1M2")

    def test_full_import_and_dedup(self) -> None:
        shoot_dir = self.media_dir / "2026_12_20_test_shoot"
        plan = build_import_plan([self.a1, self.fx5], self.media_dir, shoot_dir)
        self.assertEqual(len(plan.items_to_copy), 7)
        self.assertEqual(len(plan.items_skipped), 0)
        self.assertTrue(plan.has_enough_space)

        stats = execute_import_plan(plan, verify=True, show_progress=False)
        self.assertEqual(stats.errors, [])
        # 7 items: 5 video clips (+5 XML = 10 files) + 2 ARW photos = 12 files
        self.assertEqual(stats.files_copied, 12)
        self.assertEqual(stats.files_verified, 12)

        # Verify exact directory structure
        expected = [
            shoot_dir / "A1ii/RAWS/DSC00001.ARW",
            shoot_dir / "A1ii/RAWS/DSC00002.ARW",
            shoot_dir / "A1ii/SLOG3/120fps/C2426.MP4",
            shoot_dir / "A1ii/SLOG3/120fps/C2426M01.XML",
            shoot_dir / "FX5/RAW/24fps/A004C001_261220AA/A004C001_261220AA.mxf",
            shoot_dir / "FX5/RAW/24fps/A004C001_261220AA/A004C001_261220AAM01.xml",
            shoot_dir / "FX5/RAW/60fps/A004C002_261220BB/A004C002_261220BB.mxf",
            shoot_dir / "FX5/RAW/60fps/A004C002_261220BB/A004C002_261220BBM01.xml",
            shoot_dir / "FX5/SLOG3/24fps/C0001.MP4",
            shoot_dir / "FX5/SLOG3/24fps/C0001M01.XML",
            shoot_dir / "FX5/SLOG3/120fps/C0002.MP4",
            shoot_dir / "FX5/SLOG3/120fps/C0002M01.XML",
        ]
        for p in expected:
            self.assertTrue(p.exists(), f"Missing expected output: {p}")

        # Re-running plan should skip all 7 already-imported items
        plan2 = build_import_plan([self.a1, self.fx5], self.media_dir, self.media_dir / "2026_12_21_again")
        self.assertEqual(len(plan2.items_to_copy), 0)
        self.assertEqual(len(plan2.items_skipped), 7)

        # With skip_existing=False, all 7 items are included
        plan3 = build_import_plan(
            [self.a1, self.fx5], self.media_dir, self.media_dir / "2026_12_21_force", skip_existing=False
        )
        self.assertEqual(len(plan3.items_to_copy), 7)

    def test_cli_dry_run_and_disk_space_guard(self) -> None:
        rc = main([
            "lions_rock",
            "--dry-run",
            "--date", "2026_12_20",
            "--media-dir", str(self.media_dir),
            "--source", str(self.a1),
            "--source", str(self.fx5),
        ])
        self.assertEqual(rc, 0)
        self.assertFalse((self.media_dir / "2026_12_20_lions_rock").exists())

        # Simulate insufficient disk space -> must abort cleanly with exit code 1
        fake_usage = mock.Mock(total=100, used=99, free=1)
        with mock.patch("slate.scanner.shutil.disk_usage", return_value=fake_usage):
            rc2 = main([
                "lions_rock",
                "--yes",
                "--no-eject",
                "--date", "2026_12_20",
                "--media-dir", str(self.media_dir),
                "--source", str(self.a1),
            ])
        self.assertEqual(rc2, 1)
        self.assertFalse((self.media_dir / "2026_12_20_lions_rock").exists())

    def test_infer_shoot_date_and_autorun_trigger(self) -> None:
        import os

        # Set deterministic mtime (2026-12-23 12:00 local) on A1ii photos
        target_ts = 1798027200  # 2026-12-23 UTC
        for p in (self.a1 / "DCIM/100MSDCF").glob("*.ARW"):
            os.utime(p, (target_ts, target_ts))

        plan = build_import_plan([self.a1], self.media_dir, self.media_dir / "_tmp")
        inferred = infer_shoot_date(plan.items_to_copy)
        self.assertIn(inferred, ("2026_12_22", "2026_12_23", "2026_12_24"))

        # Test autorun trigger: discovers card, prompts user, launches terminal with --yes --eject
        seen_file = self.root / "seen.json"
        lock_file = self.root / "lock"
        with (
            mock.patch("slate.autorun.SEEN_STATE_PATH", seen_file),
            mock.patch("slate.autorun.STATE_DIR", self.root),
            mock.patch("slate.autorun.LOCK_PATH", lock_file),
            mock.patch("slate.autorun.discover_sony_volumes", return_value=[self.a1]),
            mock.patch("slate.autorun.prompt_shoot_name_dialog", return_value="hk_street_shoot") as m_prompt,
            mock.patch("slate.autorun._launch_import_in_terminal") as m_launch,
        ):
            rc = run_autorun_trigger(self.media_dir, Path("/usr/local/bin/slate"), debounce_seconds=0)
            self.assertEqual(rc, 0)
            m_prompt.assert_called_once()
            m_launch.assert_called_once()
            _, kwargs = m_launch.call_args
            self.assertEqual(kwargs["shoot_name"], "hk_street_shoot")
            self.assertEqual(kwargs["sources"], [self.a1])

            # Second trigger while still mounted should NOT re-prompt
            rc2 = run_autorun_trigger(self.media_dir, Path("/usr/local/bin/slate"), debounce_seconds=0)
            self.assertEqual(rc2, 0)
            self.assertEqual(m_prompt.call_count, 1)


if __name__ == "__main__":
    unittest.main()
