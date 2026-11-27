# 架构决策记录（ADR）

> 每项非平凡重构决策均经过 **Deletion Test** 检验：若删除某一抽象层，复杂度是消失还是扩散到调用方？仅保留真正封装复杂性、降低总复杂度的深模块。

---

## ADR-001：隔离工作树以 v0.9.6 工作区快照为基线
- **背景**：主工作区 `/Users/ayuan/Documents/Vibe/FnTools` 在 `main`（v0.5.13）之上存在 102 处未提交开发成果（v0.9.6）。直接从 `main` HEAD 建 worktree 会丢失 15 个版本的演进与全部加固测试。
- **决策**：在 `.worktrees/arch-governance`（写入 `.git/info/exclude`，零影响主工作区）创建分支 `refactor/arch-governance`，先以一次基线快照提交（`edbf983`）固化 v0.9.6 全量状态，后续每批治理独立原子提交。
- **结果**：主工作区保持零改动；`git diff edbf983..HEAD` 纯净展示每一批架构治理改动，便于审阅与合并。
- **状态**：已实施（`edbf983`）。

---

## ADR-002：补丁内部协作者采用 `patches/_<domain>/` 下划线包约定
- **背景**：`core/patch.py:load_patches()` 通过 `pkgutil.iter_modules` 自动加载 `patches/` 下非 `_` 开头的模块。三大巨型补丁（`docker_icon_manager.py` 2132L、`emby_poster_sync.py` 2427L、`music_artist_enhancer.py` 2986L）亟需拆分，但不应破坏补丁发现机制，也不应引入新的顶层目录增加心智负担。
- **决策**：拆出的内部协作者放入 `patches/_icons/`、`patches/_media_sync/`、`patches/_music/`，由原补丁文件作为稳定门面（Patch Facade）承接对外生命周期与路由。
- **Deletion Test**：如果删除这些协作者合并回 3000 行单文件，多个并行 Agent 修改同一领域（如搜图 vs 专辑对齐 vs 元数据刷新）会产生持续冲突且难以理解；使用 `_<domain>/` 无需额外注册机制，零运行时抽象开销。
- **状态**：已实施（`f0c2779`、`2632d57`、`b2fdca9`），并由 `test_architecture_guards.py` 守卫。

---

## ADR-003：`core/` 零向上依赖原则与 `docker_web_mount` 剥离
- **背景**：`core/docker_web_mount.py` 反向导入 `clients.docker_api` 与 `core.patch`，且通过 `sys.modules.get("patches.*")` 反射读取补丁常量；`fnos_app_icons.py` 仅为复用图标字节也被迫依赖 `docker_web_mount.py`。
- **决策**：
  1. `core/docker_web_mount.py` 回归纯底座职责（823L → 413L）：HTML 注入、只读 bind-mount、静态目录与 `map.json` / `meta.json` 同步，通过 `set_map_provider` 回调解耦，零依赖 `clients/` 与 `patches/`。
  2. Compose YAML 解析、继承映射计算与容器收集迁至 `patches/_icons/web_map.py`。
  3. 跨补丁图标字节复用迁至 `patches/_icons/common.py`，切断 `fnos_app_icons.py` 对 `docker_web_mount.py` 的无关依赖，同时补齐 `reuse_sha256` 漂移校验与 `is_symlink()` 检查。
  4. 通过 `test_architecture_guards.py` 以 AST 静态检查永久禁止 `core/*` 导入 `clients.*`/`patches.*`/`server*` 或反射 `sys.modules.get("patches...")`。
- **状态**：已实施（`f0c2779`、`bbd09e7`）。

---

## ADR-004：配置策略与文件系统原语收敛为唯一权威来源（SSOT）
- **背景**：配置策略分裂在 `core/store.py`、`server.py`、`bin/fntools` 三处；原子写盘、`fsync_dir`、`O_NOFOLLOW` 无跟随读取、`sha256`、`owner_for`/`apply_owner` 散落在 6 个文件中且异常/软链语义不一致。
- **决策**：
  - 新建 `core/fs.py` 作为底层文件安全 I/O 唯一实现，保留属主变更在 root 失败时抛出原始异常子类（如 `PermissionError`）且不跟随软链的安全契约。
  - 将 `CONFIG_WHITELIST`、`SECRET_KEYS`、`ADDRESS_CREDENTIALS`、`mask_secret`、`public_config`、`clear_credentials_for_new_address`、`parse_auth_toggle`、`sync_auth_sentinel_file`、`save_json_atomic` 提升为 `core/store.py` 公开权威 API；删除死键 `sync_images`，补全 `danmaku_url` 校验。
  - 将 `core/env.py:CODE_WATCH_FILES` 改为动态扫描 `server/**/*.py`，杜绝新增拆分模块导致 NAS 升级自愈漏检。
