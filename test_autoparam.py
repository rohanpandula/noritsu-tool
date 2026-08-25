#!/usr/bin/env python3
"""Tests for noritsu.autoparam: density classification + parameter suggestion.

Self-contained; needs numpy only (calibrate_from_nlp test uses tempdir IO).
"""
import numpy as np
import tempfile
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent))
from noritsu import autoparam, io_util

# same C-41 simulation as test_roundtrip.py
DMIN = np.array([0.20, 0.35, 0.60], dtype=np.float32)


def make_scene(w=128, h=96, seed=7):
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    scene = np.stack([xx / w, yy / h,
                      0.5 + 0.5 * np.sin(4 * np.pi * xx / w)], axis=-1)
    scene = np.clip(scene + rng.normal(0, 0.02, scene.shape), 0.0, 1.0)
    return scene.astype(np.float32)


def simulate_negative(scene, density_range):
    D = DMIN[None, None, :] + density_range * scene
    return np.power(10.0, -D).astype(np.float32)


def test_classification():
    thin = autoparam.estimate_neg_density(simulate_negative(make_scene(), 0.6))
    normal = autoparam.estimate_neg_density(simulate_negative(make_scene(), 1.2))
    dense = autoparam.estimate_neg_density(simulate_negative(make_scene(), 1.8))
    assert thin["classification"] == "thin", thin["classification"]
    assert normal["classification"] == "normal", normal["classification"]
    assert dense["classification"] == "dense", dense["classification"]
    for est in (thin, normal, dense):
        assert set(est) >= {"density_range", "dmin", "dmax", "classification",
                            "thin_score", "details"}
        assert 0.0 <= est["thin_score"] <= 1.0
    assert thin["thin_score"] > dense["thin_score"]
    print("classification OK "
          f"(thin={thin['density_range']:.2f}, normal={normal['density_range']:.2f}, "
          f"dense={dense['density_range']:.2f})")


def test_suggest_params():
    est = autoparam.estimate_neg_density(simulate_negative(make_scene(), 0.6))
    for look in ("balanced", "punchy", "soft"):
        p = autoparam.suggest_params(est, preferred_look=look)
        assert p["gamma"] == round(p["gamma"], 2)
        assert p["contrast"] == round(p["contrast"], 3)
        assert p["saturation"] == round(p["saturation"], 2)
        assert 95.0 <= p["dmax_pct"] <= 100.0
        assert 0.5 <= p["confidence"] <= 1.0
        assert isinstance(p["cli_args"], list) and p["cli_args"]
        assert p["cli_preview"][-1] == "--preview"
    # custom look dict is accepted (normal-density frame: no contrast trim)
    est_normal = autoparam.estimate_neg_density(simulate_negative(make_scene(), 1.2))
    custom = {"contrast": 1.2, "sat": 1.1, "toe": 0.01,
              "gamma_offset": -0.05, "dmax_pct_offset": 0.0}
    pc = autoparam.suggest_params(est_normal, preferred_look=custom)
    assert abs(pc["contrast"] - 1.2) < 1e-6
    # thin negatives get sub-1.0 gamma per Addendum 17
    assert pc["gamma"] < 1.0
    text = autoparam.describe_params(pc)
    assert "Recommended arguments" in text and str(pc["gamma"]) in text
    print("suggest_params OK")


def test_calibrate_from_nlp():
    from noritsu import calibrate as calibmod
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        neg = simulate_negative(make_scene(), 1.2)
        ref_tif = str(td / "nlp_ref.tif")
        raw_tif = str(td / "coolscan_raw.tif")
        io_util.save_image(ref_tif, make_scene(), bits=16)
        io_util.save_image(raw_tif, neg, bits=16)
        res = autoparam.calibrate_from_nlp(
            raw_tif, ref_tif, output_npz=str(td / "out.calib.npz"))
        assert Path(res["calib_path"]).exists()
        assert res["lut_shape"] == calibmod.calibrate(
            neg, make_scene())["lut"].shape
        assert 0.0 <= res["ncc"] <= 1.0001
        assert len(res["rms_per_channel"]) == 3
    print(f"calibrate_from_nlp OK (ncc={res['ncc']})")


def main():
    test_classification()
    test_suggest_params()
    test_calibrate_from_nlp()
    print("ALL AUTOPARAM TESTS PASS")


if __name__ == "__main__":
    main()
