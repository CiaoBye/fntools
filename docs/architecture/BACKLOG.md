# 架构治理优化任务池（Backlog）与待确认事项

---

## 一、已完成治理批次（全部闭环收口并合入 `main`）

| 批次 | Commit | 主题 | 核心变更与删除项 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| **Batch 0** | `1c7b6fc` | 治理基线文档 | 建立 `ARCHITECTURE_MAP.md` / `ADR.md` / `BACKLOG.md` / `PROGRESS.md` | 已完成 |
| **Batch 1** | `bddc3ad` | 内核原语与配置 SSOT | 新建 `core/fs.py`；统一 `core/store.py` 配置策略/脱敏/凭据清理，删死键 `sync_images` 并补全 `danmaku_url` 校验；`core/env.py` 动态发现 `CODE_WATCH_FILES`；`core/backup.py` + `core/icon_recovery.py` 共享恢复链遍历与 `BackupManager.for_record` | 已完成 |
| **Batch 2** | `dba1b79` | 客户端传输与图像基元归一 | 新建 `clients/image_format.py` 消除 8 处重复魔数；统一 `http_ipv4.NoRedirectHandler` 删除 4 处 `_NoRedirect`；扩展 `secure_download.py` 删除 `music_artist_enhancer.py` 重复 SSRF 下载器；拆出 `clients/icon_codec.py` | 已完成 |
| **Batch 3** | `f0c2779` | 图标子系统去倒置与去重 | 修复 `core/docker_web_mount.py` 反向依赖与 `sys.modules` 反射（823L→413L）；新建 `patches/_icons/{common,auto_detect,web_map}.py` 收敛三大图标补丁公共实现并补齐 `reuse_sha256` 与 `is_symlink` 缺口；`icon_library.py` 复用 `core.fs.atomic_write` | 已完成 |
| **Batch 4** | `2632d57` | 影视/海报/弹幕子系统解耦 | 新建 `core/js_bundle.py` 统一 `.js/.js.gz` 扫描与写回；拆出 `patches/_media_sync/{helpers,scope,matcher,writer,exceptions,diagnostics}.py`；消除 `emby_poster_sync`（2427L→1397L）与 `library_cover_sync` 4 处图片上传链路重复；修复 `on_stop` 清理 webhook 队列与 join 线程 | 已完成 |
| **Batch 5** | `b2fdca9` | 音乐子系统解耦 | 拆出 `patches/_music/{common,online_search,album_align,metadata_sync,diagnostics}.py`；`music_artist_enhancer.py`（2986L→1204L）路由切换 `_ROUTE_TABLE`；消除 3 处 sidecar/stat 签名重复；统一 `music_features.py` 对齐状态查询与 `music_auto_refresh.py` 原子写盘 | 已完成 |
| **Batch 6** | `378d20c` | HTTP 服务层模块化 & 生命周期脚本归一 | 拆出 `server_auth.py`、`server_routes.py`（`server.py` 1670L→822L）；删除 `PREVIEW_API_PATHS` 重复与 3× 同构预览路由；抽出 `cmd/_common.sh` 消除生命周期脚本重复逻辑 | 已完成 |
| **Batch 7** | `6d86e4c` | 前端 UI 模块化与测试加载器 | 拆分 6,120 行 `app/ui/index.html`（→396L）+ `assets/` 原生 CSS/JS 静态资产，服务端自动注入 `?v=__ASSET_V__` 哈希与 ETag；统一弹窗焦点陷阱（`attachModalBehavior`）与表单收集（`collectConfigFields`）；删除零引用旧卡片 CSS；新建 `tests/_ui_loader.py` 迁移 9 个 UI 测试 | 已完成 |
| **Batch 8** | `bbd09e7` + `f22ccac` | 自动化架构守卫与终审验收 | 新增 `tests/test_architecture_guards.py` 并登记到 `tools/deploy.sh`；收尾清理 `BackupManager.__new__`、`_read_regular_nofollow`、全部 9 个 `cmd/*` 生命周期脚本；独立复审与文档归档 | 已完成 |
| **Batch 9** | `40a5256` | 移除 `/upload-test` 与 `media_host`，同步线程状态实例化 | 彻底移除 `/upload-test` 与 `media_host`/`base_from_host`；`EmbyPosterSync`/`LibraryCoverSync` 后台线程与队列状态迁入实例并迁移测试夹具；补充防回退守卫；确认 PD-04/05 维持现状 | 已完成 |
| **Batch 10** | `0771f0d` | 移除面板精简音乐抽屉，统一以飞牛音乐注入弹窗为主力 | 删除 `app/ui/assets/music-drawer.js` 与 `music-manage` 动作，保留 `views.js:musicWebOrigin()` 支撑「打开飞牛音乐」及快捷导入/重导/对齐操作，快进合入 `main` | 已完成 |
| **Release** | `feb51ee` + 本次提交 | 发布 `v0.9.7`、NAS 实机升级与 `deploy.sh --install` | NAS 58 套测试全绿打包 `v0.9.7` 并通过 `appcenter-cli install-local` 实机升级核验；为 `tools/deploy.sh` 补齐 `--install` 自动安装能力并同步全仓在用文档 | 已完成 |

---

## 二、已拍板产品/架构决策（6/6 全部收口）

| ID | 事项 | 决策与现状 | 状态 |
| :--- | :--- | :--- | :--- |
| **PD-01** | 面板音乐歌手抽屉 vs 飞牛音乐页注入弹窗的功能分工 | 采用方案 B：以飞牛音乐注入弹窗（`music_enhancer.js`）为唯一完整管理界面，彻底删除面板精简抽屉 `music-drawer.js`，面板保留快捷导入/强制刷新/仅保留专辑艺术家及「打开飞牛音乐」 | 已完成 |
| **PD-02** | `emby_poster_sync.py` 废弃路由 `/upload-test` | 已彻底移除，并纳入 `test_architecture_guards.py` 防回流守卫 | 已完成 |
| **PD-03** | 遗留配置字段 `media_host` 退场 | 已全仓移除 `media_host` 与无调用方的 `clients.media.base_from_host`，统一仅以 `media_base` 为准，并纳入 `test_architecture_guards.py` 防回流守卫 | 已完成 |
| **PD-04** | `danmaku_overlay.js` 与 `clients/media.py` 签名密钥双写 | 维持零构建双写现状，由 `test_architecture_guards.py:test_danmaku_and_media_signing_key_in_sync` 自动校验防漂移 | 已确认维持 |
| **PD-05** | `fntools.fpk` 二进制发布产物 Git 跟踪策略 | 继续由 Git 跟踪便于直接下载，不做仓库策略变更 | 已确认维持 |
| **PD-06** | `EmbyPosterSync` / `LibraryCoverSync` 类级后台线程状态实例化 | 已将两处补丁的后台轮询线程、Webhook 队列、重试状态与锁全部迁至 `__init__` 实例属性，同步迁移 3 套测试夹具并由 `test_architecture_guards.py` 防退回 | 已完成 |
