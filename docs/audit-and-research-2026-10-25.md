# FnTools 0.5.13 审计与 fnOS 对比调研（2026-10-25）

> **修复状态（0.6.0）**：第一节 P0 / P1 / P2 已全部处理，详见 CHANGELOG 0.6.0。
> - 卸载回滚：实机发现升级同样会触发 `TRIM_APP_STATUS=UNINSTALL`，最终改为延迟回滚，2 分钟内未重新安装才执行。
> - 默认免令牌：按产品决策保留，改为加固配置校验和跨站拦截。
> - 未改：docker slug 规则（无法实测，只加注释）、`*.fnos.net` 后缀信任（为不影响 FN Connect 而保留，登记具体域名后只信任已登记的）。
>
> 已在 NAS（fnOS 1.2.0800）上通过 `appcenter-cli install-local` 升级到 0.6.0 并完成实机回归。

只读审计，未改代码。基线：本地 `pytest` 547 项全部通过；`fntools.fpk` 内 `app.tgz` 与源码逐字节一致，未混入 tests / tools / `__pycache__` / token。
标「已复现」的为脚本实测，「实机确认」为在 NAS（192.168.31.100）上验证，标「待验证」的仍需确认，其余均已读代码确认。

## 〇、实机确认结果（2026-10-25）

环境：fnOS **1.2.0800**（内核 6.18.18.c1126-trim），飞牛影视 **0.9.8-1**，飞牛音乐 **1.0.10**，相册 0.9.14，fnpack 1.2.4，appcenter-cli 1.0.2，FnTools 0.5.13 运行中（**免令牌模式**，`require_admin_token` 未设置）。

| 待确认项 | 结论 |
|---|---|
| 卸载回调时序 | **确认有问题，升为 P0。** 用探针应用实测两次：`uninstall_init` 时 `TRIM_APPDEST`（`/vol1/@appcenter/<app>`）仍在，`uninstall_callback` 时已被删除，`/var/apps/<app>` 只剩 `cmd/`。FnTools 历史 `uninstall.log` 共 76 条记录，**全部是“程序目录已不存在，跳过自动回滚”**。 |
| 升级流程 | FnTools 自己的日志显示，UI 升级会依次执行 **卸载回调 → 安装回调 → 升级回调**（0.5.13 升级：19:52:02 卸载、19:52:03 安装、19:52:05 升级）。所以回滚**不能简单挪到 `uninstall_init`**，否则每次升级都会把补丁全部回滚。必须按 `TRIM_APP_STATUS` 区分：实测真正卸载时为 `UNINSTALL`；升级时的取值还没测到（`appcenter-cli install-fpk` 不支持升级，只能从 UI 测）。建议下个版本先在回调日志里记录 `TRIM_APP_STATUS`，确认后再放开回滚。 |
| 请求夹带（P0#1） | **实机复现**：对运行中的 18080 发送带 `Origin: evil` 的 `POST /api/config`，并在请求体里夹带 `GET /api/health`。同一连接上先返回 403，紧接着返回 200（内层请求被执行）。验证时只用了无副作用的内层请求。 |
| 影视锁定字段 | **不冲突。** 官方锁定保存在 `trimmedia.db` 的 `field_lock` 表（`entity_type, entity_id, field_name, is_locked`）。FnTools 走官方 `saveEditDetail` 写入 `posters_locked` 等字段，落的就是这张表：现有 415 个条目的 posters 已锁定，backdrops 413 个，logos 407 个。注意：停用补丁不会解锁，官方“刷新元数据”之后也不会覆盖这些图。 |
| fn-preview 资源消耗（P1#7） | 实机 `trim-media` 二进制 **73MB**，每次请求整读一遍（单次约 0.3s）。10 个并发约 730MB。 |
| fnOS CLI | NAS 上**没找到**第三方报道里提到的 OAuth 版 fnOS CLI 可执行文件（推测是装在电脑端的客户端）。系统里有 `appcenter-cli`（install / install-fpk / install-local / uninstall / start / stop / status / list / default-volume 等）和 `/usr/trim/bin/trim_open_gateway`（开放 API 网关）。`install-local` 可用于 Docker 入口方案。 |
| fnpack 模板 | 1.2.4 的 `fnpack create` 模板已改用 `platform = x86`，不再有 `arch`、`install_type`。打包校验通过，未见 `arch` 字段被拒，但建议跟进。 |
| docker slug（带端口镜像） | 本机容器里没有带端口的私有仓库镜像，**无法实测**，仍待验证。 |
| 其他发现 | `/vol1/@appdata/fntools` 是旧安装留下的数据目录（9 月，属主 Ayuan），当前实际数据目录是 `/usr/local/apps/@appdata/fntools`，可以手动清理。音乐自动刷新历史上出现过“文件不存在 → 保留基线”的重复 WARN（9-30），与 P1#11 吻合。 |

