# Slate

CLI tool for ingesting Sony camera cards (A1 II, FX5, FX3, FX6, etc.) into `~/Documents/Media` with automatic organization by camera, format (`RAW` / `SLOG3` / `RAWS`), and frame rate.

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

## Usage

```bash
# Interactive mode (auto-detects cards, prompts for shoot name, previews plan, confirms)
slate

# Specify shoot name directly (still previews plan and asks confirmation)
slate lions_rock

# Preview only without copying
slate lions_rock --dry-run

# Auto-confirm and safe-eject cards when verified
slate lions_rock --yes --eject

# Override date, include already-imported files, or use exact frame-rate labels
slate lions_rock --date 2026_12_20 --include-existing --exact-fps

# Scan a specific card/folder explicitly
slate lions_rock --source /Volumes/A004CBLC
```

## Key Features

- **Auto-detects Sony cards** under `/Volumes` (skips Macintosh HD, external backup SSDs, and NAS shares)
- **Camera detection** from Sony XML `Device/@modelName` and `.ARW` EXIF tags
- **Duplicate detection** against everything already in `~/Documents/Media` (by filename + exact byte size)
- **Disk space pre-check** before copying anything
- **Parallel per-card streaming copy** with atomic `.part` writes and **`blake2b` readback checksum verification**
- **Resilient I/O error reporting** if a card reader drops out
- **Safe eject** via `diskutil eject` after verified import
