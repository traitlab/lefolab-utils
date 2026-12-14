#!/usr/bin/env python3
r"""
DEM (DSM or DTM) with ellipsoidal heights in EPSG:4326 from the lidar
products of Foret Ouverte (https://www.foretouverte.gouv.qc.ca/, "Produits derives
issus du lidar": MNT and MHC per 1/20 000 feuillet).

  1. Tiles: each input is a feuillet folder (MNT_<feuillet>.tif + MHC_<feuillet>.tif,
     searched recursively), an MNT_ or MHC_ file (its pair is taken from the same
     folder), or a feuillet code (e.g. 32G08NE): the tiles are then read from the
     MFFP server, only the AOI window is downloaded. Any other raster is used as a
     elevation model as is (e.g. HRDEM DSM or DTM, with --vertical-crs 6647).
  2. Grid: the AOI (all features) is buffered by --buffer metres in the CRS of the
     first tile; the bounding box of the buffered AOI is snapped to the tile grid.
  3. DSM = MNT + MHC (MHC nodata, e.g. water, counts as 0 m), per tile; with --dtm,
     the MNT only (DTM, the MHC is not read). Tiles in
     another CRS (other MTM zone) are reprojected to this grid (bilinear).
  4. Overlaps between tiles are merged with --overlap (mean by default). The
     largest difference between tiles in the overlaps is printed: it should be small.
  5. Orthometric -> ellipsoidal heights with the geoid grid at every pixel (PROJ;
     CGVD28 = HTv2.0 1997 grid for Foret Ouverte), and reprojection to EPSG:4326
     (WGS84 ellipsoidal heights, required by DJI Pilot 2), or with --project to a
     projected CRS (UTM zone of the AOI by default) for other software. The range of
     the geoid height N over the area is printed, to compare with GPS-H.

Usage:
    python dem_ortho_to_ellipsoidal.py INPUT [INPUT ...] --aoi AOI.gpkg -o OUT.tif

Examples:
    # Downloaded feuillets (folders with MNT_*.tif and MHC_*.tif)
    python dem_ortho_to_ellipsoidal.py lidar/32G08NE lidar/32G08SE \
        --aoi aoi.gpkg --buffer 200 -o dsm_ellips_4326.tif
    # Read the feuillets directly from the MFFP server
    python dem_ortho_to_ellipsoidal.py 32G08NE 32G08SE --aoi aoi.gpkg -o dsm_ellips_4326.tif
    # DTM (MNT only) read from the MFFP server
    python dem_ortho_to_ellipsoidal.py 32G08NE 32G08SE --dtm --aoi aoi.gpkg -o dtm_ellips_4326.tif
    # Projected (UTM zone of the AOI, WGS84 ellipsoidal heights), not for DJI Pilot 2
    python dem_ortho_to_ellipsoidal.py 32G08NE --project --aoi aoi.gpkg -o dsm_ellips_utm.tif

The geoid grid is downloaded by PROJ from cdn.proj.org if needed (PROJ_NETWORK=ON
is set by this script), or install it once with: projsync --file ca_nrc_HT2_1997.tif

Requires GDAL (>= 3.6) Python bindings and numpy, e.g.:
    conda create -n dem -c conda-forge gdal numpy
"""
import os

os.environ.setdefault("PROJ_NETWORK", "ON")  # before GDAL/PROJ start: download geoid grids if missing

import argparse
import glob
import math
import re
import sys

import numpy as np
from osgeo import gdal, ogr, osr

osr.UseExceptions()
ogr.UseExceptions()
gdal.UseExceptions()
gdal.SetConfigOption("GDAL_CACHEMAX", "1024")
gdal.SetConfigOption("GDAL_HTTP_MAX_RETRY", "3")
gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")  # faster /vsicurl/

