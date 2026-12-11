#!/usr/bin/env python3
"""
PPK the pictures of DJI drone missions with RTKLIB demo5 (rnx2rtkp + convbin), and write
the corrected camera positions in the same <mission>_POS.txt format as DJI Terra.

For every flight folder (a folder containing a .MRK timestamp file and the rover .obs RINEX
file):
1. The base station logs (hourly raw RTCM3 .DAT files of a D-RTK 2, named
   RTK<n>_<YYYYMMDDHHMM UTC>_<serial>.DAT) covering the flight are concatenated and
   converted to RINEX with convbin.
2. The IGS merged broadcast ephemerides of the flight day(s) are downloaded from BKG
   (internet access required). They give far more robust results than the ephemerides of
   the base and drone logs, with which some flights do not fix at all.
3. The rover trajectory is computed with rnx2rtkp (kinematic, combined forward/backward,
   continuous ambiguity resolution), with the base fixed at the given antenna position.
4. The trajectory is interpolated at the shutter time of every picture (.MRK file), and
   the antenna to camera offset of the .MRK file (N, E, V in mm, V pointing down) is applied.

A mission is the folder holding the flight folders; one <mission>_POS.txt is written per
mission, with every flight. Photo Name is the absolute path of the picture, Altitude the
ellipsoidal height, Yaw/Pitch/Roll the gimbal angles of the XMP tags, and the accuracies the
standard deviations of the PPK solution (horizontal = sqrt(sdn^2 + sde^2), vertical = sdu).
An extra last column, PPK Quality, gives the solution status of each picture (fix, float...).
A <mission>_POS_info.txt next to it records the processing settings and the status of each flight.

The positions are relative to the base, so the pictures are in the CRS of the base position:
WGS84 by default, or e.g. NAD83(CSRS) with a NAD83(CSRS) base position (geographic coordinates).
--input-crs only labels it in the _POS_info.txt. Heights are ellipsoidal, unless --vertical-crs
is given (e.g. 9245, CGVD2013a(2010), geoid model CGG2013a): the base height is then orthometric in this vertical
CRS, converted to ellipsoidal for the processing, and the picture heights are converted back to
orthometric with the geoid model at each picture (grid downloaded by PROJ if needed).

Usage:
  python ppk_pictures.py \\
      --base-logs /path/to/base_logs \\
      --base-pos 45.5572 -73.5558 10.000 \\
      [--input-crs 4617 --vertical-crs 9245] [--output /path/to/output_folder] \\
      /path/to/mission_folder /path/to/folder_of_missions
"""

import argparse
import gzip
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np
import pyproj


# GPS epoch, and the GPS-UTC offset. 18 s since 2017-01-01; bump it if a leap second is
# ever introduced.
GPS_EPOCH = datetime(1980, 1, 6)
LEAP_SECONDS = 18
SECONDS_PER_WEEK = 604800

# Base logs taken before the flight start (or after its end) by this margin, so the
# trajectory is complete at both ends.
BASE_MARGIN = timedelta(minutes=10)
# Largest gap (s) between two trajectory epochs to interpolate a picture position.
MAX_INTERP_GAP = 1.0

BASE_LOG_PATTERN = re.compile(r'^RTK\d+_(\d{12})_.*\.DAT$', re.IGNORECASE)
PICTURE_PATTERN = re.compile(r'^DJI_\d{14}_(\d{4})(_.*)?\.JPG$', re.IGNORECASE)
XMP_TAGS = ['GimbalYawDegree', 'GimbalPitchDegree', 'GimbalRollDegree']

# DJI Terra columns, plus PPK Quality (ignored by Metashape, which reads the columns by number).
POS_HEADER = ('Photo Name,Latitude,Longitude,Altitude,Yaw,Pitch,Roll,'
              'Horizontal Accuracy,Vertical Accuracy,PPK Quality')
Q_LABELS = {1: 'fix', 2: 'float', 3: 'sbas', 4: 'dgps', 5: 'single', 6: 'ppp'}

