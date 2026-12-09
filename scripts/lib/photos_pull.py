#!/usr/bin/env python3
"""Asterward Lumen Sync, Photos app source.

Reads the Photos app library (through osxphotos) instead of the iCloud web
service. Keeps a ledger that links each Photos item to the file(s) it became in
DEST_LIBRARY, so a later run can tell what is new and what was deleted.

Hidden items are filtered out at the first read. They are never exported,
listed or moved, and they never count as deleted.

Subcommands that need osxphotos (run with the osxphotos interpreter):
  snapshot  <ledger.csv> <out.json> [library]
  export    <snapshot.json> <todo.txt> <staging> <staged.csv> [timeout] [photokit]

Subcommands that are pure Python (tested offline):
  baseline     <snapshot.json> <originals> <copy_manifest.csv> <ledger.csv> <cutoff_iso>
  plan         <snapshot.json> <ledger.csv> <staged.csv> <todo.txt>
  deletions    <snapshot.json> <ledger.csv> <dest_library> <report.csv> <max_fraction> <apply 0|1>
  ledger-update <ledger.csv> <staged.csv> <copy_manifest.csv> <match.csv> <staging> <skipped_dir>
  due          <dest_library> <days>
"""

import csv
import json
import os
import re
import shutil
import sys
from datetime import datetime, timedelta

LEDGER_FIELDS = ["uuid", "role", "status", "source_relpath", "destination", "linked_by", "updated"]
STAGED_FIELDS = ["uuid", "relpath", "size_bytes", "date", "staged"]
DELETED_DIR = "_Deleted_in_iCloud"
# Statuses whose destination file came from iCloud and may be moved on deletion.
MOVABLE = {"linked", "copied"}


