#!/usr/bin/env python3
"""
Recipe Photo/Video → Recipe Files
=================================
Reads a folder of recipe photos and videos, uses Azure OpenAI's vision API to extract the
recipe(s) from each one, and saves every recipe as an editable Markdown file with a copy of
the photo or video frame it came from. Nothing is sent to Mealie: check and edit the files,
delete any you don't want, then upload them with upload_recipes.py.

Handles multiple recipes per photo automatically.

Requirements:
    pip install requests python-dotenv
    ffmpeg (for videos)

Setup:
    AZURE_OPENAI_API_KEY    – Azure OpenAI API key (Azure portal → your OpenAI resource → Keys)
    AZURE_OPENAI_ENDPOINT   – Azure OpenAI endpoint e.g. https://my-resource.openai.azure.com
    AZURE_OPENAI_DEPLOYMENT – Name of your GPT-4o deployment e.g. gpt-4o

Usage:
    python3 import_from_media.py ~/recipes/photos                  # saves to ~/recipes/photos/_recipes
    python3 import_from_media.py ~/recipes/photos --out ~/review   # saves somewhere else
    python3 import_from_media.py ~/recipes/photos --dry-run        # extract, but save nothing
"""

import argparse
import os
import re
import shutil
import sys
import uuid
import json
import base64
import hashlib
import logging
import mimetypes
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv

from recipe_files import UNNAMED_PREFIX, read_recipe, recipe_paths, write_recipe

load_dotenv(Path.home() / ".env")

# ── Configuration ──────────────────────────────────────────────────────────────

AZURE_OPENAI_API_KEY    = os.environ.get("AZURE_OPENAI_API_KEY", "")
AZURE_OPENAI_ENDPOINT   = os.environ.get("AZURE_OPENAI_ENDPOINT", "").rstrip("/")
AZURE_OPENAI_DEPLOYMENT = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
AZURE_OPENAI_API_VERSION = "2024-02-01"

SUPPORTED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
SUPPORTED_VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".webm"}
SUPPORTED_EXTENSIONS       = SUPPORTED_IMAGE_EXTENSIONS | SUPPORTED_VIDEO_EXTENSIONS

# How often to extract a frame from video (seconds). Lower = more frames = slower + more API calls.
VIDEO_FRAME_INTERVAL = float(os.environ.get("VIDEO_FRAME_INTERVAL", "2"))

# Videos longer than this (seconds) are split into chunks before processing.
VIDEO_SPLIT_THRESHOLD = float(os.environ.get("VIDEO_SPLIT_THRESHOLD", "300"))  # 5 minutes

# A video's filename is only used as a tag if it's in one of the standard tag formats,
# e.g. "Book: Jamie's 30 Minute Meals.mp4" or "Family: Nan.mp4"
STANDARD_TAG = re.compile(r"(Book|Family): \S.*")

# Max number of files to process per run. 0 = process all.
PROCESS_LIMIT = 0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Video frame extraction ─────────────────────────────────────────────────────

def check_ffmpeg() -> bool:
    """Return True if ffmpeg is available on PATH."""
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def get_video_duration(video_path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(video_path)],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        try:
            return float(result.stdout.strip())
        except ValueError:
            pass
    return 0.0


