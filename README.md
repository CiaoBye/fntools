# 飞牛工具箱（FnTools）

为飞牛 fnOS 打造的可扩展、**可回滚**的系统补丁框架。每个痛点 = 一个独立补丁，
按需启用，随时一键还原。

> 设计目标：让"改系统"这件事变得**安全、可验证、可撤销**。

---

## 为什么需要它

飞牛 fnOS 上很多体验问题无法通过官方设置解决，只能改系统文件或前端资源。
直接手改的风险是：**改坏了不知道改了什么、系统升级后失效、想还原却找不到原文件**。

FnTools 把这类改动收进一个统一框架：

| 能力 | 说明 |
|------|------|
| 🧩 补丁化 | 每个改动是一个独立模块，可单独启用/停用 |
| 🛡️ 自动备份 | 任何写操作前先快照，内容寻址去重存储 |
| ↩️ 一键回滚 | 单补丁回滚 / 全部回滚，卸载应用时自动回滚 |
| 🧪 dry-run | 执行前预演，明确列出将要改动什么 |
| 📝 审计日志 | 每次改动都有记录，可追溯"谁在什么时候改了什么" |
| 🔍 漂移保护 | 若文件在补丁之后被外部改动，回滚时不会静默覆盖 |

---

## 项目结构

```
fntools/
├── manifest                    # fnOS 应用元数据（run-as root，端口 18080）
├── config/
│   ├── privilege               # root 权限声明
│   └── resource                # usr-local-linker：把 CLI 链到 /usr/local/bin
├── cmd/                        # 生命周期脚本（main + 安装/升级/卸载/配置回调）
├── wizard/                     # 安装与升级向导文案
├── app/
│   ├── server/                 # 后端（Python 3.11，仅标准库 + requests）
│   │   ├── core/               # ★ 内核：补丁框架 / 备份回滚 / 日志 / 配置
│   │   ├── clients/            # ★ 外部客户端：飞牛影视（含签名）/ Emby / TMDB / Fanart / 原生云端
│   │   ├── patches/            # ★ 补丁目录：新增痛点只需加一个文件（影视 4 个 + 音乐 3 个）
│   │   ├── bin/fntools         # 命令行工具
│   │   └── server.py           # HTTP 服务 + REST API + Webhook 接收
│   └── ui/                     # Web 管理面板（零依赖单页 + 音乐前端注入脚本）
├── tools/deploy.sh             # 一键：同步 → NAS 跑测试 → 打包 → 下载 → 校验
└── tests/                      # 内核 / 链路 / 生命周期 / 安全 / 各补丁专项测试
```

> 开发调试时 `python3 server.py` 会在本地起服务；
> 发布走 `bash tools/deploy.sh --verify`，它会替你把除「应用中心点击安装」以外的环节全部做完。

---

## 安装

1. 下载 `fntools.fpk`
2. 飞牛 **应用中心 → 左下角「手动安装」** → 选择该文件
3. 安装后桌面出现「飞牛工具箱」图标

> 该应用声明 `install_type = root`（补丁需要写系统文件）。
> 因此**不适合提交到官方应用中心**，本地手动安装不受此限制（fndesk 同样方式分发）。

---

## 使用

### Web 面板
点击桌面「飞牛工具箱」图标，或访问 `http://<NAS_IP>:18080`。

左侧导航按应用分组（影视 / 音乐），系统页（备份 / 日志 / 设置）在其下方；
右侧是当前分组的功能列表，一个功能一栏，栏上是开关与常用操作，
展开后是该功能的全部操作与专属选项。「设置」页只放 Emby、图片源密钥、代理等跨功能的连接配置；
「全部还原」在「备份」页。新增其他应用的功能时，补丁声明 `group` 即出现在对应分组下。
备份列表里的「预演回滚」会先列出各文件的还原、删除、跳过或校验错误。升级后补丁失效时，
总览会显示原因，支持的网页补丁可先预演再重新应用。

个人 NAS 默认直接进入面板，无需管理令牌。若 NAS 网络中有不受信任的设备，可在 NAS 终端执行 `fntools config --set require_admin_token=true` 启用令牌模式；恢复免令牌模式用 `fntools config --set require_admin_token=false`。令牌模式的登录框会显示令牌文件位置，令牌保存在应用数据目录的 `admin_token` 文件中（权限 600），登录状态保留 24 小时。飞牛音乐、飞牛影视的跨端口管理入口与工具箱面板需使用同一个 NAS 主机名或 IP。免令牌模式只接受通过 IP、本机主机名或飞牛远程访问域名打开面板（防止 DNS 重绑定）；经自定义域名反向代理访问时，执行 `fntools config --set allowed_hosts=<域名>` 放行。

