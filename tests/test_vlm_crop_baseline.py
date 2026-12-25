"""Regression baseline for QCAD 27.1 GUI screenshot window lookup and crops.

Ground truth measured live against QCAD 27.1 (Qt6 dark UI, 1522x1019 window,
Layer List panel open, auto-fit view of a 34x22 drawing): red markers planted
at drawing coordinates (2,20), (32,20), (17,11), (32,2), (2,2) appear at
pixel (212,270), (1117,270), (664,541), (1117,812), (212,813).

These tests pin find_qcad_window() and the re-baselined make_zoomed_crop
ui_margins to that measurement, so a future UI/theme/window change cannot
silently mis-aim the VLM verification crops.
"""
import types

import pytest
from PIL import Image, ImageDraw

from cli_anything.qcad.utils.vlm_verify_loop import make_zoomed_crop

# Measured QCAD 27.1 auto-fit ground truth (drawing units -> window pixels).
WIN_SIZE = (1522, 1019)
MEASURED_MARKERS = {
    (2.0, 20.0): (212, 270),
    (32.0, 20.0): (1117, 270),
    (17.0, 11.0): (664, 541),
    (32.0, 2.0): (1117, 812),
    (2.0, 2.0): (212, 813),
}
NEW_MARGINS = (152, 210, 345, 146)   # re-baselined for QCAD 27.1
OLD_MARGINS = (70, 100, 350, 150)    # 3.x-era defaults, known stale


def _synthetic_screenshot(path):
    """1522x1019 dark canvas with red squares at the measured marker pixels."""
    img = Image.new("RGB", WIN_SIZE, (0, 0, 0))
    draw = ImageDraw.Draw(img)
    for (px, py) in MEASURED_MARKERS.values():
        draw.rectangle((px - 7, py - 7, px + 7, py + 7), fill=(255, 0, 0))
    img.save(path)
    return path


def _red_centroid_in_crop(crop_path, crop_box):
    """Centroid of red pixels inside the crop, in crop-local coordinates."""
    import numpy as np
    arr = np.array(Image.open(crop_path).convert("RGB")).astype(int)
    red = (arr[:, :, 0] > 120) & (arr[:, :, 0] - arr[:, :, 1] > 50) & (arr[:, :, 0] - arr[:, :, 2] > 50)
    ys, xs = np.nonzero(red)
    assert len(xs) > 0, "no marker found in crop"
    return xs.mean(), ys.mean(), len(xs), (crop_box[2] - crop_box[0]) / 2, (crop_box[3] - crop_box[1]) / 2


def test_center_crop_lands_on_measured_center_marker(tmp_path):
    full = _synthetic_screenshot(str(tmp_path / "full.png"))
    out = str(tmp_path / "crop_center.png")
    make_zoomed_crop(full, (17.0, 11.0), 6.0, out, upscale=1)
    # Expected box from the re-baselined margins: (483, 360, 845, 722)
    box = (483, 360, 845, 722)
    cx, cy, n, half_w, half_h = _red_centroid_in_crop(out, box)
    # The center marker (664, 541) maps to crop-local (181, 181) == crop center.
    assert abs(cx - half_w) <= 3 and abs(cy - half_h) <= 3, (cx, cy, half_w, half_h)
    # Only the center marker fits in this crop: corner markers must be excluded.
    assert n < 400, n


def test_corner_crop_lands_on_measured_corner_marker(tmp_path):
    full = _synthetic_screenshot(str(tmp_path / "full.png"))
    out = str(tmp_path / "crop_corner.png")
    make_zoomed_crop(full, (2.0, 20.0), 4.0, out, upscale=1)
    # Expected box from the re-baselined margins: (91, 149, 332, 390)
    box = (91, 149, 332, 390)
    cx, cy, n, half_w, half_h = _red_centroid_in_crop(out, box)
    # The top-left marker (212, 270) maps to crop-local (121, 121) ~ center.
    assert abs(cx - half_w) <= 3 and abs(cy - half_h) <= 3, (cx, cy, half_w, half_h)
    assert n < 400, n


def test_new_margins_beat_3x_era_defaults(tmp_path):
    """The re-baselined margins land the marker on the crop center; the old
    3.x-era margins mis-aim it by ~70px on the same measured screenshot."""
    full = _synthetic_screenshot(str(tmp_path / "full.png"))

    out_new = str(tmp_path / "crop_new.png")
    make_zoomed_crop(full, (17.0, 11.0), 6.0, out_new, ui_margins=NEW_MARGINS, upscale=1)
    box_new = (483, 360, 845, 722)
    cx, cy, _, half_w, half_h = _red_centroid_in_crop(out_new, box_new)
    assert abs(cx - half_w) <= 2 and abs(cy - half_h) <= 2

    out_old = str(tmp_path / "crop_old.png")
    make_zoomed_crop(full, (17.0, 11.0), 6.0, out_old, ui_margins=OLD_MARGINS, upscale=1)
    # Old margins give box (426, 274, 815, 694); marker (664, 541) lands at
    # crop-local (238, 267) vs crop center (194.5, 210): ~71px off.
    box_old = (426, 274, 815, 694)
    cx, cy, _, half_w, half_h = _red_centroid_in_crop(out_old, box_old)
    assert ((cx - half_w) ** 2 + (cy - half_h) ** 2) ** 0.5 > 30


# ── find_qcad_window ──────────────────────────────────────────

def _patch_xdotool(monkeypatch, search_stdout, geometry=None):
    import cli_anything.qcad.utils.visual_verifier as vv

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["xdotool", "search"]:
            return types.SimpleNamespace(stdout=search_stdout, returncode=0)
        if cmd[:2] == ["xdotool", "getwindowgeometry"]:
            w, h = geometry[cmd[-1]]
            stdout = (f"WINDOW={cmd[-1]}\nX=0\nY=0\n"
                      f"WIDTH={w}\nHEIGHT={h}\nSCREEN=0\n")
            return types.SimpleNamespace(stdout=stdout, returncode=0)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(vv.subprocess, "run", fake_run)


def test_find_qcad_window_single_match(monkeypatch):
    import cli_anything.qcad.utils.visual_verifier as vv
    _patch_xdotool(monkeypatch, "113246233\n")
    assert vv.find_qcad_window() == "113246233"


def test_find_qcad_window_picks_largest(monkeypatch):
    """Main window (1522x1019) must win over a transient dialog (627x416)
    and a tiny helper window — not the 'last match' of the old name search."""
    import cli_anything.qcad.utils.visual_verifier as vv
    _patch_xdotool(monkeypatch, "111\n222\n333\n",
                   geometry={"111": (627, 416), "222": (1522, 1019), "333": (200, 100)})
    assert vv.find_qcad_window() == "222"


def test_find_qcad_window_none(monkeypatch):
    import cli_anything.qcad.utils.visual_verifier as vv
    _patch_xdotool(monkeypatch, "")
    assert vv.find_qcad_window() is None