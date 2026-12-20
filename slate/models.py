"""Data models for Slate ingest planning and execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class MediaItem:
    """A single media asset (photo or video clip + optional XML sidecar) to import."""

    volume: Path
    camera: str
    camera_raw: str
    kind: str  # "photo" or "video"
    category: str  # "RAWS", "RAW", "SLOG3", etc.
    fps_label: Optional[str]  # e.g. "24fps", "60fps", "120fps", or None for photos
    src_path: Path
    sidecar_path: Optional[Path]
    clip_folder_name: Optional[str]  # e.g. "A004C001_2612193E" for FX5 CINE clips
    size_bytes: int
    sidecar_size_bytes: int = 0
    already_imported_at: Optional[str] = None

    @property
    def total_bytes(self) -> int:
        return self.size_bytes + self.sidecar_size_bytes

    def dest_paths(self, shoot_dir: Path) -> tuple[Path, Optional[Path]]:
        """Compute destination path(s) inside shoot_dir."""
        if self.kind == "photo":
            out_dir = shoot_dir / self.camera / self.category
            return out_dir / self.src_path.name, None

        out_dir = shoot_dir / self.camera / self.category
        if self.fps_label:
            out_dir = out_dir / self.fps_label
        if self.clip_folder_name:
            out_dir = out_dir / self.clip_folder_name

        dst_media = out_dir / self.src_path.name
        dst_sidecar = (out_dir / self.sidecar_path.name) if self.sidecar_path else None
        return dst_media, dst_sidecar


@dataclass
class CardScanResult:
    """Result of scanning a single mounted card or source directory."""

    volume: Path
    cameras: list[str] = field(default_factory=list)
    items: list[MediaItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def is_sony_card(self) -> bool:
        return bool(self.items or self.errors)


@dataclass
class ImportPlan:
    """Complete resolved plan ready for confirmation and execution."""

    shoot_dir: Path
    media_root: Path
    cards: list[CardScanResult]
    items_to_copy: list[MediaItem]
    items_skipped: list[MediaItem]
    disk_free_bytes: int
    disk_total_bytes: int

    @property
    def total_copy_bytes(self) -> int:
        return sum(item.total_bytes for item in self.items_to_copy)

    @property
    def total_copy_files(self) -> int:
        return sum(2 if item.sidecar_path else 1 for item in self.items_to_copy)

    @property
    def has_enough_space(self) -> bool:
        return self.disk_free_bytes > self.total_copy_bytes

    @property
    def unreadable_cards(self) -> list[CardScanResult]:
        return [c for c in self.cards if c.errors]
