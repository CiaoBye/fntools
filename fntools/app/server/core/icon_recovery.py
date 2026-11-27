"""Keep one original recovery point across successive changes to an icon.

Callers hold OPERATIONS across target writes, these updates and assignment saves.
Legacy records are joined by their before/after content, not random backup IDs.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import backup


def _item(record: backup.BackupRecord, target: Path):
    if len(record.items) != 1:
        return None
    item = record.items[0]
    return item if Path(item.path) == target else None


def chain(patch_id: str, target: Path, entry: dict[str, Any],
          *, exclude_id: str | None = None) -> list[backup.BackupRecord]:
    """Return the referenced recovery point followed by its legacy ancestors."""
    records = [rec for rec in backup.list_records()
               if rec.patch_id == patch_id and rec.applied and not rec.reverted
               and rec.backup_id != exclude_id
               and _item(rec, target) is not None]
    reference = entry.get("backup_id")
    seen_references = set()
    while reference and reference not in seen_references:
        seen_references.add(reference)
        referenced = backup.find_record(reference)
        if (referenced is None or referenced.patch_id != patch_id or
                _item(referenced, target) is None or not referenced.reverted):
            break
        reference = referenced.meta.get("superseded_by")
    head = next((r for r in records if r.backup_id == reference), None)
    if head is None:
        return []
    result = [head]
    visited = {head.backup_id}
    while head.items[0].existed and head.items[0].sha256:
        candidates = [r for r in records if r.backup_id not in visited
                      and r.created_at <= head.created_at
                      and r.items[0].after_sha256 == head.items[0].sha256]
        if not candidates:
            break
        # Identity rewrites can share hashes; walk the closest available record.
        head = max(candidates, key=lambda r: r.created_ns)
        result.append(head)
        visited.add(head.backup_id)
    return result


def retire(records: list[backup.BackupRecord], keep_id: str) -> None:
    for rec in records:
        if rec.backup_id == keep_id or rec.reverted:
            continue
        rec.reverted = True
        rec.phase = "reverted"
        rec.reverted_at = time.strftime("%Y-%m-%d %H:%M:%S")
        rec.meta["superseded_by"] = keep_id
        rec.save()


def normalize(patch_id: str, target: Path, entry: dict[str, Any]) -> backup.BackupRecord | None:
    """Migrate a referenced legacy chain, preserving its earliest original."""
    records = chain(patch_id, target, entry)
    if not records:
        finished = backup.find_record(entry.get("backup_id"))
        if finished and finished.reverted and finished.patch_id == patch_id and _item(finished, target):
            return finished
        return None
    baseline, current = records[-1], records[0]
    original = baseline.items[0]
    after = current.items[0]
    original.after_sha256 = after.after_sha256
    original.after_size = after.after_size
    original.after_mtime = after.after_mtime
    baseline.meta["icon_recovery_version"] = 1
    baseline.save()
    retire(records, baseline.backup_id)
    return baseline


def finish_write(patch_id: str, target: Path, previous: dict[str, Any],
                 manager: backup.BackupManager) -> backup.BackupRecord:
    """Extend a baseline only when this write continues our previous content."""
    fresh = manager.record
    previous_records = chain(patch_id, target, previous, exclude_id=fresh.backup_id)
    if not previous_records:
        return fresh
    baseline = previous_records[-1]
    before = fresh.items[0]
    continuation = (not before.existed or
                    (before.sha256 is not None and
                     before.sha256 == previous_records[0].items[0].after_sha256))
    if not continuation:
        # A system rebuild/upgrade supplied new official content. Its snapshot
        # is now the recovery point; the older version must not be restored.
        retire(previous_records, fresh.backup_id)
        return fresh
    original = baseline.items[0]
    original.after_sha256 = before.after_sha256
    original.after_size = before.after_size
    original.after_mtime = before.after_mtime
    baseline.meta["icon_recovery_version"] = 1
    baseline.save()
    retire(previous_records + [fresh], baseline.backup_id)
    return baseline


def discard(patch_id: str, target: Path, entry: dict[str, Any]) -> list[str]:
    """「放弃记录」：让该图标的恢复点退出可还原列表，但不动任何文件。

    用于外部改动后无法安全还原、用户决定保留现状的场景。恢复点只标记为已退役
    （meta.discarded_at），不删除备份文件，必要时仍可在备份目录里找到原图。
    返回被退役的 backup_id 列表。
    """
    records = chain(patch_id, target, entry)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    retired: list[str] = []
    for rec in records:
        if rec.reverted:
            continue
        rec.reverted = True
        rec.phase = "reverted"
        rec.reverted_at = stamp
        rec.meta["discarded_at"] = stamp
        rec.save()
        retired.append(rec.backup_id)
    return retired
