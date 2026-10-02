# 飞牛音乐歌词刷新机制与修复验证

测试日期：2026-09-30（Asia/Shanghai）。

结论：飞牛音乐 1.0.10 的扫描在解析前跳过已入库且未标记删除的文件；没有找到可安全调用的官方强制重解析接口。原 FnTools 的元数据刷新只更新基本标签，无法更新歌词。本次已将已有本地歌词的强制重读并入「刷新元数据」，部署到 NAS 的 FnTools，并通过真实页面完成刷新和播放器验收，保留原曲目和歌词 ID。正式 FPK 安装包已同步更新。

## 样本检查

本地样本位于 `fnosTools 样本数据`。只读取原始文件，没有修改样本。

| 项目 | 无滚动歌词版 | 修改内嵌歌词版 |
| --- | --- | --- |
| M4A 字节数 | 59,256,197 | 59,260,675 |
| 音频编码 | ALAC，48 kHz，双声道 | ALAC，48 kHz，双声道 |
| 音频时长 | 266.899875 秒 | 266.899875 秒 |
| 内嵌 lyrics 字符数 | 484 | 1392 |
| 时间标签数量 | 0 | 45 |
| 同目录 LRC | 与内嵌歌词完全一致 | 与内嵌歌词完全一致 |
| 风格 | 国语流行 | 国际流行 |

歌词文本 SHA-256（UTF-8）：

- 原版：`8b5f8d2c688b7cfa4abfcfc8c66c38b317c52baf719941cd54655856f745300e`
- 修改版：`412008bd5de1d6d310dec78bd791d02d5ec8c8e3f500fd775525ce163d15cc0c`

因此两份样本并非只改变歌词，风格、封面及部分其他标签也存在差异。测试同时替换 M4A 和 LRC；没有单独测定仅替换内嵌歌词或仅替换 LRC 的效果。

## NAS 实机复现

根据 `~/.ssh/config` 使用 `ssh fnos`，目标 AyuanFN，地址 192.168.31.100，SSH 端口 1222。飞牛音乐为原生应用，不是 Docker 容器。

现有曲库路径 `/vol2/1000/Media/Link/Musiclink`，元数据偏好 `local_only`，在线下载歌词关闭。测试前不存在样本标题对应的曲目。

新增独立目录：

```text
/vol2/1000/Media/Link/Musiclink/FnTools歌词刷新测试-20260930/
├── same-path/     # 原版首次入库后，同路径替换为修改版
└── fresh-path/    # 修改版首次入库对照
```

两组均使用 `sample.m4a`、`sample.lrc`、`cover.jpg`。现有音乐文件与曲库配置未修改。文件监听会自动入库，此外在 Codex 独立浏览器中实际点击了音乐库扫描按钮。

1. 原版首次入库：播放器显示「纯文本歌词不支持自动滚动」。
2. 同路径将 M4A、LRC、封面替换为修改版，再扫描：播放器仍显示原版纯文本歌词。
3. 完整重新载入音乐页面：旧路径仍显示纯文本歌词，排除了仅由当前页面内存缓存导致的解释。
4. 修改版另放新路径首次入库：播放器显示时间歌词，点击歌词「迟来的雨季」跳转到约 0:24，随后播放进度推进。截图记录了约 0:32 的歌词状态。

![原版首次入库](lyrics-test-original-20260930.jpg)

![同路径替换并扫描后仍显示旧歌词](lyrics-test-stale-20260930.jpg)

![修改版新路径首次入库](lyrics-test-fresh-20260930.jpg)

## 数据库与日志证据

只读查询数据库 `/usr/local/apps/@appdata/trim.music/db/music.db`。

| 项目 | same-path | fresh-path |
| --- | --- | --- |
| track.id | 11688 | 11689 |
| track.guid | `237127e390324ac78bc8eca2602128b8` | `1fd417bacde5431b8dd55b13924b14f3` |
| 数据库 audio_file.size | 59,256,197（旧值） | 59,260,675 |
| 磁盘真实大小 | 59,260,675 | 59,260,675 |
| track.updated_at | 19:36:34，替换后未更新 | 19:39:01 |
| 内嵌歌词 lyric.id / source | 20740 / 1 | 20742 / 1 |
| 外置歌词 lyric.id / source | 20741 / 2 | 20743 / 2 |