- **状态**：已实施（`bddc3ad`、`b2fdca9`、`bbd09e7`）。

---

## ADR-005：统一 HTTP 安全传输、位图校验与 SSRF 下载链路
- **背景**：4 个客户端重复定义 `_NoRedirect`；8 处重复位图魔数检测；`music_artist_enhancer.py` 因 `secure_download.py` 仅支持 PNG 而复制了 68 行 SSRF 重定向循环并依赖私有符号。
- **决策**：
  - 统一使用 `clients/http_ipv4.py:NoRedirectHandler`，删除全部 4 个私有 `_NoRedirect`。
  - 新增 `clients/image_format.py` 作为位图魔数/MIME/扩展名识别与校验唯一实现。
  - 扩展 `clients/secure_download.py`（新增 `download_raster_image` 与按主机注入请求头能力），彻底删除 `music_artist_enhancer.py` 的重复 SSRF 下载循环。
  - 将 `clients/container_icon_probe.py` 的纯图像编解码与受限子进程拆分至 `clients/icon_codec.py`。
- **状态**：已实施（`dba1b79`）。

---

## ADR-006：前端面板采用零构建原生静态模块化 + 服务端内容哈希防缓存错配
- **背景**：`app/ui/index.html` 达 6,120 行，CSS/HTML/JS 高度混编，且 5 处弹窗焦点陷阱与 2 处表单收集重复。fnOS 运行时无前端构建链，升级切换期间需防止 HTML 与外部 JS/CSS 缓存版本错配。
- **决策**：
  - 拆分为薄 `app/ui/index.html`（396L，保留 `#boot-mask` 关键内联样式防白屏）+ `app/ui/assets/{tokens,layout,workbench,components}.css` + `app/ui/assets/{core,patches,views,dialogs,icon-workbench,boot}.js`（初版含 `music-drawer.js`，后依 ADR-012 合并移除）。
  - `server.py:_static()` 返回 `index.html` 时动态计算 `app/ui/assets/` 内容短哈希并替换 `?v=__ASSET_V__`（同时折叠进 `ETag`）。
  - 在 `core.js` 提取 `attachModalBehavior()`（带嵌套 `app.inert` 引用计数）统一全部弹窗焦点陷阱，在 `views.js` 提取 `collectConfigFields()` 统一表单收集，删除零引用的旧版卡片死 CSS。
  - 新增 `tests/_ui_loader.py` 为 9 个前端单测提供稳定的资产聚合加载入口。
  - **`music_enhancer.js` 保持单文件与原 `mountWebButtons()` 结构不动**：`test_audit_music_frontend.py` 直接对 `function mountWebButtons()` 源码体做静态契约断言（`_hotUntil`、`_idleTick`、`scanDetailMarks()`），在无真实飞牛音乐 React-SPA DOM 环境下强行切片风险高于收益，故不作无谓扰动。
- **Deletion Test**：零引入构建工具链、零新增依赖、零改变 fnOS 打包结构，同时将 6,120 行单体变为按职责清晰隔离的 11 个小文件。
- **状态**：已实施（`378d20c`、`6d86e4c`、`0771f0d`）。

---

## ADR-007：生命周期 Shell 脚本共享 `cmd/_common.sh`
- **背景**：`cmd/` 下 9 个生命周期脚本反复拷贝 5 候选 `SERVER_DIR` 探测、`/tmp/fntools-dev` root 安全守卫、安全生命周期日志追加与 `.install_gen` 锁更新等安全逻辑。
- **决策**：提取 `fntools/cmd/_common.sh`，由全部 9 个脚本按自身目录相对 `source` 引入，并同步更新沙箱单测复制 `_common.sh` 与脚本保持同构，由 `test_architecture_guards.py` 自动检查覆盖与 `bash -n` 语法。
- **状态**：已实施（`378d20c` 与终审收口提交）。

---

## ADR-008：HTTP 服务层拆分为生命周期外壳、会话鉴权与路由分发三模块
- **背景**：`server.py` 达 1,670 行，混杂会话签发/CSRF/限流/登录页渲染、3 段完全同构的 TMDB/FN/Fanart 预览路由、重复常量 `PREVIEW_API_PATHS` 及服务启动/自愈生命周期。
- **决策**：拆出 `server_auth.py`（313L，会话/令牌/CSRF/登录页）与 `server_routes.py`（517L，统一 `handle_poster_preview` 与业务 API 分发），`server.py` 收敛为 822L 薄 HTTP 处理器与服务生命周期入口，保留既有外部/测试依赖符号兼容导出。
- **状态**：已实施（`378d20c`）。

---

