#!/usr/bin/env bash
# Usage: ./verify_terra_output.sh [--cog] [--copc] [--list FILE] MISSION...
#   Checks that the outputs of process_terra_output.sh match their originals in /data, so the
#   originals can be deleted. Nothing is deleted or modified.
#   MISSION = mission name or glob pattern (quoted), searched in all year folders
#   No step flag = both steps. The output must be next to its original in /data, with the same
#   name (dom.tif -> dom.cog.tif, cloud_merged.las -> cloud_merged.copc.laz).
#   --cog:  output is a COG; same size, georeferencing, CRS, bands, types, nodata, masks;
#           same pixels (per-band checksum + computed min/max: reads every pixel)
#   --copc: same checks as lefolab-stac-src batch_pre_processing_copc_one_mission.sh -v:
#           output is a COPC (pdal info --metadata: compressed, copc, copc_info), opens with
#           pdal info, same header count, header bounds within one scale step (the original
#           header may hold unquantized bounds), original bigger than output, same srs;
#           plus every dimension of the original exists with the same count/min/max/average
#           (streamed, low RAM). ScanAngleRank: 0.006 tolerance if the original is LAS < 1.4
#           (whole degrees -> 0.006 degree steps in the COPC point formats)
#   --list FILE: write the originals that passed (safe to delete), one path per line, to FILE
#   Exit code 1 if any check failed or an output is missing.
# Ex:  ./verify_terra_output.sh 20260527_sblgeante_l2
#      ./verify_terra_output.sh --copc --list ~/deletable.txt '*_sblgeante_l2' 20260515_sbltopcroche_l2
set -euo pipefail
shopt -s nullglob

src_root=/mnt/nfs/conrad/labolaliberte_data/terra
export GDAL_PAM_ENABLED=NO   # never write .aux.xml (/data is read-only)

do_cog=0; do_copc=0; list=; missions=()
while (( $# )); do
  case "$1" in
    --cog)    do_cog=1 ;;
    --copc)   do_copc=1 ;;
    --list)   list=${2:?--list needs a file}; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    -*) echo "Unknown option: $1" >&2; exit 1 ;;
    *)  missions+=("$1") ;;
  esac
  shift
