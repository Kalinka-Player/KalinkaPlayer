#!/usr/bin/env python3
"""Print the job matrix of image-build.yml: the images its inputs pick.

Reads the workflow's inputs as a JSON object on stdin. ``all_images``, which an
image release sets, picks every image; a manual run has a box per target.
"""

import json
import sys
from pathlib import Path
from typing import Dict, List

IMAGES = Path(__file__).resolve().parents[1] / "packages/kalinka-image/images.json"


def select(images: List[Dict], inputs: Dict) -> List[Dict]:
    return [
        image
        for image in images
        if inputs.get("all_images") or inputs.get(image["target"])
    ]


def main() -> int:
    picked = select(json.loads(IMAGES.read_text()), json.load(sys.stdin))
    if not picked:
        print("::error::No image is ticked, so there is nothing to build", file=sys.stderr)
        return 1
    print(json.dumps(picked))
    return 0


if __name__ == "__main__":
    sys.exit(main())
