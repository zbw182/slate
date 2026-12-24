"""macOS card-insertion autorun daemon (LaunchAgent StartOnMount) for Slate."""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import plistlib
import shlex
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Optional

from .copier import format_bytes
from .models import ImportPlan, MediaItem
from .scanner import build_import_plan, discover_sony_volumes

LAUNCH_AGENT_LABEL = "com.danielzheng.slate.autorun"
LAUNCH_AGENT_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"
LOG_PATH = Path.home() / "Library" / "Logs" / "slate-autorun.log"
STATE_DIR = Path.home() / ".cache" / "slate"
SEEN_STATE_PATH = STATE_DIR / "seen_mounts.json"
LOCK_PATH = Path("/tmp/slate-autorun.lock")
KITTY_BIN = Path("/Applications/kitty.app/Contents/MacOS/kitty")


def _log(msg: str) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}\n"
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def send_notification(title: str, message: str) -> None:
    """Display a macOS notification banner."""
    script = (
        f'display notification {json.dumps(message)} '
        f'with title {json.dumps(title)}'
    )
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except Exception:
        pass


def _show_alert(title: str, message: str) -> None:
    script = (
        f'display alert {json.dumps(title)} '
        f'message {json.dumps(message)} as warning'
    )
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=60)
    except Exception:
        pass


def prompt_shoot_name_dialog(
    plan: ImportPlan,
    date_prefix: str,
) -> Optional[str]:
    """Pop a native macOS dialog summarizing detected media and asking for a shoot name."""
    cam_parts: list[str] = []
    by_cam: dict[str, dict[str, int]] = {}
    for item in plan.items_to_copy:
        entry = by_cam.setdefault(item.camera, {"photos": 0, "videos": 0, "bytes": 0})
        if item.kind == "photo":
            entry["photos"] += 1
        else:
            entry["videos"] += 1
        entry["bytes"] += item.total_bytes

    for cam, info in sorted(by_cam.items()):
        bits: list[str] = []
        if info["photos"]:
            bits.append(f"{info['photos']:,} ARW")
        if info["videos"]:
            unit = "clip" if info["videos"] == 1 else "clips"
            bits.append(f"{info['videos']:,} {unit}")
        cam_parts.append(f"• {cam}: {', '.join(bits)} ({format_bytes(info['bytes'])})")

    lines = [
        "New Sony media ready to import & auto-eject:",
        "",
        *cam_parts,
    ]
    if plan.items_skipped:
        skip_bytes = sum(i.total_bytes for i in plan.items_skipped)
        lines.append(
            f"• Skipping {len(plan.items_skipped):,} already-imported items ({format_bytes(skip_bytes)})"
        )

    after_free = plan.disk_free_bytes - plan.total_copy_bytes
    lines.extend([
        "",
        f"Total to copy: {format_bytes(plan.total_copy_bytes)}  |  Free after: {format_bytes(after_free)}",
        f"Folder name: {date_prefix}_<shoot_name>",
        "",
        "Enter shoot name:",
    ])

    body = "\n".join(lines)
    script = (
        'try\n'
        f'  set res to display dialog {json.dumps(body)} '
        'default answer "" '
        'with title "Slate — Card Inserted" '
        'buttons {"Cancel", "Import & Eject"} '
        'default button "Import & Eject"\n'
        '  return text returned of res\n'
        'on error number -128\n'
        '  return "__SLATE_CANCEL__"\n'
        'end try'
    )
    proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=3600)
    if proc.returncode != 0:
        return None
    ans = proc.stdout.strip()
    if ans == "__SLATE_CANCEL__" or not ans:
        return None
    return ans


def infer_shoot_date(items: list[MediaItem]) -> str:
    """Infer YYYY_MM_DD from the most common modification date among items to import."""
    dates: Counter[str] = Counter()
    for item in items:
        try:
            ts = item.src_path.stat().st_mtime
            dates[dt.datetime.fromtimestamp(ts).strftime("%Y_%m_%d")] += 1
        except OSError:
            continue
    if dates:
        return dates.most_common(1)[0][0]
    return dt.date.today().strftime("%Y_%m_%d")


def _volume_fingerprint(vol: Path) -> str:
    """Return a stable fingerprint for a currently mounted volume instance."""
    try:
        st = vol.stat()
        return f"{vol}:{st.st_dev}:{int(st.st_mtime)}"
    except OSError:
        return str(vol)