> 验证副作用：探针应用 `fntprobe` 已卸载，临时文件和数据目录都已删除。fnOS 为它创建的系统用户 `fntprobe`（uid 982）仍然留着，没有自行删除，以免和飞牛账户库不一致。如果要清理，请在「用户」设置里处理，或告诉我执行 `userdel`。

---

## 一、审计结论

### P0 —— 建议立即修（可被局域网或外部网页直接利用）

| # | 问题 | 位置 | 说明 |
|---|---|---|---|
| 1 | **HTTP 请求夹带绕过 CSRF / Host 校验**（已复现） | `server.py:343-358` `_authorize_api`、`:863` `_hook`、`:405` `read_json` | `protocol_version = HTTP/1.1` keep-alive，但 403/401 等提前返回分支不读完请求体，剩余字节被当成下一个请求执行。外部网页 `fetch(no-cors, body=内层请求)` → 外层 403、内层（无 Origin）在免令牌模式下被放行，可改配置、rollback-all、启停补丁、删备份。修复：`_route` 统一读完/丢弃请求体，或未读完时 `close_connection = True`；`Transfer-Encoding` 直接 411。 |
| 2 | **`/save-cover` 任意 URL 抓取：SSRF + 读本机文件** | `patches/music_artist_enhancer.py:409-425` `download_image` | 直接 `urllib.urlopen(image_url)`，`file://` 可用。`file:///…/admin_token`、`/etc/shadow` 会以 0644 写入封面库/媒体目录 `artist.jpg`，再经 SMB 或封面接口读回。修复：改用已有 `clients/secure_download.py`，只放 https + 搜图源白名单，写盘前校验图片魔数（base64 上传同理，加 `validate=True`）。 |
| 3 | **改地址不清凭据，密钥/密码被发往新地址** | `server.py:688-704`、`:780-786` | 改 `emby_url` / `media_base` 后轮询会带旧 token 请求新地址；`/api/media/login` 只校验“等于已配置地址”。与 #1 组合可窃取 Emby key、飞牛账号密码。修复：同一请求未给新凭据时清空对应 token；login 只允许内网/回环地址。 |
| 4 | **卸载时自动回滚从未执行过**（实机确认） | `cmd/uninstall_callback:27-37` | callback 执行时程序目录已被删除，回滚总被跳过，卸载后系统文件一直停留在打过补丁的状态。修复：在 `uninstall_init` 里执行，并只在 `TRIM_APP_STATUS=UNINSTALL` 时回滚（升级也会触发卸载回调，见第〇节）；callback 保留为兜底。 |
| 5 | **默认免令牌 + 0.0.0.0 + root**（需你决策） | `core/store.py:108`、`server.py:342-359` | 局域网任意非浏览器客户端可直接 `POST /api/rollback-all` 等；`/api/config` 值无类型/路径校验。建议：至少破坏性接口必须带令牌，配置值做白名单校验；或首次启动默认生成令牌。 |

### P1 —— 正确性 / 稳定性，建议本轮一起修

