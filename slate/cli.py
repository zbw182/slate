"""Interactive CLI for Slate — Sony camera card ingest."""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shutil
import sys
from collections import defaultdict
from pathlib import Path
from typing import Optional

from . import __version__
from .autorun import (
    LOG_PATH,
    autorun_status,
    infer_shoot_date,
    install_launch_agent,
    run_autorun_trigger,
    send_notification,
    uninstall_launch_agent,
)
from .copier import eject_volume, execute_import_plan, format_bytes
from .models import ImportPlan, MediaItem
from .scanner import build_import_plan, discover_sony_volumes

DEFAULT_MEDIA_DIR = Path.home() / "Documents" / "Media"


def _resolve_slate_bin() -> Path:
    """Resolve the installed `slate` launcher script path."""
    local_bin = Path.home() / ".local" / "bin" / "slate"
    if local_bin.exists():
        return local_bin
    repo_bin = Path(__file__).resolve().parent.parent / "bin" / "slate"
    if repo_bin.exists():
        return repo_bin
    return Path(sys.argv[0]).resolve()


class Style:
    """Minimal ANSI styling that degrades cleanly when stdout is not a TTY."""

    def __init__(self) -> None:
        self.enabled = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    def _wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def bold(self, s: str) -> str:
        return self._wrap("1", s)

    def dim(self, s: str) -> str:
        return self._wrap("2", s)

    def cyan(self, s: str) -> str:
        return self._wrap("36", s)

    def green(self, s: str) -> str:
        return self._wrap("32", s)

    def yellow(self, s: str) -> str:
        return self._wrap("33", s)

    def red(self, s: str) -> str:
        return self._wrap("31", s)


def slugify_shoot_name(raw: str, date_prefix: str) -> str:
    """Normalize a shoot name into YYYY_MM_DD_slug (preserving explicit YYYY_MM_DD_ prefix)."""
    cleaned = raw.strip()
    if re.match(r"^\d{4}_\d{1,2}_\d{1,2}_.+", cleaned):
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", cleaned).strip("_")
        return slug
    slug = re.sub(r"[^A-Za-z0-9]+", "_", cleaned.lower()).strip("_")
    if not slug:
        return date_prefix
    return f"{date_prefix}_{slug}"


def _group_items(items: list[MediaItem]) -> dict[str, dict[str, dict]]:
    """Group items by camera -> relative bucket (e.g. RAWS, RAW/24fps, SLOG3/120fps)."""
    grouped: dict[str, dict[str, dict]] = defaultdict(dict)
    for item in items:
        bucket = item.category if item.kind == "photo" else f"{item.category}/{item.fps_label}"
        entry = grouped[item.camera].setdefault(
            bucket,
            {
                "count": 0,
                "sidecars": 0,
                "bytes": 0,
                "kind": item.kind,
                "clip_folders": False,
            },
        )
        entry["count"] += 1
        if item.sidecar_path:
            entry["sidecars"] += 1
        entry["bytes"] += item.total_bytes
        if item.clip_folder_name:
            entry["clip_folders"] = True
    return grouped


def _bucket_sort_key(bucket: str) -> tuple[int, str, float]:
    """Order RAWS first, then by category and numeric frame rate (24fps before 120fps)."""
    if bucket == "RAWS":
        return (0, "", 0.0)
    parts = bucket.split("/", 1)
    cat = parts[0]
    m = re.search(r"(\d+(?:\.\d+)?)", parts[1]) if len(parts) > 1 else None
    fps_num = float(m.group(1)) if m else 9999.0
    return (1, cat, fps_num)