def _load_seen_mounts() -> dict[str, str]:
    try:
        data = json.loads(SEEN_STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def _save_seen_mounts(seen: dict[str, str]) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        SEEN_STATE_PATH.write_text(json.dumps(seen, indent=2), encoding="utf-8")
    except OSError:
        pass


def _launch_import_in_terminal(
    slate_bin: Path,
    shoot_name: str,
    date_prefix: str,
    sources: list[Path],
    media_root: Path,
) -> None:
    """Open a visible terminal window running slate with live progress and auto-eject."""
    cmd_parts = [
        str(slate_bin),
        shoot_name,
        "--date",
        date_prefix,
        "--media-dir",
        str(media_root),
        "--yes",
        "--eject",
        "--notify",
    ]
    for src in sources:
        cmd_parts.extend(["--source", str(src)])

    quoted = " ".join(shlex.quote(p) for p in cmd_parts)
    shell_cmd = f'{quoted}; echo ""; read -k 1 "?Press any key to close..."'

    if KITTY_BIN.exists():
        subprocess.Popen(
            [
                str(KITTY_BIN),
                "--single-instance=no",
                "--title",
                f"Slate — {date_prefix}_{shoot_name}",
                "/bin/zsh",
                "-c",
                shell_cmd,
            ],
            start_new_session=True,
        )
        return

    # Fallback: macOS Terminal.app
    applescript = f'tell application "Terminal"\nactivate\ndo script {json.dumps(shell_cmd)}\nend tell'
    subprocess.Popen(["osascript", "-e", applescript], start_new_session=True)


def run_autorun_trigger(media_root: Path, slate_bin: Path, debounce_seconds: float = 2.5) -> int:
    """Entry point invoked by launchd StartOnMount when a volume mounts."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _log("Another autorun trigger is already active; exiting.")
        lock_fd.close()
        return 0

    try:
        # Debounce so dual cards plugged in together mount before scanning
        if debounce_seconds > 0:
            time.sleep(debounce_seconds)

        mounted_vols = discover_sony_volumes()
        seen = _load_seen_mounts()

        # Prune unmounted volumes so re-inserting a card always re-triggers
        mounted_keys = {str(v) for v in mounted_vols}
        seen = {k: fp for k, fp in seen.items() if k in mounted_keys}

        new_vols = [
            v for v in mounted_vols if seen.get(str(v)) != _volume_fingerprint(v)
        ]
        _save_seen_mounts(seen)

        if not new_vols:
            return 0

        _log(f"Detected newly mounted Sony card(s): {[str(v) for v in new_vols]}")

        # Mark seen immediately so a second mount event doesn't duplicate prompts
        for v in new_vols:
            seen[str(v)] = _volume_fingerprint(v)
        _save_seen_mounts(seen)

        # Build dry-run plan (skipping already-imported media)
        placeholder_dir = media_root / "_preview"
        plan = build_import_plan(
            sources=new_vols,
            media_root=media_root,
            shoot_dir=placeholder_dir,
            skip_existing=True,
        )

        if plan.unreadable_cards and not plan.items_to_copy:
            names = ", ".join(c.volume.name for c in plan.unreadable_cards)
            _log(f"Unreadable card(s): {names}")
            send_notification(
                "Slate — Card Read Error",
                f"Cannot read {names} (I/O error). Try re-seating the card reader.",
            )
            return 1

        if not plan.items_to_copy:
            names = ", ".join(v.name for v in new_vols)
            _log(f"All media on {names} already imported ({len(plan.items_skipped)} skipped).")
            send_notification(
                "Slate — Already Imported",
                f"{names}: all {len(plan.items_skipped):,} items are already in ~/Documents/Media.",
            )
            return 0

        if not plan.has_enough_space:
            shortfall = plan.total_copy_bytes - plan.disk_free_bytes
            _log(f"Insufficient disk space: short by {format_bytes(shortfall)}")
            _show_alert(
                "Slate — Insufficient Disk Space",
                f"Need {format_bytes(plan.total_copy_bytes)} to import, but only "
                f"{format_bytes(plan.disk_free_bytes)} is free (short by {format_bytes(shortfall)}).",
            )
            return 1

        date_prefix = infer_shoot_date(plan.items_to_copy)
        shoot_name = prompt_shoot_name_dialog(plan, date_prefix)
        if not shoot_name:
            _log("User cancelled import dialog.")
            return 0

        _log(f"Launching import for '{shoot_name}' (date={date_prefix}) from {[str(v) for v in new_vols]}")
        _launch_import_in_terminal(
            slate_bin=slate_bin,
            shoot_name=shoot_name,
            date_prefix=date_prefix,
            sources=new_vols,
            media_root=media_root,
        )
        return 0
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fd.close()


def install_launch_agent(slate_bin: Path, media_root: Path) -> Path:
    """Install and load the macOS LaunchAgent that triggers Slate on card insertion."""
    LAUNCH_AGENT_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    plist_data = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": [
            str(slate_bin),
            "--autorun-trigger",
            "--media-dir",
            str(media_root),
        ],
        "StartOnMount": True,
        "RunAtLoad": False,
        "StandardOutPath": str(LOG_PATH),
        "StandardErrorPath": str(LOG_PATH),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
    }

    with open(LAUNCH_AGENT_PATH, "wb") as f:
        plistlib.dump(plist_data, f)

    uid = os.getuid()
    domain = f"gui/{uid}"
    # Unload any previous instance cleanly, then bootstrap
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{LAUNCH_AGENT_LABEL}"],
        capture_output=True,
    )
    res = subprocess.run(
        ["launchctl", "bootstrap", domain, str(LAUNCH_AGENT_PATH)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap failed: {res.stderr.strip() or res.stdout.strip()}")
    return LAUNCH_AGENT_PATH


def uninstall_launch_agent() -> bool:
    """Unload and remove the macOS LaunchAgent."""
    uid = os.getuid()
    subprocess.run(
        ["launchctl", "bootout", f"gui/{uid}/{LAUNCH_AGENT_LABEL}"],
        capture_output=True,
    )
    removed = False
    if LAUNCH_AGENT_PATH.exists():
        LAUNCH_AGENT_PATH.unlink()
        removed = True
    if SEEN_STATE_PATH.exists():
        try:
            SEEN_STATE_PATH.unlink()
        except OSError:
            pass
    return removed


def autorun_status() -> tuple[bool, bool, str]:
    """Return (plist_exists, loaded_in_launchctl, detail_text)."""
    exists = LAUNCH_AGENT_PATH.exists()
    uid = os.getuid()
    proc = subprocess.run(
        ["launchctl", "print", f"gui/{uid}/{LAUNCH_AGENT_LABEL}"],
        capture_output=True,
        text=True,
    )
    loaded = proc.returncode == 0
    return exists, loaded, str(LAUNCH_AGENT_PATH)
