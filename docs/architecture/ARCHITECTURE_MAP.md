# FnTools 架构地图与熵源清查（基线 v0.9.6）

> 生成时间：2026-11-27  
> 治理基线：branch `refactor/arch-governance` @ `edbf983`（v0.9.6 快照）  
> 目标形态：高内聚、低耦合、单一权威来源（SSOT）、深模块、可机器约束、适合多 Agent 并行开发的工程体系。

---

## 1. 运行环境与产品硬约束

| 约束维度 | 真实约束 | 对架构设计的边界要求 |
| :--- | :--- | :--- |
| 后端运行时 | fnOS NAS 上运行 Python 3.11+（`install_type = root`），仅标准库 + `requests` | 严禁引入新的第三方 Python 运行时依赖；语法保持 Python 3.11+ 兼容 |
| 前端运行时 | 零构建（no npm/webpack）直接由 `server.py` 托管 `app/ui/`，并嵌入 fnOS 桌面 iframe | 模块化拆分必须为原生浏览器可直接加载的静态 CSS/JS，配合 `?v=` 哈希防缓存错配；保留 `#boot-mask` 关键内联样式防白屏 |
| 外部注入脚本 | `app/ui/music_enhancer.js`（注入飞牛音乐 `:5666`）、`app/ui/danmaku_overlay.js`（复制到飞牛影视 `/v/static/`） | 交付产物必须保持自包含单文件、零外部模块依赖 |
| 系统文件修改 | 所有修改必须可回滚，通过 `core/backup.py` 内容寻址快照或 `core/bind_mount.py` 只读挂载完成 | 严禁破坏锁顺序（`OPERATIONS -> STATE`）与备份事务恢复点协议 |
| 打包边界 | `tools/deploy.sh` 打包 `fntools/` 目录为 `fntools.fpk`；禁止包内出现 `tests`/`tools`/`__pycache__` | 架构文档存放于仓库根 `docs/architecture/`，不影响 `.fpk` 产物体积 |
| 补丁自动发现 | `core/patch.py:load_patches()` 扫描 `patches/` 下非 `_` 开头模块 | 补丁内部协作者包统一以下划线前缀命名（`patches/_icons/`、`patches/_media_sync/`、`patches/_music/`），不改变公开补丁注册清单 |

---

## 2. 分层架构与目标依赖方向

