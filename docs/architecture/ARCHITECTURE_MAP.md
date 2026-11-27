# FnTools 架构地图（治理后现态 · v0.9.7）

> 更新时间：2026-11-28  
> 所在分支：`main`（已完成全部 10 批架构治理与 6/6 产品决策收口，并上线 NAS `v0.9.7`）  
> 架构状态：分层单向依赖、零内部循环依赖与关键规范已由 `fntools/tests/test_architecture_guards.py`（11 项守卫）自动化固化。

---

## 1. 运行环境与产品硬约束

| 约束维度 | 真实约束 | 架构守卫与边界 |
| :--- | :--- | :--- |
| 后端运行时 | fnOS NAS 上运行 Python 3.11+（`install_type = root`），仅标准库 + `requests` | 零新增第三方运行时依赖；保持 Python 3.11+ 兼容 |
| 前端运行时 | 零构建（no npm/webpack）直接由 `server.py` 托管 `app/ui/`，并嵌入 fnOS 桌面 iframe | 拆分为薄 `index.html`（396L）+ `app/ui/assets/` 10 个原生 CSS/JS 静态资产，`server.py` 动态注入 `?v=__ASSET_V__` 并折叠进 `ETag`；保留 `#boot-mask` 关键内联样式防白屏 |
| 外部注入脚本 | `app/ui/music_enhancer.js`（注入飞牛音乐 `:5666`）、`app/ui/danmaku_overlay.js`（复制到飞牛影视 `/v/static/`） | 保持单文件自包含、零外部模块依赖；`danmaku_overlay.js` 与 `clients/media.py` 签名密钥受 `test_architecture_guards.py` 同步校验 |
| 系统文件修改 | 所有修改通过 `core/backup.py` 内容寻址快照或 `core/bind_mount.py` 只读挂载完成 | 严守锁顺序 `OPERATIONS -> STATE`（音乐写操作 `OPERATIONS -> _music_write_lock`）与备份事务恢复点协议 |
| 打包与部署边界 | `tools/deploy.sh` 打包 `fntools/` 为 `fntools.fpk`（禁止混入 `tests`/`tools`/`__pycache__`），`--install` 自动从干净 `.fpk` 解包并调用 `appcenter-cli install-local` 原地升级 | 架构治理文档位于仓库根 `docs/architecture/`，不影响 `.fpk` 产物；所有 `tests/test_*.py` 必须登记在 `tools/deploy.sh` |
| 补丁自动发现 | `core/patch.py:load_patches()` 扫描 `patches/` 下非 `_` 开头模块 | 补丁内部协作者包统一以 `_` 前缀命名（`patches/_icons/`、`patches/_media_sync/`、`patches/_music/`），不污染公开补丁清单 |

---

## 2. 分层架构与单向依赖契约（已通过 AST 守卫验证）

```mermaid
flowchart TD
    L4["Layer 4: 入口与交付层<br/>server.py / server_auth.py / server_routes.py / bin/fntools / cmd/{_common.sh,main,*_callback,*_init} / app/ui/{index.html,assets/*}"]
    L3["Layer 3: 业务补丁层（领域纵切）<br/>patches/*.py + patches/_{icons,media_sync,music}/*"]
    L2["Layer 2: 外部客户端与协议层<br/>clients/{http_ipv4,image_format,secure_download,icon_codec,container_icon_probe,icon_library,docker_api,emby,media,tmdb,fanart,fn_cloud}.py"]
    L1["Layer 1: 核心底座层（零向上依赖）<br/>core/{env,locking,log,fs,store,backup,icon_recovery,bind_mount,docker_web_mount,js_bundle,exec,patch}.py"]

    L4 --> L3
    L4 --> L2
    L4 --> L1
    L3 --> L2
    L3 --> L1
    L2 --> L1
```

### 已全部消除的分层倒置与越界耦合
1. **`core/docker_web_mount.py` 反向依赖归零**：原对 `clients.docker_api`、`core.patch` 及 `sys.modules.get("patches.*")` 的反射依赖已全部剥离至 `patches/_icons/web_map.py`，通过 `set_map_provider` 依赖注入回调交互。
2. **`patches/fnos_app_icons.py` 解耦 Docker 挂载基座**：跨补丁图标字节复用迁移至 `patches/_icons/common.py`。
3. **跨模块私有符号越界归零**：`server*.py` 全面使用 `core/store.py` 公开 API；`patches/*` 全面使用 `clients/secure_download.py` 公开 API；全仓 `BackupManager.__new__` 归零，统一改用 `BackupManager.for_record(record)`。
4. **服务端叶模块零内部循环依赖**：经 Tarjan SCC（覆盖顶层与函数内惰性导入）验证，全仓 `app/server/**/*.py` 循环数为 **0**；`core/` 仅允许 `core/patch.py` 插件加载器执行 `import patches`。

