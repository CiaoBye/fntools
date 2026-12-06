"""Keep one original recovery point across successive changes to an icon."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import backup


def _item(record: backup.BackupRecord, target: Path):
    return record.items[0] if len(record.items) == 1 and Path(record.items[0].path) == target else None


def chain(patch_id: str, target: Path, entry: dict[str, Any], *, exclude_id: str | None = None) -> list[backup.BackupRecord]:
    records = [r for r in backup.list_records()
               if r.patch_id == patch_id and r.applied and not r.reverted and r.backup_id != exclude_id and _item(r, target) is not None]
    ref, seen = entry.get("backup_id"), set()
    while ref and ref not in seen:
        seen.add(ref)
        rec = backup.find_record(ref)
        if rec is None or rec.patch_id != patch_id or _item(rec, target) is None or not rec.reverted:
            break
        ref = rec.meta.get("superseded_by")
    head = next((r for r in records if r.backup_id == ref), None)
    return backup.walk_single_item_ancestors(head, records, exclude_id=exclude_id, include_ties=False) if head is not None else []


def retire(records: list[backup.BackupRecord], keep_id: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for rec in records:
        if rec.backup_id != keep_id and not rec.reverted:
            rec.reverted, rec.phase, rec.reverted_at = True, "reverted", stamp
            rec.meta["superseded_by"] = keep_id
            rec.save()


def _copy_after(dst: backup.BackupItem, src: backup.BackupItem) -> None:
    dst.after_sha256, dst.after_size, dst.after_mtime = src.after_sha256, src.after_size, src.after_mtime


def normalize(patch_id: str, target: Path, entry: dict[str, Any]) -> backup.BackupRecord | None:
    if not (records := chain(patch_id, target, entry)):
        fin = backup.find_record(entry.get("backup_id"))
        return fin if (fin and fin.reverted and fin.patch_id == patch_id and _item(fin, target)) else None
    baseline, current = records[-1], records[0]
    _copy_after(baseline.items[0], current.items[0])
    baseline.meta["icon_recovery_version"] = 1
    baseline.save()
    retire(records, baseline.backup_id)
    return baseline


def finish_write(patch_id: str, target: Path, previous: dict[str, Any], manager: backup.BackupManager) -> backup.BackupRecord:
    fresh = manager.record
    if not (prev_recs := chain(patch_id, target, previous, exclude_id=fresh.backup_id)):
        return fresh
    baseline, before = prev_recs[-1], fresh.items[0]
    if not (not before.existed or (before.sha256 is not None and before.sha256 == prev_recs[0].items[0].after_sha256)):
        retire(prev_recs, fresh.backup_id)
        return fresh
    _copy_after(baseline.items[0], before)
    baseline.meta["icon_recovery_version"] = 1
    baseline.save()
    retire(prev_recs + [fresh], baseline.backup_id)
    return baseline


def discard(patch_id: str, target: Path, entry: dict[str, Any]) -> list[str]:
    stamp, retired = time.strftime("%Y-%m-%d %H:%M:%S"), []
    for rec in chain(patch_id, target, entry):
        if not rec.reverted:
            rec.reverted, rec.phase, rec.reverted_at = True, "reverted", stamp
            rec.meta["discarded_at"] = stamp
            rec.save()
            retired.append(rec.backup_id)
    return retired