done
(( ${#missions[@]} )) || { echo "No mission given (see --help)" >&2; exit 1; }
(( do_cog + do_copc )) || { do_cog=1; do_copc=1; }

# set +u: the env's activate scripts read unset variables (PDAL_DRIVER_PATH)
set +u; source /opt/miniconda3/bin/activate untwine; set -u   # pdal, gdal, python3

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# Compares the metadata of an original ($2) and its output ($3), both JSON. $1 = cog | copc.
# Prints one line per difference and exits 1 if there is any.
read -r -d '' compare_py <<'PY' || true
import json, math, sys
mode = sys.argv[1]
src, dst = (json.load(open(p)) for p in sys.argv[2:4])
errs = []

def find(d, key):
    """First dict holding key, depth-first (pdal metadata nesting varies between commands)."""
    if isinstance(d, dict):
        if key in d:
            return d
        d = list(d.values())
    if isinstance(d, list):
        for v in d:
            r = find(v, key)
            if r is not None:
                return r
    return None

def check(what, x, y, tol=0.0):
    num = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y))
    if num and math.isnan(x) and math.isnan(y):
        return
    if (abs(x - y) <= tol) if num else (x == y):
        return
    errs.append(f"{what}: original={x!r} output={y!r}")

if mode == "cog":
    layout = dst.get("metadata", {}).get("IMAGE_STRUCTURE", {}).get("LAYOUT")
    if layout != "COG":
        errs.append(f"output is not a COG (LAYOUT={layout!r})")
    check("size", src.get("size"), dst.get("size"))
    check("geoTransform", src.get("geoTransform"), dst.get("geoTransform"))
    check("CRS", src.get("coordinateSystem", {}).get("wkt"), dst.get("coordinateSystem", {}).get("wkt"))
    sb, db = src.get("bands", []), dst.get("bands", [])
    check("band count", len(sb), len(db))
    for i, (s, d) in enumerate(zip(sb, db), 1):
        for k in ("type", "colorInterpretation", "noDataValue"):
            check(f"band {i} {k}", s.get(k), d.get(k))
        check(f"band {i} mask", s.get("mask", {}).get("flags"), d.get("mask", {}).get("flags"))
        for k in ("checksum", "computedMin", "computedMax"):
            if k not in s or k not in d:
                errs.append(f"band {i} {k} missing")
            else:
                check(f"band {i} {k}", s[k], d[k])

elif mode == "copc":
    sh, dh = find(src, "scale_x"), find(dst, "scale_x")   # LAS header metadata
    if sh is None or dh is None:
        sys.exit("no LAS header in pdal metadata")
    check("point count", sh.get("count"), dh.get("count"))
    # Coordinates may be requantized (other offset): allow one scale step
    scale = {a: max(sh.get("scale_" + a, 0), dh.get("scale_" + a, 0)) for a in "xyz"}
    for k in ("minx", "miny", "minz", "maxx", "maxy", "maxz"):
        check(k, sh.get(k), dh.get(k), scale[k[-1]])
    ss, ds = sh.get("srs") or {}, dh.get("srs") or {}
    check("SRS", ss.get("compoundwkt", ss.get("wkt")), ds.get("compoundwkt", ds.get("wkt")))
    sst, dst_ = find(src, "statistic"), find(dst, "statistic")
    if sst is None or dst_ is None:
        sys.exit("no filters.stats output in pdal metadata")
    sd = {x["name"]: x for x in sst["statistic"]}
    dd = {x["name"]: x for x in dst_["statistic"]}
    missing = [n for n in sd if n not in dd]
    if missing:
        errs.append("dimensions missing in output: " + ", ".join(missing))
    if "X" in dd and dd["X"].get("count") != dh.get("count"):
        errs.append(f"output: header says {dh.get('count')} points, {dd['X'].get('count')} read")
    for n in (n for n in sd if n in dd):
        xyz = {"X": scale["x"], "Y": scale["y"], "Z": scale["z"]}.get(n)
        check(f"{n} count", sd[n].get("count"), dd[n].get("count"))
        for k in ("minimum", "maximum", "average"):
            x, y = sd[n].get(k), dd[n].get(k)
            # Averages depend on read order (COPC = octree order): relative tolerance
            tol = xyz if xyz is not None else 1e-6
            # LAS < 1.4 stores whole degrees; COPC (formats 6-8) 0.006 degree steps
            if n == "ScanAngleRank" and sh.get("minor_version", 4) < 4:
                tol = max(tol, 0.006)
            if k == "average" and isinstance(x, (int, float)):
                tol = max(tol, 1e-9 * abs(x))
            check(f"{n} {k}", x, y, tol)

for e in errs:
    print(e)
sys.exit(1 if errs else 0)
PY

n_ok=0; n_fail=0; n_missing=0; deletable=()

# Record and print a result: $1 = OK | FAIL | MISSING, $2 = original (in $dir), $3 = details
record() {
  case "$1" in
    OK)      n_ok=$((n_ok + 1)); deletable+=("$dir/$2") ;;
    FAIL)    n_fail=$((n_fail + 1)) ;;
    MISSING) n_missing=$((n_missing + 1)) ;;
  esac
  echo "    $1${3:+: ${3//$'\n'/$'\n'      }}"
}

# gdalinfo JSON of raster $1 into $2, with checksum and exact min/max (reads every pixel)
tif_meta() {
  gdalinfo -json -mm -checksum "$1" > "$2"
}

# pdal metadata of point cloud $1 into $2: header + filters.stats over all points in stream
# mode (pdal info --stats would load the whole cloud in RAM)
pc_meta() {
  python3 -c 'import json,sys; print(json.dumps({"pipeline": [
    {"type": "readers.las", "filename": sys.argv[1]},
    {"type": "filters.stats"}, {"type": "writers.null"}]}))' "$1" > "$tmp/pipeline.json"
  pdal pipeline --stream --metadata "$2" "$tmp/pipeline.json"
}

