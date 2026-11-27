r"""
Conservative composite DSM for flight planning.

  1. Warp every DSM onto one common grid (union extent, MAX resampling).
  2. Per pixel, take the MAX over all dates (negative heights treated as NoData).
     Optional --temporal-check: if the highest date is more than --temporal-gap
     metres above every other date, use the second-highest instead.
  3. Towers: add --tower-add metres within --tower-buffer metres of each point
     in the towers GeoPackage.
  4. Write a Cloud-Optimized GeoTIFF.

Usage:
    python make_max_composite.py
    python make_max_composite.py --temporal-check --temporal-gap 2

Example with every option (Windows cmd, ^ = line continuation):
    python make_max_composite.py ^
      --pattern "path_to_all_dsm\*_bciwhole_rx1rii_dsm.cog.tif" ^
      --out "out\2026_bciwhole_rx1rii_maxdsm.cog.tif" ^
      --res 0.16 ^
      --towers "path_to_towers\towers.gpkg" ^
      --tower-buffer 20 ^
      --tower-add 25 ^
      --temporal-check ^
      --temporal-gap 2 ^
      --workers 8

Requires GDAL (>= 3.1) and numpy, e.g.:
    conda create -n dsm -c conda-forge gdal numpy
"""
import argparse
import glob
import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from osgeo import gdal, ogr, osr

gdal.UseExceptions()
gdal.SetConfigOption("GDAL_CACHEMAX", "4096")
NODATA = -32767.0
BLOCK = 2048
HERE = os.path.dirname(os.path.abspath(__file__))


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pattern", default=os.path.join(HERE, "*_dsm.cog.tif"))
    ap.add_argument("--out", default=os.path.join(HERE, "composite_max_dsm.cog.tif"))
    ap.add_argument("--res", type=float, default=0.16, help="output pixel size (m)")
    ap.add_argument("--towers", default=r"D:\LEFO\2024_BCI\GIS data\ART_Tower_Locations.gpkg")
    ap.add_argument("--tower-buffer", type=float, default=20.0, help="radius (m)")
    ap.add_argument("--tower-add", type=float, default=25.0, help="height added (m)")
    ap.add_argument("--temporal-check", action="store_true",
                    help="use 2nd-highest date when the highest stands alone")
    ap.add_argument("--temporal-gap", type=float, default=2.0, help="(m)")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--keep-tmp", action="store_true", help="keep _composite_tmp folder")
    return ap.parse_args()


def read_towers(path, raster_wkt):
    ds = ogr.Open(path)
    lyr = ds.GetLayer()
    dst = osr.SpatialReference(raster_wkt)
    src = lyr.GetSpatialRef()
    for s in (src, dst):
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    tr = None if src.IsSame(dst) else osr.CoordinateTransformation(src, dst)
    pts = []
    for f in lyr:
        g = f.GetGeometryRef().Clone()
        if tr:
            g.Transform(tr)
        pts.append((g.GetX(), g.GetY()))
    return pts


