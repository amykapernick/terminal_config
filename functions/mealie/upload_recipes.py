#!/usr/bin/env python3
"""
Recipe Files → Mealie Uploader
==============================
Uploads the recipe files that import_from_media.py saved, after you've checked them.

It first looks over every file and writes what's worth a second look to _check.md in the
folder: missing names, ingredients or steps, similar names (often the same recipe misread from
another video frame), names already in Mealie, and tags that would be new. It then asks before
uploading. Uploaded files move to _uploaded/, so it's safe to stop and run again. Files whose
name is already in Mealie, or already used by another file, are left where they are.

Requirements:
    pip install requests python-dotenv

Setup:
    MEALIE_URL    – Base URL of your Mealie instance e.g. http://localhost:9000
    MEALIE_TOKEN  – Mealie API token (Profile → API Tokens)

Usage:
    python3 upload_recipes.py ~/recipes/photos/_recipes --check   # only write _check.md
    python3 upload_recipes.py ~/recipes/photos/_recipes           # check, ask, then upload
    python3 upload_recipes.py ~/recipes/photos/_recipes --yes     # upload without asking
"""

import argparse
import difflib
import logging
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import requests
from dotenv import load_dotenv

from recipe_files import (IMAGES_DIR, REPORT_NAME, UNNAMED_PREFIX, UPLOADED_DIR,
                          read_recipe, recipe_paths)

load_dotenv(Path.home() / ".env")

MEALIE_URL   = os.environ.get("MEALIE_URL", "http://localhost:9000").rstrip("/")
MEALIE_TOKEN = os.environ.get("MEALIE_TOKEN", "")

# How alike two names from the same folder must be to get flagged (0 to 1)
SIMILAR_NAMES = 0.8

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Mealie API ─────────────────────────────────────────────────────────────────

MEALIE_HEADERS = {
    "Authorization": f"Bearer {MEALIE_TOKEN}",
    "Content-Type": "application/json",
}


def mealie_get_tags() -> dict[str, dict]:
    resp = requests.get(f"{MEALIE_URL}/api/organizers/tags?perPage=500",
                        headers=MEALIE_HEADERS, timeout=15)
    resp.raise_for_status()
    return {
        t["name"].lower(): {"id": t["id"], "slug": t["slug"], "name": t["name"]}
        for t in resp.json().get("items", [])
    }


def mealie_create_tag(name: str) -> Optional[dict]:
    resp = requests.post(f"{MEALIE_URL}/api/organizers/tags",
                         headers=MEALIE_HEADERS,
                         json={"name": name}, timeout=15)
    if resp.status_code in (200, 201):
        t = resp.json()
        return {"id": t["id"], "slug": t["slug"], "name": t["name"]}
    # Mealie can return 409 or 500 when a tag already exists — search for it
    search = requests.get(f"{MEALIE_URL}/api/organizers/tags",
                          headers=MEALIE_HEADERS,
                          params={"search": name, "perPage": 10}, timeout=15)
    if search.status_code == 200:
        for t in search.json().get("items", []):
            if t["name"].lower() == name.lower():
                log.info("  Found existing tag: %s", name)
                return {"id": t["id"], "slug": t["slug"], "name": t["name"]}
    log.warning("Could not create tag '%s': %s", name, resp.text)
    return None


def mealie_ensure_tags(names: list[str], cache: dict) -> list[dict]:
    result = []
    for name in names:
        key = name.strip().lower()
        if not key:
            continue
        tag_info = cache.get(key)
        if not tag_info:
            log.info("  Creating new tag: %s", name.strip())
            tag_info = mealie_create_tag(name.strip())
            if tag_info:
                cache[key] = tag_info
        if tag_info:
            result.append(tag_info)
    return result


def mealie_get_recipe_names() -> set[str]:
    resp = requests.get(f"{MEALIE_URL}/api/recipes", headers=MEALIE_HEADERS,
                        params={"perPage": -1}, timeout=60)
    resp.raise_for_status()
    return {(r.get("name") or "").strip().lower() for r in resp.json().get("items", [])}


def mealie_create_recipe(name: str) -> tuple[Optional[str], bool]:
    """Returns (slug, is_duplicate). slug is None on failure."""
    for attempt in range(2):
        try:
            resp = requests.post(f"{MEALIE_URL}/api/recipes",
                                 headers=MEALIE_HEADERS,
                                 json={"name": name}, timeout=30)
            break
        except requests.exceptions.RequestException as e:
            if attempt == 0:
                log.warning("Network error creating recipe '%s': %s — retrying in 60s", name, e)
                time.sleep(60)
            else:
                log.error("Network error creating recipe '%s': %s", name, e)
                return None, False
    if resp.status_code in (200, 201):
        slug = resp.json()
        return (slug if isinstance(slug, str) else slug.get("slug")), False
    if resp.status_code == 409:
        log.info("  Recipe '%s' already exists in Mealie, skipping.", name)
        return None, True
    log.error("Failed to create recipe '%s': %s %s", name, resp.status_code, resp.text)
    return None, False


