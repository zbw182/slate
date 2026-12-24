# Slate

CLI tool for ingesting Sony camera cards (A1 II, FX5, FX3, FX6, etc.) into `~/Documents/Media` with automatic organization by camera, format (`RAW` / `SLOG3` / `RAWS`), and frame rate — plus optional macOS autorun on card insertion.

## Organization Layout

```text
~/Documents/Media/YYYY_MM_DD_<shoot_name>/
├── A1ii/
│   ├── RAWS/              # .ARW photos
│   └── SLOG3/
│       └── 120fps/        # .MP4 + M01.XML sidecars
└── FX5/
    ├── RAW/
    │   ├── 24fps/         # A004C... clip folders (.mxf + M01.xml)
    │   └── 60fps/
    └── SLOG3/
        ├── 24fps/         # .MP4 + M01.XML sidecars
        └── 120fps/
```

## Autorun on Card Insertion (macOS)

```bash
# Enable macOS LaunchAgent (triggers automatically when a Sony card is plugged in)
slate --autorun-install

# Check status or disable
slate --autorun-status
slate --autorun-uninstall
```

When you insert a Sony card:
1. Slate debounces briefly (so dual cards plugged in together are handled in one go), ignores non-Sony volumes, and skips files already in `~/Documents/Media`.
2. If all files on the card are already imported, it posts a quiet notification and does not interrupt you.
3. If new files are found, a native macOS dialog shows the new media summary, auto-inferred shoot date, and free disk space, prompting you for the shoot name.
4. Submitting opens a terminal window with live transfer speed + `blake2b` verification and **automatically safe-ejects** the card(s) when finished (plus a completion notification).

## Manual CLI Usage

```bash
# Interactive mode (auto-detects cards, infers date, prompts for shoot name, confirms, auto-ejects)
slate

# Specify shoot name directly (still previews plan and confirms before copying)
slate hk_street_shoot

# Preview only without copying
slate hk_street_shoot --dry-run

# Auto-confirm and keep card mounted after copy
slate hk_street_shoot --yes --no-eject

# Override date, include already-imported files, or use exact frame-rate labels
slate hk_street_shoot --date 2026_12_23 --include-existing --exact-fps

# Scan a specific card/folder explicitly
slate hk_street_shoot --source /Volumes/A004CBLC
```

## Key Features

- **Autorun on card insertion** via macOS `LaunchAgent` (`StartOnMount`), native shoot-name prompt, and live terminal progress
- **Auto-detects Sony cards** under `/Volumes` (skips Macintosh HD, external backup SSDs, and NAS shares)
- **Auto-infers shoot date** from the new media files on the card
- **Camera detection** from Sony XML `Device/@modelName` and `.ARW` EXIF tags
- **Duplicate detection** against everything already in `~/Documents/Media` (by filename + exact byte size)
- **Disk space pre-check** before copying anything
- **Parallel per-card streaming copy** with atomic `.part` writes and **`blake2b` readback checksum verification**
- **Auto safe-eject** via `diskutil eject` after a verified, error-free copy (override with `--no-eject`)