# Checks of lefolab-stac-src batch_pre_processing_copc_one_mission.sh -v (lib_pdal2.sh):
# original $1, COPC $2. Prints one line per failed check; returns 1 if any failed.
stac_copc_checks() {
  local src=$1 dst=$2 errs=() a b
  pdal info --metadata "$src" > "$tmp/src_info.json" 2> "$tmp/err" \
    && pdal info --metadata "$dst" > "$tmp/dst_info.json" 2>> "$tmp/err" \
    || { echo "pdal info --metadata failed: $(tail -n 3 "$tmp/err")"; return 1; }
  # is_copc
  [[ $(jq -r '.metadata.compressed' "$tmp/dst_info.json") == true \
    && $(jq -r '.metadata.copc' "$tmp/dst_info.json") == true \
    && $(jq -r '.metadata.copc_info' "$tmp/dst_info.json") != null ]] \
    || errs+=("output is not a COPC (pdal info --metadata: compressed/copc/copc_info)")
  # open_copc
  pdal info "$dst" > /dev/null 2> "$tmp/err" \
    || errs+=("output does not open with pdal info: $(tail -n 3 "$tmp/err")")
  # compare_statistics: same count; bounds within one scale step (largest of the two files)
  a=$(jq -r --slurpfile d "$tmp/dst_info.json" '.metadata as $s | $d[0].metadata as $o
    | (if $s.count != $o.count then "header count: original=\($s.count) output=\($o.count)"
       else empty end),
      ("minx","miny","minz","maxx","maxy","maxz" | . as $k
       | ([$s["scale_" + $k[3:]], $o["scale_" + $k[3:]]] | max) as $t
       | select(($s[$k] - $o[$k]) | fabs > $t)
       | "header \($k): original=\($s[$k]) output=\($o[$k]) (tolerance \($t))")' \
    "$tmp/src_info.json")
  [[ -z $a ]] || errs+=("$a")
  # compare_files_by_size: original must be bigger than the COPC
  a=$(stat -c %s "$src"); b=$(stat -c %s "$dst")
  (( a > b )) || errs+=("output is not smaller than original: original=$a output=$b bytes")
  # compare_srs
  [[ $(jq -c '.metadata.srs' "$tmp/src_info.json") == "$(jq -c '.metadata.srs' "$tmp/dst_info.json")" ]] \
    || errs+=("srs differ (pdal info --metadata .metadata.srs)")
  (( ${#errs[@]} )) || return 0
  printf '%s\n' "${errs[@]}"
  return 1
}

# Verify /data file $1 against its output (same name, extension $2); $3 = cog | copc
verify() {
  local f=$1 o=$dir/${1%.*}$2 r start=$SECONDS
  if [[ ! -e $o ]]; then
    echo "  $f"; record MISSING "$f" "no ${f%.*}$2 found"; return 0
  fi
  echo "  $f -> $o"
  if [[ $3 == cog ]]; then
    tif_meta "$dir/$f" "$tmp/src.json" 2> "$tmp/err" \
      && tif_meta "$o" "$tmp/dst.json" 2>> "$tmp/err" \
      || { record FAIL "$f" "gdalinfo failed: $(tail -n 3 "$tmp/err")"; return 0; }
  else
    if ! r=$(stac_copc_checks "$dir/$f" "$o"); then
      record FAIL "$f" "$r"; return 0
    fi
    pc_meta "$dir/$f" "$tmp/src.json" 2> "$tmp/err" \
      && pc_meta "$o" "$tmp/dst.json" 2>> "$tmp/err" \
      || { record FAIL "$f" "pdal failed: $(tail -n 3 "$tmp/err")"; return 0; }
  fi
  if r=$(python3 -c "$compare_py" "$3" "$tmp/src.json" "$tmp/dst.json" 2>&1); then
    record OK "$f" "identical ($((SECONDS - start))s)"
  else
    record FAIL "$f" "$r"
  fi
}

# Resolve missions -> folders (year = parent folder, found automatically)
dirs=()
for p in "${missions[@]}"; do
  found=("$src_root"/*/$p/)
  (( ${#found[@]} )) || echo "WARNING: no mission matches '$p'" >&2
  dirs+=("${found[@]}")
done

for dir in "${dirs[@]}"; do
  dir=${dir%/}
  m=$(basename "$dir")
  year=$(basename "$(dirname "$dir")")
  echo "===== $year/$m ====="
  cd "$dir"

  if (( do_cog )); then
    for f in *.tif; do
      [[ "$f" == *.cog.tif ]] && continue
      verify "$f" .cog.tif cog
    done
  fi

  if (( do_copc )); then
    for f in *.las *.laz; do
      [[ "$f" == *.copc.laz ]] && continue
      verify "$f" .copc.laz copc
    done
  fi
done

echo "===== Summary ====="
echo "OK: $n_ok   FAIL: $n_fail   MISSING: $n_missing"
if (( ${#deletable[@]} )); then
  echo "Originals safe to delete:"
  printf '  %s\n' "${deletable[@]}"
fi
if [[ -n $list ]]; then
  : > "$list"
  (( ${#deletable[@]} )) && printf '%s\n' "${deletable[@]}" > "$list"
  echo "List written to $list"
fi
(( n_fail + n_missing == 0 ))