def mealie_delete_recipe(slug: str) -> None:
    resp = requests.delete(f"{MEALIE_URL}/api/recipes/{slug}",
                           headers=MEALIE_HEADERS, timeout=15)
    if resp.status_code not in (200, 204):
        log.warning("  Could not delete empty recipe shell '%s': %s", slug, resp.status_code)


def mealie_update_recipe(slug: str, payload: dict) -> tuple[bool, bool]:
    """Returns (success, is_duplicate)."""
    for attempt in range(2):
        try:
            resp = requests.patch(f"{MEALIE_URL}/api/recipes/{slug}",
                                  headers=MEALIE_HEADERS,
                                  json=payload, timeout=30)
            break
        except requests.exceptions.RequestException as e:
            if attempt == 0:
                log.warning("Network error updating recipe '%s': %s — retrying in 60s", slug, e)
                time.sleep(60)
            else:
                log.error("Network error updating recipe '%s': %s", slug, e)
                return False, False
    if resp.status_code in (200, 201):
        return True, False
    if resp.status_code == 400:
        try:
            detail = resp.json().get("detail", {})
            msg = detail.get("message", "") if isinstance(detail, dict) else str(detail)
            if "already exists" in msg.lower():
                return False, True
        except Exception:
            pass
    log.error("Failed to update '%s': %s %s", slug, resp.status_code, resp.text)
    return False, False


# ── Payload builder ────────────────────────────────────────────────────────────

def build_mealie_payload(recipe: dict, tag_objects: list) -> dict:
    recipe_instructions = [
        {"id": str(uuid.uuid4()), "title": "", "text": step, "ingredientReferences": []}
        for step in recipe.get("steps", [])
    ]

    recipe_ingredients = [
        {
            "note": ing,
            "unit": None,
            "food": None,
            "disableAmount": True,
            "quantity": 0,
            "originalText": ing,
            "referenceId": "",
        }
        for ing in recipe.get("ingredients", [])
    ]

    notes = []
    if recipe.get("notes"):
        notes.append({"title": "", "text": recipe["notes"]})

    total_time = None
    try:
        hours = float(recipe.get("time_hours") or 0)
        if hours:
            total_time = int(hours * 60)
    except (ValueError, TypeError):
        pass

    serves = None
    try:
        s = recipe.get("serves")
        if s is not None:
            serves = int(s)
    except (ValueError, TypeError):
        pass

    return {
        "name": recipe["name"],
        "description": "",
        "recipeYield": str(serves) if serves else "",
        "recipeServings": serves,
        "totalTime": total_time,
        "recipeCategory": [],
        "tags": tag_objects,
        "tools": [],
        "recipeIngredient": recipe_ingredients,
        "recipeInstructions": recipe_instructions,
        "notes": notes,
        "extras": {},
        "settings": {
            "public": True,
            "showNutrition": False,
            "showAssets": False,
            "landscapeView": False,
            "disableComments": False,
            "disableAmount": True,
            "locked": False,
        },
    }


# ── Checks ─────────────────────────────────────────────────────────────────────

def upload_tags(recipe: dict) -> list[str]:
    """The file's tags plus the "needs work" ones, worked out here so fixing the file clears them."""
    tags = list(recipe["tags"])
    if is_unnamed(recipe):
        tags.append("needs-name")
    if not recipe["ingredients"]:
        tags.append("no-ingredients")
    if not recipe["steps"]:
        tags.append("no-steps")
    return list({t.lower(): t for t in tags}.values())


def is_unnamed(recipe: dict) -> bool:
    return recipe["name"].startswith(UNNAMED_PREFIX)


def check_recipes(out_dir: Path, recipes: dict[Path, dict], mealie_names: set[str]) -> dict[Path, list[str]]:
    """Return what's worth a second look, by file."""
    found: dict[Path, list[str]] = {}
    items = list(recipes.items())

    for path, recipe in items:
        notes = found.setdefault(path, [])
        notes += recipe["problems"]
        if not recipe["name"]:
            notes.append("no name (won't be uploaded)")
        elif is_unnamed(recipe):
            notes.append("needs a name")
        if not recipe["ingredients"]:
            notes.append("no ingredients")
        if not recipe["steps"]:
            notes.append("no steps")
        if recipe["name"].lower() in mealie_names:
            notes.append("already in Mealie (won't be uploaded)")

    for i, (path_a, a) in enumerate(items):
        for path_b, b in items[i + 1:]:
            if not a["name"] or not b["name"] or is_unnamed(a) or is_unnamed(b):
                continue
            name_a, name_b = a["name"].lower(), b["name"].lower()
            if name_a == name_b:
                word = "same name as"
            elif path_a.parent == path_b.parent:
                match = difflib.SequenceMatcher(None, name_a, name_b)
                if match.quick_ratio() < SIMILAR_NAMES or match.ratio() < SIMILAR_NAMES:
                    continue
                word = "similar to"
            else:
                continue
            found[path_a].append(f"{word} {path_b.relative_to(out_dir)} ({b['name']})")
            found[path_b].append(f"{word} {path_a.relative_to(out_dir)} ({a['name']})")

    return {path: notes for path, notes in found.items() if notes}


