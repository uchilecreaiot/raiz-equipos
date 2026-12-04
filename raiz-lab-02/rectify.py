#!/usr/bin/env python3
"""Rectify and crop a root photo to the rhizotron frame from its four corners.

Same rules as rouze-winbox (`backend/src/rouze/hardware/rectify.py`): corners are fractions of the
photo's width and height, `(x, y)` with y pointing down, clockwise from the top left. A homography
maps that quadrilateral to a rectangle whose width is the mean of the top and bottom edges and
whose height is the mean of the sides. The photo is sampled bilinearly and can then be rotated
clockwise. Only needs numpy and Pillow.

Usage:
    python3 rectify.py INPUT.jpg OUTPUT.jpg --corners "x1,y1 x2,y2 x3,y3 x4,y4" [--rotate 90]
    python3 rectify.py INPUT.jpg OUTPUT.jpg    # reads RECTIFY_CORNERS and RECTIFY_ROTATE from the environment
"""

from __future__ import annotations

import argparse
import os
import sys

import numpy as np
from PIL import Image

#: The quadrilateral must cover at least this fraction of the photo.
MIN_AREA = 0.05
JPEG_QUALITY = 92

Point = tuple[float, float]
Corners = list[Point]

#: Clockwise rotations and their Pillow equivalent (Pillow rotates counterclockwise).
ROTATIONS = {
    0: None,
    90: Image.Transpose.ROTATE_270,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}


def parse_corners(text: str) -> Corners:
    """Turn `"x1,y1 x2,y2 x3,y3 x4,y4"` (`;` also separates) into four validated points."""
    tokens = [token for token in text.replace(";", " ").split() if token]
    try:
        corners = [tuple(float(value) for value in token.split(",")) for token in tokens]
    except ValueError as exc:
        raise ValueError(f"Unreadable corners: {text!r}") from exc
    return validate_corners(corners)  # type: ignore[arg-type]


def validate_corners(corners: Corners) -> Corners:
    """Require four points between 0 and 1 forming a convex, clockwise and not too small
    quadrilateral (the same rules as rouze-winbox)."""
    if len(corners) != 4 or any(len(point) != 2 for point in corners):
        raise ValueError("The frame needs four corners, each with its x and y")
    points = np.array(corners, dtype=np.float64)
    if not np.isfinite(points).all() or (points < 0).any() or (points > 1).any():
        raise ValueError("Corners must lie inside the photo (0 to 1)")
    edges = np.roll(points, -1, axis=0) - points
    next_edges = np.roll(edges, -1, axis=0)
    # With y pointing down, a clockwise turn has a positive cross product.
    turns = edges[:, 0] * next_edges[:, 1] - edges[:, 1] * next_edges[:, 0]
    if (turns <= 0).any():
        raise ValueError("Corners must form a convex quadrilateral, clockwise from the top left")
    shifted = np.roll(points, -1, axis=0)
    area = 0.5 * float(np.sum(points[:, 0] * shifted[:, 1] - shifted[:, 0] * points[:, 1]))
    if area < MIN_AREA:
        raise ValueError(f"The frame must cover at least {MIN_AREA:.0%} of the photo")
    return [(float(x), float(y)) for x, y in points]


def homography(source: np.ndarray, target: np.ndarray) -> np.ndarray:
    """The 3x3 matrix mapping each point of `source` to its pair in `target`, last element 1."""
    rows, values = [], []
    for (x, y), (u, v) in zip(source, target, strict=True):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        values.extend([u, v])
    solution = np.linalg.solve(np.array(rows, np.float64), np.array(values, np.float64))
    return np.append(solution, 1.0).reshape(3, 3)


def output_size(points: np.ndarray) -> tuple[int, int]:
    """Width (mean of top and bottom edges) and height (mean of the sides) of the output, in px."""
    top_left, top_right, bottom_right, bottom_left = points
    width = (np.linalg.norm(top_right - top_left) + np.linalg.norm(bottom_right - bottom_left)) / 2
    height = (np.linalg.norm(bottom_left - top_left) + np.linalg.norm(bottom_right - top_right)) / 2
    return max(1, round(float(width))), max(1, round(float(height)))


def rectify(image: Image.Image, corners: Corners) -> Image.Image:
    """The photo rectified and cropped to the quadrilateral."""
    width, height = image.size
    points = np.array(corners, np.float64) * np.array([width, height], np.float64)
    out_width, out_height = output_size(points)
    rectangle = np.array([[0, 0], [out_width, 0], [out_width, out_height], [0, out_height]], np.float64)
    # Pillow wants the inverse transform: for each output pixel, the matching point in the photo.
    inverse = homography(rectangle, points)
    return image.transform(
        (out_width, out_height),
        Image.Transform.PERSPECTIVE,
        tuple(inverse.ravel()[:8]),
        Image.Resampling.BILINEAR,
    )


def rotate(image: Image.Image, degrees: int) -> Image.Image:
    """Rotate `degrees` clockwise (0, 90, 180 or 270); with 90 the left side ends up on top."""
    if degrees not in ROTATIONS:
        raise ValueError(f"Rotation must be 0, 90, 180 or 270, not {degrees}")
    method = ROTATIONS[degrees]
    return image if method is None else image.transpose(method)


def process(image: Image.Image, corners: Corners, degrees: int = 0) -> Image.Image:
    """Rectify the photo to the frame, then rotate it."""
    return rotate(rectify(image.convert("RGB"), corners), degrees)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input")
    parser.add_argument("output")
    parser.add_argument("--corners", default=os.getenv("RECTIFY_CORNERS", ""))
    parser.add_argument(
        "--rotate",
        type=int,
        default=int(os.getenv("RECTIFY_ROTATE", "0") or 0),
        help="clockwise degrees after rectifying: 0, 90, 180 or 270",
    )
    args = parser.parse_args()
    if not args.corners.strip():
        print("error: missing corners (--corners or RECTIFY_CORNERS)", file=sys.stderr)
        return 2
    corners = parse_corners(args.corners)
    with Image.open(args.input) as image:
        result = process(image, corners, args.rotate)
    result.save(args.output, quality=JPEG_QUALITY)
    print(f"rectified: {args.output} ({result.width}x{result.height})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