FEUILLET_RE = re.compile(r"^\d{2,3}[A-P]\d{2}(NE|NO|SE|SO)$", re.IGNORECASE)
MFFP_URL = ("/vsicurl/https://diffusion.mffp.gouv.qc.ca/Diffusion/DonneeGratuite/Foret/"
            "IMAGERIE/Produits_derives_LiDAR/{sheet}/{feuillet}/{product}_{feuillet}.tif")
NODATA = -9999.0
M_PER_DEG = 111320.0


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+",
                    help="feuillet folders, MNT_/MHC_ files, feuillet codes (read from the MFFP server) "
                         "or surface rasters")
    ap.add_argument("--aoi", required=True, help="AOI vector file (any CRS, all features are used)")
    ap.add_argument("-o", "--output", required=True, help="output GeoTIFF (EPSG:4326, ellipsoidal heights)")
    ap.add_argument("--buffer", type=float, default=100.0,
                    help="buffer around the AOI, metres (default: 100)")
    ap.add_argument("--res", type=float, default=None,
                    help="output resolution, metres (default: resolution of the first tile)")
    ap.add_argument("--overlap", choices=["mean", "max", "first"], default="mean",
                    help="value where tiles overlap: mean, max (highest surface, safest), "
                         "or first input (default: mean)")
    ap.add_argument("--dtm", action="store_true",
                    help="DTM: use the MNT only, as is (the MHC is not read). Default: DSM = MNT + MHC")
    ap.add_argument("--vertical-crs", default="EPSG:5713",
                    help="vertical CRS of the input heights (default: EPSG:5713, CGVD28 with "
                         "HTv2.0 1997, Foret Ouverte; EPSG:6647 = CGVD2013 for HRDEM)")
    ap.add_argument("--target-crs", default="EPSG:4326",
                    help="geographic CRS of the output, ellipsoidal heights on its ellipsoid "
                         "(default: EPSG:4326 WGS84; EPSG:4617 for NAD83(CSRS))")
    ap.add_argument("--project", nargs="?", const="utm", default=None, metavar="CRS",
                    help="projected output, for software other than DJI Pilot 2 (which needs EPSG:4326). "
                         "--project alone: UTM zone of the AOI, on the datum of --target-crs "
                         "(e.g. EPSG:32618 with the default WGS84). "
                         "--project CRS: that projected CRS (e.g. EPSG:2950, NAD83(CSRS) / MTM 8). "
                         "Heights are ellipsoidal on the datum of the output CRS")
    ap.add_argument("--save-ortho", action="store_true",
                    help="also write the merged orthometric DEM in the tile CRS (<output>_ortho.tif)")
    return ap.parse_args()


# ---------------------------------------------------------------- inputs

def pair_path(path, product):
    """MNT_x.tif -> MHC_x.tif (same folder, any case of the extension)."""
    folder, name = os.path.split(path)
    other = re.sub(r"^(MNT|MHC)_", product + "_", name, flags=re.IGNORECASE)
    hits = [p for p in glob.glob(os.path.join(folder, "*")) if os.path.basename(p).lower() == other.lower()]
    return hits[0] if hits else None


def tile_from_file(path, dtm):
    name = os.path.basename(path)
    m = re.match(r"^(MNT|MHC)_(.+)\.tiff?$", name, flags=re.IGNORECASE)
    if not m or m.group(2).lower().startswith("ombre"):
        return dict(name=name, mnt=path, mhc=None, surface=True)
    mnt = path if m.group(1).upper() == "MNT" else pair_path(path, "MNT")
    mhc = None if dtm else (path if m.group(1).upper() == "MHC" else pair_path(path, "MHC"))
    if mnt is None:
        sys.exit(f"ERROR: no MNT_ file next to {path}")
    if mhc is None and not dtm:
        sys.exit(f"ERROR: no MHC_ file next to {path} (or use --dtm)")
    return dict(name=m.group(2), mnt=mnt, mhc=mhc, surface=False)