| # | 问题 | 位置 | 说明 |
|---|---|---|---|
| 5 | **dry-run 不由框架强制，“预演”会真写系统文件** | `core/patch.py:140-146`、`patches/compose_icons.py:310-324` | `PatchContext.write/copy` 不看 `dry_run`；compose-icons 预演会真改 `/usr/trim/www` 并置 enabled，留下孤立 dry-run 备份记录。修复：在 `PatchContext` 层拦截写入。 |
| 6 | **库范围读取异常时退回“全部条目”，可能把榜单库海报写进真实条目** | `patches/emby_poster_sync.py:209-219` | 异常与“确实对应不上”都返回 None。修复：异常时本轮中止、保留基线；补测试。 |
| 7 | **未鉴权 `/api/fn-preview` 每次整读 trim-media 二进制（≤128MB）** | `server.py:518-529` → `clients/fn_cloud.py:148-156` | 并发请求可打满内存；同时是开放签名代理。修复：按 (path, mtime, size) 缓存凭据；接口要求会话或限流。 |
| 8 | **`/api/docker-icon` 分发错误 + 匿名触发外网下载** | `patches/docker_icon_manager.py:681`、`server.py:549-563`、`clients/icon_library.py:174-249` | 未知 source（compose/app）被改成 `hd`，先打 GitHub/jsdelivr（各 20s 超时），同名时返回错图并缓存 1 天；任意名字可触发下载、`icon_local_dir` 下任意 png 可被读。修复：按 source 精确分派、未知返回 None；只下载索引内名字；未登录只读缓存。 |
| 9 | **系统应用图标在补丁停用时仍可写 `/usr/trim/www`** | `patches/fnos_app_icons.py:445-451`、`ui/index.html:1686` | 后端不检查 enabled、UI 缺 `needsEnabled`，绕过了 `default_enabled=False` 的保护（写 www 触发重建、断连）。 |
| 10 | **歌手目录靠猜，artist.jpg 可能写进别人目录或曲库根** | `music_artist_enhancer.py:713-797`、`:951-970` | 匹配失败仍取上级目录；歌手名为空恒命中。修复：目录名与歌手名规范化相等才写；匹配不到不写本地。 |
| 11 | **音乐自动刷新永久失败时每 60s 无限重试** | `patches/music_auto_refresh.py:121-125`、`:224-231` | 新歌手名/新增歌词等不可恢复的情况会反复 ffprobe + POST 元数据并刷 WARN。修复：元数据成功即更新基线，其余指数退避 + 上限。 |
| 12 | **整库导入封面时写事务包住全部文件 IO** | `music_artist_enhancer.py:830-888` | 长时间持有 sqlite 写锁，飞牛音乐扫描报 `database is locked`；`:871` 非原子写。修复：事务外原子写文件，最后短事务批量 UPDATE。 |
| 13 | **hide-no-avatar-actors 兜底还原会切坏前端 JS**（已复现） | `patches/hide_no_avatar_actors.py:38-46` | 截到第一个 `";let "`，注入代码内部就有 `;let f=`；`residue_free` 仍判无残留。修复：删除兜底或改截注入尾部，写入前校验原锚点。 |
| 14 | **配置读失败被当空配置写回，整份配置丢失** | `core/store.py:16-20`、`:56-68` | 损坏/EIO 一次即抹掉 token 与补丁状态，`initialized` 回 false 后默认补丁重新自启。修复：区分不存在与读失败，后者拒写并保留 `.bak`。 |
| 15 | ~~卸载回滚时机~~ | — | 已实机确认，升为 P0#4。 |
| 16 | **单个图片类型失败导致整条反复重传，飞牛图片库堆积孤儿文件** | `emby_poster_sync.py:664-672`、`:1027-1038` | 基线按条目整体提交。修复：按图片类型逐项提交，只重试失败项。webhook / `/sync-item` 成功后也不更新 `emby_tags`（`:705-730`），每次多传一遍。 |
| 17 | **`discover_local_token` 调用面过宽且可能长时间阻塞** | `clients/media.py:447-501` | 扫描所有疑似凭据列，逐个以 30s 超时试探；`media_base` 非本机时会把本机会话发出去。修复：仅回环地址启用、只查已知表列、短超时 + 冷却，不在 `check()` 同步执行。 |

### P2 —— 低风险 / 体验 / 性能（按模块）