---

## 3. 核心规范化权威模块目录（SSOT & Canonical Implementations）

| 领域 / 语义 | 权威模块 | 替代并删除的旧重复实现 |
| :--- | :--- | :--- |
| 安全文件 I/O 与哈希原语 | `core/fs.py` | 散落 6 处的 `_fsync_dir` / `_sha256` / 原子写盘 / `_read_regular_nofollow` / `_owner_for` / `_apply_owner` |
| 配置白名单、脱敏与凭据清理 | `core/store.py` | `server.py` 与 `bin/fntools` 重复硬编码的 `SECRET_KEYS` / `CONFIG_WHITELIST` / 脱敏逻辑；删除死键 `sync_images`；补齐 `danmaku_url` 校验 |
| 代码升级自愈指纹 | `core/env.py:CODE_WATCH_FILES` | 原硬编码 31 个文件名列表，改为动态扫描 `server/**/*.py` |
| 恢复点祖先链遍历 | `core/backup.py` + `core/icon_recovery.py` | 消除两处重复恢复链遍历；统一 `BackupManager.for_record(record)` |
| JS / `.js.gz` 包透明读写 | `core/js_bundle.py` | `poster_search_all_langs.py` 与 `hide_no_avatar_actors.py` 重复的 gzip/文本读写与候选扫描 |
| HTTP 无重定向与 SSRF 下载 | `clients/http_ipv4.py` + `clients/secure_download.py` | 4 处重复 `class _NoRedirect`；`music_artist_enhancer.py` 68L 重复图片下载循环 |
| 位图魔数 / MIME / 扩展名校验 | `clients/image_format.py` | 散落 8 处的重复位图魔数检测与扩展名推断 |
| 容器图标编解码与受限子进程 | `clients/icon_codec.py` | 从 `clients/container_icon_probe.py` 剥离独立编解码模块 |
| 图标子系统公共能力与映射 | `patches/_icons/{common,auto_detect,web_map}.py` | 三大图标补丁 12+ 组重复方法；补齐 `reuse_sha256` 防漂移与 `is_symlink()` 校验 |
| 影视海报同步域内协作者 | `patches/_media_sync/{helpers,scope,matcher,writer,exceptions,diagnostics}.py` | `emby_poster_sync.py` 与 `library_cover_sync.py` 4 处重复下载转码上传链路与 7 处锁超时样板 |
| 音乐增强域内协作者 | `patches/_music/{common,online_search,album_align,metadata_sync,diagnostics}.py` | 3 处重复 5 元组 stat 签名与 `.lrc/.txt` sidecar 扫描；`music_features.py` 原生 SQLite 重复对齐逻辑 |
| HTTP 鉴权与业务路由 | `server_auth.py` + `server_routes.py` | `server.py` 巨型单文件路由、重复 `PREVIEW_API_PATHS` 与 3 段同构预览路由 |
| 生命周期 Shell 公共原语 | `cmd/_common.sh` | 全部 9 个 `cmd/*` 脚本重复的 `SERVER_DIR` 探测循环、`/tmp` root 安全守卫、安全生命周期日志追加与 `.install_gen` 锁更新 |
| 前端面板模块与弹窗焦点管理 | `app/ui/assets/{tokens,layout,workbench,components}.css` + `{core,patches,views,dialogs,icon-workbench,boot}.js` | 6,120 行单体 `index.html`；5 处重复 `app.inert`/焦点陷阱（统一为 `attachModalBehavior`）；2 处配置表单收集（统一为 `collectConfigFields`）；零引用旧版卡片 CSS；与 `music_enhancer.js` 重复的面板精简音乐抽屉 `music-drawer.js` |
| 前端测试统一加载器 | `tests/_ui_loader.py` | 9 个前端测试直接绑定单文件 `index.html` 读取方式 |
| 自动化架构防回归守卫 | `tests/test_architecture_guards.py` | 无机器约束（现已接入 `tools/test_local.py` 与 `tools/deploy.sh`） |