def collect_tiles(inputs, dtm):
    tiles, seen = [], set()
    for inp in inputs:
        if os.path.isdir(inp):
            files = [p for p in glob.glob(os.path.join(inp, "**", "*"), recursive=True)
                     if re.match(r"^MNT_(?!ombre).+\.tiff?$", os.path.basename(p), flags=re.IGNORECASE)]
            if not files:
                sys.exit(f"ERROR: no MNT_*.tif in {inp}")
            found = [tile_from_file(p, dtm) for p in sorted(files)]
        elif os.path.isfile(inp):
            found = [tile_from_file(inp, dtm)]
        elif FEUILLET_RE.match(inp):
            f = inp.upper()
            url = lambda product: MFFP_URL.format(sheet=f[:-4], feuillet=f, product=product)
            found = [dict(name=f, mnt=url("MNT"), mhc=None if dtm else url("MHC"), surface=False)]
        else:
            sys.exit(f"ERROR: {inp} is not a file, a folder or a feuillet code (e.g. 32G08NE)")
        for t in found:
            key = os.path.abspath(t["mnt"]) if not t["mnt"].startswith("/vsi") else t["mnt"]
            if key not in seen:
                seen.add(key)
                tiles.append(t)
    return tiles


# ---------------------------------------------------------------- grid

def srs_of(ds):
    srs = ds.GetSpatialRef()
    if srs is None:
        sys.exit(f"ERROR: {ds.GetDescription()} has no CRS")
    srs = srs.Clone()
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def user_srs(text):
    srs = osr.SpatialReference()
    srs.SetFromUserInput(text)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def aoi_bounds(aoi_path, work_srs, buffer, origin, res):
    """Bounding box of the buffered AOI in the work CRS, snapped outward to the tile grid."""
    ds = ogr.Open(aoi_path)
    if ds is None:
        sys.exit(f"ERROR: cannot open {aoi_path}")
    geom = None
    for layer in ds:
        lsrs = layer.GetSpatialRef()
        if lsrs is None:
            sys.exit(f"ERROR: {aoi_path} has no CRS")
        lsrs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        ct = osr.CoordinateTransformation(lsrs, work_srs)
        for feat in layer:
            g = feat.GetGeometryRef()
            if g is None:
                continue
            g = g.Clone()
            g.Transform(ct)
            geom = g if geom is None else geom.Union(g)
    if geom is None or geom.IsEmpty():
        sys.exit(f"ERROR: no geometry in {aoi_path}")
    geom = geom.Buffer(buffer)
    xmin, xmax, ymin, ymax = geom.GetEnvelope()
    x0, y0 = origin
    xmin = x0 + math.floor((xmin - x0) / res) * res
    xmax = x0 + math.ceil((xmax - x0) / res) * res
    ymin = y0 + math.floor((ymin - y0) / res) * res
    ymax = y0 + math.ceil((ymax - y0) / res) * res
    return (xmin, ymin, xmax, ymax), geom


def read_on_grid(path, work_srs, bounds, res):
    """Warp a raster onto the work grid; nodata -> NaN."""
    ds = gdal.Warp("", path, format="MEM", dstSRS=work_srs.ExportToWkt(), outputBounds=bounds,
                   xRes=res, yRes=res, resampleAlg="bilinear", dstNodata=np.nan,
                   outputType=gdal.GDT_Float32, multithread=True)
    arr = ds.GetRasterBand(1).ReadAsArray().astype(np.float32)
    arr[~np.isfinite(arr) | (arr < -1e30)] = np.nan
    return arr


# ---------------------------------------------------------------- geoid

def geoid_heights(src_srs, dst_srs, bounds, n=5):
    """Height added to the orthometric heights (N + datum change) on an n x n grid of points."""
    ct = osr.CoordinateTransformation(src_srs, dst_srs)
    xmin, ymin, xmax, ymax = bounds
    out = []
    for x in np.linspace(xmin, xmax, n):
        for y in np.linspace(ymin, ymax, n):
            out.append(ct.TransformPoint(float(x), float(y), 0.0)[2])
    return np.array(out)


