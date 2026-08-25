"""Auto-parameter selection and calibration workflows for cross-scanner usage.

Three capabilities:
1. Estimate negative density from a linear scan → classify as thin/normal/dense.
2. Suggest optimal CLI args (--gamma, --dmax-pct, --contrast, --sat) based on
   the density estimate and a preferred look.
3. Calibrate from Negative Lab Pro (NLP) output: wrap calibrate.py so that the
   user can scan a frame on a Coolscan, export the NLP "Noritsu" rendering, and
   fit a per-channel LUT that makes noritsu-tool match NLP's reference.

Reference (Addendum 17 of JOURNEY.md):
    Thin negatives:  --gamma 0.7-0.8  --dmax-pct 98.0  --contrast 1.05-1.15  --sat 1.1-1.2
    Dense negatives: --gamma 1.0      --dmax-pct 99.5
    Normal:          --gamma 0.98     --dmax-pct 99.8  --contrast 1.05      --sat 1.0
"""
import numpy as np

from . import invert, io_util

# ---------------------------------------------------------------------------
# Density estimation from a linear scan
# ---------------------------------------------------------------------------

# Density range thresholds (log10 transmittance range after mask removal).
# These are empirical bounds on the scene's useful density range:
#   thin (underexposed neg):  compressed range, ~0.6-0.9
#   normal:                   ~0.9-1.5
#   dense (overexposed neg):  ~1.5+
THIN_DMAX = 0.9       # density range below this = thin negative
DENSE_DMIN = 1.5      # density range above this = dense negative


def estimate_neg_density(linear, dmin_pct=0.5, dmax_pct=99.5):
    """Analyse a linear scan and return a density-estimate dict.

    Args:
        linear: (H,W,3) float32 linear transmittance in [0,1].
        dmin_pct: percentile for Dmin estimation (default 0.5).
        dmax_pct: percentile for Dmax estimation (default 99.5).

    Returns:
        dict with keys:
            density_range: float, mean per-channel Dmax-Dmin.
            dmin: (3,) float32.
            dmax: (3,) float32.
            classification: str, 'thin', 'normal', or 'dense'.
            thin_score: 0..1, how thin the negative feels (0=thick, 1=very thin).
            details: dict with per-channel ranges, border Dmin if available.
    """
    density = invert.to_density(linear)

    # Try border-based Dmin first (most reliable)
    border_dmin = invert.estimate_dmin_border(density, frac=0.03)
    if border_dmin is not None:
        dmin = border_dmin
    else:
        mask = invert.film_valid_mask(linear)
        dmin = invert.estimate_dmin(density, dmin_pct, mask)

    mask_dmax = invert.film_valid_mask(linear, black_th=0.0005)
    dmax = invert.estimate_dmax(density, dmax_pct, mask_dmax)

    rng = dmax - dmin
    mean_range = float(rng.mean())

    # Classification
    if mean_range < THIN_DMAX:
        classification = "thin"
    elif mean_range > DENSE_DMIN:
        classification = "dense"
    else:
        classification = "normal"

    # Thin_score: 0 = very dense, 1 = very thin
    thin_score = np.clip(1.0 - (mean_range - 0.4) / 1.6, 0.0, 1.0)

    # Additional statistics: histogram spread (contrast proxy)
    flat = density.reshape(-1, 3)
    # Mean per-channel standard deviation in the density-normalized range
    normed = (flat - dmin[None, :]) / np.maximum(rng[None, :], 0.05)
    normed = np.clip(normed, 0.0, 1.0)
    ch_stds = [float(normed[:, c].std()) for c in range(3)]
    mean_spread = float(np.mean(ch_stds))

    return {
        "density_range": mean_range,
        "dmin": dmin,
        "dmax": dmax,
        "classification": classification,
        "thin_score": float(thin_score),
        "details": {
            "per_channel_ranges": [float(rng[c]) for c in range(3)],
            "histogram_spread": mean_spread,
            "border_dmin_available": border_dmin is not None,
        },
    }


# ---------------------------------------------------------------------------
# Parameter suggestion
# ---------------------------------------------------------------------------

# Look presets: each defines a base parameter set that is then modulated by
# the density classification.
_LOOK_PRESETS = {
    "balanced": {
        "label": "Balanced (default Noritsu character)",
        "contrast": 1.05,
        "sat": 1.0,
        "toe": 0.02,
        "gamma_offset": 0.0,        # added to classification base
        "dmax_pct_offset": 0.0,     # added to classification base
    },
    "punchy": {
        "label": "Punchy (more contrast, higher saturation)",
        "contrast": 1.15,
        "sat": 1.2,
        "toe": 0.01,
        "gamma_offset": -0.05,      # slightly lower gamma for more pop
        "dmax_pct_offset": 0.0,
    },
    "soft": {
        "label": "Soft (lifted shadows, gentle color)",
        "contrast": 0.95,
        "sat": 0.9,
        "toe": 0.04,
        "gamma_offset": 0.05,
        "dmax_pct_offset": -0.5,
    },
}

