# 飞牛工具箱（FnTools）

为飞牛 fnOS 打造的可扩展、**可回滚**的系统补丁框架。每个痛点 = 一个独立补丁，按需启用，随时一键还原。

> 设计目标：让「改系统」变得**安全、可验证、可撤销**。架构约束由 [test_architecture_guards.py](fntools/tests/test_architecture_guards.py) 自动守卫，外部系统实测边界见 [AGENTS.md](AGENTS.md)。

## 核心能力

- **补丁化与干跑（dry-run）**：12 个独立补丁按需启停，执行前预演计划改动。
- **内容寻址自动备份与漂移保护**：写前快照 + SHA-256 去重；若文件被外部或系统升级改过，默认跳过不盲覆（需 `--force` 强制），卸载自动延迟判定并回滚。
- **默认管理员令牌鉴权（fail-closed）**：`admin_token`（`0600`）+ HMAC 会话 + 撤销表；支持 `fntools config --set require_admin_token=false` 切至受限可信内网模式。

## 内置补丁

| 分组 | 补丁 ID | 能力简介 |
|---|---|---|
| 影视 | `emby-poster-sync` | Emby 海报/背景/Logo 实时 Webhook + 轮询同步至飞牛影视 |
| 影视 | `library-cover-sync` | Emby 媒体库封面同步至飞牛影视自定义封面 |
| 影视 | `poster-search-all-langs` | 飞牛影视封面弹窗三源切换（飞牛原生 / TMDB 全语言 / Fanart） |
| 影视 | `hide-no-avatar-actors` | 隐藏影视详情页无头像演职人员（含占位图识别） |
| 音乐 | `music-artist-cover` / `music-metadata-sync` / `music-auto-refresh` / `music-artist-align` | 歌手本地/在线换封面、曲目年份与本地歌词安全刷新、文件变更自动刷新、合唱客串歌手列表净化（可逐行回滚） |
| 图标 | `docker-icon-manager` / `compose-icons` / `fnos-app-icons` | 四标签统一图标工作台：14,072 内置图标 + 容器自动探测（LABEL/Web/Archive）+ 只读 `mount --bind` 零写入 `/usr/trim/www` |

## 安装与使用

1. 前往 [GitHub Releases](https://github.com/CiaoBye/fntools/releases/latest) 下载 `fntools.fpk`
2. 飞牛 **应用中心 → 左下角「手动安装」** 选择该文件（声明 `install_type = root`）
3. 访问 `http://<NAS_IP>:18080`（或在终端查看 `<数据目录>/admin_token` 登录）

### 常用命令

```bash
fntools doctor                      # 环境/依赖/连通性/补丁状态自检
fntools status / list               # 查看环境与补丁状态
fntools enable <id> [--dry-run]     # 启用或预演补丁
fntools disable <id>                # 停用并回滚
fntools backups / rollback <id>     # 查看或回滚指定备份
fntools rollback-all [--force]      # 一键回滚全部补丁
fntools config --set key=value      # 修改配置
fntools logs --type audit -n 100    # 查看审计日志
fntools music-diagnose [--json]     # 音乐补丁环境体检
```

## 开发、测试与部署

```bash
# 从 fntools/ 目录运行本地全套验证（含领域套件、属性测试、形式化不变量与架构守卫）
python3 tools/test_local.py
python3 tests/test_architecture_guards.py
bash tests/test_lifecycle.sh
node tests/docker_web_patch_check.cjs
python3 tools/benchmark.py             # 核心热路径性能基准

# 同步 CHANGELOG → 向导并部署打包
python3 tools/sync_wizard_changelog.py --check
bash tools/deploy.sh --verify          # 构建并校验 .fpk
bash tools/deploy.sh --install         # 自动在 NAS 上原地升级并验证
```

> 变更日志见 [CHANGELOG.md](CHANGELOG.md)。Images provided by [TMDB](https://www.themoviedb.org/). This product uses the TMDB API but is not endorsed or certified by TMDB.