def projected_srs(text, geographic, lon, lat):
    """Projected CRS of --project: 'utm' = UTM zone of (lon, lat) on the datum of `geographic`."""
    if text.lower() != "utm":
        srs = user_srs(text)
        if not srs.IsProjected():
            sys.exit(f"ERROR: {text} is not a projected CRS")
        return srs
    srs = osr.SpatialReference()
    srs.CopyGeogCSFrom(geographic)
    zone = int((lon + 180) // 6) + 1
    srs.SetProjCS(f"{geographic.GetName()} / UTM zone {zone}{'N' if lat >= 0 else 'S'}")
    srs.SetUTM(zone, int(lat >= 0))
    matches = [m for m, confidence in srs.FindMatches() if confidence == 100]  # EPSG code if there is one
    if matches:
        srs = matches[0]
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def main():
    args = parse_args()
    tiles = collect_tiles(args.inputs, args.dtm)
    print(f"{len(tiles)} tile(s): " + ", ".join(t["name"] for t in tiles))

    first = gdal.Open(tiles[0]["mnt"])
    work_srs = srs_of(first)
    if not work_srs.IsProjected():
        sys.exit("ERROR: the first tile must be in a projected CRS (metres)")
    gt = first.GetGeoTransform()
    res_in = abs(gt[1])
    res = args.res or res_in
    # Snap on the tile grid if the resolution is a multiple of it (no resampling of aligned tiles).
    origin = (gt[0], gt[3]) if abs(res / res_in - round(res / res_in)) < 1e-9 else (0.0, 0.0)
    bounds, aoi_geom = aoi_bounds(args.aoi, work_srs, args.buffer, origin, res)
    first = None
    width = round((bounds[2] - bounds[0]) / res)
    height = round((bounds[3] - bounds[1]) / res)
    print(f"Grid: {work_srs.GetName()}, {res:g} m, {width} x {height} px "
          f"(AOI + {args.buffer:g} m buffer)")

    # Merge the tiles.
    total = np.zeros((height, width), np.float64)
    count = np.zeros((height, width), np.uint16)
    vmin = np.full((height, width), np.inf, np.float32)
    vmax = np.full((height, width), -np.inf, np.float32)
    merged_first = np.full((height, width), np.nan, np.float32)
    for t in tiles:
        print(f"  {t['name']}: reading", end="", flush=True)
        dem = read_on_grid(t["mnt"], work_srs, bounds, res)
        if t["mhc"]:
            mhc = read_on_grid(t["mhc"], work_srs, bounds, res)
            no_mhc = np.isfinite(dem) & ~np.isfinite(mhc)
            dem = dem + np.where(np.isfinite(mhc), mhc, 0.0)
        valid = np.isfinite(dem)
        if not valid.any():
            print(" -> outside the AOI, skipped")
            continue
        msg = f" -> {valid.mean() * 100:.1f}% of the grid"
        if t["mhc"] and no_mhc.any():
            msg += f", MHC nodata set to 0 m on {no_mhc.sum() * res * res / 1e4:.2f} ha"
        print(msg)
        total[valid] += dem[valid]
        count[valid] += 1
        np.fmin(vmin, dem, out=vmin, where=valid)
        np.fmax(vmax, dem, out=vmax, where=valid)
        take = valid & np.isnan(merged_first)
        merged_first[take] = dem[take]

    if not count.any():
        sys.exit("ERROR: no tile covers the AOI")
    has = count > 0
    if args.overlap == "mean":
        merged = np.where(has, total / np.maximum(count, 1), np.nan).astype(np.float32)
    elif args.overlap == "max":
        merged = np.where(has, vmax, np.nan).astype(np.float32)
    else:
        merged = merged_first
    overlap = count > 1
    if overlap.any():
        diff = (vmax - vmin)[overlap]
        print(f"Overlaps: {overlap.sum() * res * res / 1e4:.1f} ha, difference between tiles: "
              f"median {np.median(diff):.2f} m, 95th pct {np.percentile(diff, 95):.2f} m, "
              f"max {diff.max():.2f} m (merged with {args.overlap})")
    if not has.all():
        print(f"WARNING: {(~has).sum() * res * res / 1e4:.1f} ha of the buffered AOI box have no data "
              f"({(~has).mean() * 100:.1f}%): add the neighbouring feuillet(s)")

    # Orthometric DEM in the work CRS, with its vertical CRS.
    vert = user_srs(args.vertical_crs)
    if not vert.IsVertical():
        sys.exit(f"ERROR: {args.vertical_crs} is not a vertical CRS")
    compound = osr.SpatialReference()
    compound.SetCompoundCS(f"{work_srs.GetName()} + {vert.GetName()}", work_srs, vert)
    compound.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    target2d = user_srs(args.target_crs)
    if not target2d.IsGeographic():
        sys.exit(f"ERROR: {args.target_crs} is not a geographic CRS")
    lon, lat = osr.CoordinateTransformation(work_srs, user_srs("EPSG:4326")).TransformPoint(
        (bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2)[:2]
    if args.project:
        target2d = projected_srs(args.project, target2d, lon, lat)
    target3d = target2d.Clone()
    target3d.PromoteTo3D(None)
    target3d.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    # Check that the geoid grid is used: without it PROJ keeps the heights (shift = 0).
    ell_same_datum = compound.CloneGeogCS()
    ell_same_datum.PromoteTo3D(None)
    ell_same_datum.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    n_geoid = geoid_heights(compound, ell_same_datum, bounds)
    if np.all(np.abs(n_geoid) < 1e-6):
        sys.exit(f"ERROR: geoid model of {vert.GetName()} not available here (grid missing?). "
                 "Check the internet connection or run projsync for the grid.")
    n_total = geoid_heights(compound, target3d, bounds)
    print(f"Geoid height N ({vert.GetName()}): {n_geoid.min():.3f} to {n_geoid.max():.3f} m over the area; "
          f"shift applied to {target2d.GetName()} ellipsoidal heights: "
          f"{n_total.min():.3f} to {n_total.max():.3f} m")

    drv = gdal.GetDriverByName("MEM")
    src = drv.Create("", width, height, 1, gdal.GDT_Float32)
    src.SetGeoTransform((bounds[0], res, 0, bounds[3], 0, -res))
    src.SetSpatialRef(compound)
    band = src.GetRasterBand(1)
    band.SetNoDataValue(NODATA)
    band.WriteArray(np.where(np.isfinite(merged), merged, NODATA).astype(np.float32))

    if args.save_ortho:
        ortho = os.path.splitext(args.output)[0] + "_ortho.tif"
        gdal.Translate(ortho, src, creationOptions=["COMPRESS=DEFLATE", "PREDICTOR=3", "TILED=YES"])
        print(f"Orthometric DEM: {ortho}")

    # Per-pixel vertical shift (geoid grid) + reprojection, then label the output 2D (e.g. EPSG:4326).
    if target2d.IsProjected():
        xres = yres = res
    else:
        yres = res / M_PER_DEG
        xres = res / (M_PER_DEG * math.cos(math.radians(lat)))
    tmp = gdal.Warp("", src, format="MEM", dstSRS=target3d.ExportToWkt(), xRes=xres, yRes=yres,
                    targetAlignedPixels=target2d.IsProjected(),
                    resampleAlg="bilinear", srcNodata=NODATA, dstNodata=NODATA,
                    outputType=gdal.GDT_Float32, multithread=True)
    tmp.SetSpatialRef(target2d)
    out = gdal.Translate(args.output, tmp, format="GTiff")
    arr = out.GetRasterBand(1).ReadAsArray()
    valid = arr != NODATA
    print(f"Output: {args.output} ({out.RasterXSize} x {out.RasterYSize} px, {target2d.GetName()}, "
          f"ellipsoidal heights {arr[valid].min():.1f} to {arr[valid].max():.1f} m)")
    out = tmp = src = None


if __name__ == "__main__":
    main()