```mermaid
flowchart TD
    L4["Layer 4: 入口与交付层<br/>server.py / server_auth.py / server_routes.py / bin/fntools / cmd/* / app/ui/*"]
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

### 基线期存在的分层违规（待消除）
1. **`core/docker_web_mount.py` 反向依赖 `clients.docker_api` 与 `patches.*`**：
   - 直接 `from clients.docker_api import ...`（L25）。
   - 动态 `from . import patch as _patch` 路由跨补丁图标复用（L479）。
   - 通过 `sys.modules.get("patches.docker_icon_manager")` / `sys.modules.get("patches.compose_icons")` 反射窥探补丁模块常量（L323-355）。
2. **`patches/fnos_app_icons.py` 借道 `core/docker_web_mount.py`** 读取跨补丁复用图标，尽管系统应用图标与 Docker Web 挂载无关。
3. **`server.py` 直接访问 `core/store.py` 私有符号**：`_store._LOCK`、`_store._save`、`_store._parse_auth_toggle`、`_store._sync_auth_sentinel_file`。
4. **`patches/music_artist_enhancer.py` 直接访问 `clients/secure_download.py` 私有符号**：`_validate`、`_NoRedirect`。

---

## 3. 状态与配置所有权地图

### 3.1 配置文件 `DATA_ROOT/config.json`（`core/store.py:CONFIG`）
- **基线分裂问题**：配置默认值与类型校验在 `core/store.py`，白名单/密钥掩码/换地址清凭据在 `server.py`，CLI 密钥列表与掩码又硬编码在 `bin/fntools`；`danmaku_url` 仅在 `server.py` 白名单中、未在 `store.py` 校验表中显式声明；`sync_images` 为零调用方的僵尸默认键。
- **目标单一权威来源**：全部配置默认键、类型校验、`CONFIG_WHITELIST`、`SECRET_KEYS`、`ADDRESS_CREDENTIALS`、`mask_secret()`、`public_config()`、`clear_credentials_for_new_address()` 统一收敛到 `core/store.py`，`server.py` 与 `bin/fntools` 直接引用。

### 3.2 运行状态 `DATA_ROOT/state.json`（`core/store.py:STATE`）
| 顶层键 / 补丁 ID | 权威写入者 | 关键字段 | 外部只读消费者 |
| :--- | :--- | :--- | :--- |
| `initialized` | `server.py` 启动流程 | `bool` | `server.py` |
| `patches.<id>.{enabled,backup_id,rollback_pending,degraded,*}` | `core/patch.py` | 补丁事务生命周期元数据 | `server.py`, `core/backup.py`, CLI |
| `patches.emby-poster-sync.*` | `patches/emby_poster_sync.py` | `emby_tags`, `season_tags`, `poll_pending`, `poll_pending_kinds`, `recent_item_errors`, `locked_targets`, `webhook`, `baseline_initialized` | `server.py`, 面板 UI |
| `patches.library-cover-sync.*` | `patches/library_cover_sync.py` | `synced`, `last_sync`, `last_result` | 面板 UI |
| `patches.docker-icon-manager.*` | `patches/docker_icon_manager.py` | `assignments`, `container_assignments`, `fallback_image_assignments`, `auto_skipped_*`, `index_last_checked` | `patches/_icons/web_map.py`, `core/backup.py` |
| `patches.compose-icons.*` | `patches/compose_icons.py` | `assignments` | `patches/_icons/web_map.py`, `patches/_icons/common.py` |
| `patches.fnos-app-icons.*` | `patches/fnos_app_icons.py` | `assignments` | `patches/_icons/common.py` |

### 3.3 锁顺序契约（不可违背）
1. 全局文件锁顺序：`core.locking.OPERATIONS` → `core.locking.STATE`（严禁反向）。
2. 音乐写操作顺序：`OPERATIONS` → `_music_write_lock`（防 ABBA 死锁）。
3. 进程内局部锁（`_CACHE_LOCK`, `_INDEX_LOCK`, `_ADDR_LOCK` 等）仅在短临界区内持有，不持锁执行网络 I/O 或跨模块持久化写操作。

---

## 4. 基线体积与核心熵源清单（v0.9.6）

### 4.1 巨型文件清单（Top 10）
| 文件 | 基线行数 | 混杂职责数 | 治理目标 |
| :--- | ---: | ---: | :--- |
| `fntools/app/ui/index.html` | 6,120 | CSS+HTML+7大前端子系统 | 拆分为薄 `index.html` + `assets/{css,js}` 模块，支持 `?v=` 哈希防错配 |
| `fntools/app/server/patches/music_artist_enhancer.py` | 2,986 | 8 个职责域 + 269L 路由 | 拆出 `patches/_music/{common,online_search,album_align,metadata_sync,diagnostics}.py` |
| `fntools/app/server/patches/emby_poster_sync.py` | 2,427 | 7 个职责域 + 186L 路由 | 拆出 `patches/_media_sync/{helpers,scope,matcher,writer,exceptions}.py` |
| `fntools/app/ui/music_enhancer.js` | 2,330 | 注入单文件（含 528L 巨型函数） | 保持自包含单文件约束，内部拆解 `mountWebButtons()` 与重复工具 |
| `fntools/app/server/patches/docker_icon_manager.py` | 2,132 | 6 个职责域 + 21 个路由 | 拆出 `patches/_icons/{common,auto_detect,web_map}.py` |
| `fntools/app/server/server.py` | 1,670 | 6 个职责域 + 449L 路由 | 拆出 `server_auth.py`、`server_routes.py`，保留薄入口与生命周期 |
| `fntools/app/server/clients/container_icon_probe.py` | 1,494 | 5 个职责域（编解码+探测） | 拆出 `clients/icon_codec.py`（纯编解码与受限子进程） |
| `fntools/app/server/core/backup.py` | 1,048 | 备份+原子写+恢复链重复 | 复用 `core/fs.py`，抽出 `BackupManager.for_record` 与统一恢复链遍历 |
| `fntools/app/server/clients/icon_library.py` | 1,021 | PNG校验+索引+在线更新+缓存 | 复用 `core/fs.py:atomic_write` 与 `clients/http_ipv4.py` |
| `fntools/app/server/core/docker_web_mount.py` | 823 | 挂载基座+Compose YAML+跨补丁聚合 | 剥离业务逻辑到 `patches/_icons/web_map.py`，归零对 `clients/patches` 依赖 |

### 4.2 高优先级重复实现清单（Canonical Implementation 缺失）
1. **`_NoRedirect` 类重复 4 处**（`secure_download.py`, `tmdb.py`, `fanart.py`, `fn_cloud.py`），而 `http_ipv4.NoRedirectHandler` 已存在。
2. **图片魔数 / MIME / 扩展名校验重复 8 处**（`emby.py`, `tmdb.py`, `fanart.py`, `fn_cloud.py`, `server.py` ×3, `emby_poster_sync.py`, `library_cover_sync.py`, `poster_search_all_langs.py`, `music_artist_enhancer.py`）。
3. **SSRF 图片下载重复 2 套**（`clients/secure_download.py` vs `patches/music_artist_enhancer.py:download_image` 68L）。
4. **`_fsync_dir` / 原子写盘 / `O_NOFOLLOW` 无跟随读盘重复 4–6 处**（`core/backup.py`, `core/store.py`, `patches/music_artist_enhancer.py`, `patches/music_lyrics_refresh.py`, `patches/music_auto_refresh.py`, `clients/icon_library.py`）。
5. **三大图标补丁重复 12+ 组方法**（`_cache_dir`, `_local_dir`, `_library`, `_sha256`, `_assignments`, `_resolve`/`_decode_image_bytes`, PNG 5MB 校验, 静态副本补偿, `on_rollback` 清理），且 `compose_icons` / `fnos_app_icons` 遗漏 `reuse_sha256` 校验、`_write_fallback_image` 遗漏 `is_symlink()` 检查。
6. **`emby_poster_sync.py` 与 `library_cover_sync.py` 重复 Emby/Media 构造、静默凭据发现、图片下载转码上传链路（共 4 处）与手动锁 409 模式（7 处）**。
7. **`poster_search_all_langs.py` 与 `hide_no_avatar_actors.py` 重复 `.js/.js.gz` 透明读写与候选定位**。
8. **`music_artist_enhancer.py`、`music_auto_refresh.py`、`music_lyrics_refresh.py` 三处重复 5 元组 stat 签名与 `.lrc/.txt` sidecar 扫描**。
9. **恢复点祖先链遍历重复 2 处**（`core/icon_recovery.py:chain` vs `core/backup.py:active_backup_owners`）。
10. **生命周期脚本 `cmd/*` 重复 5 处 `SERVER_DIR` 探测、3 处 `/tmp` root 安全守卫、2 处 `.install_gen` 锁更新**。
11. **`server.py` 内部重复**：`PREVIEW_PATHS` 与 `PREVIEW_API_PATHS` 重复定义；TMDB/FN/Fanart 预览路由 3 段完全同构。
12. **`ui/index.html` 内部重复**：5 处 `app.inert` + 弹窗焦点陷阱；2 处配置表单收集；旧版卡片遗留死 CSS。
13. **配置漂移风险**：`core/env.py:CODE_WATCH_FILES` 硬编码 31 个文件名；`tools/deploy.sh` 硬编码 56 个测试文件；`core/store.py` 残留无引用键 `sync_images`。
