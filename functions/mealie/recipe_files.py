"""
Read and write recipes as Markdown files, one recipe per file.

Shared by import_from_media.py (writes them) and upload_recipes.py (reads them back).
The files are meant to be edited by hand in between:

    # Savoury Mince

    - Serves: 4
    - Time (hours): 0.5
    - Source: Family Book/IMG_1234.jpg

    ![source](images/family-book-img-1234.jpg)

    ## Tags
    - Dinner

    ## Ingredients
    - 500g mince

    ## Steps
    1. Brown the mince.

    ## Notes
    Freezes well.

Each unindented line in a list is one item, with or without its "-" or "1." marker. An indented
line carries on the item above it. Step numbers are ignored, only the order counts.
"""

import re
import shutil
from pathlib import Path
from typing import Optional

IMAGES_DIR   = "images"      # source photos/frames, next to the recipe files
UPLOADED_DIR = "_uploaded"   # recipe files move here once they are in Mealie
REPORT_NAME  = "_check.md"   # written by upload_recipes.py

UNNAMED_PREFIX = "UNNAMED RECIPE"

LIST_SECTIONS = {"tags", "ingredients", "steps"}
SECTIONS      = LIST_SECTIONS | {"notes"}


def slugify(text: str) -> str:
    return re.sub(r"[^\w]+", "-", text.lower()).strip("-_")[:80] or "recipe"


def _one_line(value) -> str:
    return " ".join(str(value).split())


def _show(value) -> str:
    return "" if value is None else _one_line(value)


def write_recipe(out_dir: Path, recipe: dict, source: str, pages: list[Path]) -> Path:
    """Write one recipe and copies of the images it was read from. Returns the new file's path."""
    # Recipes read from the same folder of photos stay together
    folder = out_dir / Path(source).parent
    images = folder / IMAGES_DIR
    images.mkdir(parents=True, exist_ok=True)

    # Video frames are all called frame_000001.jpg, so include the source's name
    stem = Path(source).stem
    pictures = []
    for page in pages:
        name = f"{stem}-{page.stem}" if page.stem.startswith("frame_") else page.stem
        image_name = slugify(name) + page.suffix.lower()
        shutil.copyfile(page, images / image_name)
        pictures.append(f"![source]({IMAGES_DIR}/{image_name})")

    lines = [
        f"# {_one_line(recipe['name'])}", "",
        f"- Serves: {_show(recipe.get('serves'))}",
        f"- Time (hours): {_show(recipe.get('time_hours'))}",
        f"- Source: {source}", "",
        *pictures, "",
        "## Tags",
        *(f"- {_one_line(t)}" for t in recipe.get("tags") or []), "",
        "## Ingredients",
        *(f"- {_one_line(i)}" for i in recipe.get("ingredients") or []), "",
        "## Steps",
        *(f"{n}. {_one_line(s)}" for n, s in enumerate(recipe.get("steps") or [], 1)), "",
        "## Notes",
        str(recipe.get("notes") or "").strip(), "",
    ]

    # Never overwrite: two photos can both hold a recipe with the same name
    base, n = slugify(recipe["name"]), 1
    while True:
        path = folder / (f"{base}.md" if n == 1 else f"{base}-{n}.md")
        try:
            with open(path, "x", encoding="utf-8") as f:
                f.write("\n".join(lines))
            return path
        except FileExistsError:
            n += 1


def _number(text: str) -> Optional[float]:
    try:
        return float(text)
    except ValueError:
        return None


def read_recipe(path: Path) -> dict:
    """Read a recipe file back. "problems" lists anything in it that can't be used."""
    recipe = {"name": "", "serves": None, "time_hours": None, "source": "",
              "tags": [], "ingredients": [], "steps": [], "notes": "", "problems": []}
    notes: list[str] = []
    section = None

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()

        heading = re.fullmatch(r"##\s+(.+?):?", line)
        if heading and heading[1].lower() in SECTIONS:
            section = heading[1].lower()
        elif section == "notes":
            notes.append(raw)
        elif not line:
            continue
        elif heading:
            recipe["problems"].append(f"unknown heading: {heading[1]}")
            section = "unknown"
        elif section is None:
            field = re.match(r"-\s*(Serves|Time \(hours\)|Source):\s*(.*)", line, re.I)
            if line.startswith("# "):
                recipe["name"] = line[2:].strip()
            elif field and field[1].lower() == "source":
                recipe["source"] = field[2]
            elif field and field[2]:
                key = "serves" if field[1].lower() == "serves" else "time_hours"
                recipe[key] = _number(field[2])
                if recipe[key] is None:
                    recipe["problems"].append(f"{field[1]} is not a number: {field[2]}")
        elif section in LIST_SECTIONS:
            marker = r"(?:[-*+]|\d+[.)])(?:\s+|$)" if section == "steps" else r"[-*+](?:\s+|$)"
            items = recipe[section]
            if raw[0].isspace() and items and not re.match(marker, line):
                items[-1] += " " + line
            else:
                item = re.sub("^" + marker, "", line)
                if item:
                    items.append(item)

    recipe["notes"] = "\n".join(notes).strip()
    return recipe


def recipe_paths(out_dir: Path, include_uploaded: bool = False) -> list[Path]:
    return sorted(
        p for p in out_dir.rglob("*.md")
        if p.name != REPORT_NAME
        and (include_uploaded or UPLOADED_DIR not in p.relative_to(out_dir).parts)
    )
