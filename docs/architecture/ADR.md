# 架构决策记录（ADR）

> 每项非平凡重构决策均经过 **Deletion Test** 检验：若删除某一抽象层，复杂度是消失还是扩散到调用方？仅保留真正封装复杂性、降低总复杂度的深模块。

---

## ADR-001：隔离工作树以 v0.9.6 工作区快照为基线
- **背景**：主工作区 `/Users/ayuan/Documents/Vibe/FnTools` 在 `main`（v0.5.13）之上存在 102 处未提交开发成果（v0.9.6）。直接从 `main` HEAD 建 worktree 会丢失 15 个版本的演进与全部加固测试。
- **决策**：在 `.worktrees/arch-governance`（写入 `.git/info/exclude`，零影响主工作区）创建分支 `refactor/arch-governance`，先以一次基线快照提交（`edbf983`）固化 v0.9.6 全量状态，后续每批治理独立原子提交。
- **结果**：主工作区保持零改动；`git diff edbf983..HEAD` 纯净展示每一批架构治理改动，便于审阅与合并。

---

## ADR-002：补丁内部协作者采用 `patches/_<domain>/` 下划线包约定
- **背景**：`core/patch.py:load_patches()` 通过 `pkgutil.iter_modules` 自动加载 `patches/` 下非 `_` 开头的模块。三大巨型补丁（`docker_icon_manager.py` 2132L、`emby_poster_sync.py` 2427L、`music_artist_enhancer.py` 2986L）亟需拆分，但不应破坏补丁发现机制，也不应引入新的顶层目录增加心智负担。
- **决策**：拆出的内部协作者放入 `patches/_icons/`、`patches/_media_sync/`、`patches/_music/`，由原补丁文件作为稳定门面（Patch Facade）并承接对外生命周期与路由。
- **Deletion Test**：如果删除这些协作者合并回 3000 行单文件，多个并行 Agent 修改同一领域（如搜图 vs 专辑对齐 vs 元数据刷新）会产生持续冲突且难以理解；使用 `_<domain>/` 无需额外注册机制，零运行时抽象开销。

---

## ADR-003：`core/` 零向上依赖原则与 `docker_web_mount` 剥离
- **背景**：`core/docker_web_mount.py` 反向导入 `clients.docker_api` 与 `core.patch`，且通过 `sys.modules.get("patches.*")` 反射读取补丁常量；`fnos_app_icons.py` 仅为复用图标字节也被迫依赖 `docker_web_mount.py`。
- **决策**：
  1. `core/docker_web_mount.py` 回归纯底座职责：HTML 注入、只读 bind-mount、静态目录与 `map.json` / `meta.json` 同步（对外接受 `mapping` 与 `needed` 或可选回调，零依赖 `clients/` 与 `patches/`）。
  2. Compose YAML 解析、继承映射计算与容器收集迁至 `patches/_icons/web_map.py`。
  3. 跨补丁图标字节复用迁至 `patches/_icons/common.py`，彻底切断 `fnos_app_icons.py` 与 `docker_web_mount.py` 的无关依赖。
  4. 通过 `test_architecture_guards.py` 以 AST 静态检查永久禁止 `core/*` 导入 `clients.*`/`patches.*`/`server*`。
- **状态**：已规划（Batch 3 实施）。

---

## ADR-004：配置策略与文件系统原语收敛为唯一权威来源（SSOT）
- **背景**：
  - 配置策略分裂在 `core/store.py`、`server.py`、`bin/fntools` 三处，导致 `danmaku_url` 校验遗漏、CLI 与 Web 密钥脱敏不同步、僵尸键 `sync_images` 残留。
  - 原子写盘、`fsync_dir`、`O_NOFOLLOW` 防 TOCTOU 读取、`sha256` 散落在 6 个文件中且细节不一致。
