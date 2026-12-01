r"""
Remove noise from a DSM (e.g. drone flew into a cloud) and fill it from DSMs of
other dates.

  1. Find the noisy areas: scan the DSM for pixels above --zmax (or use --bbox).
     Flagged areas are grouped into windows with a --margin around them.
  2. In each window, mask pixels above --zmax and, if --dtm is given, pixels more
     than --chm-max metres above the ground. Small gaps between noisy pixels are
     closed (--close) and the mask is grown by --buffer metres.
  3. Reference surface = mean of the --refs DSMs (other dates), resampled to the
     DSM grid (bilinear).
  4. Bias = DSM - reference, measured outside the mask, smoothed (--bias-sigma)
     and interpolated into the mask. Accounts for canopy change and vertical
     offsets between flights. Disable with --no-bias.
  5. Masked pixels = reference + bias. All other pixels keep their original value.
  6. Write a Cloud-Optimized GeoTIFF of the whole DSM, and a mask GeoTIFF
     (1 = filled) covering the windows. Exclude filled pixels from change
     analyses: they are not a measurement of that date.

Usage:
    python fill_dsm_noise.py DSM --zmax 410 --refs REF_DSM [REF_DSM ...]

Example (Windows cmd, ^ = line continuation):
    python fill_dsm_noise.py ^
      "20260730_sblgeante_l2\20260730_sblgeante_l2_dsm.cog.tif" ^
      --refs "20260629_sblgeante_l2\20260629_sblgeante_l2_dsm.cog.tif" ^
             "20260828_sblgeante_l2\20260828_sblgeante_l2_dsm.cog.tif" ^
      --dtm "20260730_sblgeante_l2\20260730_sblgeante_l2_dtm.cog.tif" ^
      --zmax 410 --chm-max 40 --buffer 1.5 ^
      --quicklook

Pick --zmax just above the highest real canopy: check the maximum of the DSMs
of the other dates (gdalinfo -stats), or the highest DTM value + tallest tree.

Requires GDAL (>= 3.1), numpy, scipy, and matplotlib for --quicklook, e.g.:
    conda create -n dsm -c conda-forge gdal numpy scipy matplotlib
or the Python shipped with QGIS (python-qgis.bat).
"""
import argparse
import os
import shutil
import sys
import tempfile

import numpy as np
from osgeo import gdal
from scipy import ndimage as ndi

gdal.UseExceptions()
gdal.SetConfigOption("GDAL_CACHEMAX", "2048")
TILE = 512  # pixels, tile size of the detection scan


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dsm", help="DSM to clean")
    ap.add_argument("--refs", nargs="+", required=True,
                    help="DSMs of other dates used to fill (e.g. previous and next flights)")
    ap.add_argument("--zmax", type=float, required=True,
                    help="elevation (m) above which a pixel is noise")
    ap.add_argument("--dtm", help="DTM of the same date: also mask pixels more than "
                                  "--chm-max metres above the ground")
    ap.add_argument("--chm-max", type=float, default=40.0,
                    help="max height above ground (m), used with --dtm (default 40)")
    ap.add_argument("--buffer", type=float, default=1.5,
                    help="grow the mask by this distance (m) to catch noise edges (default 1.5)")
    ap.add_argument("--close", type=float, default=0.5,
                    help="close gaps up to about this size (m) between noisy pixels (default 0.5)")
    ap.add_argument("--margin", type=float, default=50.0,
                    help="margin (m) around the noisy areas, used to measure the bias (default 50)")
    ap.add_argument("--bias-sigma", type=float, default=2.0,
                    help="smoothing (m) of the bias surface (default 2)")
    ap.add_argument("--no-bias", action="store_true",
                    help="fill with the reference surface only, no bias correction")
    ap.add_argument("--bbox", nargs=4, type=float, metavar=("XMIN", "YMIN", "XMAX", "YMAX"),
                    help="process only this area (DSM CRS) instead of scanning the whole DSM")
    ap.add_argument("--out", help="output COG (default: <dsm>_clean.cog.tif)")
    ap.add_argument("--mask-out", help="output mask (default: <dsm>_fillmask.tif)")
    ap.add_argument("--quicklook", action="store_true",
                    help="save a before/after PNG of each window next to the output")
    ap.add_argument("--keep-temp", action="store_true", help="keep the temporary patch files")
    return ap.parse_args()


def stem(path):
    base = os.path.basename(path)
    for ext in (".cog.tif", ".tif", ".tiff"):
        if base.lower().endswith(ext):
            return base[: -len(ext)]
    return os.path.splitext(base)[0]


