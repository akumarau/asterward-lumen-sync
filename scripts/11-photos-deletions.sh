#!/usr/bin/env bash
# 11-photos-deletions.sh
# Asterward Lumen Sync, Photos source. Handle items deleted in iCloud.
#
# A ledger item that Photos no longer has (Recently Deleted counts as deleted)
# has its library files MOVED, never deleted, to
# DEST_LIBRARY/_Deleted_in_iCloud/<date>/, raw partners and sidecars included.
# Only files that came from iCloud are moved. Hidden items always count as
# present. Then remove them in Lightroom: Library > Find All Missing Photos.
#
# DELETIONS_APPLY=0 writes the report without moving anything.
# DELETIONS_MAX_FRACTION (default 0.05) stops the run if more than that share of
# synced items looks deleted, which usually means Photos had not finished syncing.

set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib/common.sh"
[[ "$LUMEN_SOURCE" == "photos" ]] || die "Set LUMEN_SOURCE=photos in $CONFIG_FILE to use the Photos app."
require_mount
: "${DEST_LIBRARY:?Set DEST_LIBRARY in $CONFIG_FILE}"
MAN="$TARGET_ROOT/manifests"
SNAP="$MAN/photos-snapshot.json"
LOG_FILE="$TARGET_ROOT/logs/11-photos-deletions-$(date -u +%Y%m%dT%H%M%SZ).log"
[[ -s "$SNAP" && -s "$MAN/ledger.csv" ]] || die "Run lumen-sync photos-pull first."
REPORT="$MAN/11-deleted-in-icloud-$(date +%Y%m%d).csv"
PY="$PROJECT_ROOT/scripts/lib/photos_pull.py"

python3 "$PY" deletions "$SNAP" "$MAN/ledger.csv" "$DEST_LIBRARY" "$REPORT" \
    "${DELETIONS_MAX_FRACTION:-0.05}" "${DELETIONS_APPLY:-1}" 2>&1 | tee -a "$LOG_FILE"
RC=${PIPESTATUS[0]}
python3 "$PY" due "$DEST_LIBRARY" "${DELETED_HOLD_DAYS:-90}" 2>&1 | tee -a "$LOG_FILE"
log "Report: $REPORT"
exit "$RC"