# IGS daily merged broadcast ephemerides (all constellations), mirrored by BKG. Not every
# product is available every day: the first one found is used.
EPHEMERIS_URL = 'https://igs.bkg.bund.de/root_ftp/IGS/BRDC/{date:%Y}/{date:%j}/{product}_{date:%Y%j}0000_01D_MN.rnx.gz'
EPHEMERIS_PRODUCTS = ['BRDC00IGS_R', 'BRDC00WRD_S', 'BRDC00WRD_R', 'BRDM00DLR_S']

RTKLIB_SUMMARY = ('kinematic, combined forward/backward, L1+L2, GPS+GLONASS+Galileo+BeiDou, '
                  'continuous AR (GLONASS AR off), elevation mask 15 deg')

# rnx2rtkp options: demo5 f9p_ppk.conf (RTKLIB_EX 2.5.1), with continuous ambiguity
# resolution (fix-and-hold lost the fix of whole flights), GLONASS ambiguity resolution off
# (base and rover receivers differ), no residual file, GPS week/TOW output and the base
# position given on the command line.
RTKLIB_CONF = """\
pos1-posmode       =kinematic
pos1-frequency     =l1+l2
pos1-soltype       =combined
pos1-elmask        =15
pos1-snrmask_r     =off
pos1-snrmask_b     =off
pos1-dynamics      =on
pos1-tidecorr      =off
pos1-ionoopt       =brdc
pos1-tropopt       =saas
pos1-sateph        =brdc
pos1-navsys        =45
pos2-armode        =continuous
pos2-gloarmode     =off
pos2-bdsarmode     =on
pos2-arfilter      =on
pos2-arthres       =3
pos2-arthresmin    =3
pos2-arthresmax    =3
pos2-arthres1      =0.1
pos2-arthres2      =0
pos2-arthres3      =1e-09
pos2-arthres4      =1e-05
pos2-varholdamb    =0.1
pos2-gainholdamb   =0.01
pos2-arlockcnt     =5
pos2-minfixsats    =4
pos2-minholdsats   =5
pos2-mindropsats   =10
pos2-arelmask      =25
pos2-arminfix      =20
pos2-armaxiter     =1
pos2-elmaskhold    =15
pos2-aroutcnt      =20
pos2-maxage        =30
pos2-syncsol       =off
pos2-slipthres     =0.05
pos2-dopthres      =0
pos2-rejionno      =2
pos2-rejcode       =10
pos2-niter         =1
pos2-baselen       =0
pos2-basesig       =0
out-solformat      =llh
out-outhead        =on
out-outopt         =on
out-outvel         =off
out-timesys        =gpst
out-timeform       =tow
out-timendec       =3
out-degform        =deg
out-outsingle      =off
out-maxsolstd      =0
out-height         =ellipsoidal
out-solstatic      =all
out-outstat        =off
stats-eratio1      =300
stats-eratio2      =300
stats-eratio5      =300
stats-errphase     =0.005
stats-errphaseel   =0.005
stats-errphasebl   =0
stats-errdoppler   =1
stats-snrmax       =52
stats-errsnr       =0
stats-errrcv       =0
stats-stdbias      =30
stats-stdiono      =0.03
stats-stdtrop      =0.3
stats-prnaccelh    =3
stats-prnaccelv    =1
stats-prnbias      =0.0001
stats-prniono      =0.001
stats-prntrop      =0.0001
stats-prnpos       =0
stats-clkstab      =5e-12
ant1-anttype       =
ant1-antdele       =0
ant1-antdeln       =0
ant1-antdelu       =0
ant2-postype       =llh
ant2-pos1          ={lat}
ant2-pos2          ={lon}
ant2-pos3          ={height}
ant2-anttype       =
ant2-antdele       =0
ant2-antdeln       =0
ant2-antdelu       =0
ant2-maxaveep      =1
ant2-initrst       =on
misc-timeinterp    =on
"""


def find_rtklib_tool(name, rtklib_dir):
    """Return the path of an RTKLIB console app (rnx2rtkp, convbin).

    Looked up in rtklib_dir (the binary itself, or a demo5 source tree built in place),
    then in PATH.
    """
    if rtklib_dir:
        for candidate in (os.path.join(rtklib_dir, name),
                          os.path.join(rtklib_dir, 'app', 'consapp', name, 'gcc', name)):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    path = shutil.which(name)
    if path is None:
        raise FileNotFoundError(f"{name} not found in {rtklib_dir or 'PATH'}, use --rtklib-dir")
    return path


