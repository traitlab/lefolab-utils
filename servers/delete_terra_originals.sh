#!/usr/bin/env bash
# Usage: ./delete_terra_originals.sh [--yes] FILE
#   Deletes the originals listed in FILE (written by verify_terra_output.sh --list), one path
#   per line. Before asking, every path is checked again; a path is skipped if:
#     - it is not a regular file under /data/terra (no symlink, no "..")
#     - it is itself an output (*.cog.tif, *.copc.laz) or not a .tif/.las/.laz
#     - its output (dom.tif -> dom.cog.tif, x.las -> x.copc.laz) is missing or empty
#     - it was modified after FILE was written (the verification may be out of date)
#   Shows what will be deleted and the total size, then asks for confirmation.
#   --yes: delete without asking
#   Exit code 1 if any path was skipped or could not be deleted.
# Ex:  ./delete_terra_originals.sh ~/deletable.txt
set -euo pipefail

src_root=/mnt/nfs/conrad/labolaliberte_data/terra

yes=0; list=
while (( $# )); do
  case "$1" in
    --yes) yes=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    -*) echo "Unknown option: $1" >&2; exit 1 ;;
    *)  [[ -z $list ]] || { echo "Only one FILE allowed" >&2; exit 1; }; list=$1 ;;
  esac
  shift
done
[[ -n $list ]] || { echo "No FILE given (see --help)" >&2; exit 1; }
[[ -f $list ]] || { echo "Not a file: $list" >&2; exit 1; }

todo=(); total=0; n_skip=0

skip() { n_skip=$((n_skip + 1)); echo "  SKIP $1: $2"; }

echo "===== Checking $list ====="
while IFS= read -r f || [[ -n $f ]]; do
  [[ -z ${f//[[:space:]]/} ]] && continue
  case "$f" in
    "$src_root"/*) ;;
    *) skip "$f" "not under $src_root"; continue ;;
  esac
  [[ $f == *"/../"* || $f == *"/./"* ]] && { skip "$f" "path contains . or .."; continue; }
  [[ -L $f ]] && { skip "$f" "symlink"; continue; }
  [[ -f $f ]] || { skip "$f" "not found or not a regular file"; continue; }
  case "$f" in
    *.cog.tif|*.copc.laz) skip "$f" "is an output, not an original"; continue ;;
    *.tif)     o=${f%.*}.cog.tif ;;
    *.las|*.laz) o=${f%.*}.copc.laz ;;
    *) skip "$f" "not a .tif/.las/.laz"; continue ;;
  esac
  [[ -s $o ]] || { skip "$f" "output $(basename "$o") missing or empty"; continue; }
  [[ $f -nt $list ]] && { skip "$f" "modified after $list was written"; continue; }
  size=$(stat -c %s -- "$f")
  total=$((total + size))
  todo+=("$f")
  printf '  %8s  %s\n' "$(numfmt --to=iec "$size")" "$f"
done < "$list"

echo "===== Summary ====="
echo "To delete: ${#todo[@]} files, $(numfmt --to=iec "$total")   Skipped: $n_skip"
(( ${#todo[@]} )) || { echo "Nothing to delete."; (( n_skip == 0 )); exit; }

if (( ! yes )); then
  [[ -t 0 ]] || { echo "Not a terminal: use --yes to delete without asking" >&2; exit 1; }
  read -r -p "Delete these ${#todo[@]} files? [y/N] " ans
  [[ $ans == [yY] || $ans == [yY][eE][sS] ]] || { echo "Nothing deleted."; exit 1; }
fi

n_del=0; n_err=0
for f in "${todo[@]}"; do
  if rm -- "$f"; then n_del=$((n_del + 1)); echo "  deleted $f"
  else n_err=$((n_err + 1)); fi
done

echo "Deleted: $n_del   Errors: $n_err   Skipped: $n_skip"
(( n_skip + n_err == 0 ))