def print_plan(plan: ImportPlan, st: Style, verify: bool, auto_eject: bool) -> None:
    """Render the full dry-run / confirmation plan."""
    print()
    print(st.bold(f"Slate v{__version__} — Import Plan"))
    print(st.dim("─" * 64))

    # Detected cards
    print(st.bold("Cards:"))
    for card in plan.cards:
        cams = ", ".join(card.cameras) if card.cameras else "Unidentified"
        if card.errors:
            print(f"  {st.red('✗')} {card.volume}  ({st.red('read error')})")
            for err in card.errors:
                print(f"      {st.yellow(err)}")
            print(f"      {st.dim('Tip: eject & re-seat the card reader (ideally directly into a Mac port).')}")
        else:
            total_sz = sum(i.total_bytes for i in card.items)
            print(f"  {st.green('✓')} {card.volume}  {st.cyan(cams)}  ({len(card.items)} items, {format_bytes(total_sz)})")

    print()
    print(f"{st.bold('Destination:')} {plan.shoot_dir}")
    print(f"{st.bold('Verify mode:')} {'blake2b checksum + size' if verify else 'size only (--no-verify)'}")
    print(f"{st.bold('After copy:')}  {'auto-eject card(s)' if auto_eject else 'keep card(s) mounted (--no-eject)'}")
    print()

    # Copy breakdown
    if plan.items_to_copy:
        print(st.bold("Files to import:"))
        grouped = _group_items(plan.items_to_copy)
        for cam in sorted(grouped):
            print(f"  {st.cyan(cam + '/')}")
            for bucket in sorted(grouped[cam], key=_bucket_sort_key):
                info = grouped[cam][bucket]
                unit = "ARW" if info["kind"] == "photo" else ("clip" if info["count"] == 1 else "clips")
                extras: list[str] = []
                if info["sidecars"]:
                    extras.append(f"+{info['sidecars']} XML")
                if info["clip_folders"]:
                    extras.append("clip folders")
                extra_txt = f"  {st.dim('(' + ', '.join(extras) + ')')}" if extras else ""
                print(
                    f"    {bucket + '/':<18} {info['count']:>5,} {unit:<5}  "
                    f"{format_bytes(info['bytes']):>9}{extra_txt}"
                )
    else:
        print(st.green("Nothing new to copy — all detected media is already in your Media folder."))

    # Skipped duplicates summary
    if plan.items_skipped:
        skip_bytes = sum(i.total_bytes for i in plan.items_skipped)
        dirs = sorted({i.already_imported_at for i in plan.items_skipped if i.already_imported_at})
        sample_dirs = ", ".join(dirs[:3]) + (f" (+{len(dirs) - 3} more)" if len(dirs) > 3 else "")
        print()
        print(
            st.yellow(
                f"Skipped {len(plan.items_skipped):,} already-imported items "
                f"({format_bytes(skip_bytes)})"
            )
            + st.dim(f" — found in: {sample_dirs}")
        )

    # Disk space check
    print()
    print(st.dim("─" * 64))
    after_free = plan.disk_free_bytes - plan.total_copy_bytes
    print(
        f"  To copy:    {st.bold(format_bytes(plan.total_copy_bytes))} "
        f"({plan.total_copy_files:,} files)"
    )
    print(f"  Free space: {format_bytes(plan.disk_free_bytes)}")
    if plan.has_enough_space:
        color_fn = st.green if after_free >= 20_000_000_000 else st.yellow
        print(f"  After copy: {color_fn(format_bytes(after_free) + ' free')}")
    else:
        shortfall = plan.total_copy_bytes - plan.disk_free_bytes
        print(st.red(f"  INSUFFICIENT DISK SPACE — short by {format_bytes(shortfall)}!"))
    print(st.dim("─" * 64))


