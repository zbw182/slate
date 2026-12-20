"""Sony card auto-discovery, scanning, and ~/Documents/Media duplicate indexing."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Iterable, Optional

from .metadata import (
    classify_video_category,
    format_fps_label,
    normalize_camera_name,
    parse_sony_xml,
    read_arw_camera_model,
)
from .models import CardScanResult, ImportPlan, MediaItem

MEDIA_EXTS = {".ARW", ".MP4", ".MXF", ".MOV", ".HIF", ".JPG", ".JPEG"}
PHOTO_RAW_EXTS = {".ARW"}
VIDEO_EXTS = {".MP4", ".MXF", ".MOV"}


def _get_network_mount_points() -> set[Path]:
    """Identify network mounts (smbfs/afpfs/nfs) so auto-discovery skips NAS shares."""
    mounts: set[Path] = set()
    try:
        out = subprocess.check_output(["mount"], text=True, timeout=5)
        for line in out.splitlines():
            if " on " not in line:
                continue
            rest = line.split(" on ", 1)[1]
            if " (" not in rest:
                continue
            mp, opts = rest.rsplit(" (", 1)
            opts_l = opts.lower()
            if any(fs in opts_l for fs in ("smbfs", "afpfs", "nfs", "webdav", "autofs")):
                mounts.add(Path(mp))
    except Exception:
        pass
    return mounts


def has_sony_markers(vol: Path) -> bool:
    """Return True if a mounted volume looks like a Sony camera card."""
    try:
        entries = {p.name for p in vol.iterdir()}
    except OSError:
        # Volume exists under /Volumes but failed directory read (e.g., I/O error)
        return True

    if "SONY" in entries or "M4ROOT" in entries:
        return True
    if any(name.endswith("_CINE") for name in entries):
        return True
    if "PRIVATE" in entries:
        try:
            priv = {p.name for p in (vol / "PRIVATE").iterdir()}
            if "SONY" in priv or "M4ROOT" in priv:
                return True
        except OSError:
            return True
    if "DCIM" in entries:
        try:
            for d in (vol / "DCIM").iterdir():
                if d.is_dir() and "MSDCF" in d.name.upper():
                    return True
        except OSError:
            return True
    return False


def discover_sony_volumes(volumes_root: Path = Path("/Volumes")) -> list[Path]:
    """Find all mounted local Sony camera cards under /Volumes."""
    if not volumes_root.exists():
        return []
    net_mounts = _get_network_mount_points()
    found: list[Path] = []
    for entry in sorted(volumes_root.iterdir()):
        if entry.name.startswith(".") or entry.name in ("Macintosh HD", "Recovery"):
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        if entry in net_mounts:
            continue
        if has_sony_markers(entry):
            found.append(entry)
    return found


def build_existing_media_index(media_root: Path) -> dict[tuple[str, int], str]:
    """Index existing media files in ~/Documents/Media by (UPPER_FILENAME, size_bytes)."""
    index: dict[tuple[str, int], str] = {}
    if not media_root.exists():
        return index

    stack = [media_root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            ext = os.path.splitext(name)[1].upper()
                            if ext in MEDIA_EXTS:
                                sz = entry.stat(follow_symlinks=False).st_size
                                rel = os.path.relpath(current, media_root)
                                index.setdefault((name.upper(), sz), rel)
                    except OSError:
                        continue
        except OSError:
            continue
    return index


def _find_matching_xml(media_path: Path) -> Optional[Path]:
    """Find Sony M01 sidecar XML next to a clip (handles .XML / .xml case differences)."""
    stem = media_path.stem
    parent = media_path.parent
    for suffix in ("M01.XML", "M01.xml", "m01.xml", ".XML", ".xml"):
        candidate = parent / f"{stem}{suffix}"
        if candidate.exists():
            return candidate
    return None


def scan_card(volume: Path, exact_fps: bool = False) -> CardScanResult:
    """Scan a single Sony card for CINE RAW clips, M4ROOT video clips, and DCIM RAW photos."""
    result = CardScanResult(volume=volume)
    detected_cameras: list[str] = []

    def remember_camera(cam: str) -> None:
        if cam and cam not in detected_cameras:
            detected_cameras.append(cam)

    try:
        top_entries = sorted(volume.iterdir())
    except OSError as exc:
        result.errors.append(f"Cannot read volume directory ({exc})")
        return result

    # 1. Cinema / X-OCN RAW clips: <vol>/*_CINE/Clip/<clip_dir>/*.mxf
    for cine_dir in top_entries:
        if not (cine_dir.is_dir() and cine_dir.name.endswith("_CINE")):
            continue
        clip_root = cine_dir / "Clip"
        if not clip_root.is_dir():
            continue
        try:
            clip_dirs = sorted(p for p in clip_root.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError as exc:
            result.errors.append(f"I/O error listing {clip_root}: {exc}")
            continue

        for cdir in clip_dirs:
            try:
                files = sorted(p for p in cdir.iterdir() if p.is_file() and not p.name.startswith("."))
            except OSError as exc:
                result.errors.append(f"I/O error listing {cdir}: {exc}")
                continue
            media_files = [p for p in files if p.suffix.upper() in VIDEO_EXTS]
            for mp in media_files:
                xp = _find_matching_xml(mp)
                meta = None
                if xp is not None:
                    try:
                        meta = parse_sony_xml(xp)
                    except OSError as exc:
                        result.errors.append(f"I/O error reading {xp.name}: {exc}")
                        return result
                    except Exception as exc:
                        result.errors.append(f"Failed parsing XML {xp.name}: {exc}")

                camera = meta.camera if meta else "FX5"
                camera_raw = meta.model_raw if meta else "Unknown"
                category = classify_video_category(meta, is_cine=True)
                fps = format_fps_label(meta.capture_fps, exact=exact_fps) if meta else "unknown_fps"
                remember_camera(camera)
                result.items.append(
                    MediaItem(
                        volume=volume,
                        camera=camera,
                        camera_raw=camera_raw,
                        kind="video",
                        category=category,
                        fps_label=fps,
                        src_path=mp,
                        sidecar_path=xp,
                        clip_folder_name=cdir.name,
                        size_bytes=mp.stat().st_size,
                        sidecar_size_bytes=xp.stat().st_size if xp else 0,
                    )
                )

    # 2. M4ROOT clips: <vol>/M4ROOT/CLIP and <vol>/PRIVATE/M4ROOT/CLIP
    for m4_rel in (Path("M4ROOT/CLIP"), Path("PRIVATE/M4ROOT/CLIP")):
        clip_dir = volume / m4_rel
        if not clip_dir.is_dir():
            continue
        try:
            files = sorted(p for p in clip_dir.iterdir() if p.is_file() and not p.name.startswith("."))
        except OSError as exc:
            result.errors.append(f"I/O error listing {clip_dir}: {exc}")
            continue

        for mp in files:
            if mp.suffix.upper() not in VIDEO_EXTS:
                continue
            xp = _find_matching_xml(mp)
            meta = None
            if xp is not None:
                try:
                    meta = parse_sony_xml(xp)
                except OSError as exc:
                    result.errors.append(f"I/O error reading {xp.name}: {exc}")
                    return result
                except Exception as exc:
                    result.errors.append(f"Failed parsing XML {xp.name}: {exc}")

            camera = meta.camera if meta else (detected_cameras[0] if detected_cameras else "Sony")
            camera_raw = meta.model_raw if meta else "Unknown"
            category = classify_video_category(meta, is_cine=False)
            fps = format_fps_label(meta.capture_fps, exact=exact_fps) if meta else "unknown_fps"
            remember_camera(camera)
            result.items.append(
                MediaItem(
                    volume=volume,
                    camera=camera,
                    camera_raw=camera_raw,
                    kind="video",
                    category=category,
                    fps_label=fps,
                    src_path=mp,
                    sidecar_path=xp,
                    clip_folder_name=None,
                    size_bytes=mp.stat().st_size,
                    sidecar_size_bytes=xp.stat().st_size if xp else 0,
                )
            )

    # 3. DCIM photos (.ARW -> RAWS)
    dcim_dir = volume / "DCIM"
    if dcim_dir.is_dir():
        try:
            subdirs = sorted(p for p in dcim_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError as exc:
            result.errors.append(f"I/O error listing {dcim_dir}: {exc}")
            subdirs = []

        arw_paths: list[Path] = []
        for sub in subdirs:
            try:
                for f in sorted(sub.iterdir()):
                    if f.is_file() and not f.name.startswith(".") and f.suffix.upper() in PHOTO_RAW_EXTS:
                        arw_paths.append(f)
            except OSError as exc:
                result.errors.append(f"I/O error listing {sub}: {exc}")

        if arw_paths:
            # Read EXIF camera model from the first ARW photo (all photos on a card share camera,
            # and we avoid reading 1,000+ file headers over SD card)
            photo_model_raw: Optional[str] = None
            try:
                photo_model_raw = read_arw_camera_model(arw_paths[0])
            except OSError as exc:
                result.errors.append(f"I/O error reading {arw_paths[0].name}: {exc}")
                return result
            except Exception:
                photo_model_raw = None

            fallback_cam = detected_cameras[0] if detected_cameras else "Sony"
            photo_camera = normalize_camera_name(photo_model_raw, fallback=fallback_cam)
            remember_camera(photo_camera)

            for arw in arw_paths:
                try:
                    sz = arw.stat().st_size
                except OSError as exc:
                    result.errors.append(f"I/O error stating {arw.name}: {exc}")
                    break
                result.items.append(
                    MediaItem(
                        volume=volume,
                        camera=photo_camera,
                        camera_raw=photo_model_raw or "Unknown",
                        kind="photo",
                        category="RAWS",
                        fps_label=None,
                        src_path=arw,
                        sidecar_path=None,
                        clip_folder_name=None,
                        size_bytes=sz,
                        sidecar_size_bytes=0,
                    )
                )

    result.cameras = detected_cameras
    return result


def build_import_plan(
    sources: Iterable[Path],
    media_root: Path,
    shoot_dir: Path,
    skip_existing: bool = True,
    exact_fps: bool = False,
) -> ImportPlan:
    """Scan cards, check duplicates in media_root, and compute disk space requirements."""
    cards = [scan_card(src, exact_fps=exact_fps) for src in sources]
    existing_index = build_existing_media_index(media_root) if skip_existing else {}

    items_to_copy: list[MediaItem] = []
    items_skipped: list[MediaItem] = []

    for card in cards:
        for item in card.items:
            key = (item.src_path.name.upper(), item.size_bytes)
            existing_rel = existing_index.get(key)
            if skip_existing and existing_rel is not None:
                items_skipped.append(
                    MediaItem(
                        **{**item.__dict__, "already_imported_at": existing_rel}
                    )
                )
            else:
                items_to_copy.append(item)

    # Disk space on destination filesystem
    probe_dir = shoot_dir
    while not probe_dir.exists() and probe_dir.parent != probe_dir:
        probe_dir = probe_dir.parent
    usage = shutil.disk_usage(probe_dir)

    return ImportPlan(
        shoot_dir=shoot_dir,
        media_root=media_root,
        cards=cards,
        items_to_copy=items_to_copy,
        items_skipped=items_skipped,
        disk_free_bytes=usage.free,
        disk_total_bytes=usage.total,
    )
