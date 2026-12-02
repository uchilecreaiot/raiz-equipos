#!/usr/bin/env python3
"""Endereza y recorta una foto de raíces al marco del rizotrón a partir de sus cuatro vértices.

Mismo criterio que rouze-winbox (`backend/src/rouze/hardware/rectify.py`): los vértices van en
fracción del ancho y del alto de la foto, `(x, y)` con y hacia abajo, desde arriba a la izquierda
en sentido horario. Una homografía lleva ese cuadrilátero a un rectángulo cuyo ancho es el
promedio de los bordes de arriba y de abajo, y cuyo alto es el promedio de los laterales. La foto
se muestrea en forma bilineal. Después se puede girar en sentido horario. Solo usa numpy y Pillow.

Uso:
    python3 rectify.py INPUT.jpg OUTPUT.jpg --corners "x1,y1 x2,y2 x3,y3 x4,y4" [--rotate 90]
    python3 rectify.py INPUT.jpg OUTPUT.jpg    # lee RECTIFY_CORNERS y RECTIFY_ROTATE del entorno
"""

from __future__ import annotations

import argparse
import os
import sys

import numpy as np
from PIL import Image

#: El cuadrilátero debe cubrir al menos esta fracción de la foto.
MIN_AREA = 0.05
JPEG_QUALITY = 92

Point = tuple[float, float]
Corners = list[Point]

#: Giros en sentido horario y su equivalente en Pillow (que gira en sentido antihorario).
ROTATIONS = {
    0: None,
    90: Image.Transpose.ROTATE_270,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}


def parse_corners(text: str) -> Corners:
    """Convierte `"x1,y1 x2,y2 x3,y3 x4,y4"` (también separados por `;`) en cuatro puntos validados."""
    tokens = [token for token in text.replace(";", " ").split() if token]
    try:
        corners = [tuple(float(value) for value in token.split(",")) for token in tokens]
    except ValueError as exc:
        raise ValueError(f"Vértices ilegibles: {text!r}") from exc
    return validate_corners(corners)  # type: ignore[arg-type]


def validate_corners(corners: Corners) -> Corners:
    """Exige cuatro puntos entre 0 y 1 que formen un cuadrilátero convexo, en sentido horario y
    que no sea demasiado pequeño (las mismas reglas que rouze-winbox)."""
    if len(corners) != 4 or any(len(point) != 2 for point in corners):
        raise ValueError("El encuadre lleva cuatro vértices, cada uno con su x y su y")
    points = np.array(corners, dtype=np.float64)
    if not np.isfinite(points).all() or (points < 0).any() or (points > 1).any():
        raise ValueError("Los vértices deben quedar dentro de la foto (de 0 a 1)")
    edges = np.roll(points, -1, axis=0) - points
    next_edges = np.roll(edges, -1, axis=0)
    # Con y hacia abajo, un giro en sentido horario tiene producto cruz positivo.
    turns = edges[:, 0] * next_edges[:, 1] - edges[:, 1] * next_edges[:, 0]
    if (turns <= 0).any():
        raise ValueError(
            "Los vértices deben formar un cuadrilátero convexo, desde arriba a la izquierda y en "
            "sentido horario"
        )
    shifted = np.roll(points, -1, axis=0)
    area = 0.5 * float(np.sum(points[:, 0] * shifted[:, 1] - shifted[:, 0] * points[:, 1]))
    if area < MIN_AREA:
        raise ValueError(f"El encuadre debe cubrir al menos el {MIN_AREA:.0%} de la foto")
    return [(float(x), float(y)) for x, y in points]


def homography(source: np.ndarray, target: np.ndarray) -> np.ndarray:
    """Calcula la matriz 3x3 que lleva cada punto de `source` a su par en `target`, con el
    último elemento igual a 1."""
    rows, values = [], []
    for (x, y), (u, v) in zip(source, target):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        values.extend([u, v])
    solution = np.linalg.solve(np.array(rows, np.float64), np.array(values, np.float64))
    return np.append(solution, 1.0).reshape(3, 3)


def output_size(points: np.ndarray) -> tuple[int, int]:
    """Calcula el ancho (promedio de los bordes de arriba y de abajo) y el alto (promedio de
    los laterales) del rectángulo de salida, en píxeles."""
    top_left, top_right, bottom_right, bottom_left = points
    width = (np.linalg.norm(top_right - top_left) + np.linalg.norm(bottom_right - bottom_left)) / 2
    height = (np.linalg.norm(bottom_left - top_left) + np.linalg.norm(bottom_right - top_right)) / 2
    return max(1, round(float(width))), max(1, round(float(height)))


def rectify(image: Image.Image, corners: Corners) -> Image.Image:
    """Devuelve la foto enderezada y recortada al cuadrilátero."""
    width, height = image.size
    points = np.array(corners, np.float64) * np.array([width, height], np.float64)
    out_width, out_height = output_size(points)
    rectangle = np.array(
        [[0, 0], [out_width, 0], [out_width, out_height], [0, out_height]], np.float64
    )
    # Pillow pide la transformación inversa: para cada píxel de la salida, el punto de la foto
    # que le corresponde.
    inverse = homography(rectangle, points)
    return image.transform(
        (out_width, out_height),
        Image.Transform.PERSPECTIVE,
        tuple(inverse.ravel()[:8]),
        Image.Resampling.BILINEAR,
    )


def rotate(image: Image.Image, degrees: int) -> Image.Image:
    """Gira la foto `degrees` grados en sentido horario (0, 90, 180 o 270); con 90, el lado
    izquierdo queda arriba."""
    if degrees not in ROTATIONS:
        raise ValueError(f"El giro debe ser 0, 90, 180 o 270, no {degrees}")
    method = ROTATIONS[degrees]
    return image if method is None else image.transpose(method)


def process(image: Image.Image, corners: Corners, degrees: int = 0) -> Image.Image:
    """Endereza la foto al marco y después la gira."""
    return rotate(rectify(image.convert("RGB"), corners), degrees)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("input")
    parser.add_argument("output")
    parser.add_argument("--corners", default=os.getenv("RECTIFY_CORNERS", ""))
    parser.add_argument(
        "--rotate",
        type=int,
        default=int(os.getenv("RECTIFY_ROTATE", "0") or 0),
        help="grados en sentido horario después de enderezar: 0, 90, 180 o 270",
    )
    args = parser.parse_args()
    if not args.corners.strip():
        print("[ERROR] Faltan los vértices (--corners o RECTIFY_CORNERS)", file=sys.stderr)
        return 2
    corners = parse_corners(args.corners)
    with Image.open(args.input) as image:
        result = process(image, corners, args.rotate)
    result.save(args.output, quality=JPEG_QUALITY)
    print(f"[OK] Foto enderezada: {args.output} ({result.width}x{result.height})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