旧路径的两条歌词记录及 `stored_guid`、更新时间均未变化。最终两个路径的 LRC 均有 45 个时间标签，文本摘要均为修改版摘要。

飞牛音乐日志 `/usr/local/apps/@appdata/trim.music/log/error.log`：

```text
19:37:09 audio file is already scraped. path=.../same-path/sample.m4a
19:38:59 audio file is already scraped. path=.../same-path/sample.m4a
19:39:30 audio file is already scraped. path=.../same-path/sample.m4a
```

`info.log` 同时记录了 19:38:58 旧路径 M4A 和 LRC 的 `OnFileCloseWrite`，证明文件改动事件已经到达服务；对 LRC 的事件记录为 `skip non-audio file`。新路径则在 19:39:01 完成新建 audio_file、track 和歌词记录。

这些证据支持：这次测试中已入库路径被跳过重解析，导致服务端继续使用初次提取的歌词。没有源代码级确认飞牛内部所有分支，也没有证明所有格式与版本都具有相同行为。

## 自带功能检查

| 能力 | 实际逻辑 | 能否修复歌词 |
| --- | --- | --- |
| 飞牛音乐扫描 | 本次已入库路径报 already scraped | 本次不能 |
| FnTools 曲目信息同步 | 扫描结束自动补新曲目的空年份 | 不能 |
| FnTools 元数据差异检测 | 标题、艺术家、专辑、风格、年份 | 不检测歌词 |
| FnTools 刷新元数据 | 调用官方 `/track/metadata` 更新上述字段 | 请求体没有歌词 |
| 音乐网页「强制刷新」 | 强制导入 artist.jpg | 只刷新歌手封面 |

实现位置：

- `fntools/app/server/patches/music_features.py:170`：MusicMetadataSync。
- `fntools/app/server/patches/music_artist_enhancer.py:1303`：读取音频标签时只返回五种基础字段，丢弃 ffprobe 返回的 lyrics。
- 同文件 `:1411`：元数据差异检测没有歌词比较。
- 同文件 `:1610`、`:1694`：刷新元数据与请求体构造没有歌词字段。
- `fntools/app/ui/music_enhancer.js:897`：「改过歌手图片或歌词后」的提示与实现不一致。
- 同文件 `:1396`：doImportAllLocal(true) 只调用歌手封面导入。

实际验证：

- 现有 `test_music_metadata_drift.py` 24 条通过。
- 现有 `test_music_features.py` 8 条通过。
- 直接用现有 `_read_audio_tags()` 读取两份真实样本：都没有返回歌词，返回字段中唯一差异为风格。
- 用临时 SQLite 和两份真实样本运行现有 `refresh_metadata()`，仅拦截网络接口捕获请求体：两个请求都没有歌词字段。模拟成功数量不代表歌词刷新，未向生产音乐 API 提交此更新。
- 测试有 SQLite 夹具连接未关闭的 ResourceWarning，没有测试失败。

## 修复建议与边界

需要先修复的核心行为是扫描对已入库文件的改动识别与重解析入口。歌词重新提取属于进入重解析流程后的步骤，不能替代刷新机制的定位。需要保持原 track ID/GUID，并处理歌词来源、偏移与服务端/网页状态；不能只调用普通元数据接口并把成功数量当作歌词已更新。

目前检查到的官方前端只暴露 `/lyric/list` 读取路由，尚未确认受支持的官方歌词重提取接口。下一步应先确认接口或存储更新契约，在测试曲目上验证保留 ID 的刷新，再设计生产写入与回滚。不要直接靠删库或重新入库修复：新路径测试已经表明会创建新曲目 ID，不能保证原收藏、歌单和历史关联随之保留。

