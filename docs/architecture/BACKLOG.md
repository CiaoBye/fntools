# 架构治理优化任务池（Backlog）与待确认事项

---

## 一、已完成治理批次（8/8 全部闭环收口）

| 批次 | Commit | 主题 | 核心变更与删除项 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| **Batch 0** | `1c7b6fc` | 治理基线文档 | 建立 `ARCHITECTURE_MAP.md` / `ADR.md` / `BACKLOG.md` / `PROGRESS.md` | 已完成 |
| **Batch 1** | `bddc3ad` | 内核原语与配置 SSOT | 新建 `core/fs.py`；统一 `core/store.py` 配置策略/脱敏/凭据清理，删死键 `sync_images` 并补全 `danmaku_url` 校验；`core/env.py` 动态发现 `CODE_WATCH_FILES`；`core/backup.py` + `core/icon_recovery.py` 共享恢复链遍历与 `BackupManager.for_record` | 已完成 |
| **Batch 2** | `dba1b79` | 客户端传输与图像基元归一 | 新建 `clients/image_format.py` 消除 8 处重复魔数；统一 `http_ipv4.NoRedirectHandler` 删除 4 处 `_NoRedirect`；扩展 `secure_download.py` 删除 `music_artist_enhancer.py` 重复 SSRF 下载器；拆出 `clients/icon_codec.py` | 已完成 |
| **Batch 3** | `f0c2779` | 图标子系统去倒置与去重 | 修复 `core/docker_web_mount.py` 反向依赖与 `sys.modules` 反射（823L→413L）；新建 `patches/_icons/{common,auto_detect,web_map}.py` 收敛三大图标补丁公共实现并补齐 `reuse_sha256` 与 `is_symlink` 缺口；`icon_library.py` 复用 `core.fs.atomic_write` | 已完成 |
| **Batch 4** | `2632d57` | 影视/海报/弹幕子系统解耦 | 新建 `core/js_bundle.py` 统一 `.js/.js.gz` 扫描与写回；拆出 `patches/_media_sync/{helpers,scope,matcher,writer,exceptions,diagnostics}.py`；消除 `emby_poster_sync`（2427L→1397L）与 `library_cover_sync` 4 处图片上传链路重复；修复 `on_stop` 清理 webhook 队列与 join 线程 | 已完成 |
| **Batch 5** | `b2fdca9` | 音乐子系统解耦 | 拆出 `patches/_music/{common,online_search,album_align,metadata_sync,diagnostics}.py`；`music_artist_enhancer.py`（2986L→1204L）路由切换 `_ROUTE_TABLE`；消除 3 处 sidecar/stat 签名重复；统一 `music_features.py` 对齐状态查询与 `music_auto_refresh.py` 原子写盘 | 已完成 |
| **Batch 6** | `378d20c` | HTTP 服务层模块化 & 生命周期脚本归一 | 拆出 `server_auth.py`、`server_routes.py`（`server.py` 1670L→822L）；删除 `PREVIEW_API_PATHS` 重复与 3× 同构预览路由；抽出 `cmd/_common.sh` 消除 5 个生命周期脚本重复逻辑 | 已完成 |
| **Batch 7** | `6d86e4c` | 前端 UI 模块化与测试加载器 | 拆分 6,120 行 `app/ui/index.html`（→397L）+ `assets/` 11 个原生 CSS/JS 静态资产，服务端自动注入 `?v=__ASSET_V__` 哈希与 ETag；统一 5 处弹窗焦点陷阱（`attachModalBehavior`）与 2 处表单收集（`collectConfigFields`）；删除零引用旧卡片 CSS；新建 `tests/_ui_loader.py` 迁移 9 个 UI 测试（注：`music_enhancer.js` 依 ADR-006 保持自包含稳定） | 已完成 |
| **Batch 8** | `bbd09e7` + 终审收口 | 自动化架构守卫与终审验收 | 新增 `tests/test_architecture_guards.py`（10 项 AST/静态守卫）并登记到 `tools/deploy.sh`；收尾清理 `BackupManager.__new__`、`_read_regular_nofollow`、剩余 4 个 `cmd/*` 生命周期脚本与 `music-drawer.js` 定时清理；全量复审、验证与文档归档 | 已完成 |

---

## 二、待用户确认事项（涉及产品决策或潜在破坏性变更，本轮未擅自改动）

| ID | 事项 | 现状与问题 | 建议方案 | 为什么需要确认 |
| :--- | :--- | :--- | :--- | :--- |
| **PD-01** | 面板音乐歌手抽屉 vs 飞牛音乐页注入弹窗的功能对齐 | `app/ui/music_enhancer.js` 内嵌的管理弹窗支持 5 分类筛选标签和「仅保留专辑艺术家」按钮，而面板 `assets/music-drawer.js` 内的抽屉仅支持搜索与换图，两套交互与视觉体系不同步 | 建议将面板抽屉作为权威完整管理界面，注入页仅提供「单歌手快速换图 + 跳转工具箱完整管理」，或按需统一筛选能力 | 属于产品交互与入口取舍 |
| **PD-02** | `fntools/app/server/patches/emby_poster_sync.py` 僵尸路由 `/upload-test`（当前返回 HTTP 410）是否彻底下线 | 已返回 410 Gone 表示废弃，但尚不确定是否有外部脚本或旧面板仍探测该路径 | 确认无外部依赖后可直接删除该路由分支 | 涉及 HTTP API 契约移除 |
| **PD-03** | 面板设置表单 `media_host` 遗留字段退场策略 | 配置中同时保留 `media_base` 与历史 `media_host`，`store.py` 与 `server_routes.py` 需额外维护双字段归一化与换地址清凭据分支 | 建议确认历史升级用户已自动迁移至 `media_base` 后，将 `media_host` 标记为只读迁移项并在下一大版本移除 | 涉及旧版本配置数据迁移与兼容性窗口 |
| **PD-04** | `danmaku_overlay.js` 中的飞牛影视前端签名密钥与 `clients/media.py` 双写 | 浏览器直连飞牛影视接口依赖同款签名常量，纯静态单文件下两处各存一份；**本轮已在 `test_architecture_guards.py` 中加入自动一致性校验防漂移** | 若满意零构建现状，维持「双写 + 守卫自动校验」即可；若后续希望单源生成，可再引入轻量同步脚本 | 涉及是否保持纯零构建交付 |
| **PD-05** | `fntools.fpk` 二进制发布产物是否移出 Git 跟踪 | `.gitignore` 注明当前刻意跟踪约 520KB 的 `fntools.fpk` 便于直接下载 | 若未来改用 GitHub Releases 分发，可停止跟踪减小仓库体积 | 属于发布分发策略决定 |
| **PD-06** | `EmbyPosterSync` / `LibraryCoverSync` 的类级后台线程状态迁移为实例级 | 当前大量既有单测直接读写类属性 `EmbyPosterSync._thread` / `_webhook_queue` / `_retry_at` | 本轮保持接口与类属性契约完全兼容（仅修复 `on_stop` 清理），后续若全量重构测试夹具可改为实例注入 | 直接改签名会影响依赖类属性的测试/调用习惯 |
