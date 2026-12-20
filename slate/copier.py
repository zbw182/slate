"""High-speed parallel card copier with streaming blake2b verification and safe eject."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .models import ImportPlan, MediaItem

CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB sequential chunks


@dataclass
class CopyStats:
    files_copied: int = 0
    files_verified: int = 0
    bytes_copied: int = 0
    elapsed_seconds: float = 0.0
    errors: list[str] = field(default_factory=list)


def format_bytes(num_bytes: int) -> str:
    """Human-readable decimal GB/MB formatting matching macOS Finder."""
    if num_bytes >= 1_000_000_000_000:
        return f"{num_bytes / 1e12:.2f} TB"
    if num_bytes >= 1_000_000_000:
        return f"{num_bytes / 1e9:.2f} GB"
    if num_bytes >= 1_000_000:
        return f"{num_bytes / 1e6:.1f} MB"
    if num_bytes >= 1_000:
        return f"{num_bytes / 1e3:.1f} KB"
    return f"{num_bytes} B"


def _hash_file(path: Path) -> str:
    h = hashlib.blake2b()
    with open(path, "rb", buffering=0) as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _copy_one_file(
    src: Path,
    dst: Path,
    verify: bool,
    on_chunk,
) -> tuple[int, bool]:
    """Copy a single file atomically via .part with optional streaming blake2b verification."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    expected_size = src.stat().st_size

    # Resume shortcut: if final file already exists with exact same size, verify (if requested) and skip
    if dst.exists() and dst.stat().st_size == expected_size:
        if verify:
            if _hash_file(src) == _hash_file(dst):
                on_chunk(expected_size)
                return expected_size, True
        else:
            on_chunk(expected_size)
            return expected_size, False

    tmp = dst.with_name(dst.name + ".part")
    src_hash = hashlib.blake2b() if verify else None
    written = 0

    try:
        with open(src, "rb", buffering=0) as fsrc, open(tmp, "wb", buffering=0) as fdst:
            while True:
                buf = fsrc.read(CHUNK_SIZE)
                if not buf:
                    break
                fdst.write(buf)
                if src_hash is not None:
                    src_hash.update(buf)
                n = len(buf)
                written += n
                on_chunk(n)

        if written != expected_size:
            raise IOError(f"Short copy for {src.name}: copied {written} of {expected_size} bytes")

        shutil.copystat(src, tmp)

        if verify and src_hash is not None:
            dst_digest = _hash_file(tmp)
            if dst_digest != src_hash.hexdigest():
                raise IOError(f"Checksum mismatch after copying {src.name}")

        os.replace(tmp, dst)
        return written, verify
    except Exception:
        # Remove broken .part file so we never leave partial junk behind
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def execute_import_plan(
    plan: ImportPlan,
    verify: bool = True,
    show_progress: bool = True,
) -> CopyStats:
    """Copy all planned items using one worker thread per physical volume."""
    stats = CopyStats()
    if not plan.items_to_copy:
        return stats

    by_volume: dict[Path, list[MediaItem]] = defaultdict(list)
    for item in plan.items_to_copy:
        by_volume[item.volume].append(item)

    total_bytes = plan.total_copy_bytes
    total_files = plan.total_copy_files
    lock = threading.Lock()
    copied_bytes = 0
    copied_files = 0
    verified_files = 0
    last_draw = 0.0
    t0 = time.monotonic()
    is_tty = sys.stdout.isatty()

    def render_progress(force: bool = False) -> None:
        nonlocal last_draw
        if not show_progress:
            return
        now = time.monotonic()
        if not force and (now - last_draw) < 0.15:
            return
        last_draw = now
        elapsed = max(now - t0, 0.01)
        pct = (copied_bytes / total_bytes * 100.0) if total_bytes else 100.0
        speed_mb = copied_bytes / 1e6 / elapsed
        rem_bytes = max(total_bytes - copied_bytes, 0)
        eta_s = rem_bytes / max(copied_bytes / elapsed, 1.0) if copied_bytes > 0 else 0
        eta_str = f"{int(eta_s // 60)}m{int(eta_s % 60):02d}s" if eta_s >= 60 else f"{int(eta_s)}s"

        bar_w = 24
        filled = int(bar_w * min(pct, 100.0) / 100.0)
        bar = "█" * filled + "░" * (bar_w - filled)
        line = (
            f"  [{bar}] {pct:5.1f}%  "
            f"{format_bytes(copied_bytes)} / {format_bytes(total_bytes)}  "
            f"({copied_files}/{total_files} files)  "
            f"{speed_mb:5.0f} MB/s  ETA {eta_str}"
        )
        if is_tty:
            sys.stdout.write("\r\033[K" + line)
            sys.stdout.flush()
        elif force:
            print(line, flush=True)

    def on_chunk(n: int) -> None:
        nonlocal copied_bytes
        with lock:
            copied_bytes += n
            render_progress(force=False)

    def worker(vol_items: list[MediaItem]) -> list[str]:
        nonlocal copied_files, verified_files
        vol_errors: list[str] = []
        for item in vol_items:
            dst_media, dst_sidecar = item.dest_paths(plan.shoot_dir)
            pairs = [(item.src_path, dst_media)]
            if item.sidecar_path and dst_sidecar:
                pairs.append((item.sidecar_path, dst_sidecar))
            for src, dst in pairs:
                try:
                    _sz, was_verified = _copy_one_file(src, dst, verify=verify, on_chunk=on_chunk)
                    with lock:
                        copied_files += 1
                        if was_verified:
                            verified_files += 1
                        render_progress(force=False)
                except Exception as exc:
                    vol_errors.append(f"{src}: {exc}")
        return vol_errors

    with ThreadPoolExecutor(max_workers=max(1, len(by_volume))) as pool:
        futures = [pool.submit(worker, items) for items in by_volume.values()]
        for fut in as_completed(futures):
            stats.errors.extend(fut.result())

    with lock:
        render_progress(force=True)
        if show_progress and is_tty:
            sys.stdout.write("\n")
            sys.stdout.flush()

    stats.files_copied = copied_files
    stats.files_verified = verified_files
    stats.bytes_copied = copied_bytes
    stats.elapsed_seconds = time.monotonic() - t0
    return stats


def eject_volume(volume: Path) -> tuple[bool, str]:
    """Safely eject a mounted macOS volume via diskutil."""
    try:
        proc = subprocess.run(
            ["diskutil", "eject", str(volume)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        msg = (proc.stdout or proc.stderr).strip()
        return proc.returncode == 0, msg
    except Exception as exc:
        return False, str(exc)
