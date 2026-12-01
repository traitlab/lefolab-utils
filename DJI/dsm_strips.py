#!/usr/bin/env python3
"""
Striped DSM for DJI Pilot 2 terrain follow.

Each flight line gets ONE constant elevation (median of the canopy in its strip,
water artefacts removed), so the drone holds a fixed altitude along each line
and only changes altitude during the turns.

Requires: numpy, rasterio
Input DSM must be in a projected CRS in metres (e.g. UTM 18S = EPSG:32718).
Tip: resample a fine DSM to 2-5 m first (gdalwarp -tr 2 2 -r average), it is
faster and Pilot 2 does not need more.
"""
import csv
import math

import numpy as np
import rasterio
from rasterio.transform import Affine, array_bounds
from rasterio.warp import Resampling, calculate_default_transform, reproject

# ---------------- PARAMETERS ----------------
DSM_IN = "DJI/tbs_lidar/tbs_dsm_1m.tif"              # Terra DSM, projected CRS (metres)
OUT_UTM = "DJI/tbs_lidar/tbs_dsm_strips_utm.tif"      # to check in QGIS
OUT_WGS84 = "DJI/tbs_lidar/tbs_dsm_strips_wgs84.tif"  # to import in Pilot 2
CSV_OUT = "DJI/tbs_lidar/tbs_dsm_strips_stats.csv"

WATER_MAX = 210    # pixels <= this value are ignored (water artefacts)
ROUTE_KMZ = "DJI/tbs_lidar/tbswhole-m300-l1.kmz"  # route exported from Pilot 2. SPACING and FIRST_LINE are read from it.
                         # Set to None to use the two manual values below.
COURSE_ANGLE = 269     # "Course angle" shown in Pilot 2 (degrees, clockwise from North)
SPACING = None          # manual line spacing (m), only used if ROUTE_KMZ is None
FIRST_LINE = None        # manual (x, y) of a point on one flight line (DSM CRS), only if ROUTE_KMZ is None
STAT = "median"      # "median", "mean", or a number for a percentile (e.g. 75)
PAD = 400          # metres added around the DSM so the route and turns stay inside it
AGL = 160          # planned height above the strip value (report only)
NODATA = -9999
# --------------------------------------------


def perp_coord(transform, height, width, theta):
    """Coordinate of each pixel centre measured perpendicular to the flight lines (m)."""
    cols, rows = np.meshgrid(np.arange(width) + 0.5, np.arange(height) + 0.5)
    x = transform.c + cols * transform.a + rows * transform.b
    y = transform.f + cols * transform.d + rows * transform.e
    return -math.sin(theta) * x + math.cos(theta) * y


def lines_from_kmz(path, crs, theta):
    """Read the flight line waypoints from a Pilot 2 KMZ and return (spacing, point on first line)."""
    import re
    import zipfile
    from rasterio.warp import transform as warp_transform

    with zipfile.ZipFile(path) as zf:
        names = [n for n in zf.namelist() if n.endswith("waylines.wpml")]
        if not names:
            raise SystemExit("No waylines.wpml in the KMZ: save the route in Pilot 2 before exporting.")
        xml = zf.read(names[0]).decode("utf-8")

    pts = re.findall(r"<Point>\s*<coordinates>\s*([-\d.]+)\s*,\s*([-\d.]+)", xml)
    if len(pts) < 4:
        raise SystemExit("Not enough waypoints found in waylines.wpml.")
    lon = [float(a) for a, _ in pts]
    lat = [float(b) for _, b in pts]
    xs, ys = map(np.array, warp_transform("EPSG:4326", crs, lon, lat))

    # group waypoints into lines by their position perpendicular to the course
    p = -math.sin(theta) * xs + math.cos(theta) * ys
    ps = np.sort(p)
    breaks = np.where(np.diff(ps) > 10.0)[0] + 1
    centers = np.array([np.median(c) for c in np.split(ps, breaks) if c.size >= 2])
    if centers.size < 2:
        raise SystemExit("Could not find at least 2 flight lines in the KMZ (check COURSE_ANGLE).")

    spacing = float(np.median(np.diff(centers)))
    j = int(np.argmin(np.abs(p - centers[0])))
    first = (float(xs[j]), float(ys[j]))
    dev = np.abs(centers - (centers[0] + np.round((centers - centers[0]) / spacing) * spacing)).max()
    print(f"KMZ: {centers.size} lines, spacing {spacing:.1f} m, max deviation from regular spacing {dev:.1f} m")
    return spacing, first


def strip_stat(values):
    if STAT == "median":
        return float(np.median(values))
    if STAT == "mean":
        return float(np.mean(values))
    return float(np.percentile(values, STAT))