def gps_to_utc(gps_time):
    return gps_time - timedelta(seconds=LEAP_SECONDS)


def files_with_ext(folder, ext):
    """Files of a folder with the given extension (case insensitive), sorted."""
    return sorted(os.path.join(folder, f) for f in os.listdir(folder)
                  if os.path.splitext(f)[1].lower() == ext and os.path.isfile(os.path.join(folder, f)))


def flight_files(folder):
    """Return (mrk, obs) of a flight folder, or None if it is not one."""
    mrk = files_with_ext(folder, '.mrk')
    obs = files_with_ext(folder, '.obs')
    if not mrk or not obs:
        return None
    if len(mrk) > 1:
        timestamp = [f for f in mrk if f.endswith('_Timestamp.MRK')]
        if len(timestamp) != 1:
            raise ValueError(f"Multiple .MRK files in {folder}")
        mrk = timestamp
    if len(obs) > 1:
        raise ValueError(f"Multiple .obs files in {folder}")
    return mrk[0], obs[0]


def find_missions(folders):
    """Return {mission folder: [flight folders]} for the flight folders below the given folders."""
    missions = {}
    for folder in folders:
        folder = os.path.realpath(folder)
        for root, dirs, _ in os.walk(folder):
            dirs.sort()
            if flight_files(root):
                missions.setdefault(os.path.dirname(root), []).append(root)
    return missions


def rinex_time_span(obs_path):
    """(first, last) observation times (GPS) of a RINEX observation file, from its header."""
    times = {}
    with open(obs_path, 'r', errors='replace') as f:
        for line in f:
            label = line[60:].strip()
            if label in ('TIME OF FIRST OBS', 'TIME OF LAST OBS'):
                y, mo, d, h, mi, s = line[:43].split()
                times[label] = datetime(int(y), int(mo), int(d), int(h), int(mi)) + timedelta(seconds=float(s))
            elif label == 'END OF HEADER':
                break
    if len(times) != 2:
        raise ValueError(f"No TIME OF FIRST/LAST OBS in the header of {obs_path}")
    return times['TIME OF FIRST OBS'], times['TIME OF LAST OBS']


def list_base_logs(base_dir):
    """Return [(start UTC, path)] of the base logs, sorted by start time."""
    logs = []
    for name in os.listdir(base_dir):
        match = BASE_LOG_PATTERN.match(name)
        if match:
            logs.append((datetime.strptime(match.group(1), '%Y%m%d%H%M'), os.path.join(base_dir, name)))
    return sorted(logs)


def select_base_logs(base_logs, start_utc, end_utc):
    """Base logs overlapping [start_utc, end_utc] (with BASE_MARGIN).

    The base starts a new log at every full hour, so a log lasts until the start of the
    next one, at most until the next full hour.
    """
    start_utc -= BASE_MARGIN
    end_utc += BASE_MARGIN
    selected = []
    for i, (log_start, path) in enumerate(base_logs):
        log_end = log_start.replace(minute=0) + timedelta(hours=1)
        if i + 1 < len(base_logs):
            log_end = min(log_end, base_logs[i + 1][0])
        if log_start <= end_utc and log_end > start_utc:
            selected.append((log_start, path))
    return selected


def read_mrk(mrk_path):
    """Return {index: (gps time in s since GPS epoch, N, E, V offsets in m)} of a .MRK file."""
    events = {}
    with open(mrk_path, 'r', errors='replace') as f:
        for line in f:
            fields = line.strip().split('\t')
            if len(fields) < 6:
                continue
            index = int(fields[0])
            week = int(fields[2].strip('[] '))
            seconds = week * SECONDS_PER_WEEK + float(fields[1])
            n, e, v = (float(fields[k].split(',')[0]) / 1000 for k in (3, 4, 5))
            events[index] = (seconds, n, e, v)
    return events