def main():
    a = parse_args()
    out = os.path.abspath(a.out)
    inputs = sorted(p for p in glob.glob(a.pattern) if os.path.abspath(p) != out)
    if not inputs:
        sys.exit(f"no inputs match {a.pattern}")
    print(f"{len(inputs)} inputs:", *[os.path.basename(p) for p in inputs], sep="\n  ")

    # ---- 1. warp all inputs to a common grid (lightweight VRTs) -------------
    xs, ys = [], []
    for p in inputs:
        ds = gdal.Open(p)
        gt = ds.GetGeoTransform()
        xs += [gt[0], gt[0] + gt[1] * ds.RasterXSize]
        ys += [gt[3], gt[3] + gt[5] * ds.RasterYSize]
        wkt = ds.GetProjection()
    tmpdir = os.path.join(os.path.dirname(out), "_composite_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    vrts = []
    for i, p in enumerate(inputs):
        v = os.path.join(tmpdir, f"warped_{i}.vrt")
        gdal.Warp(v, p, format="VRT", outputBounds=(min(xs), min(ys), max(xs), max(ys)),
                  xRes=a.res, yRes=a.res, targetAlignedPixels=True, resampleAlg="max",
                  srcNodata=NODATA, dstNodata=NODATA, outputType=gdal.GDT_Float32)
        vrts.append(v)
    ref = gdal.Open(vrts[0])
    nx, ny, gt = ref.RasterXSize, ref.RasterYSize, ref.GetGeoTransform()
    print(f"grid: {nx} x {ny} @ {a.res} m")

    towers = read_towers(a.towers, wkt) if a.towers else []
    print(f"towers: {len(towers)} points, +{a.tower_add} m within {a.tower_buffer} m")
    print(f"temporal check: {'ON, gap > %.1f m' % a.temporal_gap if a.temporal_check else 'off'}")

    # ---- 2+3. per-block composite ------------------------------------------
    local = threading.local()

    def process(block):
        x0, y0, w, h = block
        if not hasattr(local, "ds"):
            local.ds = [gdal.Open(v) for v in vrts]
        st = np.stack([d.GetRasterBand(1).ReadAsArray(x0, y0, w, h) for d in local.ds])
        st = st.astype("f4")
        st[st < 0] = -np.inf   # NoData (-32767) and impossible negative heights
        if a.temporal_check:
            st.sort(axis=0)
            top, second = st[-1], st[-2]
            with np.errstate(invalid="ignore"):   # -inf - -inf where no data
                lonely = (top - second > a.temporal_gap) & np.isfinite(second)
            comp = np.where(lonely, second, top)
        else:
            comp = st.max(axis=0)
        valid = np.isfinite(comp)

        # towers: distance from pixel centres to each point
        px = gt[0] + (x0 + np.arange(w) + 0.5) * gt[1]
        py = gt[3] + (y0 + np.arange(h) + 0.5) * gt[5]
        near = np.zeros((h, w), bool)
        r = a.tower_buffer
        for tx, ty in towers:
            if px[0] - r <= tx <= px[-1] + r and py[-1] - r <= ty <= py[0] + r:
                near |= (px[None, :] - tx) ** 2 + (py[:, None] - ty) ** 2 <= r * r
        comp[near & valid] += a.tower_add

        comp[~valid] = NODATA
        return x0, y0, comp

    tmp_tif = os.path.join(tmpdir, "composite_tmp.tif")
    dst = gdal.GetDriverByName("GTiff").Create(
        tmp_tif, nx, ny, 1, gdal.GDT_Float32,
        ["TILED=YES", "BLOCKXSIZE=512", "BLOCKYSIZE=512", "BIGTIFF=YES"])
    dst.SetGeoTransform(gt)
    dst.SetProjection(wkt)
    band = dst.GetRasterBand(1)
    band.SetNoDataValue(NODATA)
    dst.SetMetadata({
        "SOURCES": ";".join(os.path.basename(p) for p in inputs),
        "METHOD": f"max over dates; temporal_check={a.temporal_check} gap={a.temporal_gap}",
        "TOWERS": f"{a.towers}; +{a.tower_add} m within {a.tower_buffer} m",
    })

    blocks = [(x, y, min(BLOCK, nx - x), min(BLOCK, ny - y))
              for y in range(0, ny, BLOCK) for x in range(0, nx, BLOCK)]
    t0 = time.time()
    with ThreadPoolExecutor(a.workers) as ex:
        for i, (x0, y0, arr) in enumerate(ex.map(process, blocks), 1):
            band.WriteArray(arr, x0, y0)
            if i % max(1, len(blocks) // 20) == 0 or i == len(blocks):
                print(f"  composite: {i}/{len(blocks)} blocks  [{(time.time()-t0)/60:.1f} min]",
                      flush=True)
    dst = band = None

    # ---- 4. COG ------------------------------------------------------------
    print("writing COG ...", flush=True)
    gdal.Translate(out, tmp_tif, format="COG", creationOptions=[
        "COMPRESS=DEFLATE", "PREDICTOR=YES", "BLOCKSIZE=512", "BIGTIFF=IF_SAFER",
        "OVERVIEW_RESAMPLING=NEAREST", "NUM_THREADS=ALL_CPUS"])
    ref = None
    if a.keep_tmp:
        os.remove(tmp_tif)
    else:
        shutil.rmtree(tmpdir, ignore_errors=True)
    print(f"done in {(time.time()-t0)/60:.1f} min -> {out}")


if __name__ == "__main__":
    main()
