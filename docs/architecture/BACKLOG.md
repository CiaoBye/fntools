# 架构治理优化任务池（Backlog）与待确认事项

---

## 一、可执行治理批次（高内聚闭环执行）

| 批次 | 主题 | 核心变更与删除项 | 状态 |
| :--- | :--- | :--- | :--- |
| **Batch 0** | 治理基线文档 | 建立 `ARCHITECTURE_MAP.md` / `ADR.md` / `BACKLOG.md` / `PROGRESS.md` | 进行中 |
| **Batch 1** | 内核原语与配置 SSOT | 新建 `core/fs.py`；统一 `core/store.py` 配置策略/脱敏/凭据清理并删死键 `sync_images`、补全 `danmaku_url` 校验；`core/env.py` 动态发现 `CODE_WATCH_FILES`；`core/backup.py` + `core/icon_recovery.py` 共享恢复链遍历与 `BackupManager.for_record` | 待执行 |
| **Batch 2** | 客户端传输与图像基元归一 | 新建 `clients/image_format.py` 消除 8 处重复魔数；统一 `http_ipv4.NoRedirectHandler` 删除 4 处 `_NoRedirect`；统一 `is_loopback_url` / 代理校验 / JSON 限长读取 / 错误脱敏；扩展 `secure_download.py` 删除 `music_artist_enhancer.py` 重复下载器；拆出 `clients/icon_codec.py` | 待执行 |
| **Batch 3** | 图标子系统去倒置与去重 | 修复 `core/docker_web_mount.py` 反向依赖与 `sys.modules` 反射；新建 `patches/_icons/{common,auto_detect,web_map}.py` 收敛三大图标补丁 12+ 组重复实现并补齐 `reuse_sha256` 与 `is_symlink` 缺口；`icon_library.py` 复用 `core.fs.atomic_write` | 待执行 |
| **Batch 4** | 影视/海报/弹幕子系统解耦 | 新建 `core/js_bundle.py` 统一 `.js/.js.gz` 扫描与写回；拆出 `patches/_media_sync/{helpers,scope,matcher,writer,exceptions}.py`；消除 `emby_poster_sync` 与 `library_cover_sync` 4 处图片上传链路及 7 处锁超时重复；修复 `on_stop` 清理 webhook 队列线程 | 待执行 |
| **Batch 5** | 音乐子系统解耦 | 拆出 `patches/_music/{common,online_search,album_align,metadata_sync,diagnostics}.py`；消除 3 处 sidecar/stat 签名重复；统一 `music_features.py` DB 查询入口；删除 `music_artist_enhancer.py` 内重复的 `_fsync_dir` / `download_image` / `_read_regular_nofollow` | 待执行 |
| **Batch 6** | HTTP 服务层模块化 & 生命周期脚本归一 | 拆出 `server_auth.py`、`server_routes.py`；删除 `PREVIEW_API_PATHS` 重复与 3x 预览路由重复；抽出 `cmd/_common.sh` 消除 5 个生命周期脚本重复逻辑 | 待执行 |
| **Batch 7** | 前端 UI 模块化与脚本整理 | 拆分 6,120 行 `app/ui/index.html` 为薄入口 + `assets/{css,js}` 模块，服务端自动注入 `?v=<hash>` 防缓存错配；统一 5 处弹窗焦点陷阱；删除零引用旧卡片 CSS；拆解 `music_enhancer.js` 528 行 `mountWebButtons()`；更新并增强前端测试 | 待执行 |
| **Batch 8** | 自动化架构守卫与终审验收 | 新增 `tests/test_architecture_guards.py`（分层依赖、无循环、禁止重复实现、单文件行数棘轮、测试/指纹覆盖率、JS 语法校验）；接入 `tools/deploy.sh`；全量独立复审与测试验收 | 待执行 |

---

## 二、待用户确认事项（涉及产品决策或潜在破坏性变更，本轮暂不擅自改动）

| ID | 事项 | 现状与问题 | 建议方案 | 为什么需要确认 |
| :--- | :--- | :--- | :--- | :--- |
| **PD-01** | 面板音乐歌手抽屉 vs 飞牛音乐页注入弹窗的功能对齐 | `app/ui/music_enhancer.js` 内嵌的管理弹窗支持 5 分类筛选标签和「仅保留专辑艺术家」按钮，而面板 `index.html` 内的抽屉仅支持搜索与换图，两套交互与视觉体系不同步 | 建议将面板抽屉作为权威完整管理界面，注入页仅提供「单歌手快速换图 + 跳转工具箱完整管理」，或按需统一筛选能力 | 属于产品交互与入口取舍 |
| **PD-02** | `fntools/app/server/patches/emby_poster_sync.py` 僵尸路由 `/upload-test`（当前返回 HTTP 410）是否彻底下线 | 已返回 410 Gone 表示废弃，但尚不确定是否有外部脚本或旧面板仍探测该路径 | 确认无外部依赖后可直接删除该路由分支 | 涉及 HTTP API 契约移除 |
| **PD-03** | 面板设置表单 `media_host` 遗留字段退场策略 | 配置中同时保留 `media_base` 与历史 `media_host`，`store.py` 与 `server.py` 需额外维护双字段归一化与换地址清凭据分支 | 建议确认历史升级用户已自动迁移至 `media_base` 后，将 `media_host` 标记为只读迁移项并在下一大版本移除 | 涉及旧版本配置数据迁移与兼容性窗口 |
| **PD-04** | `danmaku_overlay.js` 中的飞牛影视前端签名密钥与 `clients/media.py` 双写 | 浏览器直连飞牛影视接口依赖同款签名常量，纯静态单文件下两处各存一份 | 保持现状并在 `test_architecture_guards.py` 中增加一致性校验，或在引入轻量同步脚本时生成 | 变更同步方式涉及构建/校验流程偏好 |
| **PD-05** | `fntools.fpk` 二进制发布产物是否移出 Git 跟踪 | `.gitignore` 注明当前刻意跟踪约 520KB 的 `fntools.fpk` 便于直接下载 | 若未来改用 GitHub Releases 分发，可停止跟踪减小仓库体积 | 属于发布分发策略决定 |
| **PD-06** | `EmbyPosterSync` / `LibraryCoverSync` 的类级后台线程状态迁移为实例级 | 当前大量既有单测直接读写类属性 `EmbyPosterSync._thread` / `_webhook_queue` / `_retry_at` | 本轮保持接口与类属性契约完全兼容（仅修复 `on_stop` 清理），后续若全量重构测试夹具可改为实例注入 | 若直接改签名会影响依赖类属性的测试/调用习惯 |
