# 架构治理进度追踪（PROGRESS）

- **当前状态**：已完成全部治理并快进合并至 `main`、推送 `origin/main`、发布并自动升级 NAS 至 **`v0.9.7`**；临时工作树/分支/stash 已清理完毕
- **基线提交**：`edbf983`（v0.9.6 完整快照）
- **基线 → 终态测试指标**：
  - Python 测试套件：56/56（1,131 项）→ **57/57（1,145 项，新增 11 项架构防回归守卫 + 前端资产哈希路由、`/upload-test` 下线及 `deploy.sh --install` 语法检查）**
  - 生命周期测试（`test_lifecycle.sh`）：30/30 通过
  - Node 前端脚本校验：`danmaku_overlay_check.cjs`、`docker_web_patch_check.cjs` 全部通过，`node --check` 覆盖全部 8 个 UI JS 文件
  - 向导/清单一致性（`sync_wizard_changelog.py --check`）：通过（`v0.9.7`）
  - NAS 实机验收（`fnos`）：58 套远端测试全绿，`appcenter-cli install-local` 自动升级至 `0.9.7`，`/api/health` 与 11 个已启用补丁全部健康在线

---

## 批次执行日志

| 批次 | Commit | 主题 | 核心成果 | 验证结果 |
| :--- | :--- | :--- | :--- | :--- |
| Baseline | `edbf983` | v0.9.6 基线快照 | 建立隔离工作树与全绿基线 | 56 suites / 1,131 tests + lifecycle 30 + 2 Node + changelog check |
| Batch 0 | `1c7b6fc` | 治理文档建档 | 建立 `ARCHITECTURE_MAP.md` / `ADR.md` / `BACKLOG.md` / `PROGRESS.md` | 文档就绪 |
| Batch 1 | `bddc3ad` | 内核原语与配置 SSOT | 新增 `core/fs.py`；收敛 `core/store.py` 公开策略 API、删死键 `sync_images`、补 `danmaku_url` 校验；`core/env.py` 动态扫描 `CODE_WATCH_FILES`；统一 `BackupManager.for_record` 与恢复链遍历 | 56/56 PASS |
| Batch 2 | `dba1b79` | 客户端传输与图像基元归一 | 新增 `clients/image_format.py`（消 8 处重复魔数）；统一 `http_ipv4.NoRedirectHandler`（删 4 处 `_NoRedirect`）；扩展 `secure_download.py`；拆出 `clients/icon_codec.py`（`container_icon_probe.py` 1494→998L） | 56/56 PASS |
| Batch 3 | `f0c2779` | 图标子系统去倒置与去重 | 新建 `patches/_icons/{common,auto_detect,web_map}.py`；净化 `core/docker_web_mount.py`（823→413L，零向上依赖）；三大图标补丁归一并补齐 `reuse_sha256` 与 `is_symlink` 防护；`icon_library.py` 复用 `core.fs.atomic_write` | 56/56 PASS |
| Batch 4 | `2632d57` | 影视/海报/弹幕子系统解耦 | 新增 `core/js_bundle.py`；新建 `patches/_media_sync/{helpers,scope,matcher,writer,exceptions,diagnostics}.py`；`emby_poster_sync.py` 2427→1397L；统一上传链路并修复 `on_stop` webhook 线程清理 | 56/56 PASS |
| Batch 5 | `b2fdca9` | 音乐子系统解耦 | 新建 `patches/_music/{common,online_search,album_align,metadata_sync,diagnostics}.py`；`music_artist_enhancer.py` 2986→1204L 并改用 `_ROUTE_TABLE`；统一 3 处 sidecar/stat 签名、`music_features.py` 对齐查询与 `music_auto_refresh.py` 原子写盘 | 56/56 PASS |
| Batch 6 | `378d20c` | HTTP 服务模块化 & 生命周期归一 | 拆出 `server_auth.py`（313L）与 `server_routes.py`（517L），`server.py` 1670→822L，统一 3× 预览路由并加 `?v=__ASSET_V__` 注入；抽出 `cmd/_common.sh` 统一 5 个生命周期脚本 | 56/56 PASS + lifecycle 30/30 + `bash -n` |
| Batch 7 | `6d86e4c` | 前端面板模块化与测试加载器 | 拆分 `app/ui/index.html`（6120→397L）+ `assets/` 11 个 CSS/JS 静态资产；统一 5 处弹窗焦点管理（`attachModalBehavior`）与表单收集（`collectConfigFields`）；删零引用旧卡片 CSS；新增 `tests/_ui_loader.py` 迁移 9 套 UI 测试 | 56/56 PASS (1,132 tests) + `node --check` + 2 `.cjs` |
| Batch 8A | `bbd09e7` | 自动化架构防回归守卫 | 新增 `tests/test_architecture_guards.py`（10 项静态守卫）并接入 `tools/deploy.sh`；收尾清理残留 `BackupManager.__new__` 与 `_read_regular_nofollow` | 57/57 PASS (1,142 tests) |
| Batch 8B | `f22ccac` | 独立复审收口与终版归档 | 补齐全部 9 个 `cmd/*` 脚本共享 `_common.sh`、加固 AST 守卫（`AnnAssign`/`sys.modules[...]`/`import_module`/可执行 `run_test` 匹配）、完善 `music-drawer.js` Esc 清理并归档终版 4 份治理文档 | 57/57 PASS (1,142) + lifecycle 30/30 + 2 Node + changelog check |
| Batch 9 | `40a5256` | 移除 `/upload-test` 与 `media_host`，后台线程状态实例化 | 删除 `/upload-test`、全仓移除 `media_host` 与 `base_from_host`、`EmbyPosterSync`/`LibraryCoverSync` 后台状态迁入实例并迁移 4 套测试夹具，新增防回退守卫并确认 PD-04/05 维持现状 | 57/57 PASS (1,144) + lifecycle 30/30 + 2 Node + changelog check |
| Batch 10 | `0771f0d` | 移除面板精简音乐抽屉并合并主分支 | 删除 `app/ui/assets/music-drawer.js` 与 `music-manage` 入口，保留快捷按钮与「打开飞牛音乐」；全量验证后快进合并至 `main` | 57/57 PASS (1,144) + lifecycle 30/30 + 2 Node + changelog check |
| Release | `feb51ee` | 发布 `v0.9.7` 并实机升级 NAS | 更新版本号与向导日志，NAS 58 套测试全绿构建下载 `fntools.fpk`（503,155 字节），推送 `origin/main` 并经 `appcenter-cli install-local` 升级线上验证通过 | NAS 58/58 PASS + `/api/health` v0.9.7 OK |
| Tooling & Docs | 本次提交 | `deploy.sh --install` 与全仓文档同步 | 为 `tools/deploy.sh` 增加 `--install` 自动升级安装能力与语法测试，全面更新 `README.md` 与 `docs/architecture/*.md` | 57/57 PASS + `bash -n deploy.sh` |