# Classification base params. These are the starting point; look presets
# modulate them.
_CLASS_BASE = {
    "thin": {
        "gamma": 0.75,
        "dmax_pct": 98.0,
        "description": "Thin/underexposed negative: low gamma + narrow Dmax",
    },
    "normal": {
        "gamma": 0.98,
        "dmax_pct": 99.5,
        "description": "Normal negative: standard parameters",
    },
    "dense": {
        "gamma": 1.0,
        "dmax_pct": 99.8,
        "description": "Dense/overexposed negative: higher gamma + wider Dmax",
    },
}


def suggest_params(density_estimate, preferred_look="balanced"):
    """Suggest optimal CLI arguments based on density estimate.

    Args:
        density_estimate: dict from estimate_neg_density().
        preferred_look: str key into _LOOK_PRESETS, or a dict with keys
            {'contrast', 'sat', 'toe', 'gamma_offset', 'dmax_pct_offset'}.

    Returns:
        dict with recommended CLI args, plus a description and confidence:
            gamma, dmax_pct, contrast, sat, toe, no_auto_wb (bool),
            classification, description, confidence (float 0..1),
            cli_args (list of str for direct use with argparse),
            cli_preview (list of str including --preview).
    """
    classification = density_estimate["classification"]
    thin_score = density_estimate["thin_score"]

    if isinstance(preferred_look, str):
        preset = _LOOK_PRESETS.get(preferred_look, _LOOK_PRESETS["balanced"])
    else:
        preset = preferred_look

    cb = _CLASS_BASE[classification]

    gamma = cb["gamma"] + preset["gamma_offset"]
    dmax_pct = cb["dmax_pct"] + preset["dmax_pct_offset"]
    contrast = preset["contrast"]
    sat = preset["sat"]
    toe = preset["toe"]

    # Refine gamma within the class: for thin negatives, interpolate gamma
    # smoothly based on thin_score so a barely-thin frame gets ~0.85 and a
    # very-thin one gets ~0.70.
    if classification == "thin":
        gamma = 0.70 + (1.0 - thin_score) * 0.20  # 0.70 (very thin) → 0.90 (barely thin)
        # Also reduce contrast slightly for very thin frames to avoid clipping
        if thin_score > 0.7:
            contrast *= 0.95
    elif classification == "dense":
        # Dense: gamma 1.0-1.15 depending on how dense
        dense_score = 1.0 - thin_score  # high = very dense
        gamma = 1.0 + dense_score * 0.15
        # Higher sat helps dense negatives maintain punch
        sat *= 1.0 + dense_score * 0.1

    gamma = round(gamma, 2)
    dmax_pct = round(dmax_pct, 1)
    contrast = round(contrast, 3)
    sat = round(sat, 2)

    # Confidence: how certain we are these params are optimal
    # Lower confidence for thin negatives (more variable) and very dense ones
    if classification == "thin":
        confidence = max(0.6, 1.0 - thin_score * 0.4)
    elif classification == "dense":
        dense_score = 1.0 - thin_score
        confidence = max(0.65, 1.0 - dense_score * 0.3)
    else:
        confidence = 0.85

    cli = [
        f"--gamma {gamma}",
        f"--contrast {contrast}",
        f"--sat {sat}",
        f"--dmax-pct {dmax_pct}",
        f"--toe {toe}",
    ]

    cli_preview = cli + ["--preview"]

    return {
        "gamma": gamma,
        "dmax_pct": dmax_pct,
        "contrast": contrast,
        "saturation": sat,
        "toe": toe,
        "no_auto_wb": False,
        "classification": classification,
        "look": preset.get("label", preferred_look) if isinstance(preferred_look, str) else "custom",
        "description": cb["description"],
        "confidence": round(confidence, 3),
        "cli_args": cli,
        "cli_preview": cli_preview,
    }


