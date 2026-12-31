#!/usr/bin/env python3
"""
Recipe Photo/Video → Recipe Files
=================================
Reads a folder of recipe photos and videos, uses Azure OpenAI's vision API to extract the
recipe(s) from each one, and saves every recipe as an editable Markdown file with a copy of
the photo or video frame it came from. Nothing is sent to Mealie: check and edit the files,
delete any you don't want, then upload them with upload_recipes.py.

Handles multiple recipes per photo automatically. To join photos of one recipe over several
pages, put them in a folder starting with "[link]", or name them lasagna-1.jpg, lasagna-2.jpg
(see group_multi_page_images).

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
import time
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

# Number of consecutive video frames sent to the vision API together in a sliding window,
# so a recipe split across a page turn (e.g. ingredients on one frame, steps on the next)
# gets merged instead of read as separate/incomplete recipes. 1 = old behaviour (one frame
# per request). Higher = better at catching multi-page splits but more tokens per request.
VIDEO_FRAME_WINDOW = int(os.environ.get("VIDEO_FRAME_WINDOW", "2"))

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


# Matches a trailing page-number suffix on a filename stem, e.g.:
#   lasagna-1.jpg / lasagna-2.jpg
#   lasagna_p1.jpg / lasagna_p2.jpg
#   lasagna page2.jpg / lasagna pg 2.jpg
PAGE_SUFFIX_RE = re.compile(r"^(?P<base>.+?)[-_ ]+(?:p(?:g|age)?)?[-_ ]*(?P<num>\d{1,2})$", re.IGNORECASE)

# A folder is treated as "linked" (all images inside = one recipe) if EITHER:
#   (a) its name starts with this prefix, e.g. "[link] pad thai", "[link]pad-thai", or
#   (b) it contains a marker file whose name — ignoring extension — is one of these
#       (case-insensitive), e.g. an empty file named "linked", "linked.txt", ".linked".
LINK_FOLDER_PREFIX = "[link]"
LINK_MARKER_NAMES = {"linked", ".linked"}


def tag_name(name: str) -> str:
    """Undo the stand-in characters Windows shares (SMB) use for ":" in file and folder names."""
    return name.replace("\uf022", ":").replace("\uf03a", ":")


def strip_link_prefix(name: str) -> str:
    """Remove a leading '[link]' folder-name prefix (case-insensitive), if present."""
    if name.strip().lower().startswith(LINK_FOLDER_PREFIX):
        return name.strip()[len(LINK_FOLDER_PREFIX):].strip(" -_")
    return name


def is_linked_recipe_folder(folder: Path) -> bool:
    """True if `folder` is marked (by name prefix or marker file) as one linked recipe."""
    if folder.name.strip().lower().startswith(LINK_FOLDER_PREFIX):
        return True
    try:
        return any(
            child.is_file() and child.stem.lower() in LINK_MARKER_NAMES
            for child in folder.iterdir()
        )
    except OSError:
        return False


def group_multi_page_images(files: list[Path]) -> list[list[Path]]:
    """
    Group image files that are linked pages of the same recipe.

    Two ways to link photos together:

    1. Folder prefix (recommended) — put all the photos for one recipe in their own
       folder, and prefix the folder name with "[link]", e.g. "[link] pad thai" or
       "[link]pad-thai". Every image directly inside is treated as one recipe, sent to
       the vision API together, in filename order. The "[link]" prefix is stripped
       before the folder name is applied as a tag. Alternatively, instead of renaming
       the folder, you can drop an empty marker file named "linked" (or "linked.txt",
       ".linked") inside it — same effect, useful if you don't want to rename folders.

    2. Filename page-number suffix (fallback, no folder needed) — name photos with a
       shared base and a trailing page number, e.g.:
           lasagna-1.jpg, lasagna-2.jpg
           carrot_cake_p1.jpg, carrot_cake_p2.jpg
       Files in the same folder sharing a base name are grouped together.

    Files that don't match either convention are processed as single standalone
    images, same as before.
    """
    groups: list[list[Path]] = []
    remaining: list[Path] = []

    # ── 1. Folder-marker linking ────────────────────────────────────────────
    linked_folder_cache: dict[Path, bool] = {}
    folder_groups: dict[Path, list[Path]] = {}
    for f in files:
        folder = f.parent
        if folder not in linked_folder_cache:
            linked_folder_cache[folder] = is_linked_recipe_folder(folder)
        if linked_folder_cache[folder]:
            folder_groups.setdefault(folder, []).append(f)
        else:
            remaining.append(f)

    for folder, imgs in folder_groups.items():
        groups.append(sorted(imgs, key=lambda p: p.name))
        log.info("  Linked folder '%s': %d page(s) → 1 recipe.", folder.name, len(imgs))

    # ── 2. Filename page-number suffix (only for files not already grouped) ────
    buckets: dict[tuple, list[tuple[int, Path]]] = {}
    singles: list[Path] = []

    for f in remaining:
        m = PAGE_SUFFIX_RE.match(f.stem)
        if not m:
            singles.append(f)
            continue
        key = (f.parent, m.group("base").strip().lower())
        buckets.setdefault(key, []).append((int(m.group("num")), f))

    for items in buckets.values():
        if len(items) < 2:
            singles.append(items[0][1])
            continue
        items.sort(key=lambda t: t[0])
        groups.append([p for _, p in items])

    groups.extend([f] for f in singles)
    groups.sort(key=lambda g: g[0].name)
    return groups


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


MULTI_PAGE_EXTRACT_PROMPT = """You are a recipe extraction assistant. You are shown several images,
in order, which are consecutive pages/photos of the SAME recipe (e.g. a recipe that continues
onto a second page, or a recipe card photographed front and back).