def main():
    # Pilot 2 course angle (clockwise from North) -> line direction (counter-clockwise from East)
    theta = math.radians((90.0 - COURSE_ANGLE) % 180.0)  # 90 and 270 give the same lines

    with rasterio.open(DSM_IN) as src:
        if src.crs is None or not src.crs.is_projected:
            raise SystemExit("DSM must be in a projected CRS in metres "
                             "(e.g. gdalwarp -t_srs EPSG:32718 in.tif out.tif).")
        band = src.read(1, masked=True)
        transform, crs = src.transform, src.crs
        res = abs(transform.a)

    z = band.filled(np.nan).astype("float64")
    with np.errstate(invalid="ignore"):
        valid = np.isfinite(z) & (z > WATER_MAX)
    if not valid.any():
        raise SystemExit("No valid pixels above WATER_MAX.")

    spacing, first_line = SPACING, FIRST_LINE
    if ROUTE_KMZ:
        spacing, first_line = lines_from_kmz(ROUTE_KMZ, crs, theta)

    # --- assign every pixel to the strip of its nearest flight line ---
    h, w = z.shape
    p = perp_coord(transform, h, w, theta)
    if first_line is None:
        p_line = p[valid].min() + spacing / 2
    else:
        p_line = -math.sin(theta) * first_line[0] + math.cos(theta) * first_line[1]
    k = np.floor((p - p_line) / spacing + 0.5).astype(int)

    # --- statistics per strip ---
    k_valid, z_valid = k[valid], z[valid]
    order = np.argsort(k_valid, kind="stable")
    k_sorted, z_sorted = k_valid[order], z_valid[order]
    ks, starts = np.unique(k_sorted, return_index=True)
    groups = np.split(z_sorted, starts[1:])

    rows, values = [], []
    for kk, v in zip(ks, groups):
        val = strip_stat(v)
        values.append(val)
        vmin, vmax = float(v.min()), float(v.max())
        p5 = float(np.percentile(v, 5))
        rows.append({
            "strip": int(kk),
            "line_offset_m": round(p_line + kk * spacing, 1),
            "n_pixels": int(v.size),
            "value": round(val, 1),
            "min": round(vmin, 1),
            "p5": round(p5, 1),
            "p95": round(float(np.percentile(v, 95)), 1),
            "max": round(vmax, 1),
            "clearance_tallest_m": round(val + AGL - vmax, 1),
            "range_low_canopy_m": round(val + AGL - p5, 1),  # distance to the low canopy (p5)
        })
    values = np.array(values)

    # --- build the striped raster (padded, strips extended over the whole width) ---
    pad_px = int(math.ceil(PAD / res))
    ho, wo = h + 2 * pad_px, w + 2 * pad_px
    t_out = transform * Affine.translation(-pad_px, -pad_px)
    k_out = np.floor((perp_coord(t_out, ho, wo, theta) - p_line) / spacing + 0.5).astype(int)

    all_k = np.arange(ks.min(), ks.max() + 1)
    lut = np.interp(all_k, ks, values)  # strips without data take interpolated values
    out = lut[np.clip(k_out, ks.min(), ks.max()) - ks.min()].astype("float32")

    profile = dict(driver="GTiff", height=ho, width=wo, count=1, dtype="float32",
                   crs=crs, transform=t_out, nodata=NODATA, compress="deflate")
    with rasterio.open(OUT_UTM, "w", **profile) as dst:
        dst.write(out, 1)

    # --- WGS84 copy for Pilot 2 (nearest neighbour keeps the steps sharp) ---
    dst_crs = "EPSG:4326"
    t_wgs, w_wgs, h_wgs = calculate_default_transform(
        crs, dst_crs, wo, ho, *array_bounds(ho, wo, t_out))
    out_wgs = np.full((h_wgs, w_wgs), NODATA, dtype="float32")
    reproject(source=out, destination=out_wgs,
              src_transform=t_out, src_crs=crs, src_nodata=NODATA,
              dst_transform=t_wgs, dst_crs=dst_crs, dst_nodata=NODATA,
              resampling=Resampling.nearest)
    profile.update(height=h_wgs, width=w_wgs, crs=dst_crs, transform=t_wgs)
    with rasterio.open(OUT_WGS84, "w", **profile) as dst:
        dst.write(out_wgs, 1)

    # --- report ---
    with open(CSV_OUT, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    print(f"{'strip':>5} {'value':>7} {'p5':>7} {'max':>7} {'clear':>7} {'range':>7}")
    for r in rows:
        flag = ""
        if r["clearance_tallest_m"] < 80:
            flag += "  <- low clearance"
        if r["range_low_canopy_m"] > 180:
            flag += "  <- lowest canopy near L1 range limit"
        print(f"{r['strip']:>5} {r['value']:>7} {r['p5']:>7} {r['max']:>7} "
              f"{r['clearance_tallest_m']:>7} {r['range_low_canopy_m']:>7}{flag}")
    print(f"\nWritten: {OUT_UTM}, {OUT_WGS84}, {CSV_OUT}")


if __name__ == "__main__":
    main()
