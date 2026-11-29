#!/usr/bin/env python3
"""Update the conda recipe from a published PyPI sdist."""

import argparse
import hashlib
import json
import re
from pathlib import Path
from urllib.request import urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument(
        "--recipe",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "recipe" / "meta.yaml",
    )
    args = parser.parse_args()

    if not re.fullmatch(r"\d+\.\d+\.\d+(?:[a-zA-Z0-9.]+)?", args.version):
        parser.error("version must be a PEP 440 version without a URL path")

    with urlopen(f"https://pypi.org/pypi/xeditor/{args.version}/json", timeout=30) as response:
        metadata = json.load(response)

    sdist = next(
        (item for item in metadata["urls"] if item["packagetype"] == "sdist"),
        None,
    )
    if sdist is None:
        raise SystemExit(f"No sdist found for xeditor {args.version}")

    digest = hashlib.sha256()
    with urlopen(sdist["url"], timeout=60) as response:
        while chunk := response.read(1024 * 1024):
            digest.update(chunk)
    sha256 = digest.hexdigest()

    recipe = args.recipe.read_text(encoding="utf-8")
    recipe, count = re.subn(
        r'\{% set version = "[^"]+" %\}',
        f'{{% set version = "{args.version}" %}}',
        recipe,
        count=1,
    )
    if count != 1:
        raise SystemExit("Could not find the recipe version declaration")
    recipe, count = re.subn(
        r"sha256: (?:[0-9a-f]{64}|REPLACE_WITH_SDIST_SHA256)",
        f"sha256: {sha256}",
        recipe,
        count=1,
    )
    if count != 1:
        raise SystemExit("Could not find the recipe SHA-256 placeholder")
    with args.recipe.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(recipe)
    print(f"Updated {args.recipe} to {args.version} ({sha256})")


if __name__ == "__main__":
    main()