def to_float(a, nodata):
    a = a.astype(np.float32)
    if nodata is not None:
        a[a == nodata] = np.nan
    return a


def scan(band, nodata, zmax, X, Y):
    """Count pixels above zmax per TILE x TILE tile."""
    nx, ny = -(-X // TILE), -(-Y // TILE)
    counts = np.zeros((ny, nx), np.int64)
    for ty in range(ny):
        y0 = ty * TILE
        h = min(TILE, Y - y0)
        a = to_float(band.ReadAsArray(0, y0, X, h), nodata)
        hit = np.zeros((h, nx * TILE), bool)
        hit[:, :X] = a > zmax
        counts[ty] = hit.reshape(h, nx, TILE).sum(axis=(0, 2))
        if ty % 20 == 0 or ty == ny - 1:
            print(f"  scan {100 * (ty + 1) / ny:5.1f}%", flush=True)
    return counts


def find_windows(counts, px, margin, X, Y):
    """Group flagged tiles into windows (col0, row0, width, height)."""
    pad = int(np.ceil(margin / (TILE * px)))
    flagged = ndi.binary_dilation(counts > 0, iterations=pad) if pad else counts > 0
    labels, n = ndi.label(flagged, structure=np.ones((3, 3)))
    wins = []
    for sl in ndi.find_objects(labels):
        r0, r1 = sl[0].start * TILE, min(sl[0].stop * TILE, Y)
        c0, c1 = sl[1].start * TILE, min(sl[1].stop * TILE, X)
        wins.append((c0, r0, c1 - c0, r1 - r0))
    return wins


def bbox_window(bbox, gt, X, Y):
    xmin, ymin, xmax, ymax = bbox
    c0 = max(0, int(np.floor((xmin - gt[0]) / gt[1])))
    c1 = min(X, int(np.ceil((xmax - gt[0]) / gt[1])))
    r0 = max(0, int(np.floor((ymax - gt[3]) / gt[5])))
    r1 = min(Y, int(np.ceil((ymin - gt[3]) / gt[5])))
    if c1 <= c0 or r1 <= r0:
        sys.exit("--bbox does not overlap the DSM")
    return (c0, r0, c1 - c0, r1 - r0)


def warp_to(src_path, bounds, W, H, srs):
    src = gdal.Open(src_path)
    snd = src.GetRasterBand(1).GetNoDataValue()
    o = gdal.Warp("", src, format="MEM", outputBounds=bounds, width=W, height=H,
                  dstSRS=srs, resampleAlg="bilinear", srcNodata=snd, dstNodata=-9999,
                  outputType=gdal.GDT_Float32)
    a = to_float(o.GetRasterBand(1).ReadAsArray(), -9999)
    return a


def disk(r):
    yy, xx = np.ogrid[-r:r + 1, -r:r + 1]
    return (xx ** 2 + yy ** 2) <= r * r


def bias_surface(dsm, ref, mask, px, sigma_m):
    """DSM - ref outside the mask, smoothed and interpolated into the mask."""
    H, W = dsm.shape
    k = max(1, int(round(0.7 / px)))  # work at ~0.7 m
    Hc, Wc = -(-H // k), -(-W // k)
    D = dsm - ref
    D[mask] = np.nan
    Dp = np.full((Hc * k, Wc * k), np.nan, np.float32)
    Dp[:H, :W] = D
    with np.errstate(all="ignore"):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            Dc = np.nanmedian(Dp.reshape(Hc, k, Wc, k), axis=(1, 3))
    valid = np.isfinite(Dc)
    if not valid.any():
        print("  no valid DSM - ref pixels around the mask: bias set to 0")
        return np.zeros_like(dsm), (np.nan,) * 3
    s = sigma_m / (px * k)
    num = ndi.gaussian_filter(np.where(valid, Dc, 0), s)
    den = ndi.gaussian_filter(valid.astype(np.float64), s)
    Ds = np.where(valid, num / np.maximum(den, 1e-6), np.nan).astype(np.float32)
    ring = Ds[ndi.binary_dilation(~valid, iterations=max(1, int(5 / (px * k)))) & valid]
    mem = gdal.GetDriverByName("MEM").Create("", Wc, Hc, 1, gdal.GDT_Float32)
    b = mem.GetRasterBand(1)
    b.SetNoDataValue(-9999)
    b.WriteArray(np.where(np.isfinite(Ds), Ds, -9999))
    gdal.FillNodata(b, None, maxSearchDist=max(Hc, Wc), smoothingIterations=5)
    Df = b.ReadAsArray().astype(np.float32)
    Df[Df == -9999] = 0
    up = ndi.zoom(Df, k, order=1)[:H, :W] if k > 1 else Df[:H, :W]
    if up.shape != (H, W):
        up = np.pad(up, ((0, H - up.shape[0]), (0, W - up.shape[1])), mode="edge")
    stats = (np.nanmedian(ring), np.nanpercentile(ring, 5), np.nanpercentile(ring, 95)) \
        if ring.size else (np.nan,) * 3
    return up, stats


def hillshade(z, px):
    gy, gx = np.gradient(z, px)
    sl = np.arctan(np.hypot(gx, gy))
    asp = np.arctan2(-gx, gy)
    az, al = np.radians(315), np.radians(45)
    return np.sin(al) * np.cos(sl) + np.cos(al) * np.sin(sl) * np.cos(az - asp)


def quicklook(path, before, after, mask, px):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    f = max(1, max(before.shape) // 1500)
    b, a, m = before[::f, ::f], after[::f, ::f], mask[::f, ::f]
    vmin, vmax = np.nanpercentile(a, 1), np.nanpercentile(a, 99.9)
    fig, ax = plt.subplots(1, 3, figsize=(18, 6))
    for axi, z, t in ((ax[0], b, "original"), (ax[1], a, "filled")):
        axi.imshow(z, cmap="terrain", vmin=vmin, vmax=vmax)
        axi.imshow(hillshade(z, px * f), cmap="gray", alpha=0.35)
        axi.set_title(t)
    ax[2].imshow(hillshade(a, px * f), cmap="gray")
    ax[2].contour(m, [0.5], colors="r", linewidths=0.6)
    ax[2].set_title("filled hillshade + mask edge")
    for axi in ax:
        axi.axis("off")
    plt.tight_layout()
    plt.savefig(path, dpi=90)
    plt.close(fig)


def write_tif(path, arr, gt, srs, dtype, nodata):
    H, W = arr.shape
    d = gdal.GetDriverByName("GTiff").Create(path, W, H, 1, dtype,
                                             ["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"])
    d.SetGeoTransform(gt)
    d.SetProjection(srs)
    b = d.GetRasterBand(1)
    b.SetNoDataValue(nodata)
    b.WriteArray(arr)
    d.FlushCache()
    d = None


def main():
    args = parse_args()
    dsm_path = os.path.abspath(args.dsm)
    out_dir = os.path.dirname(dsm_path)
    out = args.out or os.path.join(out_dir, stem(dsm_path) + "_clean.cog.tif")
    mask_out = args.mask_out or os.path.join(out_dir, stem(dsm_path) + "_fillmask.tif")
    for p in [args.dsm] + args.refs + ([args.dtm] if args.dtm else []):
        if not os.path.exists(p):
            sys.exit(f"File not found: {p}")
    if os.path.abspath(out) == dsm_path:
        sys.exit("--out must differ from the input DSM")
    for p in (out, mask_out):
        os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)

    ds = gdal.Open(dsm_path)
    band = ds.GetRasterBand(1)
    nd = band.GetNoDataValue()
    out_nd = nd if nd is not None else -9999.0
    gt, srs = ds.GetGeoTransform(), ds.GetProjection()
    px = gt[1]
    X, Y = ds.RasterXSize, ds.RasterYSize
    print(f"DSM {X} x {Y} px, pixel {px:.4f} m, NoData {nd}")

    # 1. windows
    if args.bbox:
        wins = [bbox_window(args.bbox, gt, X, Y)]
    else:
        print(f"Scanning for pixels above {args.zmax} m ...")
        counts = scan(band, nd, args.zmax, X, Y)
        print(f"  {counts.sum()} pixels above {args.zmax} m")
        if counts.sum() == 0:
            print("Nothing to fill.")
            return
        wins = find_windows(counts, px, args.margin, X, Y)
    print(f"{len(wins)} window(s) to process")

    tmp = tempfile.mkdtemp(prefix="filldsm_", dir=os.path.dirname(os.path.abspath(out)))
    patches, masks, total = [], [], 0
    try:
        for i, (c0, r0, W, H) in enumerate(wins, 1):
            wgt = (gt[0] + c0 * px, px, 0, gt[3] + r0 * gt[5], 0, gt[5])
            bounds = (wgt[0], wgt[3] + H * gt[5], wgt[0] + W * px, wgt[3])
            print(f"\nWindow {i}/{len(wins)}: {W} x {H} px, "
                  f"x {bounds[0]:.0f}-{bounds[2]:.0f}, y {bounds[1]:.0f}-{bounds[3]:.0f}")
            dsm = to_float(band.ReadAsArray(c0, r0, W, H), nd)

            # 2. mask
            m0 = dsm > args.zmax
            print(f"  above {args.zmax} m: {int(m0.sum())} px")
            if args.dtm:
                dtm = warp_to(args.dtm, bounds, W, H, srs)
                with np.errstate(invalid="ignore"):
                    m_chm = (dsm - dtm) > args.chm_max
                print(f"  more than {args.chm_max} m above ground: {int(m_chm.sum())} px "
                      f"({int((m_chm & ~m0).sum())} not caught by --zmax)")
                m0 |= m_chm
            if not m0.any():
                print("  nothing to fill")
                continue
            it = int(round(args.close / px / 2))
            if it:
                m0 = ndi.binary_closing(m0, structure=np.ones((3, 3)), iterations=it)
            r = int(round(args.buffer / px))
            mask = (ndi.binary_dilation(m0, structure=disk(r)) if r else m0)
            mask = (mask & np.isfinite(dsm)) | m0
            print(f"  mask: {int(mask.sum())} px ({mask.sum() * px * px:.0f} m2)")

            # 3. reference
            refs = [warp_to(p, bounds, W, H, srs) for p in args.refs]
            for p, rf in zip(args.refs, refs):
                print(f"  ref {os.path.basename(p)}: max in mask {np.nanmax(rf[mask]):.1f} m, "
                      f"no data in mask {int(np.isnan(rf[mask]).sum())} px")
            with np.errstate(all="ignore"):
                import warnings
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    ref = np.nanmean(np.stack(refs), axis=0)

            # 4. bias
            if args.no_bias:
                bias = np.zeros_like(dsm)
            else:
                bias, (med, p5, p95) = bias_surface(dsm, ref, mask, px, args.bias_sigma)
                print(f"  bias DSM - ref near the mask: median {med:+.2f} m, "
                      f"p5 {p5:+.2f}, p95 {p95:+.2f}")

            # 5. fill
            filled = dsm.copy()
            filled[mask] = (ref + bias)[mask]
            left = int(np.isnan(filled[mask]).sum())
            print(f"  filled max {np.nanmax(filled[mask]):.1f} m, window max "
                  f"{np.nanmax(dsm):.1f} -> {np.nanmax(filled):.1f} m"
                  + (f", {left} px left as NoData (no reference)" if left else ""))
            if args.dtm:
                print(f"  filled max height above ground {np.nanmax((filled - dtm)[mask]):.1f} m")
            total += int(mask.sum())

            pp = os.path.join(tmp, f"patch_{i}.tif")
            mp = os.path.join(tmp, f"mask_{i}.tif")
            write_tif(pp, np.where(np.isfinite(filled), filled, out_nd).astype(np.float32),
                      wgt, srs, gdal.GDT_Float32, out_nd)
            write_tif(mp, mask.astype(np.uint8), wgt, srs, gdal.GDT_Byte, 0)
            patches.append(pp)
            masks.append(mp)
            if args.quicklook:
                ql = os.path.join(os.path.dirname(os.path.abspath(out)),
                                  f"{stem(out)}_quicklook_{i}.png")
                quicklook(ql, dsm, filled, mask, px)
                print(f"  quicklook: {ql}")
            del dsm, filled, refs, ref, bias, mask, m0

        if not patches:
            print("Nothing filled.")
            return

        # 6. outputs
        print(f"\nWriting {out} ({total} px filled) ...")
        vrt = os.path.join(tmp, "mosaic.vrt")
        gdal.BuildVRT(vrt, [dsm_path] + patches, srcNodata=out_nd, VRTNodata=out_nd)
        gdal.Translate(out, vrt, format="COG",
                       creationOptions=["COMPRESS=DEFLATE", "PREDICTOR=3", "BIGTIFF=IF_SAFER",
                                        "NUM_THREADS=ALL_CPUS", "OVERVIEWS=IGNORE_EXISTING",
                                        "OVERVIEW_RESAMPLING=AVERAGE"],
                       callback=gdal.TermProgress_nocb)
        mvrt = os.path.join(tmp, "mask.vrt")
        gdal.BuildVRT(mvrt, masks, srcNodata=0, VRTNodata=0)
        gdal.Translate(mask_out, mvrt, format="GTiff",
                       creationOptions=["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"])
        print(f"Mask: {mask_out}")
    finally:
        if args.keep_temp:
            print(f"Temporary files kept in {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print("Done.")


if __name__ == "__main__":
    main()
