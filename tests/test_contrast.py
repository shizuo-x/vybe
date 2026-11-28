"""Contrast gate for every VYBE theme.

Run: python -m pytest tests/test_contrast.py -q

A palette that fails here must not ship. The failure this prevents is real: an
earlier build used rgba(0,0,0,0.42) secondary text on the green fill and measured
2.83:1 -- unreadable, and invisible to a visual check.
"""

import os
import re
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CSS = os.path.join(ROOT, "src", "static", "style.css")


def _lum(hexcolor):
    h = hexcolor.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = (int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))

    def f(v):
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = f(r), f(g), f(b)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def ratio(fg, bg):
    a, b = _lum(fg), _lum(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def parse_themes():
    """Pull --paper/--accent/--ink/--ink-quiet out of each [data-theme] block."""
    with open(CSS, encoding="utf-8") as fh:
        css = fh.read()

    themes = {}
    for m in re.finditer(r'\[data-theme="([a-z]+)"\]\s*\{(.*?)\}', css, re.S):
        name, body = m.group(1), m.group(2)
        vals = dict(re.findall(r"--([a-z-]+):\s*(#[0-9A-Fa-f]{3,8})", body))
        if {"paper", "accent", "ink", "ink-quiet"} <= set(vals):
            themes[name] = vals
    return themes


THEMES = parse_themes()


def test_all_five_themes_present():
    assert set(THEMES) == {"sage", "lilac", "butter", "blush", "slate"}, THEMES.keys()


@pytest.mark.parametrize("name", sorted(THEMES))
def test_body_text_on_paper(name):
    """Body ink must clear WCAG AA on the page background."""
    t = THEMES[name]
    r = ratio(t["ink"], t["paper"])
    assert r >= 4.5, f"{name}: ink on paper is {r:.2f}:1 (need 4.5)"


@pytest.mark.parametrize("name", sorted(THEMES))
def test_secondary_text_on_paper(name):
    """Timestamps/artists on the page background: AA for normal text."""
    t = THEMES[name]
    r = ratio(t["ink-quiet"], t["paper"])
    assert r >= 4.5, f"{name}: quiet ink on paper is {r:.2f}:1 (need 4.5)"


@pytest.mark.parametrize("name", sorted(THEMES))
def test_secondary_text_on_accent(name):
    """Secondary text also sits on the progress fill -- this is the pair that
    broke in an earlier build, so it gets its own assertion."""
    t = THEMES[name]
    r = ratio(t["ink-quiet"], t["accent"])
    assert r >= 4.5, f"{name}: quiet ink on accent fill is {r:.2f}:1 (need 4.5)"


@pytest.mark.parametrize("name", sorted(THEMES))
def test_body_text_on_accent(name):
    t = THEMES[name]
    r = ratio(t["ink"], t["accent"])
    assert r >= 7.0, f"{name}: ink on accent fill is {r:.2f}:1 (need 7.0 AAA)"


@pytest.mark.parametrize("name", sorted(THEMES))
def test_accent_is_distinct_from_paper(name):
    """The fill has to be visible against the page, but stay pastel (low contrast
    is fine here -- this is a surface, not text)."""
    t = THEMES[name]
    r = ratio(t["accent"], t["paper"])
    assert 1.05 <= r <= 2.2, f"{name}: accent/paper ratio {r:.2f} outside 1.05-2.2"


@pytest.mark.parametrize("name", sorted(THEMES))
def test_accent_is_pastel(name):
    """Pastel = high lightness, low saturation. Guard the brief."""
    h = THEMES[name]["accent"].lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    mx, mn = max(r, g, b), min(r, g, b)
    light = (mx + mn) / 2
    sat = 0.0 if mx == mn else (mx - mn) / (2.0 - mx - mn if light > 0.5 else mx + mn)
    assert light >= 0.72, f"{name}: accent lightness {light:.2f} too dark for pastel"
    assert sat <= 0.55, f"{name}: accent saturation {sat:.2f} too vivid for pastel"