def _prompt_yes_no(prompt: str, default: bool = False) -> bool:
    suffix = " [Y/n]: " if default else " [y/N]: "
    try:
        ans = input(prompt + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not ans:
        return default
    return ans in ("y", "yes")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="slate",
        description="Auto-detect Sony camera cards (A1 II, FX5, etc.) and import footage organized by camera, RAW/SLOG3, and frame rate.",
    )
    p.add_argument(
        "name",
        nargs="?",
        help="Shoot name (e.g. 'lions_rock' -> YYYY_MM_DD_lions_rock, or full 'YYYY_MM_DD_name'). Prompted interactively if omitted.",
    )
    p.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Scan cards and print the import plan without copying anything.",
    )
    p.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompt and start copying immediately.",
    )
    p.add_argument(
        "--date",
        help="Override shoot date prefix (format: YYYY_MM_DD; default: auto-inferred from new media).",
    )
    p.add_argument(
        "--media-dir",
        type=Path,
        default=DEFAULT_MEDIA_DIR,
        help=f"Destination Media root folder (default: {DEFAULT_MEDIA_DIR}).",
    )
    p.add_argument(
        "--source",
        type=Path,
        action="append",
        help="Explicit card/volume path(s) to scan instead of auto-discovering /Volumes.",
    )
    p.add_argument(
        "--include-existing",
        action="store_true",
        help="Copy all files even if matching files already exist in ~/Documents/Media.",
    )
    p.add_argument(
        "--exact-fps",
        action="store_true",
        help="Use exact frame rate labels (23.98fps, 59.94fps, 119.88fps) instead of rounded (24fps, 60fps, 120fps).",
    )
    p.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip blake2b readback checksum verification (still checks exact byte size).",
    )
    eject_grp = p.add_mutually_exclusive_group()
    eject_grp.add_argument(
        "--eject",
        action="store_true",
        help="Automatically safe-eject imported cards after a successful verified copy (default).",
    )
    eject_grp.add_argument(
        "--no-eject",
        action="store_true",
        help="Keep cards mounted after import instead of auto-ejecting.",
    )
    p.add_argument(
        "--notify",
        action="store_true",
        help="Send a macOS notification banner when the import finishes.",
    )

    auto_grp = p.add_argument_group("autorun on card insertion (macOS LaunchAgent)")
    auto_grp.add_argument(
        "--autorun-install",
        action="store_true",
        help="Install and enable the macOS LaunchAgent to auto-prompt on Sony card insertion.",
    )
    auto_grp.add_argument(
        "--autorun-uninstall",
        action="store_true",
        help="Disable and remove the macOS card-insertion LaunchAgent.",
    )
    auto_grp.add_argument(
        "--autorun-status",
        action="store_true",
        help="Check whether card-insertion autorun is installed and active.",
    )
    auto_grp.add_argument(
        "--autorun-trigger",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    st = Style()
    media_root = args.media_dir.expanduser()
    slate_bin = _resolve_slate_bin()

    # Handle autorun management commands first
    if args.autorun_install:
        try:
            plist_path = install_launch_agent(slate_bin=slate_bin, media_root=media_root)
            print(st.green("✓ Installed and activated Slate card-insertion autorun!"))
            print(f"  LaunchAgent: {plist_path}")
            print(f"  Log file:    {LOG_PATH}")
            print(st.dim("  Plug in any Sony card to auto-prompt for shoot name, import new files, and auto-eject."))
            return 0
        except Exception as exc:
            print(st.red(f"Failed to install autorun LaunchAgent: {exc}"), file=sys.stderr)
            return 1

    if args.autorun_uninstall:
        removed = uninstall_launch_agent()
        if removed:
            print(st.green("✓ Uninstalled Slate card-insertion autorun."))
        else:
            print(st.yellow("Slate autorun LaunchAgent was not installed."))
        return 0

    if args.autorun_status:
        exists, loaded, plist_path = autorun_status()
        status_txt = st.green("active") if (exists and loaded) else st.yellow("inactive")
        print(f"Slate autorun: {status_txt}")
        print(f"  LaunchAgent: {plist_path} ({'present' if exists else 'missing'})")
        print(f"  Loaded:      {'yes' if loaded else 'no'}")
        print(f"  Log file:    {LOG_PATH}")
        return 0

    if args.autorun_trigger:
        return run_autorun_trigger(media_root=media_root, slate_bin=slate_bin)

    # 1. Validate explicit date if given
    explicit_date: Optional[str] = None
    if args.date:
        explicit_date = args.date.strip().replace("-", "_")
        if not re.match(r"^\d{4}_\d{1,2}_\d{1,2}$", explicit_date):
            print(st.red(f"Invalid --date '{args.date}'. Expected YYYY_MM_DD."), file=sys.stderr)
            return 2

    # 2. Discover or validate source cards
    if args.source:
        sources = [p.expanduser().resolve() for p in args.source]
        missing = [p for p in sources if not p.exists()]
        if missing:
            for m in missing:
                print(st.red(f"Source path not found: {m}"), file=sys.stderr)
            return 2
    else:
        sources = discover_sony_volumes()
        if not sources:
            print(st.yellow("No Sony camera cards detected under /Volumes."))
            print(st.dim("Plug in a card (or pass --source /path/to/card) and run 'slate' again."))
            return 1

    # 3. Scan cards first so we can auto-infer shoot date & skip prompting if nothing new
    print(st.dim("Scanning cards and checking existing media..."))
    preview_plan = build_import_plan(
        sources=sources,
        media_root=media_root,
        shoot_dir=media_root / "_pending",
        skip_existing=not args.include_existing,
        exact_fps=args.exact_fps,
    )

    date_prefix = explicit_date or infer_shoot_date(preview_plan.items_to_copy)

    # 4. Determine shoot folder name
    shoot_input = args.name
    if not shoot_input:
        if not preview_plan.items_to_copy or args.dry_run or args.yes or not sys.stdin.isatty():
            shoot_input = "shoot"
        else:
            try:
                shoot_input = input(f"Shoot name (will create {date_prefix}_<name>): ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nCancelled.")
                return 130
            if not shoot_input:
                print(st.red("Shoot name cannot be empty."), file=sys.stderr)
                return 2

    folder_name = slugify_shoot_name(shoot_input, date_prefix)
    shoot_dir = media_root / folder_name
    plan = ImportPlan(
        shoot_dir=shoot_dir,
        media_root=preview_plan.media_root,
        cards=preview_plan.cards,
        items_to_copy=preview_plan.items_to_copy,
        items_skipped=preview_plan.items_skipped,
        disk_free_bytes=preview_plan.disk_free_bytes,
        disk_total_bytes=preview_plan.disk_total_bytes,
    )

    verify = not args.no_verify
    auto_eject = not args.no_eject
    print_plan(plan, st, verify=verify, auto_eject=auto_eject)

    if args.dry_run:
        return 0

    if not plan.items_to_copy:
        if plan.unreadable_cards:
            return 1
        if auto_eject:
            ejectable = [c.volume for c in plan.cards if str(c.volume).startswith("/Volumes/")]
            if ejectable and (
                args.eject
                or (sys.stdin.isatty() and _prompt_yes_no("All files already imported. Safely eject card(s)?", default=False))
            ):
                _run_ejects(ejectable, st)
        return 0

    if not plan.has_enough_space:
        print(st.red("Aborting: free up disk space before importing."))
        if args.notify:
            send_notification("Slate — Import Aborted", "Insufficient disk space on destination drive.")
        return 1

    # 5. Confirm before writing anything
    if not args.yes:
        if not sys.stdin.isatty():
            print(st.red("Non-interactive session: re-run with --yes to execute or --dry-run to preview."), file=sys.stderr)
            return 2
        if not _prompt_yes_no("Proceed with import?", default=False):
            print("Cancelled — no files were copied.")
            return 0

    # 6. Execute parallel copy + verification
    print()
    print(st.bold("Importing..."))
    stats = execute_import_plan(plan, verify=verify, show_progress=True)

    # 7. Final report
    print()
    avg_speed = stats.bytes_copied / 1e6 / max(stats.elapsed_seconds, 0.01)
    if stats.errors:
        print(st.red(f"Completed with {len(stats.errors)} error(s):"))
        for err in stats.errors[:10]:
            print(f"  {st.red('✗')} {err}")
        if len(stats.errors) > 10:
            print(f"  ... and {len(stats.errors) - 10} more")
        if args.notify:
            send_notification("Slate — Import Errors", f"{len(stats.errors)} error(s) occurred; card was NOT ejected.")
        return 1

    verify_txt = f" ({stats.files_verified:,} blake2b verified)" if verify else ""
    print(
        st.green("✓ Import complete!")
        + f"  {stats.files_copied:,} files{verify_txt}, "
        + f"{format_bytes(stats.bytes_copied)} in {stats.elapsed_seconds:.1f}s "
        + f"({avg_speed:.0f} MB/s avg)"
    )
    usage = shutil.disk_usage(shoot_dir)
    print(f"  Destination: {shoot_dir}")
    print(f"  Disk free:   {format_bytes(usage.free)}")

    # 8. Auto-eject imported volumes (default ON unless --no-eject)
    ejected_names: list[str] = []
    if auto_eject:
        imported_vols = sorted({item.volume for item in plan.items_to_copy if str(item.volume).startswith("/Volumes/")})
        if imported_vols:
            ejected_names = _run_ejects(imported_vols, st)

    if args.notify:
        eject_note = f" • Ejected {', '.join(ejected_names)}" if ejected_names else ""
        send_notification(
            f"Slate — {folder_name} Complete",
            f"{stats.files_copied:,} files ({format_bytes(stats.bytes_copied)}) verified{eject_note}",
        )

    return 0


def _run_ejects(volumes: list[Path], st: Style) -> list[str]:
    print()
    ejected: list[str] = []
    for vol in volumes:
        ok, msg = eject_volume(vol)
        if ok:
            print(f"  {st.green('✓')} Ejected {vol.name}")
            ejected.append(vol.name)
        else:
            print(f"  {st.yellow('!')} Could not eject {vol.name}: {msg}")
    return ejected
