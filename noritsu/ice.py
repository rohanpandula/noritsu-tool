"""ICE-style infrared dust & scratch removal (Noritsu Digital ICE/masking model).

Why this module exists (see JOURNEY.md Addendum 16):
    DefScanningEnv.xml from the LS-600 confirms the machine default TIFFs are
    produced with

        Digital_Ice_Func=1     <- infrared dust removal ON
        Digital_Masking_Func=1 <- digital masking ON
        DustSearchSw=1         <- dust search ON

    i.e. the scanner infers a defect map from the IR channel and retouches the
    RGB pixels under it before writing the TIFF. Those are per-pixel *spatial*
    operations; the per-channel tone LUT that calibrate.py learns cannot
    represent them, which is the ~6% NCC floor left after geometry + tone.

Physical model:
    C-41 dyes are essentially transparent to near-infrared, so the IR channel
    of a negative scan records the film base only. Dust, hairs, scratches and
    fingerprints sit on the film surface and are opaque to IR: they *block*
    IR light, so in linear transmittance space dust reads DARK in IR, or
    equivalently BRIGHT in IR density (D = -log10 T). Detection is therefore:

        score = D_ir - blur(D_ir)      (local excess IR density)
        mask  = connected components of (score > threshold)

    The masking step replaces the masked pixels with an inpainting estimate
    from surrounding clean pixels (cv2.inpaint), optionally blended by the
    defect strength (soft mask) to mimic Noritsu's gradual correction.

Conventions (same as the rest of noritsu.*):
    - images are float32 in [0,1], RGB channel order;
    - IR input is linear transmittance of the IR channel in [0,1];
    - cv2 is imported lazily.
"""
import numpy as np

EPS = 1e-4


def _cv2():
    try:
        import cv2
        return cv2
    except ImportError as e:  # pragma: no cover
        raise ImportError(
            "noritsu.ice requires OpenCV (pip install opencv-python)") from e


def ir_density(ir, eps=EPS):
    """IR transmittance [0,1] -> IR density. Dust is bright here."""
    return -np.log10(np.clip(np.asarray(ir, dtype=np.float32), eps, None))


def detect_dust(
    ir,
    threshold=0.10,
    blur_sigma=20.0,
    min_area=2,
    max_area_frac=0.01,
    dilate=1,
    return_score=False,
):
    """Detect dust/scratches from a linear IR channel.

    Args:
        ir: (H,W) float32 in [0,1] — linear IR transmittance (dust = dark).
        threshold: excess IR density over local background to call dust.
            0.10 == transmittance ratio 0.79 (the 0.80 ratio validated on real
            Coolscan RGBI data in digital-ice-2026/bench/compare-4way-real.py).
        blur_sigma: sigma of the Gaussian that estimates the smooth IR
            background (film base). Larger tolerates longer scratches.
        min_area / max_area_frac: connected-component size gates in pixels /
            fraction of frame (rejects grain specks and film-edge blobs).
        dilate: mask dilation iterations (grow mask over defect penumbra).
        return_score: also return the excess-density score map.

    Returns:
        mask: bool (H,W) dust mask. (mask, score) if return_score.
    """
    cv2 = _cv2()
    ir = np.asarray(ir, dtype=np.float32)
    if ir.ndim == 3:
        ir = ir[..., -1] if ir.shape[-1] >= 4 else ir.mean(axis=-1)

    d = ir_density(ir)
    bg = cv2.GaussianBlur(d, (0, 0), blur_sigma)
    score = d - bg
    raw = (score > threshold).astype(np.uint8)

    n, labels, stats, _ = cv2.connectedComponentsWithStats(raw, connectivity=8)
    max_area = max(64, int(max_area_frac * ir.size))
    mask = np.zeros_like(raw)
    for i in range(1, n):
        area = stats[i, cv2.CC_STAT_AREA]
        if min_area <= area <= max_area:
            mask[labels == i] = 1

    if dilate > 0:
        mask = cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=dilate)

    mask = mask.astype(bool)
    return (mask, score) if return_score else mask


def inpaint_pixels(rgb, mask, method="telea", radius=4):
    """Inpaint masked pixels from surrounding clean pixels.

    method: 'telea' (fast marching, good for small defects, default) or
            'navier' (Navier-Stokes diffusion, smoother on edges).
    Runs in float32 to preserve scanner precision (falls back to uint8 only
    if the OpenCV build rejects float inpainting).
    """
    cv2 = _cv2()
    flags = cv2.INPAINT_TELEA if method == "telea" else cv2.INPAINT_NS
    mask_u8 = np.ascontiguousarray(mask > 0).astype(np.uint8)
    if not mask_u8.any():
        return np.ascontiguousarray(rgb, dtype=np.float32)
    rgb = np.ascontiguousarray(np.clip(rgb, 0.0, 1.0), dtype=np.float32)
    # cv2.inpaint accepts 32-bit float only for single-channel images
    # (3-channel is limited to 8-bit), so inpaint each channel as float32:
    # full precision, no quantization.
    if rgb.ndim == 2:
        return cv2.inpaint(rgb, mask_u8, radius, flags).astype(np.float32)
    out = np.stack(
        [cv2.inpaint(rgb[..., c], mask_u8, radius, flags) for c in range(rgb.shape[-1])],
        axis=-1)
    return out.astype(np.float32)