建议优化：将歌手封面「强制刷新」提示中的「或歌词」移除，避免误导。复现阶段仅记录；后续实现阶段已修正按钮文字与提示，未部署。

测试限制：浏览器曾记录 Native playback failed 与播放心跳错误；歌词显示、时间跳转及进度推进已实际验证，但不据此宣称完整音频播放链路无错误。初次测试没有读取歌词存储内容，后续只读机制排查已补充该验证，见下文。歌词接口直开被浏览器阻止，未绕过。

## 后续只读排查：刷新机制

用户指出应先理解刷新机制，随后读取了官方前端和 NAS 安装的官方二进制。没有修改生产代码、配置、数据库或文件标记。

二进制为 `trim-music v1.0.10`，构建 revision `61fd0045d52ece04312710118c5a8219740d2640`，SHA-256 `7436662717399e4d111a71b62594b8d389bd92180dde35056850efc1f8f07191`。原文件位置 `/usr/local/apps/@appcenter/trim.music/trim-music`。通过 Go 运行时函数表与结构体字段元数据恢复函数名和字段偏移，再核对反汇编的实际分支。关键节选见 `music-refresh-mechanism-evidence-20260930.txt`。以下伪代码是对二进制控制流的还原，不是官方源代码。

### 1. 普通扫描在解析之前跳过现有文件

官方前端扫描单库请求为 `POST /shared-library/scan`，仅传 `{guid}`；扫描全部库请求无强制参数。服务端 `sharedLibraryService.Scan` 将库 ID 交给 `scanner.ScanSharedLibrary`，进入文件扫描任务。

`scanner.fileScanTaskHandler`（入口地址 `0x1122d60`）关键分支：

```go
existing := audioFileDao.GetByPath(context.audioPath)
if existing != nil && !existing.IsPhysicalFileDeleted {
    log("audio file is already scraped")
    return nil
}
context.isRescrape = existing != nil
scrapeAudioFileMetadata(context) // CUE 有另一分支
```

结构体字段信息确认 `entity.AudioFile` 的偏移 `0xd8` 是 `IsPhysicalFileDeleted`，`scanner.scanPipelineContext` 的偏移 `0` 是 `isRescrape`。实际指令在 `0x1122dfb` 检查 `0xd8`，旧记录未标记删除则日志并返回；只有跳过条件不成立才在 `0x1122e69` 写入 `isRescrape` 并继续解析。

此分支在调用音频标签解析前发生，没有使用文件 size、hash 或 mtime 判定是否应该重新解析。所以外部修改歌词后，仅改变文件大小或时间戳不会突破该条件。

### 2. 文件监听也回到同一个扫描入口

`sharedLibraryFSEventHandler.OnFileModified` 只记日志。`OnFileCloseWrite` 查询路径、处理物理删除标记，并调用 `scanner.ScanFile`。该扫描最终仍进入上述任务判断，因此收到写入事件不等于完成重解析。

同目录 LRC 在这条入口中不是合法音频文件，前一次日志已经实证 `skip non-audio file`；没有看到这条路径对已入库歌曲单独重新提取 sidecar 歌词。

### 3. 服务内部确有重新刮削分支，但用途和副作用不同

不能把“普通扫描不刷新”扩大成“官方没有刷新实现”。内部确有：

```text
isRescrape
  → persistAudioFileScrapeResultAfterRescrape
  → audioFileManager.UpdateAfterRecover
  → persistAudioFileTrackAfterRescrape
  → trackManager.Update
  → replaceTrackLyricsAfterRescrape
```

当前已定位的 `fileScanTaskHandler` 触发条件是旧路径记录存在且 `IsPhysicalFileDeleted=true`，与恢复已删除文件的流程相关。普通编辑文件不具备该条件。官方客户端没有暴露单曲强制重解析入口；仍不据此断言不存在其他隐藏服务端入口。

`replaceTrackLyricsAfterRescrape` 会删除原歌词记录及对应存储，再创建新歌词记录，同时调用 `userTrackLyricPreferenceDao.DeleteByTrackID` 和 `userTrackLyricOffsetDao.DeleteByTrackID`。因此直接借用这条恢复链可能清掉用户的歌词选择和时间偏移；整条重新刮削还涉及封面、歌手、专辑、风格关联。没有把生产歌曲标记成删除来尝试触发它，也没有验证其动态恢复行为。

