# 飞牛音乐（trim.music v1.1.19）元数据刷新机制调研与无分裂更新方案

> 记录日期：2026-12-10  
> 调研对象：飞牛音乐 `trim.music` v1.1.19（二进制反汇编 + NAS 实机对照测试）  
> 核心目标：**磁盘音频标签刷新后，飞牛音乐同步更新，且不生成额外曲目/专辑版本，不破坏任何听歌数据。**

---

## 一、核心结论速查

### 1. 听歌数据绝对安全的前提
经核查 `/var/apps/trim.music/var/db/music.db` 全表结构，所有用户听歌数据均**只绑定在 `track.id` 上，与 `album.id` 无关**：
- `play_history(user_id, track_id, play_count)`
- `favorite_track(user_id, track_id)`
- `playlist_track(user_id, playlist_id, track_id, added_at)`
- `user_track_lyric_preference(user_id, track_id, lyric_id)`
- `user_track_lyric_offset(user_id, track_id, lyric_id, offset_ms)`

因此，**只要 `track.id` 不变，所有播放记录、收藏、歌单、歌词偏好都 100% 保留**。而 `track.id` 的唯一锚点是 `audio_file.path`（`UNIQUE` 约束）：
- ✅ 原路径覆写、`rsync` 写临时文件后原子替换原路径、飞牛音乐运行期间库内 `mv` 改名 → **复用原 `audio_file.id` 与原 `track.id`**，不生成重复曲目，不丢听歌数据。
- ❌ 删库重建、停服期间改路径、或同时保留两份不同路径文件 → 会生成新 `track.id` 或丢失原记录关联。

### 2. 为什么“带年份 / 不带年份”会额外生成版本？
- **曲目层（`track`）**：同一路径原地更新年份**不会**生成两首歌；只有不同路径两份文件并存才会生成 2 首歌。
- **专辑层（`album`）——真正会生成额外版本的地方**：
  - 飞牛音乐原生本地刮削匹配专辑的键是 **`(name, metadata_mode, release_date 精确字符串, album_artist ID 集合)`**（`albumManager.GetOrCreateIfAbsentForLocal` → `findLocalByNameAndReleaseDateAndArtistIDs`）。
  - 只要 `release_date` 变化（如 `NULL` → `'2020'`，或 `'2020'` → `'2020-07-22'`），必然**新建一条 `album` 行**并迁走 `track.album_id`；且**旧专辑永远不会自动删除**（`DeleteIfIsOrphanAmongIDs` 仅在删除整个媒体库时调用）。
  - 前端列表/搜索 SQL 均通过 `INNER JOIN track ... WHERE is_audio_file_deleted = 0 AND is_admin_deleted = 0` 过滤 0 曲目专辑：
    - 整张专辑全部曲目改为**完全相同的日期字符串** → 界面合为 1 张，旧 `album` 永久残留在数据库里成 0 曲目僵尸行。
    - 同专辑里**部分无年份、部分带年份，或日期格式混用（`2020` vs `2020-07-22`）** → 界面直接分裂为 **2 张同名专辑**。
  - **存量库高危点**：2026-09-25 入库（v1.1.19 之前）的 **362 张旧专辑** `album.release_date` 均为 `NULL`；若只修改其中部分曲目触发原生重扫，会立刻在界面分裂成两张同名专辑。

---

## 二、飞牛音乐 v1.1.19 底层刷新全链路（实证）

### 1. 触发入口（无后台定时扫盘）
二进制中无定时文件扫盘任务，刷新只有 3 个入口：
1. **实时文件监控**（`file-monitor-client-go` → `sharedLibraryFSEventHandler`）
2. **手动扫描**（`/api/v1/shared-library/scan`、`/api/v1/shared-library/scan-all`）
3. **网页 / API 单曲编辑**（`POST /api/v1/track/metadata`，只改库、不读磁盘）

