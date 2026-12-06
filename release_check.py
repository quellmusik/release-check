#!/usr/bin/env python3
"""
release_check.py — Validate a music album release package and print a
DistroKid-ready prep sheet.

Read-only: never modifies any file in the release folder.
Requires: ffprobe and ffmpeg on PATH.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# DistroKid fixed metadata for this release pipeline
ARTIST = "Quell"
GENRE = "Rock / Alternative"
SONGWRITER = "Samuel Watts"
EXPLICIT = "No"

LOUDNESS_TOLERANCE_DB = 1.5
TRUE_PEAK_LIMIT_DBFS = -0.3
REQUIRED_COVER_SIZE = (3000, 3000)

TRACK_NAME_RE = re.compile(r"^(\d{2,})\s*[.\-_]?\s*(.+)\.wav$", re.IGNORECASE)
COVER_EXTS = {".jpg", ".jpeg", ".png"}


@dataclass
class TrackInfo:
    path: Path
    number: int
    title: str
    sample_rate: Optional[int] = None
    bit_depth: Optional[int] = None
    sample_fmt: Optional[str] = None
    codec: Optional[str] = None
    duration_sec: Optional[float] = None
    integrated_lufs: Optional[float] = None
    true_peak_dbfs: Optional[float] = None
    flags: list[str] = field(default_factory=list)

    @property
    def duration_mss(self) -> str:
        if self.duration_sec is None:
            return "?:??"
        total = int(round(self.duration_sec))
        m, s = divmod(total, 60)
        return f"{m}:{s:02d}"


def die(msg: str, code: int = 1) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def require_tools() -> None:
    for tool in ("ffprobe", "ffmpeg"):
        try:
            subprocess.run(
                [tool, "-version"],
                capture_output=True,
                check=True,
            )
        except (FileNotFoundError, subprocess.CalledProcessError):
            die(f"{tool} not found on PATH. Install FFmpeg and try again.")


def discover_tracks(folder: Path) -> list[TrackInfo]:
    tracks: list[TrackInfo] = []
    for path in sorted(folder.iterdir()):
        if not path.is_file():
            continue
        if path.suffix.lower() != ".wav":
            # Non-WAV audio with a numeric prefix is a hard failure later via
            # the "must be WAV" check if someone named it 01-foo.flac etc.
            # Cover images and other sidecars are ignored here.
            m_bad = re.match(r"^(\d{2,})", path.name)
            if m_bad and path.suffix.lower() not in COVER_EXTS:
                tracks.append(
                    TrackInfo(
                        path=path,
                        number=int(m_bad.group(1)),
                        title=path.stem,
                        flags=["NOT WAV"],
                    )
                )
            continue
        m = TRACK_NAME_RE.match(path.name)
        if not m:
            continue
        number = int(m.group(1))
        title = m.group(2).strip()
        # Strip a leading separator leftover like " - Title" already handled
        # by the regex; clean any remaining leading punctuation.
        title = re.sub(r"^[\s.\-_]+", "", title).strip() or path.stem
        tracks.append(TrackInfo(path=path, number=number, title=title))

    tracks.sort(key=lambda t: (t.number, t.path.name))
    if not tracks:
        die(f"No numbered WAV tracks found in {folder}")
    return tracks


def discover_cover(folder: Path) -> Path:
    covers = [
        p
        for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in COVER_EXTS
    ]
    if not covers:
        die("No cover image found (expected one .jpg/.jpeg/.png).")
    if len(covers) > 1:
        names = ", ".join(c.name for c in covers)
        die(f"Multiple cover images found ({names}). Keep exactly one.")
    return covers[0]


def ffprobe_stream(path: Path) -> dict:
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as exc:
        die(f"ffprobe failed on {path.name}: {exc.stderr or exc}")
    data = json.loads(proc.stdout)
    streams = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    if not streams:
        die(f"No audio stream in {path.name}")
    stream = streams[0]
    fmt = data.get("format", {})
    return {"stream": stream, "format": fmt}


def analyze_track_probe(track: TrackInfo) -> None:
    if "NOT WAV" in track.flags:
        return

    info = ffprobe_stream(track.path)
    stream = info["stream"]
    fmt = info["format"]

    track.codec = stream.get("codec_name")
    track.sample_fmt = stream.get("sample_fmt")
    try:
        track.sample_rate = int(stream.get("sample_rate") or 0) or None
    except (TypeError, ValueError):
        track.sample_rate = None

    # Prefer bits_per_raw_sample / bits_per_sample; fall back to sample_fmt.
    bits = stream.get("bits_per_raw_sample") or stream.get("bits_per_sample")
    if bits not in (None, "0", 0, "N/A"):
        try:
            track.bit_depth = int(bits)
        except (TypeError, ValueError):
            track.bit_depth = None
    if track.bit_depth is None and track.sample_fmt:
        # s16 / s16p → 16, s24 / s32 / s32p → 24/32, flt / fltp / dbl → float
        fmt_map = {
            "u8": 8,
            "u8p": 8,
            "s16": 16,
            "s16p": 16,
            "s24": 24,
            "s32": 32,
            "s32p": 32,
            "flt": -1,  # float sentinel
            "fltp": -1,
            "dbl": -1,
            "dblp": -1,
        }
        track.bit_depth = fmt_map.get(track.sample_fmt.lower())

    try:
        track.duration_sec = float(fmt.get("duration") or stream.get("duration") or 0)
    except (TypeError, ValueError):
        track.duration_sec = None

    # Validate container / codec expectations
    if track.path.suffix.lower() != ".wav":
        track.flags.append("NOT WAV")
    elif track.codec and track.codec.lower() not in ("pcm_s16le", "pcm_s16be", "pcm_u16le", "pcm_u16be"):
        # Still a WAV, but not 16-bit PCM integer
        if track.bit_depth == -1 or (track.sample_fmt and track.sample_fmt.lower().startswith(("flt", "dbl"))):
            track.flags.append("FLOAT PCM — convert to 16-bit before upload")
        elif track.bit_depth and track.bit_depth > 16:
            track.flags.append(f"{track.bit_depth}-bit — convert to 16-bit before upload")
        elif track.codec and track.codec.lower().startswith("pcm_"):
            # Other PCM variants (e.g. pcm_s24le, pcm_f32le)
            if "f32" in track.codec.lower() or "f64" in track.codec.lower():
                track.flags.append("FLOAT PCM — convert to 16-bit before upload")
            elif "s24" in track.codec.lower() or "s32" in track.codec.lower():
                depth = 24 if "s24" in track.codec.lower() else 32
                track.flags.append(f"{depth}-bit — convert to 16-bit before upload")
            else:
                track.flags.append(f"Non-16-bit PCM ({track.codec}) — convert before upload")
        else:
            track.flags.append(f"Unexpected codec ({track.codec})")


def analyze_loudness(track: TrackInfo) -> None:
    """Run ffmpeg loudnorm in analysis mode (read-only; output discarded)."""
    if "NOT WAV" in track.flags:
        return

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-i",
        str(track.path),
        "-af",
        "loudnorm=I=-14:TP=-1:LRA=11:print_format=json",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        die("ffmpeg not found on PATH.")

    # loudnorm prints JSON to stderr after the filter summary
    stderr = proc.stderr or ""
    json_blob = _extract_loudnorm_json(stderr)
    if not json_blob:
        track.flags.append("loudnorm analysis failed")
        return

    try:
        data = json.loads(json_blob)
    except json.JSONDecodeError:
        track.flags.append("loudnorm parse error")
        return

    try:
        track.integrated_lufs = float(data["input_i"])
    except (KeyError, TypeError, ValueError):
        track.flags.append("missing integrated loudness")

    try:
        track.true_peak_dbfs = float(data["input_tp"])
    except (KeyError, TypeError, ValueError):
        track.flags.append("missing true peak")


def _extract_loudnorm_json(stderr: str) -> Optional[str]:
    """Pull the loudnorm print_format=json object from ffmpeg stderr."""
    # Find the last JSON object in stderr (loudnorm emits one at the end)
    start = stderr.rfind("{")
    end = stderr.rfind("}")
    if start == -1 or end == -1 or end < start:
        return None
    return stderr[start : end + 1]


def probe_cover(path: Path) -> tuple[int, int]:
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as exc:
        die(f"ffprobe failed on cover {path.name}: {exc.stderr or exc}")
    data = json.loads(proc.stdout)
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video" or "width" in stream:
            w = int(stream["width"])
            h = int(stream["height"])
            return w, h
    die(f"Could not read dimensions for cover {path.name}")
    return (0, 0)  # unreachable


def apply_loudness_flags(tracks: list[TrackInfo]) -> Optional[float]:
    values = [t.integrated_lufs for t in tracks if t.integrated_lufs is not None]
    if not values:
        return None
    median = statistics.median(values)
    for t in tracks:
        if t.integrated_lufs is None:
            continue
        delta = t.integrated_lufs - median
        if abs(delta) > LOUDNESS_TOLERANCE_DB:
            direction = "quieter" if delta < 0 else "louder"
            t.flags.append(
                f"loudness {delta:+.2f} dB from median ({direction})"
            )
        if t.true_peak_dbfs is not None and t.true_peak_dbfs > TRUE_PEAK_LIMIT_DBFS:
            t.flags.append(
                f"true peak {t.true_peak_dbfs:+.2f} dBFS (limit {TRUE_PEAK_LIMIT_DBFS})"
            )
    return median


def format_duration_total(seconds: float) -> str:
    total = int(round(seconds))
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def fmt_lufs(v: Optional[float]) -> str:
    if v is None:
        return "n/a"
    return f"{v:.1f}"


def fmt_tp(v: Optional[float]) -> str:
    if v is None:
        return "n/a"
    return f"{v:+.2f}"


def print_prep_sheet(
    folder: Path,
    tracks: list[TrackInfo],
    cover: Path,
    cover_size: tuple[int, int],
    median_lufs: Optional[float],
) -> None:
    album_name = folder.name
    rates = {t.sample_rate for t in tracks if t.sample_rate}
    rate_ok = len(rates) <= 1
    common_rate = next(iter(rates)) if len(rates) == 1 else None

    total_sec = sum(t.duration_sec or 0.0 for t in tracks)
    cover_ok = cover_size == REQUIRED_COVER_SIZE

    print("=" * 64)
    print("  DISTROKID RELEASE PREP SHEET")
    print("=" * 64)
    print(f"  Folder : {folder}")
    print(f"  Album  : {album_name}")
    print(f"  Artist : {ARTIST}")
    print(f"  Genre  : {GENRE}")
    print(f"  Songwriter : {SONGWRITER}")
    print(f"  Explicit   : {EXPLICIT}")
    print("-" * 64)

    print("TRACKLIST")
    print("-" * 64)
    for t in tracks:
        print(f"  {t.number:02d}.  {t.title:<40}  {t.duration_mss:>6}")
    print("-" * 64)
    print(f"  Total runtime : {format_duration_total(total_sec)}")
    print()

    print("AUDIO SPECS")
    print("-" * 64)
    if common_rate:
        print(f"  Sample rate   : {common_rate} Hz  (identical across tracks)")
    elif rates:
        print(f"  Sample rate   : MIXED — {', '.join(str(r) for r in sorted(rates))} Hz")
        print("                  ★ All tracks must share one sample rate before upload")
    else:
        print("  Sample rate   : unknown")
    print("  Bit depth     : require 16-bit PCM WAV")
    for t in tracks:
        depth_label = (
            "float"
            if t.bit_depth == -1
            else (f"{t.bit_depth}-bit" if t.bit_depth else "unknown")
        )
        codec = t.codec or "?"
        status = "OK" if not any(
            "bit" in f.lower() or "float" in f.lower() or "pcm" in f.lower() or f == "NOT WAV"
            for f in t.flags
        ) else "FLAG"
        print(f"    [{status}] {t.number:02d}. {t.title}: {codec}, {depth_label}")
    print()

    print("COVER ART")
    print("-" * 64)
    print(f"  File : {cover.name}")
    print(f"  Size : {cover_size[0]}x{cover_size[1]} px", end="")
    if cover_ok:
        print("  ✓ exactly 3000x3000")
    else:
        print(f"  ★ must be exactly {REQUIRED_COVER_SIZE[0]}x{REQUIRED_COVER_SIZE[1]}")
    print()

    print("LOUDNESS TABLE")
    print("-" * 64)
    if median_lufs is not None:
        print(f"  Album median integrated loudness : {median_lufs:.1f} LUFS")
        print(
            f"  Flag if > {LOUDNESS_TOLERANCE_DB} dB from median, "
            f"or true peak > {TRUE_PEAK_LIMIT_DBFS} dBFS"
        )
    print()
    header = f"  {'#':<4}{'Title':<32}{'LUFS':>8}{'TP dBFS':>10}  Flags"
    print(header)
    print("  " + "-" * 60)
    for t in tracks:
        flag_txt = "; ".join(t.flags) if t.flags else "—"
        title = t.title if len(t.title) <= 30 else t.title[:29] + "…"
        print(
            f"  {t.number:<4}{title:<32}{fmt_lufs(t.integrated_lufs):>8}"
            f"{fmt_tp(t.true_peak_dbfs):>10}  {flag_txt}"
        )
    print()

    # Summary flags
    flagged = [t for t in tracks if t.flags]
    print("SUMMARY")
    print("-" * 64)
    issues: list[str] = []
    if not rate_ok:
        issues.append("Mixed sample rates across tracks")
    if not cover_ok:
        issues.append(
            f"Cover is {cover_size[0]}x{cover_size[1]}, need "
            f"{REQUIRED_COVER_SIZE[0]}x{REQUIRED_COVER_SIZE[1]}"
        )
    for t in flagged:
        for f in t.flags:
            issues.append(f"Track {t.number:02d} ({t.title}): {f}")
    if issues:
        print("  Action required before DistroKid upload:")
        for i, issue in enumerate(issues, 1):
            print(f"    {i}. {issue}")
    else:
        print("  All checks passed. Package looks DistroKid-ready.")
    print("=" * 64)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate an album release folder and print a DistroKid prep sheet."
    )
    parser.add_argument(
        "folder",
        type=Path,
        help="Path to the release folder (numbered WAVs + one cover image)",
    )
    args = parser.parse_args(argv)

    folder = args.folder.expanduser().resolve()
    if not folder.is_dir():
        die(f"Not a directory: {folder}")

    require_tools()

    tracks = discover_tracks(folder)
    cover = discover_cover(folder)

    for t in tracks:
        analyze_track_probe(t)
        analyze_loudness(t)

    median = apply_loudness_flags(tracks)
    cover_size = probe_cover(cover)

    print_prep_sheet(folder, tracks, cover, cover_size, median)
    return 0


if __name__ == "__main__":
    sys.exit(main())