库设置的 `Edit` 路径另有一个条件触发 `StopScanningSharedLibrary → ScanSharedLibrary`；从参数比较看，它针对路径变化，并不是元数据偏好变化时强制重新解析已有曲目。前端保存库后本身也未显式提交强制扫描。

### 4. 播放器读取的是提取后持久化的歌词

`lyricService.ListByTrackGUID` 先通过 `lyricDao.ListByTrackID` 查询歌词记录，只有歌词列表为空才尝试 `DownloadTrackLyricsIfAbsent`。已有歌词时走 `filestore.ReadLyric`，并非每次播放都回到 M4A 或同目录 LRC 读取当前内容。

通过音乐进程打开的文件定位到实际歌词存储：`/vol1/@appmeta/trim.music/lyric-sqlite/lyric-00.db` 至 `lyric-0f.db`。对测试曲目的 `stored_guid` 只读查询 `lyric_content.content`，结果：

| 测试路径/来源 | 字符数 | 时间标签 | SHA-256 |
| --- | --- | --- | --- |
| same-path 内嵌（source=1） | 484 | 0 | 原版摘要 |
| same-path 外置（source=2） | 484 | 0 | 原版摘要 |
| fresh-path 内嵌（source=1） | 1392 | 45 | 修改版摘要 |
| fresh-path 外置（source=2） | 1392 | 45 | 修改版摘要 |

这直接证实服务端的持久化歌词内容仍是旧版，浏览器缓存不能单独解释本次问题。网页本身还有歌词查询缓存和当前播放对象的条件，修复后仍需验收播放器是否重新取值。

### 修复方向的调整

应先设计“已入库路径发生变更时，如何安全进入重解析并保留原曲目身份”的机制，确认是否有可复用的官方入口及其副作用，再决定是否扩展 FnTools。不能先用自建歌词提取器覆盖存储，也不能通过伪造删除状态绕过扫描保护。后续动态验证应在独立测试曲目或隔离服务中完成，并检查歌词偏好、偏移、封面、收藏和歌单关联。

## 初次复现后留下的状态

保留两组 NAS 测试文件及两条曲目（音频合计约 113 MiB），用于复查。没有删除数据库记录、重启服务、改生产配置或部署补丁。原本的本地未提交改动未覆盖。

如需清理，应先确认上述测试目录与两条曲目，再通过可恢复的文件移动或经确认的删除操作处理，并检查扫描产生的记录变化。本次未执行清理。

## 强制刷新研究结论与本次实现

完整检查官方 `web.InitRoute`，以及单库扫描、元数据编辑、事件服务和直接调用链。`SharedLibraryController.Scan` 的请求结构只有 `guid`；`UpdateTrackMetadata` 只有基本曲目信息字段。没有找到单曲 force/rescrape 路由、事件或业务 RPC。内部恢复后重新刮削会删除原歌词、偏好和偏移，因此没有通过伪造删除状态触发它。

歌词存储契约已核实：主库 `lyric` 关联来源与存储 GUID，来源 `1=embedded、2=sidecar、3=scraped、4=user_linked`；`stored_guid` 首位十六进制数决定 `lyric-00.db` 至 `lyric-0f.db` 分片，表 `lyric_content(guid,content,created_at)` 存储 UTF-8 原文。官方 `/lyric/list` 每次查询内容，而非重新解析音频。因此更新已有内容即可被官方播放器读取，无须重建曲目。

本次实现：