def read_pos(pos_path):
    """Return the rnx2rtkp solution as arrays: time (s since GPS epoch), lat, lon, h, Q, sdn, sde, sdu,
    and the program version of the header."""
    rows, program = [], 'RTKLIB'
    with open(pos_path, 'r') as f:
        for line in f:
            if line.startswith('% program'):
                program = line.split(':', 1)[1].strip()
            if line.startswith('%') or not line.strip():
                continue
            fields = line.split()
            rows.append([int(fields[0]) * SECONDS_PER_WEEK + float(fields[1])] + [float(x) for x in fields[2:6]]
                        + [float(x) for x in fields[7:10]])
    if not rows:
        raise ValueError(f"No solution in {pos_path}")
    t, lat, lon, h, q, sdn, sde, sdu = np.array(rows).T
    return {'t': t, 'lat': lat, 'lon': lon, 'h': h, 'q': q.astype(int), 'sdn': sdn, 'sde': sde, 'sdu': sdu,
            'program': program}


def interpolate(pos, t):
    """Linear interpolation of the solution at time t.

    Returns (lat, lon, h, Q, sdn, sde, sdu), Q and the standard deviations being the worst of
    the two surrounding epochs, or None if t is out of the solution or in a gap.
    """
    i = np.searchsorted(pos['t'], t)
    if i == 0 or i == len(pos['t']):
        return None
    t0, t1 = pos['t'][i - 1], pos['t'][i]
    if t1 - t0 > MAX_INTERP_GAP:
        return None
    w = (t - t0) / (t1 - t0)
    lat, lon, h = ((1 - w) * pos[k][i - 1] + w * pos[k][i] for k in ('lat', 'lon', 'h'))
    q, sdn, sde, sdu = (max(pos[k][i - 1], pos[k][i]) for k in ('q', 'sdn', 'sde', 'sdu'))
    return lat, lon, h, q, sdn, sde, sdu


def apply_offset(lat, lon, h, n, e, v):
    """Move a geographic position by a north/east/down offset (m).

    WGS84 ellipsoid, also used for GRS80 (NAD83) positions: the difference is negligible.
    """
    a, e2 = 6378137.0, 6.69437999014e-3
    phi = np.radians(lat)
    w = np.sqrt(1 - e2 * np.sin(phi) ** 2)
    radius_n = a / w
    radius_m = a * (1 - e2) / w ** 3
    return (lat + np.degrees(n / (radius_m + h)),
            lon + np.degrees(e / ((radius_n + h) * np.cos(phi))),
            h - v)


def read_gimbal(picture_path):
    """Return the gimbal (yaw, pitch, roll) of the XMP tags of a DJI picture."""
    with open(picture_path, 'rb') as f:
        head = f.read(131072).decode('latin-1')
    values = []
    for tag in XMP_TAGS:
        match = re.search(rf'drone-dji:{tag}="([^"]*)"', head)
        if match is None:
            raise ValueError(f"No drone-dji:{tag} in {picture_path}")
        values.append(float(match.group(1)))
    return values


class Ephemerides:
    """IGS daily broadcast ephemeris files, each downloaded once into a folder."""

    def __init__(self, folder):
        self.folder = folder
        self.files = {}
        self.lock = threading.Lock()

    def get(self, date):
        """Return the path of the uncompressed file of a (GPS) date, downloading it if needed."""
        with self.lock:
            if date not in self.files:
                errors = []
                for product in EPHEMERIS_PRODUCTS:
                    url = EPHEMERIS_URL.format(date=date, product=product)
                    try:
                        with urllib.request.urlopen(url, timeout=60) as response:
                            data = gzip.decompress(response.read())
                    except Exception as e:
                        errors.append(f"{os.path.basename(url)}: {e}")
                        continue
                    path = os.path.join(self.folder, os.path.basename(url)[:-3])
                    with open(path, 'wb') as f:
                        f.write(data)
                    self.files[date] = path
                    break
                else:
                    raise RuntimeError(f"Could not download the IGS ephemerides of {date}: {'; '.join(errors)}")
            return self.files[date]