- **决策**：
  - 新建 `core/fs.py` 作为底层文件安全 I/O 唯一实现。
  - 将 `CONFIG_WHITELIST`、`SECRET_KEYS`、`ADDRESS_CREDENTIALS`、`mask_secret`、`public_config`、`clear_credentials_for_new_address`、`parse_auth_toggle`、`sync_auth_sentinel_file`、`save_json_atomic` 提升为 `core/store.py` 的公开权威 API，`server.py` 与 `bin/fntools` 直接复用（`server.py` 保留只读别名导入以兼容既有外部/测试引用）。
  - 将 `core/env.py:CODE_WATCH_FILES` 改为动态扫描 `server/` 下全部 `.py` 文件，杜绝新增拆分模块导致 NAS 升级自愈漏检。
- **状态**：已规划（Batch 1 实施）。

---

## ADR-005：统一 HTTP 安全传输、位图校验与 SSRF 下载链路
- **背景**：4 个客户端重复定义 `_NoRedirect`；8 处重复位图魔数检测；`music_artist_enhancer.py` 因 `secure_download.py` 仅硬编码 PNG 校验而复制了 68 行 SSRF 重定向循环并依赖私有符号。
- **决策**：
  - 统一使用 `clients/http_ipv4.py:NoRedirectHandler`，删除全部 4 个私有 `_NoRedirect` 并同步迁移 2 个紧耦合单测。
  - 新增 `clients/image_format.py` 作为位图魔数/MIME/扩展名识别与校验唯一实现。
  - 扩展 `clients/secure_download.py:download_image` 支持 `allowed_mimes` 与 `extra_headers`（如 `Referer`），彻底删除 `music_artist_enhancer.py` 的重复下载器。
  - 将 `clients/container_icon_probe.py` 的纯图像编解码与受限子进程拆分至 `clients/icon_codec.py`。
- **状态**：已规划（Batch 2 实施）。

---

## ADR-006：前端面板采用零构建原生静态模块化 + 服务端内容哈希防缓存错配
- **背景**：`app/ui/index.html` 达 6,120 行，CSS/HTML/JS 高度混编，且 5 处弹窗焦点陷阱重复。fnOS 运行时无前端构建链，且升级切换期间需防止 HTML 与外部 JS/CSS 缓存版本不一致。
- **决策**：
  - 保持零构建原生静态文件：拆分为 `app/ui/index.html`（含关键 `#boot-mask` 内联样式与语义骨架）+ `app/ui/assets/{tokens,layout,components,workbench}.css` + `app/ui/assets/{core,patches,views,dialogs,icon-workbench,music-drawer,boot}.js`。
  - 在 `server.py:_static()` 返回 `index.html` 时，自动将占位符 `__ASSET_V__` 替换为基于 `app/ui/assets/` 内容计算的短哈希（同时纳入 `ETag` 计算），保证升级后浏览器零错配加载。
  - `music_enhancer.js` 与 `danmaku_overlay.js` 因其跨源/异地静态复制运行约束，继续保持单文件自包含，仅在文件内部拆解过长函数。
- **Deletion Test**：零引入构建工具链、零新增依赖、零改变 fnOS 打包结构，同时将 6,120 行单体变为 11 个平均 ~450 行、按视图/领域清晰隔离的文件，使多 Agent 可并行开发互不冲突。
- **状态**：已规划（Batch 7 实施）。

---

## ADR-007：生命周期 Shell 脚本共享 `cmd/_common.sh`
- **背景**：`cmd/main`、`cmd/install_callback`、`cmd/upgrade_callback`、`cmd/uninstall_init`、`cmd/uninstall_callback` 反复拷贝 5 候选 `SERVER_DIR` 探测、`/tmp/fntools-dev` root 安全守卫、`.install_gen` 锁更新等关键安全逻辑，且 `upgrade_callback` 曾漏掉 `/tmp` 守卫。
- **决策**：提取 `fntools/cmd/_common.sh`，由各脚本按自身目录相对 `source` 引入，保持在 `fnpack` 打包和单测直接调用下完全一致。
- **状态**：已规划（Batch 6 实施）。