def remove_dust(
    rgb,
    ir,
    threshold=0.10,
    method="telea",
    radius=4,
    soft=False,
    soft_scale=0.35,
    mask=None,
    return_mask=False,
    **detect_kwargs,
):
    """Combined ICE pass: IR dust detection + masking/inpainting.

    Args:
        rgb: (H,W,3) float32 [0,1] linear scan.
        ir:  (H,W) float32 [0,1] linear IR transmittance of the same scan.
        threshold/method/radius: see detect_dust / inpaint_pixels.
        soft: blend original with inpainted pixels weighted by defect
            strength (mimics Noritsu's gradual masking instead of a hard
            replace). Full correction is reached ~threshold+soft_scale.
        mask: precomputed dust mask (skips detection).
        return_mask: also return the mask.

    Returns:
        cleaned RGB (cleaned, mask if return_mask).
    """
    rgb = np.ascontiguousarray(rgb, dtype=np.float32)
    score = None
    if mask is None:
        mask, score = detect_dust(ir, threshold=threshold, return_score=True,
                                  **detect_kwargs)
    mask = np.asarray(mask, dtype=bool)
    if not mask.any():
        return (rgb, mask) if return_mask else rgb

    cleaned = inpaint_pixels(rgb, mask, method=method, radius=radius)

    if soft:
        if score is None:
            _, score = detect_dust(ir, threshold=threshold, return_score=True,
                                   **detect_kwargs)
        w = np.clip((score - threshold) / max(soft_scale, 1e-6), 0.0, 1.0)
        w = np.where(mask, w, 0.0)[..., None].astype(np.float32)
        cleaned = rgb * (1.0 - w) + cleaned * w

    cleaned = np.clip(cleaned, 0.0, 1.0).astype(np.float32)
    return (cleaned, mask) if return_mask else cleaned


# ---------------------------------------------------------------------------
# Cross-scanner emulation: Noritsu ICE behaviour on other scanners' IR data
# (e.g. Nikon Coolscan 5000 / Scan Studio 4-channel RGBI TIFFs).
# ---------------------------------------------------------------------------

def load_rgbi(path):
    """Load a 4-channel (RGB+IR) scanner TIFF as float32 (H,W,4) in [0,1]."""
    import tifffile
    arr = tifffile.imread(str(path))
    if arr.ndim != 3 or arr.shape[-1] != 4:
        raise ValueError(
            f"{path}: expected an RGBI image with 4 channels, got shape {arr.shape}")
    maxv = np.iinfo(arr.dtype).max if arr.dtype in (np.uint8, np.uint16) else 1.0
    return np.clip(arr.astype(np.float32) / maxv, 0, 1)


def clean_scan(source, threshold=0.10, return_mask=True, **kwargs):
    """Noritsu-style ICE pass on a 4-channel scan (Coolscan RGBI emulation).

    source: path to an RGBI TIFF or an (H,W,4) float/uint array.
    Returns cleaned RGB (+ mask when return_mask).
    """
    rgbi = load_rgbi(source) if isinstance(source, (str,)) else np.asarray(source)
    if rgbi.shape[-1] != 4:
        raise ValueError("clean_scan expects RGB+IR input with 4 channels")
    if rgbi.dtype != np.float32 or rgbi.max() > 1.5:
        maxv = 65535.0 if rgbi.dtype == np.uint16 else 255.0
        rgbi = np.clip(rgbi.astype(np.float32) / maxv, 0, 1)
    return remove_dust(rgbi[..., :3], rgbi[..., 3], threshold=threshold,
                       return_mask=return_mask, **kwargs)


def noritsu_render_rgbi(rgbi, ice=True, ice_threshold=0.10, **pipeline_kwargs):
    """Full Noritsu pipeline on a Coolscan RGBI capture: ICE then invert/render.

    Mirrors what the LS-600 does internally (dust search + masking on the way
    out) but using the Coolscan's IR channel. Extra kwargs go to
    pipeline.process_negative.
    """
    from . import pipeline
    rgbi = np.asarray(rgbi, dtype=np.float32)
    rgb = rgbi[..., :3]
    if ice:
        rgb = remove_dust(rgb, rgbi[..., 3], threshold=ice_threshold)
    return pipeline.process_negative(rgb, **pipeline_kwargs)


def main(argv=None):
    import argparse

    from . import io_util

    ap = argparse.ArgumentParser(
        prog="noritsu-ice",
        description="IR dust removal (Noritsu ICE/masking model) for RGBI scans.")
    ap.add_argument("input", help="4-channel RGB+IR TIFF (e.g. Coolscan scan)")
    ap.add_argument("-o", "--output", required=True, help="cleaned RGB output")
    ap.add_argument("--threshold", type=float, default=0.10,
                    help="excess IR density for dust (default 0.10)")
    ap.add_argument("--method", choices=("telea", "navier"), default="telea")
    ap.add_argument("--radius", type=int, default=4)
    ap.add_argument("--soft", action="store_true",
                    help="blend by defect strength instead of hard replace")
    ap.add_argument("--mask-out", help="optional: save dust mask preview")
    ap.add_argument("--render", action="store_true",
                    help="also run the full Noritsu invert/render after ICE")
    args = ap.parse_args(argv)

    rgbi = load_rgbi(args.input)
    cleaned, mask = remove_dust(rgbi[..., :3], rgbi[..., 3],
                                threshold=args.threshold, method=args.method,
                                radius=args.radius, soft=args.soft,
                                return_mask=True)
    frac = 100.0 * mask.mean()
    print(f"dust mask: {int(mask.sum())} px ({frac:.2f}% of frame)")
    if args.render:
        from . import pipeline
        out, meta, wb = pipeline.process_negative(cleaned)
        io_util.save_image(args.output, out)
    else:
        io_util.save_image(args.output, cleaned)
    if args.mask_out:
        io_util.save_image(args.mask_out, mask.astype(np.float32), bits=8)
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