### 2. 文件事件分发（`core/service/fs_listener.go`）
| 事件 | 实际行为 | 隐患 |
| :--- | :--- | :--- |
| `OnFileCreated` / `OnFileModified` | 仅打日志，无扫描 | — |
| `OnFileCloseWrite` | `go-cache` 按 `path` 做 **3 秒 TTL 防抖**；未命中则调 `scanner.ScanFile` | **3 秒内二次写同一文件**打印 `skip duplicate close-write event` 并**静默丢弃**（已实测：1.5s 间隔写 `2021`→`2022`，库永远停在 `2021`） |
| `OnFileMoved` | `fromPath` 在 `audio_file` 表 → `MovePath` 仅改路径不重刮；`fromPath` 不在表（如 `rsync` `.tmp -> target`）→ `ScanFile(toPath)` | 原子替换会正常重扫；普通库内 `mv` 不会重读标签 |
| `OnFileDeleted` / `MovedOut` | 软删标记 `is_physical_file_deleted=1`、`is_audio_file_deleted=1` | 不删孤儿 `album` |

### 3. 变更判定与 64 KiB 盲区（`audioFileContentChanged`）
对已存在的未删除记录，满足以下任一条件才重刮：
1. `os.Stat(path).Size() != audioFile.Size`
2. `audioFile.Hash == nil`
3. `CalculateFileHash(path) != *audioFile.Hash`

`CalculateFileHash` 算法：
- `< 64 KiB`：整文件双重 SHA-256。
- `>= 64 KiB`：仅取 **文件头 64 KiB + 文件尾 64 KiB** 按小端 `uint64` 求和并加上文件大小再 SHA-256。
- **盲区**：若标签编辑被 FLAC `PADDING` 吸收导致文件字节数不变，且标签块落在头尾 64 KiB 之外（例如嵌在 >64 KiB 封面之后），飞牛音乐会误判 `audio content is unchanged` 而跳过重扫。（抽样 100 首本库 FLAC，`VORBIS_COMMENT` 均位于前 82 字节，正常不受影响。）

### 4. FLAC 与 MP3 标签解析不对称（`core/pkg/scraper/local`）
- `track.year`（`YearFromTags`）：**只读 `YEAR`**，且必须为纯整数（`strconv.Atoi`）；原生重扫 `persistAudioFileTrackAfterRescrape` 会**无条件覆写 `track.year`**（若 FLAC 无 `YEAR`，即使之前用 FnTools 补过年份也会被刷回 `NULL`）。
- `album.release_date`（`AlbumReleaseDateFromTags`）：按顺序取 `RELEASETIME` → `DATE` → `YEAR`，保留原字符串。
- `MP3Extractor`（优先级 100）会把 ID3 `TYER`/`TDRC` 归一化映射为 `YEAR`；而 FLAC/M4A 走 `FFprobeExtractor`（优先级 500），**不映射 `DATE` → `YEAR`**。
- **后果**：FLAC 仅写标准 `DATE=2020` 时，`album.release_date` 变成 `'2020'`（触发新建专辑/分裂），但 `track.year` 仍为空。