## ADR-009：影视/海报与音乐子系统深模块边界
- **背景**：`emby_poster_sync.py`（2,427L）与 `library_cover_sync.py` 重复 4 套图片下载/转码/上传链路；`poster_search_all_langs.py` 与 `hide_no_avatar_actors.py` 重复 `.js/.js.gz` 透明读写；`music_artist_enhancer.py`（2,986L）内含 269L 路由 if-chain，并与 `music_auto_refresh.py` / `music_lyrics_refresh.py` 重复 3 套 stat 签名与 sidecar 扫描。
- **决策**：
  - 提取 `core/js_bundle.py`（47L）统一 `.js/.js.gz` 透明读写与候选扫描。
  - 提取 `patches/_media_sync/{helpers,scope,matcher,writer,exceptions,diagnostics}.py` 统一上传流水线，并修复 `on_stop()` 清理 webhook 队列与 join 后台线程。
  - 提取 `patches/_music/{common,online_search,album_align,metadata_sync,diagnostics}.py`，将 `music_artist_enhancer.py` 的路由切换为声明式 `_ROUTE_TABLE`，统一 `music_features.py` 专辑对齐状态读取与 `music_auto_refresh.py` 原子持久化。
- **状态**：已实施（`2632d57`、`b2fdca9`）。

---

## ADR-010：以机器可执行 AST/静态守卫固化架构规范（Enforceable Architecture）
- **背景**：仅靠文字文档无法防止后续多人/多 Agent 开发重新引入跨层导入、循环依赖、重复工具实现或巨石文件膨胀。
- **决策**：建立 `fntools/tests/test_architecture_guards.py`（11 项静态守卫）并注册至 `fntools/tools/deploy.sh` 与 `tools/test_local.py` 自动发现集合，以「存量封顶棘轮 + 新代码零违规」机制守住分层、无循环、唯一权威实现、单文件行数上限、资产版本占位、JS/Shell 语法、代码指纹覆盖、实例级后台线程状态与部署测试门禁完整性，同时对 PD-04 的双端签名密钥施加防漂移校验。
- **状态**：已实施（`bbd09e7`、`f22ccac`、`40a5256`）。

---

## ADR-011：产品/架构拍板事项落地（PD-02～PD-06）
- **决策**：
  1. **PD-02**：彻底删除 `emby_poster_sync.py` 废弃路由 `/upload-test`。
  2. **PD-03**：全仓移除遗留配置键 `media_host` 及无调用方的 `clients/media.py:base_from_host`，统一仅以 `media_base` 作为飞牛影视地址权威来源（Webhook 回调主机从 `effective_media_base(cfg)` 解析）。
  3. **PD-04**：维持 `danmaku_overlay.js` 与 `clients/media.py` 零构建双写现状，由 `test_architecture_guards.py` 自动守卫一致性。
  4. **PD-05**：`fntools.fpk` 继续由 Git 跟踪。
  5. **PD-06**：将 `EmbyPosterSync` 与 `LibraryCoverSync` 的后台线程、停止事件、重试计时、Webhook 队列与锁全部由类属性迁移至 `__init__` 实例属性，消除多实例/单测间共享可变全局状态，并同步迁移测试夹具与新增架构守卫防止回退。
- **状态**：已实施（`40a5256`）。

---

## ADR-012：音乐歌手封面管理统一入口（PD-01 方案 B）
- **背景**：飞牛音乐注入弹窗（`app/ui/music_enhancer.js`）已提供完整的 5 分类筛选、搜图换封面、批量导入与仅保留专辑艺术家管理能力；FnTools 面板内另存一套精简版抽屉（`assets/music-drawer.js`），形成两套平行 UI。
- **决策**：采用方案 B，以飞牛音乐网页内嵌弹窗作为唯一权威完整管理入口，彻底删除面板精简抽屉 `app/ui/assets/music-drawer.js` 及 `music-manage` 动作；FnTools 面板保留「导入本地封面」「重导本地封面」「仅保留专辑艺术家」快捷操作与「打开飞牛音乐」（通过 `views.js:musicWebOrigin()` 跳转至 `/music/artists`）。
- **状态**：已实施（`0771f0d`）。

---

## ADR-013：`tools/deploy.sh --install` 基于官方 `appcenter-cli install-local` 自动升级
- **背景**：`tools/deploy.sh` 早期注释称“应用中心安装无法脚本化”，实际 NAS 已内置官方 `/usr/local/bin/appcenter-cli`（支持 `install-local` 停服 → 替换 → 启动原地升级）。
- **决策**：为 `fntools/tools/deploy.sh` 增加 `--install` 选项（自动隐含 `--verify`）：直接从刚通过干净校验的 `fntools.fpk` 解出纯净应用目录至 NAS 临时目录（避免混入 `tests/`/`tools`/缓存），执行 `appcenter-cli install-local -d <stage> -a yes`，随后轮询本机 `/api/health` 核验新版本上线且 `manifest` 一致，退出时自动清理全部远端临时目录。
- **状态**：已实施。
