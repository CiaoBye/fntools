# 调研：把弹幕转成字幕，让飞牛播放器 App 也能显示

日期：2026-10-27　环境：fnOS 1.2.0800、飞牛影视 0.9.8-1、FnTools 0.7.3

## 背景
网页端弹幕（补丁 `danmaku`）已在 Safari + Lucky HTTPS 域名下实测可用；飞牛播放器 App 不加载网页脚本，没有弹幕。
思路：把弹幕转成 ASS 外挂字幕，走飞牛影视自带的「添加字幕」，让原生 App 当字幕渲染。

## 已确认（实机 / 前端源码）
| 项 | 结论 |
|---|---|
| 字幕接口 | 影视前端定义了 `POST /subtitle/upload/:media_guid`、`GET /subtitle/dl/:guid`、`DELETE /subtitle/del`、`PUT /subtitle/mark`、`POST /subtitle/search|download|predownload`；`/stream/list/:guid` 列出条目的流（含字幕）。「添加 NAS 字幕文件」对应 `/subtitle/upload`（无 guid）的变体，参数未核实 |
| 支持的外挂格式 | 前端白名单：`srt / sub / ssa / ass / vtt / sup`（上传校验 `R9`）；格式枚举 `srt/vtt/ass/ssa` |
| 网页端 ASS 渲染 | JASSUB（libass 的 wasm 版），字体用自带的 `font/GoNotoCurrent.woff2`（含中日韩），未设置 `dropAllAnimations`，所以 `\move` 等动画可用 |
| 数据库 | `media_stream` 表（`is_external`、`filepath`、`origin_filename`、`uploader`、`source`…）；当前库里 **0 条外挂字幕**，还没有外挂字幕落盘位置的样本 |
| NAS 工具 | `/usr/bin/ffmpeg`、`ffprobe` 可用（可抽取内嵌文本字幕） |

## 转换原型（`scripts/danmaku2ass_lite.py`）
- 输入弹弹play comment，输出 ASS：滚动弹幕 `\move` 右→左，顶部 / 底部 `\an8 / \an2` 固定，颜色 `\c`。
- 轨道分配 + 密度上限（每秒最多 8 条）。用嫁金钗第 1 集实测：16743 条 → 10997 条，ASS 约 1MB，同屏最多 59 条。
- 本机 ffmpeg 没带 libass，没能渲染成图验证；真实渲染需在影视网页（JASSUB）或 App 上看。

## 未知，需要实测
1. **App 的字幕渲染能力**：是完整 libass（`\move` 动画可用）、只支持定位不支持动画，还是把 ASS 拍扁成纯文本。三种结果决定方案能不能做。
   → 用 `docs/danmaku-subtitle-probe.ass`：在任意一集「添加 → 添加电脑字幕文件」，网页和 App 各播放前 40 秒，对照 7 个带编号的测试项。
2. **外挂字幕的存储位置与接口参数**：上传后文件落在哪、`/subtitle/upload` 的表单字段，要么抓前端请求，要么在测试条目上试一次。
3. **同屏能否有两条字幕轨**：影视网页的字幕选择是单选；App 未知。若只能选一条，开弹幕就会关掉原字幕。

## 主要限制（即使 App 渲染没问题）
- **弹幕会顶掉原字幕**：只能选一条字幕轨时，需要把弹幕合并进字幕再上传。外挂 / 内嵌的文本字幕（srt/ass）可用 ffmpeg 抽出后合并；内嵌图形字幕（PGS/DVD，库里约 5000 条）无法合并。
- **不是动态开关**：弹幕在字幕列表里是一条轨道，切换字幕才能开关；密度、字号、速度在生成时固定。
- **要预先生成并上传**：需要按剧集匹配御坂、批量生成 ASS 并上传（或写到视频同目录），占用御坂调用额度，新弹幕不会自动更新。
- 视频版本与弹幕时间轴不一致时需要偏移，现有网页版同样存在。

## 实测结果
用户用 `danmaku-subtitle-probe.ass` 在网页和 App 测试后反馈「不行」（未提供逐项现象），方案**暂时搁置**。如以后要重启，需先拿到 7 个测试项各自的现象，判断 App 是否支持定位 / 动画。

## 下一步（原计划，已搁置）
1. 你用 `docs/danmaku-subtitle-probe.ass` 在网页和 App 各测一次，告诉我 7 个测试项的现象；
2. 根据结果决定：App 支持动画 → 做「生成 + 上传」补丁；只支持静态 → 做静态版（顶部 / 底部固定）；拍扁成纯文本 → 放弃。