### 5. 官方 `/track/metadata` API 行为边界
- `GET /track/metadata?guid=...` 返回的 `track.album` 是对象 `{"guid": ..., "name": ...}`，而 `POST /track/metadata` 要求 `album` 为字符串（已在本次同步修复 [metadata_sync.py](file:///Users/ayuan/Documents/Vibe/FnTools/fntools/app/server/patches/_music/metadata_sync.py)）。
- `POST /track/metadata` 只更新 `track`、`track_artist`、`track_genre` 并刷新搜索索引，**不会修改 `album.release_date`，也不会合并已分裂的同名专辑**，也无法导入内嵌封面或新增不在库中的歌手/流派。

---

## 三、最有效、最方便的解决方案（推荐架构）

### 为什么单一手段不够？
| 方案 | 能否保听歌数据 | 能否更新封面/新歌手/全字段 | 能否避免专辑分裂与僵尸行 | 综合评价 |
| :--- | :---: | :---: | :---: | :--- |
| 删库重建 | ❌ 全部销毁 | ✅ | ✅ | **不可接受** |
| 只靠飞牛原生监听 | ✅（原路径） | ✅ | ❌ 分裂、留僵尸、FLAC 丢 `year`、3s 防抖漏刷 | 有明显缺陷 |
| 只靠 FnTools 调 `/track/metadata` | ✅ | ❌ 无封面/新歌手/专辑日期 | ⚠️ 拦不住磁盘写入触发的原生监听 | 无法单打独斗 |
| Hook / 魔改 `trim-music` 二进制 | ✅ | ✅ | ✅ | 每次升级失效、风险高 |
| **推荐：源头双写规范 + FnTools 专辑收口与补漏闭环** | **✅ 100% 保留** | **✅ 全字段同步** | **✅ 自动合并 + 零僵尸** | **最省心、零侵入、抗升级** |

---

### 推荐方案分两层落地

#### 第一层：日常磁盘更新规范（零代码改动，立刻见效）
1. **永远原路径落盘**：原地覆写或用 `rsync` 原子替换原路径；不要在同一库里保留无年份和带年份两份副本；库内改名在飞牛音乐运行状态下执行 `mv`。
2. **FLAC 统一双写标签**：在标签工具（Picard / Mp3tag / Kid3 / 批处理脚本）中配置规则：
   - 同时写入 `YEAR`（4 位数字，如 `2020`）和 `DATE`（同专辑所有曲目保持完全一致的格式，建议统一 `YYYY` 或统一 `YYYY-MM-DD`，不混用）；
   - 修改年份时**整张专辑一起保存**，避免同专一半有、一半无。
3. **单次落盘写完**：同一文件的封面、歌词、标签合并在一次写入完成，避免 3 秒内对同一文件连续写入两次触发防抖丢事件。

> 仅做到这一层，新入库或整专同步的 FLAC/MP3 都会被飞牛原生监听在 ~10ms 内完整更新，曲目和专辑在界面均不重复，听歌数据 100% 保留。

#### 第二层：FnTools 后续补齐“专辑收口 + 历史对齐 + 漏刷兜底”（彻底无脑用）
后续在 FnTools 音乐模块新增/增强以下 **3 个轻量能力**，即可实现“无论怎么改磁盘标签（哪怕只改一首歌、只写 `DATE`、3 秒内连写两次、或动到 362 张历史旧专），飞牛音乐最终状态永远干净一致”：

##### 1. 历史旧专辑 `release_date` 一次性回填（消除 362 张旧专分裂地雷）
- **做法**：
  - 事务外并发 `ffprobe` 读取每个 `album.release_date IS NULL` 专辑下全部活跃曲目的日期标签（按飞牛原生优先级 `RELEASETIME -> DATE -> YEAR` 取值）；
  - 当该专辑曲目拥有一致的非空日期时，在持锁 `OPERATIONS -> _music_write_lock` 的极短 `BEGIN IMMEDIATE` 事务内直接执行：
    ```sql
    UPDATE album SET release_date = ?, updated_at = CURRENT_TIMESTAMP
    WHERE id = ? AND release_date IS NULL
    ```
  - 全部回填后调一次 `POST /music/api/v1/search/index/rebuild`。
- **效果**：362 张老专辑原地升级成 v1.1.19 格式，之后哪怕只修改其中 1 首歌触发原生重扫，也能精确命中原专辑 ID，**不再分裂**。

##### 2. 同名分裂专辑自动合并 + 孤儿僵尸行清理（核心收口能力）
- **触发时机**：提供面板手动按钮「合并重复专辑并清理空专辑」，并可选挂载在 `music-auto-refresh` 巡检末尾（仅当检测到重复同名专辑或 0 曲目僵尸专辑时才执行）。
- **合并算法（严格不碰 `track.id` 和任何听歌数据表）**：
  1. **只读扫描分组**：将 `album` 按 `(shared_library_id, lower(trim(name)), metadata_mode, sorted_album_artist_ids)` 分组（**忽略 `release_date`**），找出含 `>= 2` 条 `album` 记录的分组。
  2. **选举唯一主专辑**：按「有 `cover_guid` 优先 → 活跃曲目数最多 → `id` 最小」选出保留的 `keep_id`，其余记为 `drop_ids`。
  3. **确定合并后字段**：
     - `release_date`：取组内非空且最完整的值（优先 `YYYY-MM-DD`，次选 `YYYY`）；
     - `cover_guid`：若主专辑为空则继承 `drop_ids` 中第一个非空封面。
  4. **极短 `BEGIN IMMEDIATE` 事务（持 `OPERATIONS -> _music_write_lock`）**：
     - 迁移曲目（含活跃与软删引用，避免悬空外键）：
       ```sql
       UPDATE track SET album_id = ?, updated_at = CURRENT_TIMESTAMP WHERE album_id IN (...)
       ```
     - 更新主专辑的 `release_date` / `cover_guid`；
     - 再次确认引用为 0 后删除孤儿 `album_artist` 与 `album`：
       ```sql
       DELETE FROM album_artist WHERE album_id IN (...)
       DELETE FROM album WHERE id IN (...) AND NOT EXISTS (SELECT 1 FROM track WHERE album_id = album.id)
       ```
     - 同时可清理全库所有 0 曲目僵尸 `album`（`NOT EXISTS (SELECT 1 FROM track WHERE album_id = album.id)`，保留审计记录/合并日志）。
  5. **刷新搜索索引**：事务外调用 `POST /music/api/v1/search/index/rebuild`（在线生效，无需重启飞牛音乐）。

##### 3. 复用 `music-auto-refresh` 做漏刷与 FLAC 年份兜底
- 现有 `MusicFileWatcher` 按 `mtime + size` 定期巡检，天生能捕获飞牛原生监听的两个漏网场景：
  1. **3 秒防抖丢掉的第二次写入**（磁盘 `mtime` 比库新，但内容滞后）；
  2. **64 KiB 盲区跳过的同字节改标签**；
  3. **FLAC 只写了 `DATE` 未写 `YEAR` 导致原生重扫把 `track.year` 清空**。
- 巡检发现磁盘标签与库不一致时：
  - 文本/年份/歌词差异：直接走 `POST /track/metadata`（本次已修复 `album` 传参）+ 分片歌词库更新；
  - 若需要原生重新提取封面/新歌手，可在确认避开 3 秒窗口后通过安全方式触发单曲重扫，再由步骤 2 自动收口专辑，不留分裂与僵尸。

---

## 四、后续开发实施建议与约束备忘

1. **模块落位**（遵循 `AGENTS.md` 与 `test_architecture_guards.py`）：
   - 新建内部模块 `fntools/app/server/patches/_music/album_dedup.py`（只做只读检测、合并计划、短事务提交与搜索重建，单文件 <= 650 行，零第三方依赖）；
   - 在 `music_artist_enhancer.py` 暴露预览（dry-run）与执行接口，在 `music_auto_refresh.py` 末尾按需触发；
   - 测试合并进 `fntools/tests/test_music_suite.py` 与 `test_invariants_formal.py`（禁止新建版本号/批次命名测试文件）。
2. **安全与并发约束**：
   - 全程遵守全局锁序 `OPERATIONS -> _music_write_lock -> STATE`；
   - 文件 `ffprobe` 读取、HTTP 调 `/search/index/rebuild` 必须在 SQLite 事务外完成，避免飞牛音乐报 `database is locked`；
   - 合并前输出 dry-run 预览清单并记录合并日志（保留旧 `album_id -> keep_id` 与旧 `release_date` 映射），任何异常回滚事务。
3. **测试验收要点**：
   - 验证合并前后 `play_history`、`favorite_track`、`playlist_track`、`user_track_lyric_preference`、`user_track_lyric_offset` 行数与关联 `track_id` 100% 不变；
   - 验证同专分裂（`NULL` + `'2020'` + `'2020-07-22'`）合并后仅剩 1 张专辑、0 条僵尸行、封面不丢失。