- **服务端**：slowloris 可耗尽线程（`server.py:243`、无并发上限）；SIGTERM 不处理，`on_stop` 从不执行，pending 事务启动时不恢复（`:1104-1115`）；正在生效的恢复点可被删除（`:732-738`）；CLI `config --set` 全部存字符串，`sync_enabled=false` 仍为开启（`bin/fntools:239-241`）；logout 不撤销会话；备份块先算哈希再复制、rename 前不 fsync、还原不校验 sha、不记录 uid/gid（`core/backup.py`）；信任 `*.fnos.net` 后缀可能被 DNS 重绑定利用（待验证）。
- **影视**：Emby 图片下载无大小上限（`emby.py:285-294`）；WebP 以 `.png` 上传（`emby_poster_sync.py:1042`，待验证）；`/selftest` 会真写并锁定一个条目的海报；webhook 在 HTTP 线程里等全库轮询结束，`/sync-item` 不加锁；webhook 自动注册用 127.0.0.1 且不清理旧地址；`image_types` 默认值三处不一致；`fn_cloud` 取二进制中第一个 UUID，换 client id 后误报兼容；TMDB/Fanart 先跟随重定向再查主机；`guid` 未校验拼路径；hide-actors 描述说保留编剧但实际只保留导演。
- **音乐**：注入脚本每次 DOM 变化都全页 textContent 扫描，且在开关判断之前（`music_enhancer.js:1536-1541`）；自动刷新每 30s 全库 stat，机械盘无法休眠；写回 artist.jpg 丢失原属主；旧封面与备份只增不减；`FNTOOLS_PORT = 18080` 写死；面板歌手头像相对路径 404（`index.html:3520`）；HTTPS / FN Connect 访问时静默失效（待验证）；`refresh_metadata` 无 album 标签时提交 `None`（`:1860`，待验证）；重量级 GET 扫描（metadata-drift / missing-years）无互斥、可被外部 `<img>` 触发；整个 `:5666` 源可带凭据调用写接口。
- **图标**：只校验 PNG 文件头，不限宽高（解压炸弹）；上传实际上限约 750KB（`MAX_BODY_BYTES = 1MB` + base64）而文案写 5MB；appid 允许 `.`、slug 不要求属于现有镜像；系统升级覆盖容器图标后面板仍显示“已自定义”；外部改动后还原无 force/放弃记录；compose loader 不随端口更新；compose 注入按子串匹配项目名可能配错图（待验证）；每次请求重新解析 78KB 图标索引。
- **测试缺口**：`test_ui_and_silent_auth.py:69-81` 实际没测到 `discover_local_token`；#1、#5、#6、#7、#13、#16 均无回归测试。
- **打包**：`deploy.sh` 打包后只 grep `__pycache__`，建议同时检查 tests / tools / token 类文件。

### 做得好的部分
`secure_download` + `http_ipv4` 的 DNS 固定、逐跳重定向校验、端口/大小/魔数限制未发现绕过；备份回滚事务（意图登记、漂移检测、可续做、flock）设计细致；图标写入的路径校验、拒绝符号链接、原子写扎实；前端 XSS 转义与 SQL 参数化全面。主要问题集中在 **HTTP 层信任边界** 和 **个别没复用已有安全组件的入口**。

---

## 二、fnOS 现状（截至 2026-10-25）

> 来源以官方论坛周报 club.fnnas.com 与 developer.fnnas.com 为主；标「第三方」的来自媒体报道，未见官方原文。

**系统**：2026-06-25 进入 **1.2.x**（v1.2.0012，Windows 式 ACL 权限）→ 0201（Docker 导入导出、macvlan、GPU）→ **0302（访问码；补丁更新可自动安装）** → **0401（应用开放 API 基座）** → 0505 → 0602（备份和还原）/0604/0701 → **0800（fnOS CLI，第三方报道）**。另有不需重启的静默安全更新通道。1 月有被批量利用的路径穿越漏洞，v1.1.18 修复（第三方）。

**飞牛影视**：v0.9.0（2026-01-30）起优先读本地 NFO/图片、**可手动编辑海报与演员并锁定**、**支持自定义媒体库封面**；之后 STRM、本地字幕、IPTV。8–10 月无本体新版本。

**飞牛音乐**：2026-08-27 正式上线，v1.0.3（10-15）。自动刮削封面/歌词、可编辑歌曲信息；社区集中反馈 **歌手图大量缺失、识别率低、本地 LRC 不能自动识别、无按文件夹浏览**。

**开发规范**：`arch` 废弃改用 `platform`；新增 changelog 字段；**统一网关**（`gatewayPrefix` / `gatewaySocket`，网关校验登录态后注入 `X-Trim-Userid` / `X-Trim-Isadmin`）；开放 API（文件授权、ACL、路由主题，**无影视/音乐/Docker 业务 API**）；文档明确“普通应用运行时不建议使用 Root 模式”，但未禁止。上架仍是人工提交。