class Geoid:
    """Orthometric <-> ellipsoidal heights of a geographic CRS with a vertical CRS (geoid grid)."""

    def __init__(self, horizontal_epsg, vertical_epsg):
        pyproj.network.set_network_enabled(True)
        ellipsoidal = pyproj.CRS.from_epsg(horizontal_epsg).to_3d()
        compound = pyproj.CRS.from_user_input(f"EPSG:{horizontal_epsg}+{vertical_epsg}")
        self.name = compound.sub_crs_list[1].name
        self.to_orthometric = pyproj.Transformer.from_crs(ellipsoidal, compound, always_xy=True, only_best=True)
        self.to_ellipsoidal = pyproj.Transformer.from_crs(compound, ellipsoidal, always_xy=True, only_best=True)
        self.lock = threading.Lock()  # pyproj transformers are not thread safe

    def _height(self, transformer, lat, lon, h):
        with self.lock:
            height = transformer.transform(lon, lat, h)[2]
        if not np.isfinite(height) or abs(height - h) > 200:
            raise RuntimeError(f"Geoid model of {self.name} not available at {lat}, {lon}")
        return float(height)

    def orthometric(self, lat, lon, h):
        return self._height(self.to_orthometric, lat, lon, h)

    def ellipsoidal(self, lat, lon, h):
        return self._height(self.to_ellipsoidal, lat, lon, h)


def run(cmd, cwd):
    result = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{os.path.basename(cmd[0])} failed: {result.stderr[-500:]}")


def ppk_flight(flight, base_logs, base_pos, tools, ephemerides, tmp_root, geoid=None):
    """PPK a flight folder; return (rows of the _POS.txt, summary message, info for the _POS_info.txt)."""
    name = os.path.basename(flight)
    mrk, obs = flight_files(flight)
    start, end = rinex_time_span(obs)
    logs = select_base_logs(base_logs, gps_to_utc(start), gps_to_utc(end))
    if not logs:
        raise FileNotFoundError(f"No base log between {gps_to_utc(start)} and {gps_to_utc(end)} UTC")

    work = tempfile.mkdtemp(prefix=name[:40] + '_', dir=tmp_root)
    base_raw = os.path.join(work, 'base.rtcm3')
    with open(base_raw, 'wb') as out:
        for _, path in logs:
            with open(path, 'rb') as f:
                shutil.copyfileobj(f, out)
    run([tools['convbin'], '-r', 'rtcm3', '-tr', *logs[0][0].strftime('%Y/%m/%d %H:%M:%S').split(),
         '-v', '3.04', '-od', '-os', '-o', 'base.obs', '-n', 'base.nav', 'base.rtcm3'], work)
    base_start, base_end = rinex_time_span(os.path.join(work, 'base.obs'))
    if base_end < start or base_start > end:
        raise ValueError(f"base data ({base_start:%H:%M:%S}-{base_end:%H:%M:%S} GPS) does not overlap "
                         f"the flight ({start:%H:%M:%S}-{end:%H:%M:%S} GPS)")
    nav_files = sorted({ephemerides.get(start.date()), ephemerides.get(end.date())})

    conf = os.path.join(work, 'ppk.conf')
    with open(conf, 'w') as f:
        f.write(RTKLIB_CONF.format(lat=base_pos[0], lon=base_pos[1], height=base_pos[2]))
    run([tools['rnx2rtkp'], '-k', conf, '-o', 'rover.pos', obs, 'base.obs', *nav_files], work)
    pos = read_pos(os.path.join(work, 'rover.pos'))

    events = read_mrk(mrk)
    rows, quality, missing, failed = [], [], [], []
    for picture in sorted(os.listdir(flight)):
        match = PICTURE_PATTERN.match(picture)
        if not match:
            continue
        index = int(match.group(1))
        if index not in events:
            missing.append(picture)
            continue
        t, n, e, v = events[index]
        solution = interpolate(pos, t)
        if solution is None:
            failed.append(picture)
            continue
        lat, lon, h, q, sdn, sde, sdu = solution
        lat, lon, h = (float(x) for x in apply_offset(lat, lon, h, n, e, v))
        if geoid:
            h = geoid.orthometric(lat, lon, h)
        path = os.path.join(flight, picture)
        yaw, pitch, roll = read_gimbal(path)
        rows.append(f"{path},{lat!r},{lon!r},{h!r},{yaw:g},{pitch:g},{roll:g},"
                    f"{np.hypot(sdn, sde):.4f},{sdu:.4f},{Q_LABELS.get(q, f'Q={q}')}")
        quality.append(q)

    quality = np.array(quality)
    counts = {Q_LABELS.get(q, f'Q={q}'): int((quality == q).sum()) for q in sorted(set(quality))}
    base_names = [os.path.basename(p) for _, p in logs]
    warnings = []
    if base_start > start or base_end < end:
        warnings.append(f"base data ({base_start:%H:%M:%S}-{base_end:%H:%M:%S} GPS) does not cover "
                        f"the whole flight ({start:%H:%M:%S}-{end:%H:%M:%S} GPS)")
    if missing:
        warnings.append(f"{len(missing)} pictures not in the .MRK file, skipped: {', '.join(missing[:5])}")
    if failed:
        warnings.append(f"{len(failed)} pictures without PPK solution, skipped: {', '.join(failed[:5])}")
    message = (f"{name}: {len(rows)} pictures ({', '.join(f'{n} {q}' for q, n in counts.items()) or 'none'}), "
               f"base {', '.join(base_names)}" + ''.join(f"\n  Warning: {w}" for w in warnings))
    info = {'name': name, 'pictures': len(rows), 'counts': counts, 'base_logs': base_names,
            'ephemerides': [os.path.basename(p) for p in nav_files], 'program': pos['program'], 'warnings': warnings}
    return rows, message, info