---

## 4. 状态所有权与锁顺序契约

### 4.1 持久化数据所有权
- **`DATA_ROOT/config.json`（`core/store.py:CONFIG`）**：全部配置默认键、类型校验、`CONFIG_WHITELIST`、`SECRET_KEYS`、`ADDRESS_CREDENTIALS`、`mask_secret()`、`public_config()`、`clear_credentials_for_new_address()` 均由 `core/store.py` 唯一定义，`server*.py` 与 `bin/fntools` 直接引用。
- **`DATA_ROOT/state.json`（`core/store.py:STATE`）**：

| 顶层键 / 补丁 ID | 权威写入者 | 关键字段 | 外部只读消费者 |
| :--- | :--- | :--- | :--- |
| `initialized` | `server.py` 启动流程 | `bool` | `server.py` |
| `patches.<id>.{enabled,backup_id,rollback_pending,degraded,*}` | `core/patch.py` | 补丁事务生命周期元数据 | `server_routes.py`, `core/backup.py`, CLI |
| `patches.emby-poster-sync.*` | `patches/emby_poster_sync.py` | `emby_tags`, `season_tags`, `poll_pending*`, `recent_item_errors`, `locked_targets`, `webhook`, `baseline_initialized` | `server_routes.py`, 面板 UI |
| `patches.library-cover-sync.*` | `patches/library_cover_sync.py` | `synced`, `last_sync`, `last_result` | 面板 UI |
| `patches.docker-icon-manager.*` | `patches/docker_icon_manager.py` | `assignments`, `container_assignments`, `fallback_image_assignments`, `auto_skipped_*`, `index_last_checked` | `patches/_icons/web_map.py`, `core/backup.py` |
| `patches.compose-icons.*` | `patches/compose_icons.py` | `assignments` | `patches/_icons/web_map.py`, `patches/_icons/common.py` |
| `patches.fnos-app-icons.*` | `patches/fnos_app_icons.py` | `assignments` | `patches/_icons/common.py` |

### 4.2 锁顺序契约（不可违背）
1. 全局文件锁顺序：`core.locking.OPERATIONS` → `core.locking.STATE`（严禁反向）。
2. 音乐写操作顺序：`OPERATIONS` → `_music_write_lock`（防 ABBA 死锁）。
3. 进程内局部锁（`_CACHE_LOCK`, `_INDEX_LOCK`, `_ADDR_LOCK` 等）仅在短临界区内持有，不持锁执行网络 I/O 或跨模块持久化写操作。

---

## 5. 巨型模块瘦身对比（基线 `edbf983` → 治理完成）

| 文件 | 基线行数 | 治理后行数 | 净变化 | 现行棘轮上限 |
| :--- | ---: | ---: | ---: | ---: |
| `fntools/app/ui/index.html` | 6,120 | 396 | **-5,724 (-93.5%)** | 450 |
| `fntools/app/server/patches/music_artist_enhancer.py` | 2,986 | 1,204 | **-1,782 (-59.7%)** | 1,260 |
| `fntools/app/server/patches/emby_poster_sync.py` | 2,427 | 1,397 | **-1,030 (-42.4%)** | 1,430 |
| `fntools/app/server/patches/docker_icon_manager.py` | 2,132 | 1,582 | **-550 (-25.8%)** | 1,620 |
| `fntools/app/server/server.py` | 1,670 | 822 | **-848 (-50.8%)** | 860 |
| `fntools/app/server/clients/container_icon_probe.py` | 1,494 | 998 | **-496 (-33.2%)** | 1,030 |
| `fntools/app/server/core/docker_web_mount.py` | 823 | 413 | **-410 (-49.8%)** | 650 |
| `fntools/app/server/core/backup.py` | 1,048 | 1,006 | -42 | 1,040 |
| `fntools/app/server/clients/icon_library.py` | 1,021 | 1,002 | -19 | 1,040 |
| `fntools/app/server/patches/compose_icons.py` | 548 | 499 | -49 | 650 |
| `fntools/app/server/patches/fnos_app_icons.py` | 592 | 546 | -46 | 650 |
| `fntools/app/server/patches/library_cover_sync.py` | 386 | 354 | -32 | 650 |
| `fntools/app/server/patches/music_auto_refresh.py` | 436 | 404 | -32 | 650 |
| `fntools/app/server/patches/music_features.py` | 388 | 373 | -15 | 650 |