### 与 FnTools 功能的重叠情况

| FnTools 功能 | 官方现状 | 结论 |
|---|---|---|
| 媒体库封面同步 | 0.9.0 原生自定义媒体库封面 | 基本重叠，改定位为“从 Emby 批量同步”或降为可选 |
| 海报搜索多源 | 可手动换海报，未见多源候选 | 部分重叠，多源仍有价值；**需适配官方锁定字段** |
| Emby 海报同步 / 隐藏无头像演员 | 无 | 仍独有 |
| 音乐歌手封面 / 元数据 / 歌词 | 刮削质量差，歌手图是明显短板 | 高价值 |
| Docker / 系统应用图标 | 无（官方只“记录”） | 独有，但 Fndesk 已覆盖很全 |

**同类工具**：Fndesk（桌面美化、Docker/系统图标、影视相册美化，部分收费）、WatchCow（读容器 labels 生成 fpk 并 `appcenter-cli install-local`，让容器上桌面）、cqfnsh 脚本。FnTools 的差异点是 **可回滚 / 审计 / dry-run** 与影视、音乐的深度补丁。

---

## 三、新功能与适配建议（按优先级）

| 优先级 | 项目 | 理由与思路 |
|---|---|---|
| 高 | **适配 1.2.x 的补丁更新 / 静默更新** | 官方热补丁会覆盖被改文件。已有漂移检测，需补：定时校验 + 面板显示失效项 + 按“系统版本 + 文件指纹”判定后一键重打（容器图标目前没有 overridden 检测）。 |
| ~~高~~ 已满足 | ~~影视写入适配“锁定”~~ | 实机确认：FnTools 已通过官方接口写入 `field_lock`，和官方锁定是同一机制。可以考虑在停用补丁时提供“解除 FnTools 加的锁定”选项。 |
| 高 | **音乐：歌手图批量补全** | 社区最大痛点。复用现有多源搜图，做“只补空缺”的批量任务 + 失败重试 + 进度。需先修 P0#2 与 P1#10/#12。 |
| 高 | **音乐：本地 LRC 自动匹配导入** | 官方未实现、诉求明确。现有 `music_lyrics_refresh` 只支持已有来源记录的歌词，需扩展“新增歌词”写库路径。 |
| 高（成本低） | **manifest 现代化** | `os_min_version` 提到 ≥1.1.18（建议 1.2.0012，同时可删历史兼容路径）；`arch` → `platform`；补 changelog 字段；用当前 fnpack 校验。 |
| 中高 | **面板接入统一网关** | 走 `gatewaySocket`，用 `X-Trim-Isadmin` 鉴权，自动获得 NAS 登录态、访问码、FN Connect，同时从根上解决 P0#1/#5 的信任边界问题；独立端口可逐步收敛为仅本机。后续再考虑把 root 拆成小型特权 helper。 |
| 中高 | **Docker 容器桌面入口（WatchCow 式）** | 2024 年至今的高频诉求，官方未做。用 `appcenter-cli install-local` 生成轻量入口包 + 现有图标库，不改前端，升级不失效——比当前改 www 的 compose/app 图标（10s 内被还原，基本不生效）更稳。 |
| 中 | **影视 NFO 生成器** | 家庭视频/小众内容刮削失败；官方已优先读本地 NFO，走官方支持路径，风险低。 |
| 中 | **评估 fnOS CLI / 开放 API** | 能用正规接口完成的操作不再打补丁，提高可上架性。需先在设备上确认 CLI 能力与 OAuth 流程。 |
| 低 | 音乐按文件夹浏览、影视版本标签、S00 特别篇排序 | 需求存在，但前端改动频繁或需逆向数据库，维护成本高。 |
| 降级 | compose / 系统应用图标（改 www 方式） | 当前系统 www 约 10s 被还原，建议 UI 弱化或被 Docker 入口方案替代。 |

### 仍待确认
- 升级时的 `TRIM_APP_STATUS` 取值（需要从 UI 升级一次）
- Emby Webhooks 插件的配置结构
- docker slug 对带端口镜像的规则（本机没有这种镜像）
- WebP 上传
- `refresh_metadata` 提交 `album: None` 的语义
- fnOS CLI 的官方文档

已确认：系统 1.2.0800、卸载时序、影视锁定字段（见第〇节）。