- `music_artist_enhancer.py` 保留基本标签的官方 API 更新，只有当前曲目授权读取与元数据 POST 成功后，才提交歌词更新。成功数与歌词问题分开返回。
- `music_lyrics_refresh.py` 重读并更新已有来源 1/2 的内容；不改变主库记录或 timestamp，不动来源 3/4、歌词选择、时间偏移、收藏、历史、歌单和封面。
- 差异检测纳入歌词；快速检查同时看音频及同名 `.lrc/.txt` 的时间，完整检查可处理外部工具保留 mtime 的情况。
- MP3 支持 `lyrics-eng` 等语言标签，Ogg 支持音频流标签；不同内容有歧义时跳过。CUE 子曲目不按整文件刷新。
- 多个来源记录、共用存储 GUID、多个同名 sidecar、未知 schema/触发器、文件读取或严格解码失败均保留原值并明确提示。仅支持 UTF-8、UTF-8 BOM、UTF-16 BOM，最大内容 1 MiB。
- 当前不新增或删除歌词记录；文件歌词新增、移除时会提示，不能以这次实现代替所有格式或版本的全量重刮削。
- 更新前将原值、新值及记录身份 fsync 到 `backups/music-lyrics/` 逐行 JSON 备份。主库立即事务保护引用，各分片先加写锁并核对原值，再条件更新。跨分片异常尝试有条件补偿；进程崩溃可能留下部分提交，持久化 journal 支持恢复已写入的行。回滚发现后来修改会拒绝覆盖，不用全库快照覆盖生产数据。
- 文件检查包含设备、inode、大小、mtime 和 ctime，降低保留大小/mtime 的并发写入漏检；文件和 SQLite 之间没有全局事务，持续编辑媒体文件时仍应待外部工具保存完成再刷新。

回滚入口为 `LocalLyricsStore.restore(backup_path)`，恢复前核对原数据库路径、曲目与歌词身份和当前内容。已是原值的行跳过，等于本次新值才恢复，其它值报告冲突。该入口目前是维护接口，未接入面板的通用补丁回滚。

### 实际验证

取得 NAS 主库及四个相关分片的 SQLite 在线备份，在本机副本上使用两份真实样本通过统一 `refresh_metadata` 入口验证。基础元数据 HTTP 在该副本测试中使用 mock；歌词读取和 SQLite 写入为实际执行。旧路径两份歌词从原摘要变为新摘要、45 个时间标签；新路径无须写入；所有原曲目、歌词行和用户设置保持不变；逐行回滚完整还原了旧内容。

随后仅针对 NAS 既有测试曲目 `11688`（`same-path/sample.m4a`）运行独立模块，使用实际 ffprobe 和现有主库/分片。写前核对路径、曲目和两条歌词 ID、旧歌词摘要，并保存备份。实际更新两条歌词内容：`20740`（source 1）、`20741`（source 2）。曲目、歌词身份和所有已有关联保持不变；没有更新其他歌曲、基本标签或生产程序。

实机备份：

```text
/usr/local/apps/@appdata/fntools/backups/music-lyrics-tests/music-lyrics-9f5c4c086c0e4a69a941d4972900276d.json
```

Codex 独立浏览器通过歌曲信息核对 `same-path` 路径，重新播放后显示新滚动歌词；点击歌词跳到 `0:24`，继续播放至 `0:33` 后暂停，证明官方播放器读取了已更新内容，无须重启服务。播放器会产生正常播放历史，这与写入前的数据库关联核对分开；没有宣称整个音频链路无错误。

本轮控制台仍出现 `Native playback failed` 和播放心跳失败，初次复现已存在相同问题；本次只验收歌词读取、显示、时间跳转和进度，未扩大为音频后端故障修复。

![原路径曲目保留身份后显示新滚动歌词](lyrics-test-forced-refresh-20260930.jpg)

统一刷新界面的差异清单、确认提示、成功计数和部分失败提示通过隔离页面及模拟响应实测；这不是安装中 FnTools 的完整部署验收。

![统一刷新入口的成功结果（隔离页面、模拟响应）](lyrics-refresh-ui-result-20260930.jpg)

