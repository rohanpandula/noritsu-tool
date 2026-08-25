#!/usr/bin/env python3
"""Tests for noritsu.ice: IR dust detection + masking on synthetic data.

Self-contained; needs numpy + opencv (+ tifffile for the RGBI loader test).
"""
import numpy as np
import tempfile
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent))
from noritsu import ice


def make_rgbi(w=160, h=120, seed=3):
    """Synthetic linear RGBI scan: smooth scene, clean IR base, a few defects."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    rgb = 0.25 + 0.5 * np.stack(
        [xx / w, yy / h, 0.5 + 0.5 * np.sin(2 * np.pi * xx / w)], axis=-1)
    ir = np.full((h, w), 0.92, dtype=np.float32)  # clean film base in IR

    # dust specks: opaque to IR -> dark IR spots; also disturb RGB slightly
    specks = [(30, 40, 2), (80, 100, 3), (60, 20, 1), (110, 140, 4)]
    mask_gt = np.zeros((h, w), dtype=bool)
    for cy, cx, r in specks:
        y0, y1 = max(cy - r, 0), min(cy + r + 1, h)
        x0, x1 = max(cx - r, 0), min(cx + r + 1, w)
        ir[y0:y1, x0:x1] *= 0.35  # blocks IR light
        mask_gt[y0:y1, x0:x1] = True
    rgb = np.clip(rgb * (1 - 0.3 * mask_gt[..., None]) +
                  rng.normal(0, 0.005, rgb.shape).astype(np.float32), 0, 1)
    return rgb.astype(np.float32), ir.astype(np.float32), mask_gt


def test_ir_density():
    ir = np.array([1.0, 0.1, 0.01], dtype=np.float32)
    d = ice.ir_density(ir)
    assert d[0] == 0.0 and d[1] > 0 and d[2] > d[1]
    print("ir_density OK")


def test_detect_dust():
    rgb, ir, gt = make_rgbi()
    mask, score = ice.detect_dust(ir, threshold=0.10, return_score=True)
    # every ground-truth speck must be detected (dilated mask covers penumbra)
    assert mask.sum() > 0, "no dust detected"
    covered = (mask & gt).sum()
    assert covered >= 0.8 * gt.sum(), f"missed dust: {covered}/{gt.sum()}"
    # detection must be far more precise than random on clean areas
    false_rate = (mask & ~gt).sum() / max((~gt).sum(), 1)
    assert false_rate < 0.05, f"false-positive rate {false_rate:.3f}"
    print(f"detect_dust OK ({int(mask.sum())} px flagged)")


def test_remove_dust():
    rgb, ir, gt = make_rgbi()
    cleaned, mask = ice.remove_dust(rgb, ir, return_mask=True)
    assert mask.any()
    # masked pixels should move substantially; clean pixels untouched
    delta = np.abs(cleaned - rgb).max(axis=-1)
    assert delta[mask].mean() > 0.01, "masked pixels not corrected"
    assert delta[~mask].max() == 0.0, "clean pixels were modified"
    # soft mode stays within bounds and still touches the defects
    soft = ice.remove_dust(rgb, ir, soft=True)
    assert soft.shape == rgb.shape and soft.dtype == np.float32
    assert np.abs(soft - rgb).max(axis=-1)[mask].mean() > 0.005
    # precomputed-mask path skips detection
    out2 = ice.remove_dust(rgb, ir, mask=mask)
    assert np.allclose(out2, cleaned)
    # empty-mask passthrough
    empty = np.zeros_like(mask)
    passthrough = ice.remove_dust(rgb, ir, mask=empty)
    assert np.array_equal(passthrough, rgb)
    print("remove_dust OK")


def test_load_rgbi_and_clean_scan(tmp=True):
    try:
        import tifffile
    except ImportError:
        print("load_rgbi skipped (no tifffile)")
        return
    rgb, ir, _ = make_rgbi()
    rgbi = np.concatenate([rgb, ir[..., None]], axis=-1)
    rgbi16 = np.clip(rgbi * 65535.0, 0, 65535).astype(np.uint16)
    with tempfile.TemporaryDirectory() as td:
        p = str(Path(td) / "scan_rgbi.tif")
        tifffile.imwrite(p, rgbi16)
        arr = ice.load_rgbi(p)
        assert arr.shape == rgbi.shape and arr.dtype == np.float32
        assert arr.max() <= 1.0 + 1e-4 and arr.min() >= 0.0
        assert np.allclose(arr.max(axis=(0, 1)), rgbi.max(axis=(0, 1)), atol=2e-3)
        cleaned, mask = ice.clean_scan(p)
        assert cleaned.shape == rgb.shape and mask.shape == ir.shape
    print("load_rgbi/clean_scan OK")


def test_noritsu_render_rgbi():
    from noritsu import pipeline
    rgb, ir, _ = make_rgbi(w=96, h=72)
    rgbi = np.concatenate([rgb, ir[..., None]], axis=-1)
    out, meta, wb = ice.noritsu_render_rgbi(
        rgbi, tone_contrast=1.0, tone_gamma=1.0, saturation=1.0, auto_wb=False)
    assert out.shape == rgb.shape and out.min() >= 0.0 and out.max() <= 1.0001
    assert "dmin" in meta
    print("noritsu_render_rgbi OK")


def main():
    test_ir_density()
    test_detect_dust()
    test_remove_dust()
    test_load_rgbi_and_clean_scan()
    test_noritsu_render_rgbi()
    print("ALL ICE TESTS PASS")


if __name__ == "__main__":
    main()