def write_info(path, infos, base_pos, crs, geoid, base_height):
    """Write the _POS_info.txt of a mission: processing settings and solution status of every flight."""
    ok = [info for info in infos if 'error' not in info]
    total = {}
    for info in ok:
        for q, n in info['counts'].items():
            total[q] = total.get(q, 0) + n
    width = max(len(info['name']) for info in infos)
    lines = [f"ppk_pictures.py run {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC",
             f"{ok[0]['program']} (rnx2rtkp, convbin)",
             f"Base position (antenna, {crs}): {base_pos[0]:.9f} {base_pos[1]:.9f} {base_pos[2]:.3f}"
             + (f" ({geoid.name}; ellipsoidal {base_height:.3f})" if geoid else " (ellipsoidal)"),
             f"Pictures CRS: {crs}, " + (f"orthometric heights ({geoid.name})" if geoid else "ellipsoidal heights"),
             f"Ephemerides: {', '.join(sorted({e for info in ok for e in info['ephemerides']}))} (IGS, BKG)",
             f"Settings: {RTKLIB_SUMMARY}",
             "",
             f"{'Flight':<{width}}  Pictures   Fix  Float  Other  Base logs"]
    for info in infos:
        if 'error' in info:
            lines.append(f"{info['name']:<{width}}  FAILED: {info['error']}")
            continue
        fix, float_ = info['counts'].get('fix', 0), info['counts'].get('float', 0)
        lines.append(f"{info['name']:<{width}}  {info['pictures']:>8}  {fix:>4}  {float_:>5}  "
                     f"{info['pictures'] - fix - float_:>5}  {', '.join(info['base_logs'])}")
        lines += [f"  Warning: {w}" for w in info['warnings']]
    pictures = sum(info['pictures'] for info in ok)
    lines += ["", f"Total: {pictures} pictures, " + ', '.join(f"{n} {q}" for q, n in total.items())]
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def try_flight(flight, *args):
    """ppk_flight, but a failed flight gives no rows and its error, so the other flights are still written."""
    try:
        return ppk_flight(flight, *args)
    except Exception as e:
        name = os.path.basename(flight)
        return [], f"{name}: FAILED: {e}", {'name': name, 'error': str(e)}