实际检查：音乐相关 83 项、界面与静默鉴权 5 项、界面启动与缓存 33 项、服务端安全 18 项，共 139 项通过；新增歌词存储及集成测试其中 27 项单独运行通过且无 ResourceWarning。已有测试夹具在 Python 3.14 下有连接未关闭等 ResourceWarning，未把它描述为功能失败；本次新夹具使用显式关闭。Python AST、两个前端脚本的 JS 语法及本次修改文件的差异空白检查通过。最新模块在 NAS 再次只读检查原测试曲目，返回 `changes=0, issues=0`，确认幂等。

截至独立模块验证阶段，尚未打包、部署或重启服务。现有未提交改动保留；NAS 两组测试文件仍在，原路径测试歌曲保留更新后的滚动歌词及其备份。后续实际部署与入口验收见下文。

## 已完成：实际部署及真实页面验收

用户明确要求完成实际测试后，核对 NAS 上的四个原文件均与本次修改前基线逐字节一致，仅更新歌词刷新相关五个文件（增强模块、新歌词模块、环境指纹、面板和音乐网页脚本），保留原属主与模式。原文件备份于：

```text
/usr/local/apps/@appdata/fntools/backups/lyrics-code-20260930-210053/
```

随后通过已安装的 `/var/apps/fntools/cmd/main restart` 重启 FnTools；飞牛音乐服务没有重启。健康接口正常，`restart_required=false`，版本号仍为 0.3.51（本次以同版本热修复部署）。NAS 暂存源码上的元数据与歌词相关 51 项测试通过。

为了验收真实入口而非独立模块，先用原歌词备份将测试曲目 11688 的两份内容恢复为旧歌词，再保存曲目、歌词行、用户偏好、时间偏移、收藏和歌单关联快照。保持磁盘 M4A/LRC 为修改版，通过 Codex 独立浏览器执行：

1. 打开安装中的 FnTools → 音乐 → 曲目信息同步 → 检测差异。
2. 检出 same-path 样本的风格、年份、内嵌歌词和外置歌词差异。
3. 勾选这一首测试歌曲 → 刷新选中曲目 → 开始刷新。没有刷新其它歌曲。
4. 实际请求返回成功，页面显示「基本标签已刷新 1 / 1 个曲目，已更新 2 份歌词」，没有歌词问题或刷新失败提示；FnTools 页面控制台无错误或警告。
5. 对真实数据库再次核对：曲目 ID 11688、GUID、封面 GUID 及歌词两行完整身份保持；用户偏好、偏移、收藏、歌单关联与写前快照相同。两份内容均为修改版 SHA，45 个时间标签；年份写为文件标签中的 2026，风格变为国际流行。
6. 在飞牛音乐歌曲信息中核对 same-path 路径、新年份与风格；重新打开该歌曲，显示新时间歌词，点击跳到 0:24，进度继续推进至 1:28 后暂停并保存截图。

真实页面刷新产生的歌词备份：

```text
/usr/local/apps/@appdata/fntools/backups/music-lyrics/music-lyrics-4c46678f1ecf47dcad9d61e0ead6e666.json
```

差异清单新增逐曲勾选和全选，默认不选中；只提交选中的 GUID。刷新结束后按当前勾选数量重新计算按钮状态，避免计时器恢复过期数量。

![实际安装中的 FnTools 刷新成功](lyrics-refresh-live-ui-20260930.jpg)

![通过实际刷新入口更新后的飞牛歌词](lyrics-refresh-live-player-20260930.jpg)

正式 `fntools.fpk` 已重新构建并核对：226,569 字节，SHA-256 `74878606c8858b4d68f70a5f34d53295df460d8914167dbc013e96af70a40cde`；包内全部 30 个 app 文件及 cmd/main 与当前源码逐字节一致，无 Python 缓存。旧包保存在本机 `/tmp/fntools-fpk-before-lyrics-foc_bbdn/fntools.fpk`。本次未通过应用中心重装，而是完成上述最小文件热修复部署并提供一致的安装包。

程序回滚可从代码备份目录恢复原四个文件后重启 FnTools，新歌词模块可以保留为未使用文件；歌词回滚使用逐行 JSON 备份的 `LocalLyricsStore.restore`，不会整库覆盖。当前保留已更新的样本结果，便于用户自行查看。