def now():
    return datetime.now().isoformat(timespec="seconds")


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def write_csv(path, fields, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    os.replace(tmp, path)


def staged_path(ledger_csv):
    """photos-staged.csv sits beside the ledger in manifests/."""
    return os.path.join(os.path.dirname(os.path.abspath(ledger_csv)), "photos-staged.csv")


def load_snapshot(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# snapshot: the only place the Photos library is read
# ---------------------------------------------------------------------------
def cmd_snapshot(ledger_csv, out_json, library=None):
    import osxphotos  # noqa: needs the osxphotos interpreter

    db = osxphotos.PhotosDB(dbfile=library) if library else osxphotos.PhotosDB()
    # All items not in Recently Deleted, hidden included, used ONLY to answer
    # "does this ledger item still exist". Nothing about them is written.
    alive = set()
    items = []
    for p in db.photos(intrash=False):
        alive.add(p.uuid)
        if p.hidden or p.intrash or getattr(p, "shared", False) or getattr(p, "syndicated", False):
            continue
        if getattr(p, "shared_moment", False):
            continue
        d = p.date
        items.append({
            "uuid": p.uuid,
            "filename": p.original_filename or "",
            "size": p.original_filesize or 0,
            "date": d.isoformat() if d else "",
            "added": p.date_added.isoformat() if p.date_added else "",
            "movie": bool(p.ismovie),
            "raw_pair": bool(p.has_raw),
        })
    ledger_ids = {r["uuid"] for r in read_csv(ledger_csv)}
    missing = sorted(ledger_ids - alive)
    # Exported but not yet in the library: tracked too, so deletions can drop
    # them from the staged list.
    staged_ids = {r["uuid"] for r in read_csv(staged_path(ledger_csv))}
    missing_staged = sorted(staged_ids - alive)
    snap = {"taken": now(), "items": items, "missing_ledger_uuids": missing,
            "missing_staged_uuids": missing_staged, "library_count": len(alive)}
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(snap, fh)
    print("Photos items: %d visible (Hidden, shared and Recently Deleted left out). "
          "Ledger items no longer in Photos: %d" % (len(items), len(missing)))
    return 0


# ---------------------------------------------------------------------------
# baseline: link items already migrated by icloudpd to their Photo Library file
# ---------------------------------------------------------------------------
def index_originals(originals):
    """name.lower() -> [(relpath, size)] for every file in the icloudpd mirror."""
    idx = {}
    for root, dirs, files in os.walk(originals):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if f.startswith("._") or f.startswith(".") or f.lower().endswith((".xmp", ".part")):
                continue
            full = os.path.join(root, f)
            rel = os.path.relpath(full, originals)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            idx.setdefault(f.lower(), []).append((rel, size))
    return idx


def find_primary(item, idx):
    """Exact name+size, or icloudpd's size-suffixed name. Fallback: a unique
    name in the item's month folder or a neighbour (icloudpd may have changed
    the size with --set-exif-datetime)."""
    name, size = item["filename"], int(item["size"] or 0)
    if not name:
        return None, ""
    stem, ext = os.path.splitext(name)
    for cand in (name, "%s-%d%s" % (stem, size, ext)):
        for rel, sz in idx.get(cand.lower(), []):
            if size and sz == size:
                return rel, "name_size"
    hits = idx.get(name.lower(), [])
    if item.get("date"):
        d = datetime.fromisoformat(item["date"])
        months = {(d + timedelta(days=k)).strftime("%Y/%Y-%m") for k in (-31, 0, 31)}
        hits = [h for h in hits if os.path.dirname(h[0]) in months]
    if len(hits) == 1:
        return hits[0][0], "name_month"
    return None, ""


def companions(primary_rel, idx_by_dir):
    """Raw partner and Live Photo video icloudpd saved beside the primary."""
    folder, base = os.path.split(primary_rel)
    stem = os.path.splitext(base)[0].lower()
    out = []
    for f in idx_by_dir.get(folder, []):
        if f.lower() == base.lower():
            continue
        fs = os.path.splitext(f)[0].lower()
        if fs == stem or fs == stem + "_hevc":
            out.append(os.path.join(folder, f))
    return out


def cmd_baseline(snapshot_json, originals, copy_manifest, ledger_csv, cutoff_iso):
    snap = load_snapshot(snapshot_json)
    cutoff = datetime.fromisoformat(cutoff_iso)
    existing = {r["uuid"] for r in read_csv(ledger_csv)}
    idx = index_originals(originals)
    by_dir = {}
    for entries in idx.values():
        for rel, _ in entries:
            by_dir.setdefault(os.path.dirname(rel), []).append(os.path.basename(rel))
    copied = {}
    for r in read_csv(copy_manifest):
        if r["status"] in ("copied", "already_present"):
            copied[r["relpath"]] = r["destination"]
    rows = read_csv(ledger_csv)
    counts = {}
    for it in snap["items"]:
        if it["uuid"] in existing:
            continue
        added = datetime.fromisoformat(it["added"]) if it.get("added") else None
        if added and added.tzinfo and not cutoff.tzinfo:
            added = added.replace(tzinfo=None)
        prim, how = find_primary(it, idx)
        if not prim:
            # Added after the last full icloudpd pass: left for photos-pull.
            if added is None or added >= cutoff:
                counts["new_since_cutoff"] = counts.get("new_since_cutoff", 0) + 1
                continue
            rows.append({"uuid": it["uuid"], "role": "primary", "status": "unlinked",
                         "source_relpath": "", "destination": "", "linked_by": "", "updated": now()})
            counts["unlinked"] = counts.get("unlinked", 0) + 1
            continue
        for role, rel in [("primary", prim)] + [("companion", c) for c in companions(prim, by_dir)]:
            dest = copied.get(rel, "")
            status = "linked" if dest else "in_catalogue"
            rows.append({"uuid": it["uuid"], "role": role, "status": status, "source_relpath": rel,
                         "destination": dest, "linked_by": how, "updated": now()})
            counts[status] = counts.get(status, 0) + 1
    write_csv(ledger_csv, LEDGER_FIELDS, rows)
    print("Baseline: " + ", ".join("%s %d" % kv for kv in sorted(counts.items())))
    return 0


# ---------------------------------------------------------------------------
# plan: which visible items still need exporting
# ---------------------------------------------------------------------------
def cmd_plan(snapshot_json, ledger_csv, staged_csv, todo_txt):
    snap = load_snapshot(snapshot_json)
    known = {r["uuid"] for r in read_csv(ledger_csv)} | {r["uuid"] for r in read_csv(staged_csv)}
    todo = [it for it in snap["items"] if it["uuid"] not in known]
    with open(todo_txt, "w", encoding="utf-8") as fh:
        for it in todo:
            fh.write(it["uuid"] + "\n")
    gb = sum(int(it["size"] or 0) for it in todo) / 1e9
    print("To export: %d items, about %.1f GB" % (len(todo), gb))
    return 0


# ---------------------------------------------------------------------------
# export: originals only, into staging/YYYY/YYYY-MM
# ---------------------------------------------------------------------------
def cmd_export(snapshot_json, todo_txt, staging, staged_csv, timeout="300", photokit="0"):
    import osxphotos  # noqa
    from osxphotos import ExportOptions, PhotoExporter

    snap = load_snapshot(snapshot_json)
    meta = {it["uuid"]: it for it in snap["items"]}
    with open(todo_txt, encoding="utf-8") as fh:
        todo = [u.strip() for u in fh if u.strip() in meta]
    if not todo:
        print("Nothing to export.")
        return 0
    db = osxphotos.PhotosDB()
    opts = ExportOptions(download_missing=True, use_photokit=(photokit == "1"), edited=False,
                         live_photo=True, raw_photo=True, overwrite=False, increment=True,
                         timeout=int(timeout))
    staged = read_csv(staged_csv)
    # Files left by an interrupted run (written but never recorded) are parked
    # in staging/../skipped/orphans-<date>, so each item is exported cleanly.
    recorded = {r["relpath"] for r in staged}
    parked = 0
    for root, dirs, files in os.walk(staging):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if f.startswith("."):
                continue
            rel = os.path.relpath(os.path.join(root, f), staging)
            if rel not in recorded:
                _park(os.path.join(root, f), os.path.join(os.path.dirname(staging), "skipped",
                      "orphans-" + datetime.now().strftime("%Y%m%d"), rel))
                parked += 1
    if parked:
        print("Parked %d unrecorded files from an interrupted run" % parked, flush=True)
    if not os.path.exists(staged_csv):
        write_csv(staged_csv, STAGED_FIELDS, [])
    ok = failed = 0
    for i, uuid in enumerate(todo, 1):
        p = db.get_photo(uuid)
        if p is None or p.hidden or p.intrash:
            continue
        d = p.date
        folder = os.path.join(staging, d.strftime("%Y"), d.strftime("%Y-%m"))
        os.makedirs(folder, exist_ok=True)
        try:
            res = PhotoExporter(p).export(folder, options=opts)
            files = list(res.exported) + list(getattr(res, "skipped", []))
            if not files or getattr(res, "missing", None):
                raise RuntimeError("missing original (not downloaded): %s" % (res.missing or "no file"))
        except Exception as e:  # keep going, the next run retries
            failed += 1
            print("FAILED %s %s: %s" % (uuid, p.original_filename, e), flush=True)
            continue
        ts = d.timestamp()
        new_rows = []
        for f in files:
            try:
                os.utime(f, (ts, ts))
            except OSError:
                pass
            new_rows.append({"uuid": uuid, "relpath": os.path.relpath(f, staging),
                             "size_bytes": os.path.getsize(f), "date": d.isoformat(), "staged": now()})
        # Recorded straight away, so a restart never leaves unrecorded files.
        with open(staged_csv, "a", encoding="utf-8", newline="") as fh:
            csv.DictWriter(fh, fieldnames=STAGED_FIELDS).writerows(new_rows)
        ok += 1
        if i % 25 == 0:
            print("exported %d of %d" % (i, len(todo)), flush=True)
    print("Exported: %d items, failed: %d (retried next run)" % (ok, failed))
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# deletions: move files of items gone from Photos into _Deleted_in_iCloud
# ---------------------------------------------------------------------------
def cmd_deletions(snapshot_json, ledger_csv, dest_library, report_csv, max_fraction, apply):
    snap = load_snapshot(snapshot_json)
    gone = set(snap.get("missing_ledger_uuids", []))
    rows = read_csv(ledger_csv)
    movable_ids = {r["uuid"] for r in rows if r["status"] in MOVABLE}
    hit = [r for r in rows if r["uuid"] in gone and r["status"] in MOVABLE]
    hit_ids = {r["uuid"] for r in hit}
    limit = float(max_fraction)
    if movable_ids and len(hit_ids) > limit * len(movable_ids):
        print("STOP: %d of %d synced items look deleted, more than the %.0f%% safety limit. "
              "Is Photos fully synced? Nothing moved." % (len(hit_ids), len(movable_ids), limit * 100))
        return 2
    stamp = datetime.now().strftime("%Y-%m-%d")
    base = os.path.join(dest_library, DELETED_DIR, stamp)
    # A library file can be linked to more than one Photos item (duplicates in
    # Photos, a JPEG and a DNG imported as separate items, or a loose
    # name-in-month link). It moves only when every item using it is gone.
    in_use = {r["destination"] for r in rows if r["uuid"] not in gone and r["destination"]}
    report = []
    moved = 0
    for r in hit:
        src = r["destination"]
        rel = os.path.relpath(src, dest_library) if src.startswith(dest_library) else os.path.basename(src)
        target = os.path.join(base, rel)
        action = "would_move"
        if src in in_use:
            action = "kept_in_use"
            if apply == "1":
                r["status"] = "deleted_file_kept"
                r["updated"] = now()
        elif not os.path.isfile(src):
            action = "already_gone"
            if apply == "1":
                r["status"] = "deleted_in_icloud"
                r["updated"] = now()
        elif apply == "1":
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.exists(target):
                stem, ext = os.path.splitext(target)
                target = stem + "__" + r["uuid"][:8] + ext
            shutil.move(src, target)
            side = os.path.splitext(src)[0] + ".xmp"
            if os.path.isfile(side):
                shutil.move(side, os.path.splitext(target)[0] + ".xmp")
            r["status"] = "deleted_in_icloud"
            r["destination"] = target
            r["updated"] = now()
            action = "moved"
            moved += 1
        report.append({"uuid": r["uuid"], "file": src, "action": action,
                       "moved_to": target if action == "moved" else ""})
    # Staged files (exported, not yet in the library) of deleted items are
    # parked in skipped/, never copied in, and dropped from the staged list.
    gone_staged = set(snap.get("missing_staged_uuids", []))
    staged_csv = staged_path(ledger_csv)
    staging = os.path.join(os.path.dirname(os.path.dirname(staged_csv)), "staging")
    park_dir = os.path.join(os.path.dirname(staging), "skipped", "deleted-in-icloud-" + stamp)
    staged = read_csv(staged_csv)
    keep_staged = []
    for s in staged:
        if s["uuid"] not in gone_staged:
            keep_staged.append(s)
            continue
        src = os.path.join(staging, s["relpath"])
        if os.path.isfile(src):
            action = "parked" if apply == "1" else "would_park"
            if apply == "1":
                _park(src, os.path.join(park_dir, s["relpath"]))
        else:
            action = "dropped_staged" if apply == "1" else "would_drop_staged"
        report.append({"uuid": s["uuid"], "file": src, "action": action,
                       "moved_to": os.path.join(park_dir, s["relpath"]) if action == "parked" else ""})
    if apply == "1":
        write_csv(ledger_csv, LEDGER_FIELDS, rows)
        if len(keep_staged) != len(staged):
            write_csv(staged_csv, STAGED_FIELDS, keep_staged)
    write_csv(report_csv, ["uuid", "file", "action", "moved_to"], report)
    verb = "Moved" if apply == "1" else "Would move"
    n = lambda *acts: sum(a["action"] in acts for a in report)
    print("Deleted in iCloud: %d items. %s %d files to %s" % (
        len(hit_ids), verb, moved if apply == "1" else n("would_move"), base))
    print("Kept because another Photos item still uses the file: %d. Staged files of deleted items: %d"
          % (n("kept_in_use"), len(staged) - len(keep_staged)))
    return 0


# ---------------------------------------------------------------------------
# ledger-update: after copy-new, record where staged files went
# ---------------------------------------------------------------------------
def cmd_ledger_update(ledger_csv, staged_csv, copy_manifest, match_csv, staging, skipped_dir):
    staged = read_csv(staged_csv)
    copies = {r["relpath"]: r for r in read_csv(copy_manifest)}
    tiers = {r["relpath"]: r["tier"] for r in read_csv(match_csv)}
    ledger = read_csv(ledger_csv)
    keep, added, skipped = [], 0, 0
    seen = {l["uuid"] for l in ledger}
    for s in staged:
        rel = s["relpath"]
        c = copies.get(rel)
        if c and c["status"] in ("copied", "already_present"):
            role = "companion" if s["uuid"] in seen else "primary"
            seen.add(s["uuid"])
            ledger.append({"uuid": s["uuid"], "role": role, "status": "copied", "source_relpath": rel,
                           "destination": c["destination"], "linked_by": "photos_pull", "updated": now()})
            added += 1
            src = os.path.join(staging, rel)
            if os.path.isfile(src):  # identical file was already in the library
                _park(src, os.path.join(skipped_dir, rel))
        elif rel in tiers and tiers[rel] in ("1", "2", "3"):
            ledger.append({"uuid": s["uuid"], "role": "primary", "status": "in_catalogue",
                           "source_relpath": rel, "destination": "", "linked_by": "photos_pull",
                           "updated": now()})
            src = os.path.join(staging, rel)
            if os.path.isfile(src):
                _park(src, os.path.join(skipped_dir, rel))
            skipped += 1
        else:
            keep.append(s)  # not copied yet (tier 4 waiting, or failed): stays staged
    write_csv(ledger_csv, LEDGER_FIELDS, ledger)
    write_csv(staged_csv, STAGED_FIELDS, keep)
    print("Ledger: %d files recorded as copied, %d already in a catalogue (parked in %s), %d still staged"
          % (added, skipped, skipped_dir, len(keep)))
    return 0


def _park(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst):
        stem, ext = os.path.splitext(dst)
        dst = stem + "__dup" + ext
    shutil.move(src, dst)


# ---------------------------------------------------------------------------
# due: holding folders older than N days, which need the owner's yes to empty
# ---------------------------------------------------------------------------
def cmd_due(dest_library, days):
    base = os.path.join(dest_library, DELETED_DIR)
    if not os.path.isdir(base):
        print("No %s folder yet." % DELETED_DIR)
        return 0
    limit = datetime.now() - timedelta(days=int(days))
    due = []
    for name in sorted(os.listdir(base)):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", name) and datetime.strptime(name, "%Y-%m-%d") <= limit:
            due.append(name)
    if due:
        print("Older than %s days, ready to empty with your yes: %s" % (days, ", ".join(due)))
    else:
        print("Nothing in %s is older than %s days." % (DELETED_DIR, days))
    return 0


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd, args = sys.argv[1], sys.argv[2:]
    table = {"snapshot": cmd_snapshot, "export": cmd_export, "baseline": cmd_baseline,
             "plan": cmd_plan, "deletions": cmd_deletions, "ledger-update": cmd_ledger_update,
             "due": cmd_due}
    if cmd not in table:
        print(__doc__)
        return 2
    return table[cmd](*args)


if __name__ == "__main__":
    sys.exit(main())
