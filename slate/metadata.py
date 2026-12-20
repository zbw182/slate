"""Sony XML sidecar metadata and ARW EXIF parsing + classification."""

from __future__ import annotations

import re
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

CAMERA_MODEL_MAP: dict[str, str] = {
    "ILCE-1M2": "A1ii",
    "ILCE-1": "A1",
    "ILME-FX5": "FX5",
    "ILME-FX3": "FX3",
    "ILME-FX30": "FX30",
    "ILME-FX6": "FX6",
    "ILME-FX6V": "FX6",
    "ILME-FX9": "FX9",
    "ILME-FX2": "FX2",
    "ILCE-7SM3": "A7Siii",
    "ILCE-7M4": "A7iv",
    "ILCE-7M5": "A7v",
    "ILCE-7RM5": "A7Rv",
    "ILCE-9M3": "A9iii",
    "MPC-2610": "BURANO",
}

STANDARD_FPS_TARGETS = (24, 25, 30, 48, 50, 60, 100, 120, 240)


@dataclass(frozen=True)
class VideoMetadata:
    model_raw: str
    camera: str
    codec: str
    gamma: str
    capture_fps: str
    format_fps: str
    lut_file: str


def normalize_camera_name(model_raw: Optional[str], fallback: str = "Unknown") -> str:
    """Map Sony camera model strings (e.g. ILCE-1M2, ILME-FX5) to clean folder names."""
    if not model_raw:
        return fallback
    cleaned = model_raw.strip()
    if cleaned in CAMERA_MODEL_MAP:
        return CAMERA_MODEL_MAP[cleaned]
    upper = cleaned.upper()
    if upper in CAMERA_MODEL_MAP:
        return CAMERA_MODEL_MAP[upper]
    # Fallback: strip ILCE-/ILME- prefix and sanitize for directory naming
    short = re.sub(r"^(ILCE|ILME|DSC)-", "", cleaned, flags=re.IGNORECASE)
    short = re.sub(r"[^A-Za-z0-9_-]+", "_", short).strip("_")
    return short or fallback


def format_fps_label(fps_str: str, exact: bool = False) -> str:
    """Convert Sony XML fps strings like '23.98p', '59.94p', '119.88p' into folder labels."""
    m = re.search(r"(\d+(?:\.\d+)?)", fps_str or "")
    if not m:
        return "unknown_fps"
    val = float(m.group(1))
    if exact:
        text = f"{val:g}"
        return f"{text}fps"
    for target in STANDARD_FPS_TARGETS:
        if abs(val - target) < 0.5:
            return f"{target}fps"
    return f"{int(round(val))}fps"


def classify_video_category(meta: Optional[VideoMetadata], is_cine: bool = False) -> str:
    """Determine whether a video clip belongs in RAW, SLOG3, or a fallback profile folder."""
    if meta is None:
        return "RAW" if is_cine else "SLOG3"

    codec_u = meta.codec.upper()
    gamma_l = meta.gamma.lower()

    if "X-OCN" in codec_u or "RAW" in codec_u or gamma_l == "scene-linear":
        return "RAW"
    if "s-log3" in gamma_l or "slog3" in gamma_l or "sl3" in meta.lut_file.lower():
        return "SLOG3"
    if is_cine:
        return "RAW"
    if gamma_l:
        sanitized = re.sub(r"[^A-Za-z0-9]+", "_", meta.gamma).strip("_").upper()
        if sanitized:
            return sanitized
    return "OTHER"


def parse_sony_xml(xml_path: Path) -> VideoMetadata:
    """Parse Sony NonRealTimeMeta (*M01.XML / *M01.xml) sidecar."""
    tree = ET.parse(xml_path)
    root = tree.getroot()
    ns_uri = root.tag.split("}")[0].strip("{") if "}" in root.tag else ""
    ns = {"n": ns_uri} if ns_uri else {}

    def find(expr: str):
        if ns:
            return root.find(expr, ns)
        return root.find(expr.replace("n:", ""))

    def findall(expr: str):
        if ns:
            return root.findall(expr, ns)
        return root.findall(expr.replace("n:", ""))

    dev = find("n:Device")
    vf = find(".//n:VideoFrame")
    rel_lut = find(".//n:RelatedTo")

    items: dict[str, str] = {}
    for it in findall(".//n:Item"):
        name = it.attrib.get("name")
        val = it.attrib.get("value")
        if name and val is not None:
            items[name] = val

    model_raw = dev.attrib.get("modelName", "").strip() if dev is not None else ""
    codec = vf.attrib.get("videoCodec", "").strip() if vf is not None else ""
    cap_fps = vf.attrib.get("captureFps", "").strip() if vf is not None else ""
    fmt_fps = vf.attrib.get("formatFps", "").strip() if vf is not None else ""
    gamma = items.get("CaptureGammaEquation", "").strip()
    lut_file = rel_lut.attrib.get("file", "").strip() if rel_lut is not None else ""

    return VideoMetadata(
        model_raw=model_raw,
        camera=normalize_camera_name(model_raw),
        codec=codec,
        gamma=gamma,
        capture_fps=cap_fps or fmt_fps,
        format_fps=fmt_fps or cap_fps,
        lut_file=lut_file,
    )


def read_arw_camera_model(arw_path: Path) -> Optional[str]:
    """Read TIFF/EXIF tag 0x0110 (Model) directly from a Sony .ARW file header."""
    with open(arw_path, "rb") as f:
        hdr = f.read(8)
        if len(hdr) < 8:
            return None
        endian = "<" if hdr[:2] == b"II" else ">" if hdr[:2] == b"MM" else None
        if not endian:
            return None
        magic, ifd_off = struct.unpack(endian + "HI", hdr[2:8])
        if magic != 42:
            return None
        f.seek(ifd_off)
        raw_count = f.read(2)
        if len(raw_count) < 2:
            return None
        n_entries = struct.unpack(endian + "H", raw_count)[0]
        for _ in range(n_entries):
            entry = f.read(12)
            if len(entry) < 12:
                break
            tag, _typ, cnt, val_or_off = struct.unpack(endian + "HHII", entry)
            if tag == 0x0110:  # EXIF Camera Model
                if cnt <= 4:
                    raw = struct.pack(endian + "I", val_or_off)[:cnt]
                else:
                    f.seek(val_or_off)
                    raw = f.read(cnt)
                model = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
                return model or None
    return None
