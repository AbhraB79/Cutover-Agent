"""Colour checks for tests/test_theme.py (pure, standard library only).

- contrast(): WCAG 2.x contrast ratio (4.5:1 = AA for normal text).
- delta_e(): colour difference in OKLab x 100, the unit the dataviz validator uses
  (>= 15 normal vision, >= 8 for colour-blind simulation between neighbours).
- simulate(): Machado et al. (2009) full-severity protanopia / deuteranopia / tritanopia,
  applied in linear RGB: how a colour looks to a colour-blind viewer.
"""

from __future__ import annotations

import math

CVD = {
    "protan": ((0.152286, 1.052583, -0.204868), (0.114503, 0.786281, 0.099216), (-0.003882, -0.048116, 1.051998)),
    "deutan": ((0.367322, 0.860646, -0.227968), (0.280085, 0.672501, 0.047413), (-0.011820, 0.042940, 0.968881)),
    "tritan": ((1.255528, -0.076749, -0.178779), (-0.078411, 0.930809, 0.147602), (0.004733, 0.691367, 0.303900)),
}


def _linear(hex_colour: str) -> list[float]:
    h = hex_colour.lstrip("#")
    out = []
    for i in (0, 2, 4):
        c = int(h[i:i + 2], 16) / 255
        out.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
    return out


def luminance(hex_colour: str) -> float:
    r, g, b = _linear(hex_colour)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def simulate(rgb_linear: list[float], kind: str | None) -> list[float]:
    if kind is None:
        return rgb_linear
    m = CVD[kind]
    return [min(1.0, max(0.0, sum(m[i][j] * rgb_linear[j] for j in range(3)))) for i in range(3)]


def _oklab(rgb_linear: list[float]) -> tuple[float, float, float]:
    r, g, b = rgb_linear
    l_ = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m_ = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s_ = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
            1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
            0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_)


def delta_e(a: str, b: str, kind: str | None = None) -> float:
    return 100 * math.dist(_oklab(simulate(_linear(a), kind)), _oklab(simulate(_linear(b), kind)))