def split_video(video_path: Path, output_dir: Path, chunk_duration: float = 300.0) -> list[Path]:
    """Split a video into chunks of chunk_duration seconds. Returns sorted list of chunk paths."""
    output_dir.mkdir(parents=True, exist_ok=True)
    suffix = video_path.suffix
    output_pattern = str(output_dir / f"%d{suffix}")
    result = subprocess.run(
        [
            "ffmpeg", "-i", str(video_path),
            "-c", "copy",
            "-f", "segment",
            "-segment_time", str(int(chunk_duration)),
            "-reset_timestamps", "1",
            "-segment_start_number", "1",
            "-loglevel", "error",
            output_pattern,
        ],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        log.error("  ffmpeg split error: %s", result.stderr)
        return []
    chunks = sorted(
        [p for p in output_dir.iterdir() if p.suffix.lower() == suffix.lower() and p.stem.isdigit()],
        key=lambda p: int(p.stem),
    )
    log.info("  Split into %d chunk(s).", len(chunks))
    return chunks


def image_hash(image_path: Path) -> str:
    """Return a perceptual-ish hash of an image using its raw bytes (fast, good enough)."""
    with open(image_path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


def extract_frames(video_path: Path, output_dir: Path, interval: float = 2.0) -> list[Path]:
    """
    Extract frames from a video at the given interval (seconds) using ffmpeg.
    Returns list of extracted frame paths, deduplicated by content hash.
    """
    log.info("  Extracting frames every %.1fs …", interval)
    output_pattern = str(output_dir / "frame_%06d.jpg")

    result = subprocess.run(
        [
            "ffmpeg", "-i", str(video_path),
            "-vf", f"fps=1/{interval}",
            "-q:v", "2",          # high quality JPEG
            "-loglevel", "error",
            output_pattern,
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        log.error("  ffmpeg error: %s", result.stderr)
        return []

    all_frames = sorted(output_dir.glob("frame_*.jpg"))
    log.info("  Extracted %d raw frames.", len(all_frames))

    # Deduplicate by MD5 — cookbook pages often have long static holds
    seen_hashes: set[str] = set()
    unique_frames = []
    for frame in all_frames:
        h = image_hash(frame)
        if h not in seen_hashes:
            seen_hashes.add(h)
            unique_frames.append(frame)

    removed = len(all_frames) - len(unique_frames)
    if removed:
        log.info("  Removed %d duplicate frame(s), processing %d unique frame(s).",
                 removed, len(unique_frames))

    return unique_frames


# ── Claude Vision API ──────────────────────────────────────────────────────────

EXTRACT_PROMPT = """You are a recipe extraction assistant. Look at this image carefully.
It may be a recipe photo, or a frame from a video of a cookbook page.

Extract ALL recipes visible in the image. There may be one or multiple recipes.

If the image does not show any recipe content (e.g. it is a blank page, a chapter title,
a table of contents, a photo without a recipe, or is blurry/unreadable), return an empty array.

For each recipe, return a JSON object. Return a JSON array (even if there is only one recipe).

Each recipe object must have these fields:
- "name": string — the recipe name
- "ingredients": array of strings — each ingredient as a single string e.g. "2 cups flour"
- "steps": array of strings — each instruction step as a plain string (no numbering)
- "notes": string — any notes, tips, or variations (empty string if none)
- "serves": number or null — number of servings if mentioned
- "time_hours": number or null — total time in hours if mentioned (e.g. 0.5 for 30 minutes)
- "tags": array of strings — suggested tags based on the recipe type e.g. ["Vegetarian", "Dessert"]

Rules:
- If text is partially obscured or cut off, extract what you can
- If a field is not visible in the image, use null or empty array
- Return ONLY the JSON array, no explanation, no markdown code fences
- If you cannot identify any recipe at all, return an empty array []
"""


def extract_recipes_from_image(image_path: Path) -> Optional[list[dict]]:
    """Send image to Azure OpenAI and extract structured recipe data."""
    content_type = mimetypes.guess_type(str(image_path))[0] or "image/jpeg"
    if content_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        content_type = "image/jpeg"

    with open(image_path, "rb") as f:
        image_data = base64.standard_b64encode(f.read()).decode("utf-8")

    payload = {
        "max_tokens": 4096,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{content_type};base64,{image_data}",
                        },
                    },
                    {
                        "type": "text",
                        "text": EXTRACT_PROMPT,
                    },
                ],
            }
        ],
    }

    url = (
        f"{AZURE_OPENAI_ENDPOINT}/openai/deployments/{AZURE_OPENAI_DEPLOYMENT}"
        f"/chat/completions?api-version={AZURE_OPENAI_API_VERSION}"
    )
    resp = requests.post(
        url,
        headers={
            "api-key": AZURE_OPENAI_API_KEY,
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=60,
    )

    if resp.status_code == 400:
        err = resp.json().get("error", {})
        if err.get("code") == "content_filter" or "content_filter" in err.get("message", "").lower():
            log.warning("  Azure content filter blocked this image (input), skipping.")
            return None

    resp.raise_for_status()

    choice = resp.json()["choices"][0]
    if choice.get("finish_reason") == "content_filter":
        log.warning("  Azure content filter blocked this image (output), skipping.")
        return None
    text = choice["message"].get("content") or ""
    text = text.strip().lstrip("```json").lstrip("```").rstrip("```").strip()

    try:
        recipes = json.loads(text)
        if isinstance(recipes, list):
            return recipes
        if isinstance(recipes, dict):
            return [recipes]
    except json.JSONDecodeError as e:
        log.error("  Failed to parse Claude response as JSON: %s", e)
        log.debug("  Raw response: %s", text[:500])

    return []


# ── Main ───────────────────────────────────────────────────────────────────────

def process_frames(frames: list[Path], source: str, source_tag: str, out_dir: Path,
                   saved_names: set, dry_run: bool = False,
                   extra_tags: list[str] | None = None) -> tuple[int, int]:
    """
    Extract the recipes from a list of image frames and save each one as a file in out_dir.
    saved_names holds the names already saved from this source, so a recipe that shows on
    several frames of a video is only saved once.
    Returns (saved, blocked).
    """
    total_saved   = 0
    total_blocked = 0

    for frame in frames:
        recipes = extract_recipes_from_image(frame)
        if recipes is None:
            total_blocked += 1
            continue

        recipes = [r for r in recipes if isinstance(r, dict)]
        if not recipes:
            continue

        log.info("  Found %d recipe(s) in frame %s.", len(recipes), frame.name)

        for recipe in recipes:
            for field in ("tags", "ingredients", "steps"):
                if not isinstance(recipe.get(field), list):
                    recipe[field] = []
            for tag in [source_tag] + (extra_tags or []):
                if tag not in recipe["tags"]:
                    recipe["tags"].append(tag)

            name = " ".join(str(recipe.get("name") or "").split())
            if not name:
                name = f"{UNNAMED_PREFIX} {uuid.uuid4().hex[:6].upper()}"
                log.warning("  Recipe with no name, saving as '%s'.", name)
            recipe["name"] = name

            if name.lower() in saved_names:
                log.info("  Skipping duplicate: %s", name)
                continue
            saved_names.add(name.lower())

            if dry_run:
                log.info("  [DRY RUN] '%s' — %d ingredients, %d steps, tags=%s",
                         name, len(recipe["ingredients"]), len(recipe["steps"]), recipe["tags"])
            else:
                path = write_recipe(out_dir, recipe, source, frame)
                log.info("  ✓ Saved: %s", path.relative_to(out_dir))
            total_saved += 1

    return total_saved, total_blocked


def main():
    parser = argparse.ArgumentParser(description="Extract recipes from photos/videos into files to check.")
    parser.add_argument("photos_dir", help="Path to folder containing recipe photos/videos")
    parser.add_argument("--dry-run", action="store_true",
                        help="Extract recipes but do not save them")
    parser.add_argument("--out", help="Folder for the recipe files (default: <photos_dir>/_recipes)")
    args = parser.parse_args()

    dry_run = args.dry_run

    log.info("=== Recipe Photo/Video → Recipe Files ===")

    photos_dir = Path(args.photos_dir).expanduser()
    if not photos_dir.exists():
        log.error("photos_dir '%s' does not exist.", photos_dir)
        sys.exit(1)

    processed_dir       = photos_dir / "_processed"
    no_recipe_dir       = photos_dir / "_none"
    content_filter_dir  = photos_dir / "_content_filter"
    out_dir = Path(args.out).expanduser() if args.out else photos_dir / "_recipes"

    # _duplicate and _nameless are from older versions of this script
    _output_dirs = {"_processed", "_none", "_content_filter", "_duplicate", "_nameless", "_recipes"}

    all_files = sorted([
        p for p in photos_dir.rglob("*")
        if p.is_file()
        and p.suffix.lower() in SUPPORTED_EXTENSIONS
        and not any(part in _output_dirs for part in p.parts)
        and out_dir.resolve() not in p.resolve().parents
    ])

    def subfolder_tag(p: Path) -> str | None:
        """Return the immediate subfolder name if the file is not directly in photos_dir."""
        rel = p.relative_to(photos_dir)
        return rel.parts[0] if len(rel.parts) > 1 else None

    def split_from(p: Path) -> str | None:
        """Return the original video's name if the file is a chunk made by split_video."""
        folder = p.parent
        if not p.stem.isdigit() or folder == photos_dir:
            return None
        rel = folder.relative_to(photos_dir)
        for original in (folder, processed_dir / rel):
            if any(original.with_name(folder.name + ext).exists()
                   for e in SUPPORTED_VIDEO_EXTENSIONS for ext in (e, e.upper())):
                return folder.name
        return None

    def video_tags(p: Path) -> list[str]:
        """Return the folder's tag, plus the video's name if it's in a standard tag format."""
        folder, original = subfolder_tag(p), split_from(p)
        if original and p.parent.parent == photos_dir:
            folder = None   # the folder is only there because the video was split
        name = original or p.stem
        tags = [folder, name if STANDARD_TAG.fullmatch(name) else None]
        return list(dict.fromkeys(t for t in tags if t))

    def move_file(p: Path, dest_root: Path) -> None:
        if dry_run:
            return
        dest_dir = dest_root / p.relative_to(photos_dir).parent
        dest_dir.mkdir(parents=True, exist_ok=True)
        p.rename(dest_dir / p.name)

    if not all_files:
        log.error("No supported files found in '%s'.", photos_dir)
        sys.exit(1)

    image_files = [f for f in all_files if f.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS]
    video_files = [f for f in all_files if f.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS]

    if PROCESS_LIMIT:
        all_files = all_files[:PROCESS_LIMIT]
        image_files = [f for f in all_files if f.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS]
        video_files = [f for f in all_files if f.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS]
        log.info("PROCESS_LIMIT=%d: processing %d image(s) and %d video(s) in %s",
                 PROCESS_LIMIT, len(image_files), len(video_files), photos_dir)
    else:
        log.info("Found %d image(s) and %d video(s) in %s",
                 len(image_files), len(video_files), photos_dir)

    if video_files and not check_ffmpeg():
        log.error("ffmpeg is required for video support but was not found. "
                  "Install it with: sudo apt install ffmpeg  OR  brew install ffmpeg")
        sys.exit(1)

    if dry_run:
        log.info("DRY RUN mode – recipes will be extracted but NOT saved.")

    # Recipes saved by an earlier run that stopped partway through a file
    saved_by_source: dict[str, set] = {}
    if out_dir.exists():
        for path in recipe_paths(out_dir, include_uploaded=True):
            saved = read_recipe(path)
            saved_by_source.setdefault(saved["source"], set()).add(saved["name"].lower())

    total_saved = 0

    # ── Pre-split long videos ───────────────────────────────────────────────
    expanded_video_files = []
    for video_path in video_files:
        duration = get_video_duration(video_path)
        if duration > VIDEO_SPLIT_THRESHOLD:
            log.info("─── Splitting %s (%.0fs) into %.0fs chunks …",
                     video_path.name, duration, VIDEO_SPLIT_THRESHOLD)
            chunk_dir = video_path.parent / video_path.stem
            chunks = split_video(video_path, chunk_dir, VIDEO_SPLIT_THRESHOLD)
            if chunks:
                move_file(video_path, processed_dir)
                expanded_video_files.extend(chunks)
            else:
                log.warning("  Split failed, will process original.")
                expanded_video_files.append(video_path)
        else:
            expanded_video_files.append(video_path)
    video_files = expanded_video_files

    # ── Process images ──────────────────────────────────────────────────────
    for image_path in image_files:
        log.info("─── Processing image: %s", image_path.name)
        folder_tag = subfolder_tag(image_path)
        source = image_path.relative_to(photos_dir).as_posix()
        already_saved = saved_by_source.get(source, set())
        resumed = bool(already_saved)
        saved, blocked = process_frames(
            frames=[image_path],
            source=source,
            source_tag="from_image",
            out_dir=out_dir,
            saved_names=already_saved,
            dry_run=dry_run,
            extra_tags=[folder_tag] if folder_tag else [],
        )
        total_saved += saved
        if saved > 0 or resumed:
            move_file(image_path, processed_dir)
        elif blocked > 0:
            move_file(image_path, content_filter_dir)
        else:
            move_file(image_path, no_recipe_dir)

    # ── Process videos ──────────────────────────────────────────────────────
    for video_path in video_files:
        log.info("─── Processing video: %s", video_path.name)
        with tempfile.TemporaryDirectory() as tmpdir:
            frames = extract_frames(video_path, Path(tmpdir), VIDEO_FRAME_INTERVAL)
            if not frames:
                log.warning("  No frames extracted from %s, skipping.", video_path.name)
                move_file(video_path, no_recipe_dir)
                continue
            source = video_path.relative_to(photos_dir).as_posix()
            already_saved = saved_by_source.get(source, set())
            resumed = bool(already_saved)
            saved, blocked = process_frames(
                frames=frames,
                source=source,
                source_tag="from_video",
                out_dir=out_dir,
                saved_names=already_saved,
                dry_run=dry_run,
                extra_tags=video_tags(video_path),
            )
            total_saved += saved

            if saved > 0 or resumed:
                dest = processed_dir
            elif blocked > 0:
                dest = content_filter_dir
            else:
                dest = no_recipe_dir

            if dest != processed_dir and not dry_run:
                frames_dest = dest / video_path.relative_to(photos_dir).parent / video_path.stem
                frames_dest.mkdir(parents=True, exist_ok=True)
                for frame in frames:
                    shutil.copy2(frame, frames_dest / frame.name)
                log.info("  Saved %d frame(s) to %s", len(frames), frames_dest)

        move_file(video_path, dest)

    log.info("=== Done: %d recipe(s) %s ===", total_saved, "found" if dry_run else "saved")
    if total_saved and not dry_run:
        log.info("Check the files in %s, then run: python3 %s '%s'",
                 out_dir, Path(__file__).with_name("upload_recipes.py"), out_dir)


if __name__ == "__main__":
    main()