def write_report(out_dir: Path, recipes: dict, found: dict, new_tags: list[str]) -> Path:
    lines = ["# Recipe check", "",
             f"{len(recipes)} recipe(s), {len(found)} worth a second look.", ""]
    if new_tags:
        lines += ["## New tags", "", "Not in Mealie yet, so uploading would create them.", "",
                  *(f"- {t}" for t in new_tags), ""]
    if found:
        lines += ["## Worth a second look", ""]
        for path, notes in found.items():
            link = quote(path.relative_to(out_dir).as_posix())
            lines += [f"- [{recipes[path]['name'] or path.name}]({link})",
                      *(f"  - {n}" for n in notes)]
        lines.append("")
    lines += ["## All recipes", ""]
    for path, recipe in recipes.items():
        link = quote(path.relative_to(out_dir).as_posix())
        lines.append(f"- [{recipe['name'] or path.name}]({link}): "
                     f"{len(recipe['ingredients'])} ingredients, {len(recipe['steps'])} steps")
    report = out_dir / REPORT_NAME
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


# ── Main ───────────────────────────────────────────────────────────────────────

def upload(recipe: dict, tag_cache: dict) -> str:
    """Upload one recipe. Returns "uploaded", "duplicate" or "failed"."""
    tag_objects = mealie_ensure_tags(upload_tags(recipe), tag_cache)
    slug, is_duplicate = mealie_create_recipe(recipe["name"])
    if not slug:
        return "duplicate" if is_duplicate else "failed"
    success, is_duplicate = mealie_update_recipe(slug, build_mealie_payload(recipe, tag_objects))
    if success:
        return "uploaded"
    # Don't leave an empty recipe behind: it would look like a duplicate on the next run
    mealie_delete_recipe(slug)
    return "duplicate" if is_duplicate else "failed"


def main():
    parser = argparse.ArgumentParser(description="Upload checked recipe files to Mealie.")
    parser.add_argument("recipes_dir", help="Folder of recipe files from import_from_media.py")
    parser.add_argument("--check", action="store_true", help="Only check the files, upload nothing")
    parser.add_argument("--yes", action="store_true", help="Upload without asking")
    args = parser.parse_args()

    out_dir = Path(args.recipes_dir).expanduser()
    if not out_dir.is_dir():
        log.error("'%s' is not a folder.", out_dir)
        sys.exit(1)

    recipes = {path: read_recipe(path) for path in recipe_paths(out_dir)}
    if not recipes:
        log.error("No recipe files to upload in '%s'.", out_dir)
        sys.exit(1)

    try:
        if not MEALIE_TOKEN:
            raise RuntimeError("MEALIE_TOKEN is not set")
        tag_cache    = mealie_get_tags()
        mealie_names = mealie_get_recipe_names()
        tags         = {t.lower(): t for r in recipes.values() for t in upload_tags(r)}
        new_tags     = sorted(t for key, t in tags.items() if key not in tag_cache)
    except (requests.exceptions.RequestException, RuntimeError) as e:
        if not args.check:
            log.error("Can't reach Mealie: %s", e)
            sys.exit(1)
        log.warning("Can't reach Mealie, so not checking for existing recipes or new tags: %s", e)
        tag_cache, mealie_names, new_tags = {}, set(), []

    found  = check_recipes(out_dir, recipes, mealie_names)
    report = write_report(out_dir, recipes, found, new_tags)
    ready  = {p: r for p, r in recipes.items()
              if r["name"] and r["name"].lower() not in mealie_names}
    log.info("%d recipe(s), %d worth a second look, %d new tag(s). Details: %s",
             len(recipes), len(found), len(new_tags), report)

    if args.check:
        return
    if not ready:
        log.info("Nothing to upload.")
        return
    if not args.yes:
        try:
            answer = input(f"Upload {len(ready)} recipe(s) to {MEALIE_URL}? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            log.info("Nothing uploaded.")
            return

    counts = {"uploaded": 0, "duplicate": 0, "failed": 0}
    for path, recipe in ready.items():
        # Two files with one name: only the first goes up, the other stays to be renamed or deleted
        name   = recipe["name"].lower()
        result = "duplicate" if name in mealie_names else upload(recipe, tag_cache)
        counts[result] += 1
        log.info("  %s: %s", result, recipe["name"])
        if result == "uploaded":
            mealie_names.add(name)
            # images/ stays put, so point the moved file's picture back at it
            rel  = path.relative_to(out_dir)
            dest = out_dir / UPLOADED_DIR / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            images = Path(os.path.relpath(path.parent / IMAGES_DIR, dest.parent)).as_posix()
            text = path.read_text(encoding="utf-8")
            dest.write_text(text.replace(f"]({IMAGES_DIR}/", f"]({quote(images)}/"), encoding="utf-8")
            path.unlink()

    log.info("=== Done: %d uploaded, %d skipped (name already in Mealie), %d failed ===",
             counts["uploaded"], counts["duplicate"], counts["failed"])
    if left := recipe_paths(out_dir):
        log.info("%d file(s) not uploaded are still in %s", len(left), out_dir)


if __name__ == "__main__":
    main()
