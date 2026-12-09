#!/usr/bin/env bash
# 10-photos-pull.sh
# Asterward Lumen Sync, Photos source. Export new items from the Photos app.
#
# Reads the Photos library with osxphotos (needs Full Disk Access for the app
# that runs this). Exports ORIGINALS only (no edits), with Live Photo videos
# and raw partners, into PHOTOS_ROOT/staging/YYYY/YYYY-MM. Items that are only
# in iCloud are downloaded by Photos first. Hidden items are never read.
#
# First run: builds manifests/ledger.csv from the icloudpd migration, so the
# ~33,000 photos already in the library are not exported again.
# Afterwards: match, then copy-new (which moves staged files into the library).

set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib/common.sh"
[[ "$LUMEN_SOURCE" == "photos" ]] || die "Set LUMEN_SOURCE=photos in $CONFIG_FILE to use the Photos app."

require_mount
mkdir -p "$TARGET_ROOT"/{staging,logs,manifests,skipped}
LOG_FILE="$TARGET_ROOT/logs/10-photos-pull-$(date -u +%Y%m%dT%H%M%SZ).log"
MAN="$TARGET_ROOT/manifests"
PY="$PROJECT_ROOT/scripts/lib/photos_pull.py"
LEDGER="$MAN/ledger.csv"
STAGED="$MAN/photos-staged.csv"
SNAP="$MAN/photos-snapshot.json"
BASELINE_CUTOFF="${BASELINE_CUTOFF:-2026-11-09T00:00:00}"
PULL_MIN_FREE_GB="${PULL_MIN_FREE_GB:-60}"
EXPORT_TIMEOUT="${EXPORT_TIMEOUT:-300}"
USE_PHOTOKIT="${USE_PHOTOKIT:-0}"

check_free_space "$PULL_MIN_FREE_GB"
log "Reading the Photos library"
osxphotos_py "$PY" snapshot "$LEDGER" "$SNAP" 2>&1 | tee -a "$LOG_FILE"
[[ -s "$SNAP" ]] || die "Could not read the Photos library. Does the running app have Full Disk Access?"

if [[ ! -s "$LEDGER" ]]; then
    [[ -d "$ICLOUDPD_ROOT/originals" ]] || die "No ledger and no icloudpd mirror at $ICLOUDPD_ROOT/originals to build one from."
    log "First run: linking Photos items to the icloudpd migration (cutoff $BASELINE_CUTOFF)"
    python3 "$PY" baseline "$SNAP" "$ICLOUDPD_ROOT/originals" "$ICLOUDPD_ROOT/manifests/07-copy-new.csv" \
        "$LEDGER" "$BASELINE_CUTOFF" 2>&1 | tee -a "$LOG_FILE"
fi

TODO="$MAN/photos-todo.txt"
python3 "$PY" plan "$SNAP" "$LEDGER" "$STAGED" "$TODO" 2>&1 | tee -a "$LOG_FILE"
if [[ -n "${PULL_LIMIT:-}" ]]; then
    # awk, not head: macOS head refuses a count of 0, and 0 means "plan only".
    awk -v n="$PULL_LIMIT" 'NR <= n' "$TODO" > "$TODO.tmp"
    mv "$TODO.tmp" "$TODO"
    log "PULL_LIMIT=$PULL_LIMIT: exporting only the first $PULL_LIMIT items this run"
fi

STAMP="$TARGET_ROOT/.last-export-start"
touch "$STAMP"
set +e
osxphotos_py "$PY" export "$SNAP" "$TODO" "$TARGET_ROOT/staging" "$STAGED" "$EXPORT_TIMEOUT" "$USE_PHOTOKIT" \
    2>&1 | tee -a "$LOG_FILE"
RC=${PIPESTATUS[0]}
set -e

# Like icloudpd --set-exif-datetime: give images without a capture time the
# Photos date (already set as the file time). Staged copies only.
ext_predicate jpg jpeg heic heif tif tiff png
corpus_find "$TARGET_ROOT/staging" -cnewer "$STAMP" "${EXT_PRED[@]}" \
    | xargs -0 exiftool -q -m -P -overwrite_original -if 'not $DateTimeOriginal' \
        '-DateTimeOriginal<FileModifyDate' 2>> "$LOG_FILE" || true

if (( RC == 0 )); then
    log "Photos pull complete. Next: lumen-sync match, then lumen-sync copy-new"
else
    log "Photos pull finished with failures. They are retried on the next run."
fi
exit "$RC"