def ppk_mission(mission, flights, base_logs, base_pos, crs, geoid, tools, output_dir, overwrite, jobs):
    name = os.path.basename(mission)
    output = os.path.join(output_dir or mission, f"{name}_POS.txt")
    info_output = os.path.join(output_dir or mission, f"{name}_POS_info.txt")
    if os.path.exists(output) and not overwrite:
        return f"{output} already exists, skipped (use --overwrite to replace it)"

    # Base height used by RTKLIB: ellipsoidal.
    base_height = geoid.ellipsoidal(*base_pos) if geoid else base_pos[2]
    processing_pos = (base_pos[0], base_pos[1], base_height)
    with tempfile.TemporaryDirectory(prefix='ppk_pictures_') as tmp_root:
        ephemerides = Ephemerides(tmp_root)
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(lambda f: try_flight(f, base_logs, processing_pos, tools, ephemerides, tmp_root, geoid),
                                    flights))
    if all('error' in info for _, _, info in results):
        raise RuntimeError('; '.join(message for _, message, _ in results))

    rows = [row for flight_rows, _, _ in results for row in flight_rows]
    os.makedirs(os.path.dirname(output), exist_ok=True)
    # Same encoding as DJI Terra: UTF-8 with BOM, CRLF line endings.
    with open(output, 'w', encoding='utf-8-sig', newline='\r\n') as f:
        f.write(POS_HEADER + '\n')
        for row in rows:
            f.write(row + '\n')
    write_info(info_output, [info for _, _, info in results], base_pos, crs, geoid, base_height)
    return '\n'.join([f"{name}:"] + [f"  {message}".replace('\n', '\n  ') for _, message, _ in results]
                     + [f"  {len(rows)} pictures written to {output}"])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folders", nargs="+", help="mission folders, or folders of missions (searched recursively)")
    parser.add_argument("--base-logs", required=True, help="folder of the base station RTCM3 .DAT logs")
    parser.add_argument("--base-pos", nargs=3, type=float, required=True, metavar=("LAT", "LON", "HEIGHT"),
                        help="base antenna position (latitude, longitude, height of the antenna: ellipsoidal, "
                             "or orthometric with --vertical-crs)")
    parser.add_argument("--input-crs", type=int, default=4326,
                        help="geographic CRS of --base-pos, and so of the pictures, written in the "
                             "_POS_info.txt (e.g. 4617 for NAD83(CSRS); default: 4326, WGS84)")
    parser.add_argument("--vertical-crs", type=int,
                        help="vertical CRS of the --base-pos height and of the picture heights (e.g. 9245 for "
                             "CGVD2013a(2010)); default: ellipsoidal heights")
    parser.add_argument("--output", help="output folder of the _POS.txt files (default: each mission folder)")
    parser.add_argument("--overwrite", action="store_true", help="replace existing _POS.txt files")
    parser.add_argument("--rtklib-dir", default=os.path.expanduser("~/opt/rtklib_demo5"),
                        help="folder of rnx2rtkp and convbin, or demo5 source tree built in place "
                             "(default: %(default)s, then PATH)")
    parser.add_argument("--jobs", type=int, default=4, help="flights processed in parallel (default: %(default)s)")
    args = parser.parse_args()

    input_crs = pyproj.CRS.from_epsg(args.input_crs)
    if not input_crs.is_geographic:
        sys.exit(f"--input-crs {args.input_crs} ({input_crs.name}) is not a geographic CRS")
    crs = f"EPSG:{args.input_crs} ({input_crs.name})"
    geoid = None
    if args.vertical_crs:
        try:
            geoid = Geoid(args.input_crs, args.vertical_crs)
            geoid.ellipsoidal(*args.base_pos)
        except Exception as e:
            sys.exit(f"--vertical-crs {args.vertical_crs}: {e}")
    tools = {name: find_rtklib_tool(name, args.rtklib_dir) for name in ('rnx2rtkp', 'convbin')}
    base_logs = list_base_logs(args.base_logs)
    if not base_logs:
        sys.exit(f"No base log (RTK<n>_<YYYYMMDDHHMM>_<serial>.DAT) in {args.base_logs}")
    missions = find_missions(args.folders)
    if not missions:
        sys.exit("No flight folder (with .MRK and .obs files) found")

    for mission, flights in sorted(missions.items()):
        try:
            print(ppk_mission(mission, flights, base_logs, args.base_pos, crs, geoid, tools,
                              args.output, args.overwrite, args.jobs))
        except Exception as e:
            print(f"Failed to process mission: {mission} : {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
