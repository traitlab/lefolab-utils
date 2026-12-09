#!/usr/bin/env bash
# Usage: ./process_terra_output.sh [--rename] [--cog] [--copc] MISSION...
#   MISSION = mission name or glob pattern (quoted), searched in all year folders
#   No step flag = all steps. /data is read-only: everything is written to /upload/_data.
#   --rename: COG/COPC outputs get standard names (dom.tif -> <m>_rgb_lidar.cog.tif, ...)
#             and the Quality Report PDF is copied as <m>_report.pdf
#   --copc: point clouds > 40 GB uncompressed use untwine, smaller ones use pdal translate
#           (writers.copc loads everything in RAM); both build on /scratch, then copy to NFS
# Ex:  ./process_terra_output.sh --rename 20260527_sblgeante_l2
#      ./process_terra_output.sh --cog --copc '*_sblgeante_l2' 20260515_sbltopcroche_l2
set -euo pipefail
shopt -s nullglob

src_root=/mnt/nfs/conrad/labolaliberte_data/terra
out_root=/mnt/nfs/conrad/labolaliberte_upload/_data/terra
untwine=untwine       # from the untwine conda env (activated below)
untwine_min_gb=40     # uncompressed size (points x point_length) above which untwine is used
scratch=/scratch      # local disk for untwine temp + output (writing directly to NFS fails)

do_rename=0; do_cog=0; do_copc=0; missions=()
for a in "$@"; do
  case "$a" in
    --rename) do_rename=1 ;;
    --cog)    do_cog=1 ;;
    --copc)   do_copc=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    -*) echo "Unknown option: $a" >&2; exit 1 ;;
    *)  missions+=("$a") ;;
  esac
done
(( ${#missions[@]} )) || { echo "No mission given (see --help)" >&2; exit 1; }
(( do_rename + do_cog + do_copc )) || { do_rename=1; do_cog=1; do_copc=1; }

# set +u: the env's activate scripts read unset variables (PDAL_DRIVER_PATH)
set +u; source /opt/miniconda3/bin/activate untwine; set -u   # pdal, untwine, gdal, python3

# Output stem (no extension) for a /data file: standard name if --rename, else unchanged
stem() {
  local b=${1%.*}
  if (( do_rename )); then
    case "$1" in
      dom.tif)          b=${m}_rgb_lidar ;;
      dem.tif)          b=${m}_dtm ;;
      dsm.tif)          b=${m}_dsm ;;
      cloud_merged.las) b=${m}_lidar ;;
    esac
  fi
  echo "$b"
}

# True (and print) if output file $1 already exists in /upload/_data or /data
exists() {
  if [[ -e "$out/$1" ]]; then echo "$2 -> $1 exists in /upload/_data, skip"; return 0; fi
  if [[ -e "$dir/$1" ]]; then echo "$2 -> $1 exists in /data, skip"; return 0; fi
  return 1
}

# Uncompressed point data size in bytes (points x point_length), from the header only
las_bytes() {
  pdal info --metadata "$1" | python3 -c \
    'import json,sys; m=json.load(sys.stdin)["metadata"]; print(m["count"]*m["point_length"])'
}

# COPC $1 -> $out/$2: build on local scratch, then copy to NFS (.part + mv, so no partial file)
# Both untwine and pdal writers.copc fail when writing directly to NFS. $3 = untwine | pdal
copc_build() {
  local work rc=0
  work=$(mktemp -d "$scratch/copc_XXXXXX")
  { if [[ $3 == untwine ]]; then
      "$untwine" --files="$1" --output_dir="$work/$2" --temp_dir="$work/tmp"
    else
      pdal translate "$1" "$work/$2" \
        --writers.copc.forward=all \
        --writers.copc.threads=$(nproc)
    fi; } \
    && mkdir -p "$out" \
    && cp -- "$work/$2" "$out/$2.part" \
    && mv -- "$out/$2.part" "$out/$2" \
    || rc=$?
  rm -rf "$work"
  (( rc == 0 )) || { rm -f "$out/$2.part"; echo "$3 failed for $1" >&2; }
  return $rc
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
  out="$out_root/$year/$m"
  echo "===== $year/$m ====="
  cd "$dir"

  if (( do_rename )); then
    for p in "Quality Report-"*.pdf; do
      exists "${m}_report.pdf" "$p" && continue
      mkdir -p "$out"
      cp -v -- "$p" "$out/${m}_report.pdf"
    done
  fi

  if (( do_cog )); then
    for f in *.tif; do
      [[ "$f" == *.cog.tif ]] && continue
      name="$(stem "$f").cog.tif"
      exists "$name" "$f" && continue
      t=$(gdalinfo "$f" | grep -o 'Type=[A-Za-z0-9]*' | head -1 | cut -d= -f2)
      case "$t" in Float32|Float64) pr=3 ;; *) pr=2 ;; esac
      echo "$f -> $name (PREDICTOR=$pr)"
      mkdir -p "$out"
      gdal_translate -of COG \
        -co COMPRESS=DEFLATE -co PREDICTOR=$pr -co LEVEL=9 \
        -co BIGTIFF=IF_SAFER -co BLOCKSIZE=128 -co OVERVIEWS=AUTO \
        -co NUM_THREADS=ALL_CPUS \
        "$f" "$out/$name.part" \
        && mv -- "$out/$name.part" "$out/$name" \
        || { rm -f "$out/$name.part"; echo "gdal_translate failed for $f" >&2; exit 1; }
    done
  fi

  if (( do_copc )); then
    for f in *.las *.laz; do
      [[ "$f" == *.copc.laz ]] && { echo "$f -> already COPC, skip"; continue; }
      name="$(stem "$f").copc.laz"
      exists "$name" "$f" && continue
      bytes=$(las_bytes "$f")
      gb=$(( bytes / 1024**3 ))
      if (( bytes > untwine_min_gb * 1024**3 )); then
        echo "$f -> $name (untwine, ${gb} GB uncompressed)"
        copc_build "$f" "$name" untwine
      else
        echo "$f -> $name (pdal, ${gb} GB uncompressed)"
        copc_build "$f" "$name" pdal
      fi
    done
  fi
done
echo "Done."
