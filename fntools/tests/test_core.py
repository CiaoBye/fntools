#!/usr/bin/env python3
"""FnTools 内核自测。

覆盖最关键的安全承诺：备份 → 改动 → 回滚 必须精确还原。
运行：python3 tests/test_core.py
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent / "app" / "server"
sys.path.insert(0, str(SERVER_DIR))

# 在导入内核前把数据目录指向临时位置
_TMP = Path(tempfile.mkdtemp(prefix="fntools-test-"))
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
os.environ.pop("TRIM_PKGVAR", None)
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")

from core import backup as _backup          # noqa: E402
from core import env                        # noqa: E402
from core import patch as _patch            # noqa: E402
from core import store as _store            # noqa: E402
from patches.poster_search_all_langs import IMAGE_MARKER  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  \033[32m✓\033[0m {name}")
    else:
        FAIL += 1
        print(f"  \033[31m✗\033[0m {name} {detail}")


def section(title: str) -> None:
    print(f"\n\033[36m── {title} ──\033[0m")


# ---------------------------------------------------------------- 备份/回滚
def test_backup_modify_rollback() -> None:
    section("备份引擎：修改后回滚")
    work = _TMP / "work1"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "config.txt"
    target.write_text("原始内容", encoding="utf-8")

    mgr = _backup.BackupManager("test-patch", "测试修改")
    _backup.write_file_tracked(mgr, target, "修改后的内容")
    check("文件已被修改", target.read_text(encoding="utf-8") == "修改后的内容")

    mgr.commit()
    check("备份记录已落盘", mgr.record.path.exists())
    check("记录了应用后哈希", mgr.record.items[0].after_sha256 is not None)

    res = mgr.rollback()
    check("回滚无错误", not res["errors"], str(res["errors"]))
    check("内容已还原", target.read_text(encoding="utf-8") == "原始内容",
          f"实际={target.read_text(encoding='utf-8')!r}")


def test_backup_new_file_rollback() -> None:
    section("备份引擎：新增文件后回滚（应删除）")
    work = _TMP / "work2"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "new.txt"

    mgr = _backup.BackupManager("test-patch", "测试新增")
    mgr.track(target)
    target.write_text("新文件", encoding="utf-8")
    mgr.commit()
    check("新文件已创建", target.exists())

    res = mgr.rollback()
    check("新文件已被删除", not target.exists())
    check("回滚无错误", not res["errors"], str(res["errors"]))


def test_backup_delete_rollback() -> None:
    section("备份引擎：删除文件后回滚（应恢复）")
    work = _TMP / "work3"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "del.txt"
    target.write_text("要恢复的内容", encoding="utf-8")

    mgr = _backup.BackupManager("test-patch", "测试删除")
    mgr.track(target)
    target.unlink()
    mgr.commit()
    check("文件已删除", not target.exists())

    res = mgr.rollback()
    check("文件已恢复", target.exists())
    check("内容正确", target.exists() and target.read_text(encoding="utf-8") == "要恢复的内容")


def test_drift_detection() -> None:
    section("备份引擎：漂移检测（外部改动后不静默删除）")
    work = _TMP / "work4"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "drift.txt"

    mgr = _backup.BackupManager("test-patch", "测试漂移")
    mgr.track(target)
    target.write_text("补丁写入的内容", encoding="utf-8")
    mgr.commit()

    # 模拟用户/其他程序在补丁之后又改了它
    target.write_text("用户后来改的内容", encoding="utf-8")

    res = mgr.rollback()
    check("检测到漂移并跳过删除", len(res["skipped"]) == 1,
          f"skipped={res['skipped']}")
    check("用户改动被保留", target.exists() and
          target.read_text(encoding="utf-8") == "用户后来改的内容")

    res2 = mgr.rollback(force=True)
    check("force=True 时强制删除", not target.exists())


def test_permissions_preserved() -> None:
    section("备份引擎：权限保留")
    work = _TMP / "work5"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "exec.sh"
    target.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    os.chmod(target, 0o750)

    mgr = _backup.BackupManager("test-patch", "测试权限")
    _backup.write_file_tracked(mgr, target, "#!/bin/sh\necho changed\n", mode=0o600)
    check("权限已变更", oct(target.stat().st_mode & 0o777) == "0o600")

    mgr.commit()
    mgr.rollback()
    check("权限已还原", oct(target.stat().st_mode & 0o777) == "0o750",
          f"实际={oct(target.stat().st_mode & 0o777)}")


def test_directory_snapshot() -> None:
    section("备份引擎：目录快照回滚")
    work = _TMP / "work6"
    (work / "sub").mkdir(parents=True, exist_ok=True)
    (work / "a.txt").write_text("A", encoding="utf-8")
    (work / "sub" / "b.txt").write_text("B", encoding="utf-8")

    mgr = _backup.BackupManager("test-patch", "测试目录")
    mgr.track(work)
    shutil.rmtree(work)
    (work / "sub").mkdir(parents=True, exist_ok=True)
    (work / "c.txt").write_text("C", encoding="utf-8")
    mgr.commit()

    res = mgr.rollback()
    check("目录已还原", (work / "a.txt").exists() and (work / "sub" / "b.txt").exists())
    check("新增文件已清除", not (work / "c.txt").exists())
    check("无错误", not res["errors"], str(res["errors"]))


def test_blob_dedup() -> None:
    section("备份引擎：内容去重")
    work = _TMP / "work7"
    work.mkdir(parents=True, exist_ok=True)
    content = "相同内容" * 100
    files = []
    for i in range(5):
        p = work / f"f{i}.txt"
        p.write_text(content, encoding="utf-8")
        files.append(p)

    def count_blobs() -> int:
        return len([b for b in (env.BACKUP_DIR / "blobs").rglob("*") if b.is_file()])

    before = count_blobs()
    mgr = _backup.BackupManager("test-patch", "测试去重")
    for p in files:
        _backup.write_file_tracked(mgr, p, "改过了")
    mgr.commit()
    after = count_blobs()

    check("相同内容只存一份", after - before == 1, f"新增 {after - before} 份")

    mgr.rollback()
    ok = all(p.read_text(encoding="utf-8") == content for p in files)
    check("去重后仍能正确还原", ok)


def test_rollback_all() -> None:
    section("备份引擎：一键回滚全部")
    work = _TMP / "work8"
    work.mkdir(parents=True, exist_ok=True)
    a = work / "one.txt"
    a.write_text("原始A", encoding="utf-8")

    mgr = _backup.BackupManager("test-patch-a", "批量A")
    _backup.write_file_tracked(mgr, a, "改后A")
    mgr.commit()

    results = _backup.rollback_all()
    check("批量回滚有结果", len(results) >= 1)
    check("文件已还原", a.read_text(encoding="utf-8") == "原始A")


def test_restore_drift_protection() -> None:
    """还原前漂移检测：文件被外部改过时，不盲目覆盖（模拟系统/应用升级）。"""
    section("备份引擎：还原前漂移保护（防覆盖升级后的新文件）")
    work = _TMP / "work10"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "app-bundle.js"
    target.write_text("原始前端资源 v1", encoding="utf-8")

    mgr = _backup.BackupManager("test-patch", "模拟注入补丁")
    _backup.write_file_tracked(mgr, target, "原始前端资源 v1 + 补丁")
    mgr.commit()
    check("补丁后内容正确",
          target.read_text(encoding="utf-8") == "原始前端资源 v1 + 补丁")

    # 模拟系统/影视升级把该文件覆盖成新版本
    target.write_text("影视升级后的全新资源 v2", encoding="utf-8")

    res = mgr.rollback()
    check("检测到漂移并跳过还原", len(res["skipped"]) == 1, f"skipped={res['skipped']}")
    check("未还原（新版本被保住）",
          target.read_text(encoding="utf-8") == "影视升级后的全新资源 v2",
          target.read_text(encoding="utf-8"))
    check("skip 原因可读", res["skipped"] and "外部修改" in res["skipped"][0]["reason"],
          str(res["skipped"]))

    res2 = mgr.rollback(force=True)
    check("force=True 强制还原", len(res2["restored"]) == 1, str(res2))
    check("内容还原为备份版本",
          target.read_text(encoding="utf-8") == "原始前端资源 v1")


def test_restore_when_file_missing() -> None:
    """文件被删除时应能补回（漂移检测不能阻止正常还原）。"""
    section("备份引擎：文件丢失时正常还原")
    work = _TMP / "work11"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "gone.txt"
    target.write_text("重要内容", encoding="utf-8")

    mgr = _backup.BackupManager("test-patch", "测试文件丢失")
    _backup.write_file_tracked(mgr, target, "改过的内容")
    mgr.commit()

    target.unlink()   # 模拟文件被删除
    res = mgr.rollback()
    check("文件已补回", target.exists())
    check("补回的是备份内容",
          target.exists() and target.read_text(encoding="utf-8") == "重要内容")
    check("未被误判为漂移", not res["skipped"], str(res["skipped"]))


def test_backup_deletion() -> None:
    """删除备份记录及批量清理已回滚记录。"""
    section("备份引擎：单条删除与批量清理已回滚")
    work = _TMP / "work12"
    work.mkdir(parents=True, exist_ok=True)
    f1 = work / "del1.txt"
    f1.write_text("v1", encoding="utf-8")

    # 1. 创建备份 1 并提交
    mgr1 = _backup.BackupManager("test-patch-del1", "待删除备份1")
    _backup.write_file_tracked(mgr1, f1, "v2")
    rec1 = mgr1.commit()
    bid1 = rec1.backup_id

    # 构造并模拟快照目录
    tree_dir = env.BACKUP_DIR / "trees" / bid1
    tree_dir.mkdir(parents=True, exist_ok=True)
    (tree_dir / "dummy.txt").write_text("snapshot", encoding="utf-8")

    check("备份记录已生成", _backup.find_record(bid1) is not None)
    check("备份快照目录已存在", tree_dir.exists())

    # 测试单条删除
    ok = _backup.delete_record(bid1)
    check("单条删除成功返回 True", ok is True)
    check("记录已被移除", _backup.find_record(bid1) is None)
    check("快照目录已被移除", not tree_dir.exists())
    check("重复删除返回 False", _backup.delete_record(bid1) is False)

    # 2. 测试批量清理已回滚记录
    f2 = work / "del2.txt"
    f2.write_text("v2", encoding="utf-8")
    mgr2 = _backup.BackupManager("test-patch-del2", "未回滚备份")
    _backup.write_file_tracked(mgr2, f2, "v2-mod")
    rec2 = mgr2.commit()

    f3 = work / "del3.txt"
    f3.write_text("v3", encoding="utf-8")
    mgr3 = _backup.BackupManager("test-patch-del3", "已回滚备份")
    _backup.write_file_tracked(mgr3, f3, "v3-mod")
    rec3 = mgr3.commit()
    mgr3.rollback()
    check("rec3 状态为已回滚", _backup.find_record(rec3.backup_id).reverted is True)
    check("rec2 状态为未回滚", _backup.find_record(rec2.backup_id).reverted is False)

    # 执行批量清理
    pruned_count = _backup.delete_reverted_records()
    check("批量清理数量至少为 1", pruned_count >= 1)
    check("已回滚记录已删除", _backup.find_record(rec3.backup_id) is None)
    check("未回滚记录仍保留", _backup.find_record(rec2.backup_id) is not None)

    # 清理残留
    _backup.delete_record(rec2.backup_id)


# ---------------------------------------------------------------- 补丁框架
def test_patch_framework() -> None:
    section("补丁框架：注册 / 状态 / 生命周期")
    loaded = _patch.load_patches()
    check("能加载补丁模块", len(loaded) >= 1, f"loaded={loaded}")

    patches = _patch.all_patches()
    ids = [p.meta.id for p in patches]
    check("海报同步补丁已注册", "emby-poster-sync" in ids, f"ids={ids}")
    check("全语言补丁已注册", "poster-search-all-langs" in ids, f"ids={ids}")

    for p in patches:
        st = _patch.status_of(p)
        check(f"补丁 {p.meta.id} 可枚举状态", isinstance(st.available, bool))
        d = p.meta.to_dict()
        check(f"补丁 {p.meta.id} 导出包含 default_enabled", "default_enabled" in d)

    hide_p = _patch.get("hide-no-avatar-actors")
    check("隐藏无头像演员默认推荐开启", bool(hide_p and hide_p.meta.default_enabled))
    poster_p = _patch.get("poster-search-all-langs")
    check("海报搜索默认推荐开启", bool(poster_p and poster_p.meta.default_enabled))


def test_config_store() -> None:
    section("配置存储")
    _store.CONFIG.set("emby_url", "http://test:8096")
    check("写入后可读", _store.CONFIG.get("emby_url") == "http://test:8096")
    _store.CONFIG.update({"max_width": 1234})
    check("批量更新生效", _store.CONFIG.get("max_width") == 1234)
    check("默认值合并", _store.CONFIG.get("sync_mode") in (None, "upload", "cloud"))


def test_managed_exec_dry_run() -> None:
    section("受管命令执行：dry-run 不实际执行")
    from core.exec import Runner
    work = _TMP / "work9"
    work.mkdir(parents=True, exist_ok=True)
    marker = work / "should-not-exist.txt"

    r = Runner(dry_run=True, patch="test")
    res = r.run(f"touch {marker}")
    check("dry-run 返回成功", res.ok and res.dry_run)
    check("dry-run 未产生副作用", not marker.exists())

    r2 = Runner(dry_run=False, patch="test")
    res2 = r2.run(f"touch {marker}")
    check("真实执行生效", marker.exists())
    check("失败命令返回非零", not Runner(patch="t").run("exit 3").ok)


def test_log_tail() -> None:
    section("日志")
    from core import log as _log
    _log.info("测试日志条目", tag="test")
    lines = _log.tail(env.APP_LOG, 50)
    check("能读到应用日志", any("测试日志条目" in ln for ln in lines))

    _log.audit("test.action", patch="p1", detail="详情")
    alines = _log.tail(env.AUDIT_LOG, 50)
    check("能读到审计日志", any("test.action" in ln for ln in alines))


def test_inject_patch_end_to_end() -> None:
    """注入型补丁端到端：预演 → 应用 → 校验 → 回滚。"""
    section("注入型补丁端到端（解锁海报搜索全语言）")

    # 构造仿真的影视前端目录
    assets = _TMP / "www" / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    bundle = assets / "video-bundle.js"
    # 最小复现片段（与真实 bundle 结构一致）。
    # 关键：文件里必须**同时存在其他 await 调用** ——
    # 早先版本的宽泛正则会把它们一起改掉（实测污染 46 处），
    # 给上传/扫描等接口塞 lan 参数，导致它们报 Invalid Params。
    original = (Path(__file__).parent / "fixtures/media_poster.js").read_text()
    _store.CONFIG.set("tmdb_token", "test-only-credential")
    bundle.write_text(original, encoding="utf-8")
    other = assets / "other.js"
    other_content = "var unrelated=1;function f(){return 42}"
    other.write_text(other_content, encoding="utf-8")

    _store.CONFIG.set("assets_dir", str(assets))
    p = _patch.get("poster-search-all-langs")
    check("补丁已加载", p is not None)
    if p is None:
        return

    st = _patch.status_of(p)
    check("识别为可应用", st.available and not st.enabled, st.message)

    # dry-run 不得产生副作用
    r = _patch.enable(p, dry_run=True)
    check("dry-run 成功", r.ok, r.message)
    check("dry-run 未改文件", bundle.read_text(encoding="utf-8") == original)

    # 真正应用
    r = _patch.enable(p)
    check("应用成功", r.ok, r.message)
    check("已生成备份 ID", bool(r.backup_id))

    patched = bundle.read_text(encoding="utf-8")
    inj = patched.count(IMAGE_MARKER)
    check("已注入真实海报查询", inj == 1)
    check("已注入选中图片导入", patched.count("/*FnTools:poster-import:v2*/") == 1)
    check("已接入候选图预览", "fntools_preview" in patched)
    check("未改刮削条目搜索", "await B.scrap.search(a)" in patched)
    check("未改其他接口", "await B.mdb.scan(n)" in patched)
    check("无关文件未被改动", other.read_text(encoding="utf-8") == other_content)

    st2 = _patch.status_of(p)
    check("应用后状态为已启用", st2.enabled and st2.healthy is True, st2.message)

    # 停用 → 应回滚
    r2 = _patch.disable(p)
    check("停用成功", r2.ok, r2.message)
    restored = bundle.read_text(encoding="utf-8")
    check("文件已还原到原始内容", restored == original,
          f"长度 {len(restored)} vs {len(original)}")
    check("还原后不含补丁痕迹",
          IMAGE_MARKER not in restored)
    check("无关文件仍完好", other.read_text(encoding="utf-8") == other_content)


def main() -> int:
    print("\033[1mFnTools 内核自测\033[0m")
    print(f"临时数据目录：{_TMP}")
    env.ensure_dirs()

    test_backup_modify_rollback()
    test_backup_new_file_rollback()
    test_backup_delete_rollback()
    test_drift_detection()
    test_permissions_preserved()
    test_directory_snapshot()
    test_blob_dedup()
    test_rollback_all()
    test_restore_drift_protection()
    test_restore_when_file_missing()
    test_backup_deletion()
    test_patch_framework()
    test_config_store()
    test_managed_exec_dry_run()
    test_log_tail()
    test_inject_patch_end_to_end()

    print(f"\n\033[1m结果：\033[32m{PASS} 通过\033[0m"
          + (f"，\033[31m{FAIL} 失败\033[0m" if FAIL else ""))
    if FAIL == 0:
        shutil.rmtree(_TMP, ignore_errors=True)
    else:
        print(f"（保留现场便于排查：{_TMP}）")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