### 命令行
```bash
fntools doctor                      # ★ 安装后先跑这个：环境/依赖/连通性/补丁状态自检
fntools status                      # 环境 + 所有补丁状态
fntools list                        # 补丁清单
fntools enable <id> [--dry-run]     # 启用（--dry-run 只预演）
fntools disable <id>                # 停用并回滚
fntools backups                     # 备份记录
fntools rollback <backup_id>        # 回滚指定备份
fntools rollback-all                # 一键回滚全部
fntools config --set max_width=2000 # 改配置
fntools logs --type audit -n 100    # 审计日志
fntools music-diagnose              # 音乐环境体检（路径/权限/数据库结构），加 --json 便于上报
```

### 凭据获取（不需要手动找 token）

自 v0.3.9 起，影视凭据由**后端静默获取**，面板上不再有账号密码与登录卡片：
利用本机 root 权限，直接从飞牛影视的本地 SQLite 数据库与会话存储中探测凭据，
所以「配置」页里没有登录项，开箱即用。

需要手动介入时仍有两种方式：

```bash
# 从飞牛系统账号换一次（密码只用于本次登录，不会保存）
POST /v/api/v2/user/loginByPassword
  {"username": "<飞牛账号>", "password": sha256("<明文密码>")}
→ data.token
```

* 手动填写的三种形态会被自动识别：`localStorage["Trim-MC-token"]` 的值、
  `Authorization` 头、或整行 `Cookie`
* 想彻底清除凭据：`curl -X POST .../api/media/logout`

`fntools doctor` 会逐项检查并给出**具体修复建议**，例如：

```
── 外部服务 ────────────────────────────
  ✓ Emby http://192.168.1.100:8096  MyEmby 4.10.0.22
  ✓ 飞牛影视 http://127.0.0.1:5666  版本 0.9.8
  • 影视 Token 未配置
── 建议 ────────────────────────────────
  · 工具箱会自动尝试静默获取；失败时再手动填 token
```

---

## 内置补丁

### 1. `emby-poster-sync` — Emby 海报同步到飞牛影视

**解决什么**：飞牛影视入库时会把媒体文件夹里的图片**拷贝**进自己的图片库
（`/vol1/@appmeta/trim.media/img/.../local_<uuid4>.jpg`），索引保存的是那份副本。
所以之后在媒体文件夹里替换海报，飞牛影视**不会回头重读** —— 这正是
"改了海报不生效"的根本原因。

**怎么做**：以 Emby 为源，监听其海报变更，把当前图片推回飞牛影视索引。

**触发方式**
- **Webhook（推荐）**：Emby 后台 → 插件 → Webhooks，地址填
  `http://<NAS_IP>:18080/hook/emby/<token>`（token 由工具箱自动生成并注册到 Emby，配置文件 `config.json` 中可查）
- **定时兜底**：按 `poll_interval` 轮询 Emby 的图片版本标记，防漏事件；设为 `0` 会关闭定时轮询

**首次运行策略**（`first_run_mode`，默认 `baseline`）
- `baseline`：只记录当前基线，**不主动同步** —— 避免刚启用就把整个媒体库处理一遍
- `sync`：首次即全量对齐
- 想手动触发全量：面板点「**全量重新同步**」；「扫描变更」仅处理 Emby 图片标记变化的条目
- 「**同步异常清单**」可按媒体库与原因查看未匹配、匹配冲突、跳过与写入失败。对仍能唯一确认目标的电影或剧集，可单条重试失败的图片。

**需要配置**：Emby API Key、飞牛影视凭据（面板「设置」页，点「测试」验证）

> **不需要手动去浏览器里找影视 token。** 工具箱以 root 身份运行，
> 会从本地数据库与会话存储中静默探测影视凭据，配置页里没有登录项。
> 若需手动填写，支持 `localStorage["Trim-MC-token"]` 的值、
> 或 `Authorization` 头，或整行 `Cookie`（程序自动识别形态）。

### 2. `poster-search-all-langs` — 海报三源切换（飞牛 / TMDB / Fanart）

在影视原「封面搜索」弹窗内注入与 Semi-UI 一致的分段胶囊选择器，
三个来源互相独立、各自捕获错误、可随时切换重查：

| 来源 | 说明 |
|------|------|
| **飞牛** | 官方原生中英合并结果，零配置可用 |
| **TMDB** | 使用你自己的 API Key，**不传语言过滤**，一次拿到全部语言的海报 / 背景图 / Logo |
| **Fanart** | 使用 Fanart.tv Project API Key，按 TMDB / IMDb / TVDB ID 查询，支持 posters / backdrops / logos |