Treat the images together as one continuous source: ingredients may start on one image and
instructions may continue on another. Merge them into complete recipe(s) rather than returning
partial recipes per image.

There may occasionally be more than one recipe spanning the images (e.g. one recipe ends partway
through an image and another begins) — if so, return each as a separate recipe object.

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
- If a field is not visible in any image, use null or empty array
- Return ONLY the JSON array, no explanation, no markdown code fences
- If you cannot identify any recipe at all across the images, return an empty array []
"""


def _image_url_block(image_path: Path) -> dict:
    content_type = mimetypes.guess_type(str(image_path))[0] or "image/jpeg"
    if content_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        content_type = "image/jpeg"
    with open(image_path, "rb") as f:
        image_data = base64.standard_b64encode(f.read()).decode("utf-8")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{content_type};base64,{image_data}"},
    }


def extract_recipes_from_images(image_paths: list[Path]) -> Optional[list[dict]]:
    """
    Send one or more images to Azure OpenAI and extract structured recipe data.
    When more than one image is given, they are treated as consecutive pages of the
    same recipe(s) and sent together in a single request so the model can merge them.
    """
    prompt = EXTRACT_PROMPT if len(image_paths) == 1 else MULTI_PAGE_EXTRACT_PROMPT

    content = [_image_url_block(p) for p in image_paths]
    content.append({"type": "text", "text": prompt})

    payload = {
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": content}],
    }

    url = (
        f"{AZURE_OPENAI_ENDPOINT}/openai/deployments/{AZURE_OPENAI_DEPLOYMENT}"
        f"/chat/completions?api-version={AZURE_OPENAI_API_VERSION}"
    )

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.post(
                url,
                headers={
                    "api-key": AZURE_OPENAI_API_KEY,
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=90,
            )
            break
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if attempt < max_attempts:
                wait = 10 * attempt
                log.warning(
                    "  Network error talking to Azure OpenAI (attempt %d/%d): %s — retrying in %ds",
                    attempt, max_attempts, e, wait,
                )
                time.sleep(wait)
            else:
                log.error("  Network error talking to Azure OpenAI, giving up after %d attempts: %s",
                           max_attempts, e)
                raise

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
                   extra_tags: list[str] | None = None,
                   combine_frames: bool = False, window_size: int = 1) -> tuple[int, int, int]:
    """
    Extract the recipes from a list of image frames and save each one as a file in out_dir.
    saved_names holds the names already saved from this source, so a recipe that shows on
    several frames of a video is only saved once.

    combine_frames sends every frame in one request (linked pages of one recipe).
    window_size > 1 sends overlapping runs of frames instead, e.g. 2 sends [1,2], [2,3], [3,4],
    so a recipe split over a page turn is read whole.

    A batch that still has network errors after retrying is skipped and counted in errored, so
    the caller can leave the source in place for the next run.
    Returns (saved, blocked, errored).
    """
    total_saved   = 0
    total_blocked = 0
    total_errored = 0

    if combine_frames:
        batches = [frames]
    elif window_size > 1 and len(frames) > 1:
        step    = window_size - 1
        batches = [frames[i:i + window_size] for i in range(0, len(frames) - 1, step)]
    else:
        batches = [[f] for f in frames]

    for batch in batches:
        try:
            recipes = extract_recipes_from_images(batch)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            log.error("  Giving up on %s after repeated network errors: %s", batch[0].name, e)
            total_errored += 1
            continue
        if recipes is None:
            total_blocked += 1
            continue

        recipes = [r for r in recipes if isinstance(r, dict)]
        if not recipes:
            continue

        log.info("  Found %d recipe(s) in %s.", len(recipes), ", ".join(f.name for f in batch))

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
                path = write_recipe(out_dir, recipe, source, batch)
                log.info("  ✓ Saved: %s", path.relative_to(out_dir))
            total_saved += 1

    return total_saved, total_blocked, total_errored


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
        return tag_name(strip_link_prefix(rel.parts[0])) if len(rel.parts) > 1 else None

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
        name = tag_name(original or p.stem)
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
    image_groups = group_multi_page_images(image_files)
    for group in image_groups:
        names = ", ".join(p.name for p in group)
        log.info("─── Processing %s: %s", "linked pages" if len(group) > 1 else "image", names)
        folder_tag = subfolder_tag(group[0])
        # A linked folder is usually named after its recipe, so only book/family names are tags
        if len(group) > 1 and folder_tag and not STANDARD_TAG.fullmatch(folder_tag):
            folder_tag = None
        source = group[0].relative_to(photos_dir).as_posix()
        already_saved = saved_by_source.get(source, set())
        resumed = bool(already_saved)
        saved, blocked, errored = process_frames(
            frames=group,
            source=source,
            source_tag="from_image",
            out_dir=out_dir,
            saved_names=already_saved,
            dry_run=dry_run,
            extra_tags=[folder_tag] if folder_tag else [],
            combine_frames=len(group) > 1,
        )
        total_saved += saved
        if errored > 0:
            log.warning("  Leaving %s in place to retry next run (network error).", names)
            continue
        if saved > 0 or resumed:
            dest = processed_dir
        elif blocked > 0:
            dest = content_filter_dir
        else:
            dest = no_recipe_dir
        for image_path in group:
            move_file(image_path, dest)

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
            saved, blocked, errored = process_frames(
                frames=frames,
                source=source,
                source_tag="from_video",
                out_dir=out_dir,
                saved_names=already_saved,
                dry_run=dry_run,
                extra_tags=video_tags(video_path),
                window_size=VIDEO_FRAME_WINDOW,
            )
            total_saved += saved

            if errored > 0 and saved == 0 and blocked == 0:
                log.warning("  Leaving %s in place to retry next run (network error).", video_path.name)
                continue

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