def describe_params(params):
    """Return a human-readable string describing the recommended parameters."""
    lines = [
        f"Negative classification: {params['classification']}",
        f"Look preset:            {params['look']}",
        f"Confidence:             {params['confidence']:.0%}",
        "",
        "Recommended arguments:",
        f"  --gamma {params['gamma']}",
        f"  --contrast {params['contrast']}",
        f"  --sat {params['saturation']}",
        f"  --dmax-pct {params['dmax_pct']}",
        f"  --toe {params['toe']}",
        "",
        f"CLI: --gamma {params['gamma']} --contrast {params['contrast']} "
        f"--sat {params['saturation']} --dmax-pct {params['dmax_pct']} "
        f"--toe {params['toe']}",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# NLP-based calibration
# ---------------------------------------------------------------------------

def calibrate_from_nlp(coolscan_raw, nlp_output, output_npz=None):
    """Fit a calibration LUT using Negative Lab Pro output as the reference.

    Workflow:
        1. Scan a C-41 negative on the Coolscan → coolscan_raw (linear TIFF).
        2. Process the same raw in Lightroom with NLP's "Noritsu" preset → export
           as 16-bit sRGB TIFF → nlp_output.
        3. This function runs calibrate.py on the pair: the CLI's density inversion
           is fitted to NLP's rendering, turning NLP's validated approximation
           into a per-channel tone LUT that makes noritsu-tool match NLP.

    Args:
        coolscan_raw: path to the linear Coolscan TIFF.
        nlp_output: path to the NLP-exported 16-bit sRGB TIFF (the rendering
            that noritsu-tool should learn to reproduce).
        output_npz: path to save the calibration .npz. If None, derived from
            nlp_output (e.g. nlp_output.calib.npz).

    Returns:
        dict with keys: calib_path, lut_shape, ncc (float), per-channel RMS.
    """
    import os
    from . import calibrate as calibmod

    if output_npz is None:
        base = os.path.splitext(nlp_output)[0]
        output_npz = base + ".calib.npz"

    neg = io_util.load_image(coolscan_raw, linearize_srgb=False)
    tgt = io_util.load_image(nlp_output, linearize_srgb=False)

    calib = calibmod.calibrate(neg, tgt, use_border=True)
    calibmod.save_calib(calib, output_npz)

    # Compute quality metrics
    # Re-run the inversion and apply the calib to measure fit
    positive, _ = invert.invert_negative(neg, use_border=True)
    pred = calibmod.apply_calib(positive, calib)

    h = min(pred.shape[0], tgt.shape[0])
    w = min(pred.shape[1], tgt.shape[1])
    pred = pred[:h, :w]
    ref = tgt[:h, :w]

    def luma(arr):
        return 0.299 * arr[..., 0] + 0.587 * arr[..., 1] + 0.114 * arr[..., 2]

    def ncc(a, b):
        a = a.astype(np.float64)
        b = b.astype(np.float64)
        a = a - a.mean()
        b = b - b.mean()
        denom = np.sqrt((a * a).sum() * (b * b).sum())
        return float((a * b).sum() / denom) if denom > 0 else 0.0

    def rms(a, b):
        return float(np.sqrt(np.mean((a.astype(np.float64) - b.astype(np.float64))**2)) * 255.0)

    luma_ncc = ncc(luma(pred), luma(ref))
    per_channel = [rms(pred[..., c], ref[..., c]) for c in range(3)]

    return {
        "calib_path": output_npz,
        "lut_shape": calib["lut"].shape,
        "ncc": round(luma_ncc, 4),
        "rms_per_channel": [round(v, 2) for v in per_channel],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(
        prog="noritsu-autoparam",
        description="Analyse a negative scan and suggest optimal Noritsu-CLI params.")
    ap.add_argument("input", nargs="?", help="linear negative scan (TIFF/PNG/raw)")
    ap.add_argument("--look", choices=tuple(_LOOK_PRESETS.keys()), default="balanced",
                    help="preferred rendering look (default: balanced)")
    ap.add_argument("--nlp", metavar="NLP_OUTPUT",
                    help="NLP-exported TIFF: fit a calibration LUT from NLP "
                         "reference instead of just suggesting params")
    ap.add_argument("--output-npz", help="save calibration .npz (for use with --nlp)")
    ap.add_argument("--dmin-pct", type=float, default=0.5,
                    help="Dmin percentile for analysis (default 0.5)")
    ap.add_argument("--dmax-pct", type=float, default=99.5,
                    help="Dmax percentile for analysis (default 99.5)")

    args = ap.parse_args(argv)

    if args.nlp:
        if not args.input:
            print("error: --nlp requires an input scan")
            return 1
        result = calibrate_from_nlp(args.input, args.nlp, args.output_npz)
        print(f"Calibration saved: {result['calib_path']}")
        print(f"  LUT shape:  {result['lut_shape']}")
        print(f"  Luma NCC:   {result['ncc']:.4f}")
        print(f"  Per-ch RMS: R={result['rms_per_channel'][0]:.1f} "
              f"G={result['rms_per_channel'][1]:.1f} "
              f"B={result['rms_per_channel'][2]:.1f}")
        print("")
        print("Usage: python -m noritsu.cli <scan> -o <output> --calib "
              f"{result['calib_path']}")
        return 0

    if not args.input:
        # No input: just print the suggestion logic reference
        print("Noritsu Auto-Parameter Selection")
        print("=================================")
        print()
        for cls in ("thin", "normal", "dense"):
            print(f"  {cls}:")
            cb = _CLASS_BASE[cls]
            print(f"    base: --gamma {cb['gamma']} --dmax-pct {cb['dmax_pct']}")
            print(f"    {cb['description']}")
        print()
        print("Looks:")
        for name, preset in _LOOK_PRESETS.items():
            print(f"  {name}: {preset['label']}")
            print(f"    --contrast {preset['contrast']} --sat {preset['sat']} "
                  f"--toe {preset['toe']}")
        print()
        print("Usage: python -m noritsu.autoparam scan.tif")
        return 0

    img = io_util.load_image(args.input, linearize_srgb=False)
    density = estimate_neg_density(img, dmin_pct=args.dmin_pct, dmax_pct=args.dmax_pct)
    params = suggest_params(density, preferred_look=args.look)

    print(describe_params(params))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