- 候选图先经 NAS 本地代理预览，**仅在点击确认后**才下载并上传所选图片，
  最后仍由飞牛原编辑表单保存条目（不修改影片语言，不触发重新刮削）。
- 密钥只保存在服务端，**不会注入影视前端**。
- 注入版本会记录在补丁状态里（当前 `v7`）；从历史版本（v2–v6）升级时原地平滑迁移，
  不会覆盖原恢复点。识别不了的影视资源版本会明确报错并**拒绝改动**。
- NAS 无法直连 TMDB / Fanart 时，在「设置 → 图片源与内部服务」填出站 HTTP 代理；
  影视经 HTTPS 或反向代理访问时，另需填写可访问的工具箱 HTTPS 地址。

Images provided by [TMDB](https://www.themoviedb.org/).
This product uses the TMDB API but is not endorsed or certified by TMDB.

### 3. `hide-no-avatar-actors` — 隐藏无头像演职人员

**解决什么**：影视详情页的演职人员里混着没有头像的条目，占位灰影破坏观感。

**怎么做**：在前端注入过滤逻辑，隐藏无头像的演职人员。

- 默认**仅隐藏无头像演员/演职人员**，保留无头像导演等主创；
- 可选「同时隐藏无头像幕后人员」（`filter_crew`，默认关闭）；
- 识别并剔除历史刮削遗留的戏剧/悲剧面具等**通用占位图**（含已知占位哈希），
  这类图不会被当作有效头像；
- 不直接修改影视数据库中的演员资料；停用补丁即可恢复显示。

**需要配置**：无（推荐默认开启）。

### 4–7. 飞牛音乐：歌手封面 / 曲目信息同步 / 自动刷新元数据 / 歌手列表净化

**解决什么**：飞牛音乐不会读取媒体目录里的 `artist.jpg`，歌手列表大量灰头像；
合唱曲目会出现多个歌手头像与专辑封面错配；扫描不会重读已入库文件，
外部软件改过的标签不同步，FLAC 的 `DATE` 也不会写成年份。

**怎么做**：直读直写官方底层数据库（`music.db`）与封面库
（`/vol*/@appmeta/trim.music/cover/artist/`），需要时在飞牛音乐网页里挂载脚本。
三项功能各自有开关：

| 功能 | 补丁 ID | 开关打开 | 开关关闭 |
|------|---------|----------|----------|
| 歌手封面 | `music-artist-cover` | 可在歌手详情页用相机按钮换图（可在展开区关掉按钮） | 移除网页按钮，已换好的封面保留 |
| 曲目信息同步 | `music-metadata-sync` | 飞牛音乐扫描完成后自动补齐新曲目的空缺年份（默认开启） | 不自动写入；检测差异、手动补齐仍可用 |
| 自动刷新元数据 | `music-auto-refresh` | 默认关闭；开启后每 30 秒检测新的音频和同名歌词文件变更，稳定后自动刷新 | 停止监听；已刷新内容和歌词备份保留 |
| 歌手列表净化 | `music-artist-align` | 执行净化（改数据库，开关前确认） | 按逐行记录还原原始歌手 |

- 飞牛音乐网页入口文件只由内部补丁 `music-artist-enhancer` 写入：
  上面任一功能需要网页脚本时自动挂载，都不需要时自动移除，面板不单独显示它。
  原有接口 `/api/patch-custom/music-artist-enhancer/*` 保持不变。
- **本地封面导入**：自动关联音频与歌手目录，扫描 `artist.jpg` 批量导入，可选写回本地媒体目录；
  导入是增量的，「重导本地封面」忽略时间戳全量重导（用外部软件改过歌手图后使用）。
- **免密多源在线搜图**：网易云 / QQ 音乐 / 酷狗高清图源，结果按歌手名去重、按相关度排序。
- **曲目信息**：「检测元数据差异」对比文件内嵌标签与库里的值，可一键刷成文件里的值；
  年份优先取 `YEAR`，其次 `RELEASEDATE` / `ORIGINALDATE` / `DATE` 等时间标签，不读评论与版权。
  「刷新元数据」还会重读并更新已有内嵌和同名 `.lrc` / `.txt` 歌词，保持曲目与歌词 ID、
  用户歌词选择和时间偏移；不修改在线或手动关联的歌词。新增、移除、歧义文件或解码失败会保留原值并提示。
  在差异清单中勾选需要刷新的曲目，点击「刷新选中曲目」；默认不选中，避免无意刷新全库。
  本地歌词更新前保存逐行备份到数据目录的 `backups/music-lyrics/`；回滚核对记录身份和当前值，避免覆盖后续修改。
  目前存储契约以飞牛音乐 1.0.10 实测为依据，遇到不同表结构会拒绝歌词写入并提示；基本标签仍使用官方接口。
- **本地歌词待导入**：按批查找没有歌词记录且有唯一同名 LRC 的普通曲目，显示候选和异常路径。此操作只读。
- **自动刷新**首次开启只建立签名基线，不覆盖已有差异；之后比较设备、inode、大小、mtime 和 ctime，外部编辑保留修改时间也可识别。连续两轮稳定至少 5 秒才刷新，每轮最多 10 首；完整成功后推进基线，失败等待 60 秒重试。基线保存在数据目录 `music-auto-refresh.json`，重启可继续检测；重新开启建立新基线。
  后台只复用音乐库中有效的活跃管理员会话，不创建或保存新的令牌，无需保持浏览器打开；会话失效后显示等待登录。所有刷新记录在应用及审计日志，含结果和歌词备份路径，不含令牌和歌词正文。
- **歌手列表净化**：把合唱/客串曲目的歌手归并到主专辑艺术家，清理失去关联的客串歌手；
  逐行记录改动到 `_fntools_align_journal`，还原时保留净化后新增的数据，遇到后续人工改动跳过冲突行并提示。
  旧版全表快照无法区分后续新增数据，只保留、不自动还原。
- 从 0.3.50 及更早版本升级时自动迁移：原「飞牛音乐增强」开启时，歌手封面与曲目信息同步随之开启
  （曲目信息同步沿用原「扫描后自动补齐年份」设置），歌手列表净化按数据库里的实际状态显示。

> 换封面按钮只在**歌手详情页**（`/artists?artistId=…`）出现，
> 专辑、歌单等同样有「播放全部」按钮的页面不会被误注入。
> 按钮位置以官方排序按钮为锚点动态计算，官方前端改版导致找不到锚点时会**不注入**，
> 而不是把按钮放到错误的位置。

**在虚拟机 / 非标准环境里用不了时**，先跑环境体检，它会指出具体卡在哪一步：

```bash
fntools music-diagnose            # 逐项检查运行身份、数据库、封面库、前端资源与权限
fntools music-diagnose --json     # 输出 JSON，便于复制上报
```

体检覆盖最常见的失败原因：非 root 运行、数据库位置与表结构不匹配、
封面库只读、音乐前端路径不同、媒体目录未挂载。

---

### 8. `docker-icon-manager` — Docker 容器图标

给飞牛 Docker 界面里的容器换自定义图标：打开面板「图标」分组 → 选择容器 →
从图标库挑选 / 上传 PNG / 粘贴直链，**选中即替换**，刷新飞牛 Docker 页面即可看到。

| 能力 | 说明 |
|---|---|
| 图标写入位置 | `/usr/trim/var/dockermgr/resources/images/<镜像slug>.png` |
| 生效方式 | 飞牛 Docker 界面按 `<镜像slug>` 请求 `/docker/images/*.png`，nginx 把该路径 alias 到上述目录；**不改 Docker 配置、不重启任何服务、不碰 www 资源** |
| 图标来源 | 内置图标库 6126 个（HD-Icons 1754 为主，Dashboard 4372 备选，含 103 个中文别名）、本地上传 PNG、https 直链 |
| 一键自动匹配 | 按容器名 / 镜像名匹配图标库，可在确认前预览匹配结果 |
| 图标库本地化 | 「下载图标库到本地」一次抓取整套图标到 NAS，之后浏览与替换全部命中本地缓存（毫秒级）；已缓存的跳过，中断可续；缓存目录可在设置里改 |
| 安全 | 直链仅 https，DNS 全部解析结果须为公网地址，实际连接固定为已校验 IP；重定向逐跳复检、5 MB 上限、PNG 魔数校验 |
| 可回滚 | 写入前自动留恢复点（原文件内容或「原本不存在」）；还原时若文件被外部改过则跳过 |
| 缓存 | 该目录响应头 `expires 1h`，换完图标必要时强刷 |

几个容易踩的点，实现时都已处理：

- **文件名是镜像 slug，不是容器名**：`plexinc/pms-docker:latest` → `plexinc_pms-docker.png`
  （去掉 tag / digest，`/` 换成 `_`）。历史上按容器名 + 镜像名同时扩散写入会导致图标互相覆盖，
  因此这里只写飞牛真正会请求的那一个文件。
- **共享镜像**：`Sing-box` 与 `Singbox` 用同一个镜像时图标文件也是同一个，
  面板会在容器上明确提示「与 X 共用同一镜像，换图标会一起生效」。
- **缩略图走本机代理**（`/api/docker-icon`）：图标库里只有名称索引（85 KB），
  图片本体按需下载并长期缓存到数据目录，所以浏览器不需要能直连 GitHub，安装包也不膨胀。
- **强制 IPv4 下载**（`clients/http_ipv4.py`）：部分 NAS 只有 IPv4 出口，而 DNS 会把 IPv6 记录排在
  前面，Python 的 urllib 会逐个等待 IPv6 超时——实测同一张图标 curl 0.37 秒、urllib 默认 45.4 秒。
  这里只取 AF_INET 的解析结果，把「很多小请求」的场景拉回正常速度。
- **图标是用户数据**：关闭本功能不会删除已换好的图标（与「歌手封面」一致）；
  要还原请在管理弹窗里逐个操作，或走备份页的整体回滚。

---

### 9. `fnos-app-icons` — 系统应用图标

替换飞牛桌面 / 应用中心里各应用的图标（Docker、影视、相册、文件管理、下载中心… 共 23 个）。

| 能力 | 说明 |
|---|---|
| 图标写入位置 | `/usr/trim/www/static/app/icons/<应用>/icon.png` |
| 选图方式 | 与容器图标共用同一套图标库与本地缓存；也支持上传 PNG |
| 可回滚 | 每个应用写入前单独留恢复点，可单个还原 |
| 覆盖检测 | 系统大版本升级若重建了 live 资源，面板会提示「已被系统覆盖，请重新应用」 |

- 这些文件是**系统安装时展开的 live 资源**（实测 mtime 等于系统安装时间，而
  `/usr/trim/share/.restore/www.zip` 更早），平时不会从归档重建，所以改 live 文件即可持久生效。
- 面板用文件哈希判断「我们写的图标是否还在」，被官方覆盖时明确提示，而不是静默失效。
- 应用中文名内置在补丁里；未收录的应用 id 原样显示，不影响功能。

### 10. `danmaku` — 影视网页端弹幕（御坂弹幕服务）

**解决什么**：飞牛影视没有弹幕。本补丁让网页播放页显示弹幕，弹幕来自你自己部署的
[misaka_danmu_server](https://github.com/l429609201/misaka_danmu_server)（御坂，弹弹play 兼容 API）。

**怎么做**
- 启用时往影视静态目录写两个文件：`/v/static/fntools-danmaku.js`（弹幕脚本）和
  `/v/static/fntools-danmaku.json`（御坂地址），并在影视 `index.html` 里挂一个**同源** `<script>`。
  同源静态文件意味着 HTTP、HTTPS、反向代理（Lucky 等）、FN Connect 都能加载，不依赖 18080 端口，
  也不依赖 fnOS 统一网关的登录态。
- 脚本在浏览器里用页面自己的登录凭据（`Trim-MC-token` cookie）与请求签名读取当前条目
  （剧集按「剧名 S01E02」、电影按「片名 (年份)」匹配），直连御坂 match 并取弹幕，渲染在视频画面区域上。
- 网页播放页的「弹幕」按钮可调开关、透明度与密度，按 **D** 键也可开关。设置保存在当前浏览器，换集自动加载弹幕。
- 停用即删除这两个文件并精确移除入口标签；修改地址后在面板点「应用地址」。

**使用前请知道**
- 御坂地址含 API token，会写在**公开可读的静态配置**里（能访问你影视网页的人都能读到）。
  请在御坂里为它单独建一个有每日调用上限的 token，不要用主 token。
- HTTPS 页面要求御坂地址也是 HTTPS（浏览器会拦截混合内容）。
- **仅支持网页端**：飞牛播放器 App 不加载网页里的脚本，实测没有弹幕。想在手机上看弹幕，
  需要走 Emby + 原生支持御坂的客户端（Yamby / Hills / SenPlayer 等）。
- 影视前端升级覆盖 `index.html` 后，重新启用即可恢复（面板会提示「网页脚本未挂载」）。

---

### 影视 NFO

在工具箱「影视」页点「生成影视 NFO」，为单个家庭视频或电影预览和下载元数据文件。
将同名 `.nfo` 放到视频目录，再通过飞牛影视读取。生成器只在浏览器运行。

## 新增一个补丁

在 `app/server/patches/` 下新建文件：

```python
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register

@register
class MyPatch(Patch):
    meta = PatchMeta(
        id="my-patch",
        name="我的补丁",
        desc="解决什么问题",
        mode="inject",        # inject=改文件 / service=常驻任务
        risk="low",
        needs_root=True,
    )

    def check(self, ctx: PatchContext) -> PatchStatus:
        ...  # 只读探测

    def apply(self, ctx: PatchContext) -> ApplyResult:
        ctx.write("/path/to/file", "新内容")   # 自动备份
        return ApplyResult(ok=True, message="完成")

    def revert(self, ctx: PatchContext) -> ApplyResult:
        return ApplyResult(ok=True)            # 文件级还原由内核完成
```

内核自动接管：依赖探测 → 备份 → 应用 → 校验 → 状态记录 → 回滚。
**补丁作者不需要重写安全逻辑**，只要走 `ctx.write / ctx.copy / ctx.run`。

---

## 安全说明

- **备份位置**：应用数据目录中的 `backups/`（具体位置以 `fntools doctor` 输出为准）
- **回滚语义**：修改/删除的文件 → 还原；补丁新增的文件 → 删除；
  若文件在补丁后被外部改过 → 跳过并提示（需 `--force` 才强制）
- **内容去重**：相同内容只存一份，避免反复备份撑爆磁盘
- **事务恢复**：受管写入前持久化恢复意图；未提交、失败待恢复的记录也可重试回滚。无法确认崩溃后的文件归属时先跳过，需明确强制还原。
- **并发与图标**：生命周期、文件恢复和图标操作共用跨进程锁；连续换图保留首次原图恢复点。检测到系统升级覆盖时，下一次受管换图以新官方图作为恢复点。
- **图片直链代理**：安全下载支持 HTTP 转发/CONNECT 代理，代理请求同样固定已校验目标 IP；TLS 仍校验原始域名。此下载入口不支持 HTTPS/SOCKS 代理。
- **卸载保护**：卸载应用时自动执行 `rollback-all`，还原已跟踪的文件。停用海报同步不会自动恢复远端图片。
- **凭据**：Emby / 影视 Token 仅存本机 `config.json`（权限 600），面板展示时打码；若启用管理令牌，令牌单独保存在 `admin_token`，不会通过 HTTP 返回。免令牌模式允许能访问 NAS 18080 端口的设备管理本应用。

---

## 开发

```bash
# 本地起服务调试
cd app/server && python3 server.py

# 手动跑单套测试（详见「测试」章节）
python3 tests/test_core.py
python3 tests/test_poster_sync.py

# 打包（NAS 上已自带 fnpack）
fnpack build
```

---

## 已验证的事实（调研记录）

| 结论 | 依据 |
|------|------|
| 飞牛影视图片是入库时的副本 | 208 个 `local_*` 全部同一秒生成；抽样 12/12 与媒体文件夹文件尺寸精确匹配 |
| 影视 API 需 MD5 签名 | `raw = [SECRET, path, nonce, ts, md5(payload), apiKey].join("_")`，实测 apiKey 传空 |
| 影视搜索语言取界面语言 | `{source:n, source_keyword:t, lan:e||i}`，`apiLang` 绑定前端 locale |
| 影视只提供中/英两种元数据语言 | `/sys/config` 返回 `supported_languages: ["zh-CN","en"]` |
| 影视前端资源位置 | `/usr/local/apps/@appcenter/trim.media/static/assets/` |
| Emby 正常读取本地 poster.jpg | `Images/Primary` 返回内容与本地文件 md5 一致 |
| 原生海报接口的语言参数不起作用 | 同一影片分别传默认 / `en` / `ja` / `fr`，四次均返回相同 5 张候选（filename 集合 SHA-256 一致）；语言由服务端读影片 `lan` 决定，脚本见 `scripts/probe_native_poster_languages.py` |
| 影视图片类型必须用复数 | `getFromCloud` 的 `photo_type` 传单数 `poster` 返回 Invalid Params，须用 `posters` |
| 音乐封面库支持多存储卷 | 实际路径为 `/vol*/@appmeta/trim.music/cover/artist/`，不能写死 `vol1` |

---

## 变更日志

见 [CHANGELOG.md](CHANGELOG.md)。每个版本对应一次实际可安装的 `.fpk`。

---

## 开发与部署

```bash
# 一键：同步源码 → 在 NAS 上跑全部测试 → 打包 → 校验 → 下载到本地 → 验证安装状态
bash tools/deploy.sh --verify
```

脚本会自动完成除「应用中心点击安装」以外的所有环节 ——
飞牛的安装接口需要登录态，这一步无法脚本化。
安装后可用 `fntools doctor` 做环境自检。

### 发版流程（版本说明会自动同步）

版本说明原本散落在四处（`CHANGELOG.md`、`manifest` 的 `changelog`、
`wizard/install`、`wizard/upgrade`），手工同步必然会漏 —— 曾经就出现过
「装完新版本，安装页面还在讲三个版本前的功能」。

现在以 `CHANGELOG.md` 为唯一事实来源：

```
CHANGELOG.md  →  tools/sync_wizard_changelog.py  →  wizard/install + wizard/upgrade
                            ↑
                  tools/deploy.sh 打包前自动执行并校验
```

**发版时只需要做两件事**：写好 `CHANGELOG.md` 的新版本条目、把 `manifest` 与
`env.py` 的版本号 +1，然后跑 `bash tools/deploy.sh`。
若版本说明与 CHANGELOG 不一致，部署会**直接中止**，不会打出说明过期的包。

```bash
python3 tools/sync_wizard_changelog.py          # 手动同步（通常不需要）
python3 tools/sync_wizard_changelog.py --check  # 只校验一致性
```

### 升级后自动重启（三层保障）

「装完新版本必须停用再启用」曾反复出现，根因是**运行中的进程始终是旧代码**。
现在用三层机制覆盖，且不依赖飞牛平台的启动时序：

| 层 | 机制 | 说明 |
|---|---|---|
| 1 | 升级/安装回调调 `cmd/main restart` | 先停旧进程再拉起，避开 `start` 的「已在运行」短路 |
| 2 | 服务自检**版本漂移**并自愈 | 每 30 秒比对磁盘 `manifest` 与进程加载的版本，不一致就自动退出一次让平台重拉 |
| 3 | 面板提示 + 一键重启 | `/api/health` 暴露 `restart_required`，面板顶部显示提示条与「↻ 立即重启服务」 |

> 自动退出带防循环保护：同一进程只尝试一次、跳过启动 20 秒内的进程。
> 若平台没把服务拉起来，第 3 层的手动按钮仍可用。
> `POST /api/restart` 只在真实检测到漂移时才允许执行，不会误踢正在使用的服务。

> **改了 `app/ui/` 下的前端脚本后必须重新打包**：注入脚本由服务进程从
> 安装目录读取（`/usr/local/apps/@appcenter/fntools/ui/`），
> 只改本地源码不重装，飞牛音乐页面拿到的仍是旧版本。
> 打包后可在音乐页面控制台确认 `@version` 是否已更新。

> **排查桌面白屏**：面板现在会在服务未就绪时显示启动状态并自动重试，
> 失败原因直接写在提示里。若仍为空白，检查
> `http://<NAS_IP>:18080/api/health` 是否返回 `{"ok":true}`，
> 以及 iframe 是否需要强制刷新（静态资源已改为必须回源校验，正常情况下不需要）。

## 测试

2026-10-02 验证：**35 个 Python 套件、734 项测试/断言，以及 29 项 shell 生命周期检查全部通过**，合计 763 项。Python 套件由独立进程、临时数据目录运行。NAS Python 3.11.2 同组 35 套运行成功，722 项通过、12 项 Node.js 用例因环境缺少 Node.js 跳过（开发机已通过）。0.5.3 已在 NAS 安装，并使用独立浏览器完成关键页面与交互验收；范围、额外发现及回滚快照见 [实机验收记录](docs/live-acceptance-2026-10-02.md)，源码修复见 [本轮修复记录](docs/repair-2026-10-02.md)。

```bash
# 从 fntools/ 目录运行全部 Python 套件，输出逐套日志及 summary.json
python3 tools/test_local.py

# 内核与框架
python3 tests/test_core.py                    # 96 项：内核（备份/回滚/漂移/去重）
python3 tests/test_patch_transaction.py       # 19 项：补丁事务
bash    tests/test_lifecycle.sh               # 29 项：应用启停与重启（cmd/main）

# 本轮审计回归
python3 tests/test_audit_recovery.py          # 13 项：崩溃意图、失败恢复、并发、顺序、凭据
python3 tests/test_poster_safety.py           #  9 项：身份、歧义匹配、停用等待与取消
python3 tests/test_icon_recovery.py           # 17 项：首次原图、历史链、漂移、并发
python3 tests/test_secure_download.py         # 20 项：固定连接 IP、重定向、代理、TLS
python3 tests/test_compose_origin.py          #  3 项：脚本来源地址、会话与 CORS

# 补丁 1：Emby 海报同步
python3 tests/test_poster_sync.py             # 154 项：完整链路（mock Emby + mock 影视）
python3 tests/test_sync_retry.py              #  10 项：失败重试与轮询兜底
python3 tests/test_media_contract.py          #  12 项：影视接口契约（含 photo_type 单复数）
python3 tests/test_emby_probe_timeout.py      #   6 项：Emby 探测超时（不得拖慢启动）

# 补丁 2：海报三源切换
python3 tests/test_tmdb_poster.py             #  15 项：TMDB 图片源（部分需要 Node.js）
python3 tests/test_fanart_poster.py           #  19 项：Fanart 图片源
python3 tests/test_native_poster_route.py     #  11 项：飞牛原生路线
python3 tests/test_fn_cloud.py                #  22 项：原生云端客户端与兼容性自检
python3 tests/test_poster_search.py           #  15 项：历史注入清理与平滑升级
python3 tests/test_poster_cors.py             #  11 项：跨源限制与凭据脱敏

# 影视其余补丁、音乐功能与面板
python3 tests/test_hide_no_avatar_actors.py   #  11 项：无头像演员过滤
python3 tests/test_music_artist_enhancer.py   #  32 项：音乐共享能力、还原身份与依赖冲突
python3 tests/test_music_metadata_drift.py    #  24 项：元数据差异、刷新与年份补齐
python3 tests/test_music_features.py          #  11 项：音乐开关、网页依赖失败、迁移与全部还原
python3 tests/test_ui_and_silent_auth.py      #   5 项：面板结构、功能分组与静默认证
python3 tests/test_ui_boot_and_cache.py       #  33 项：前端契约 + 启动兜底 + 缓存 + 自愈 + UI 契约
python3 tests/test_wizard_and_restart.py      #  13 项：向导文案一致性 + 升级自动重启
```

**`test_core.py`（内核）**
- 修改 / 新增 / 删除文件后回滚
- **漂移检测**：补丁之后被外部改过的文件，回滚时不静默删除
- 权限位保留、目录快照、内容去重
- 一键回滚全部、补丁注册与状态枚举
- 注入型补丁端到端（预演 → 应用 → 校验 → 回滚）

**`test_poster_sync.py`（补丁 1，mock Emby + mock 影视）**
- 客户端连通性、签名头与凭据传递
- 完整同步链路：定位条目 → 下载图片 → 上传 → 保存 → 保留原有字段
- `saveEditDetail` 请求体构造：保留元数据、剔除 `path`/`files`/`streams` 等危险字段
- Webhook HTTP 端点：token 鉴权（403）、异常时返回 200 而非 500
- 轮询兜底：首次仅建基线、强制模式全量、变更检出、**幂等**
- 条目匹配 7 种情形（含挂载点不同、无匹配不错配）
- **凭据形态识别**：纯 token / cookie 串 / 整行 `Cookie`
- **影视地址规范化**：剥掉 `/v`、`/v/api/v1` 等后缀
- **常驻线程生命周期**：启动幂等、无泄漏、停用真停、可重复启停

**`test_ui_boot_and_cache.py`（前端脚本契约 + 面板启动 + 缓存）**
- `music_enhancer.js` 版本声明与激活横幅一致
- 歌手详情页路由闸门（`/artists` + `artistId`）确实包住「播放全部」检索
- 详情页按钮为 icon-only 规格（32×32 / 圆形 / 无内边距），且无可见文字、有 `aria-label`
- 启动遮罩先于脚本渲染、失败自动重试有上限、`boot()` 确实被调用
- 静态资源 `no-cache` + `ETag`、条件请求回 304 且**响应体为空**
- `/api/*` 保持 `no-store`，且 `Cache-Control` 只出现一次

**`test_lifecycle.sh`（应用启停）**
- `start` / `stop` / `status` 返回码语义（0 / 3）
- 幂等启动、端口冲突保护（错误写入系统日志供飞牛弹窗展示）
- 端口释放、PID 清理、生命周期日志

> 端口检测特意用 Python 实现：`ss` 与 `netstat` 在各系统上参数差异大
> （macOS 的 `netstat` 不支持 `-t`），曾导致冲突检测静默失效。

---

## 已知限制

- **Emby 海报同步已在真实环境跑通单条闭环**（《一战再战》下载 → 上传 → 保存 → 页面刷新验证，
  见[修复记录](docs/repair-2026-09-17.md#最终真实页面闭环验收)），但**全量轮询与
  Backdrop / Logo 两种图片类型尚未实机验收**，首次使用请先点「预演」。
- 影视的 `saveEditDetail` 请求体是**照抄现有字段再覆盖图片**的方式，
  若影视版本变更了字段结构，可能需要调整（日志会记录失败原因）。
- **停止同步不会恢复已经写入影视的图片**：文件补丁回滚与远端图片恢复是两种不同能力，
  远端图片需在影视编辑页手动还原。
- 补丁 2（海报搜索）与补丁 3（隐藏无头像）依赖影视前端压缩产物的具体写法。
  影视升级后若匹配不到，`check()` 会明确提示，且**不会**做任何改动；
  当前已适配并审计官方影视 0.9.8。
- 补丁 4（音乐封面增强）依赖官方音乐 `music.db` 表结构与 Web 前端产物。
  官方大版本改动后可能需要重新适配，匹配不到时同样会拒绝改动。
