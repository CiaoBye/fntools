# FnTools 领域判断与外部系统实测约束

本文件仅保留自动化检查与代码本身难以直接表达的外部系统实测约束与产品边界（分层、无循环、单源实现、单文件与模块总行数棘轮、禁止按版本/审计批次新建测试文件、零第三方依赖、锁序、锁内禁外网下载、无内联样式与测试登记均由 `fntools/tests/test_architecture_guards.py` 与 `core/locking.py` 自动强校验）。

## 外部系统实测边界（fnOS / 飞牛影视 / 飞牛音乐）
- **飞牛影视 API 契约方向相反**：`/image/temp/upload` 的 `image_type` 必须用**单数**（`poster`/`backdrop`/`logo`）；`getFromCloud` 与 `saveEditDetail` 图片字段必须用**复数**（`posters`/`backdrops`/`logos`）并同步写 `*_locked: true`。`saveEditDetail` 必须回传读取到的原始白名单元数据字段，不得提交最小载荷覆盖原有元数据；原生 `getFromCloud` 不接受语言过滤参数。
- **飞牛音乐存储与数据库**：歌手封面可能跨多存储卷（`/vol*/@appmeta/trim.music/cover/artist/`），不得硬编码 `/vol1`；写 `music.db` 必须在事务外完成文件 I/O，仅在极短 `BEGIN IMMEDIATE` 窗口内执行 SQL，避免飞牛音乐扫描报 `database is locked`。
- **fnOS 升级/卸载回调时序**：UI 升级也会依次触发卸载回调且可能携带 `TRIM_APP_STATUS=UNINSTALL`，卸载自动回滚必须经延迟判定确认未重新安装再执行；修改任何系统文件必须经 `PatchContext` / `core/backup.py`（不得裸写），且停用海报同步不自动还原远端图片。
- **零构建部署边界**：前端无构建链，`app/ui/` 修改须经 `tools/deploy.sh` 重新打包安装后才在 NAS 生效；发版时仅需更新 `CHANGELOG.md`、`manifest` 与 `core/env.py` 版本号并由 `sync_wizard_changelog.py` 同步向导。

## 测试组织与性能防回归约定
- **测试落位三选一**：常规业务回归进对应领域套件（`test_*_suite.py` / `test_core_backup_store.py` / `test_server_http_auth.py`），输入边界与历史缺陷防复发进 `test_bug_properties.py`（属性测试），状态机与安全不变量进 `test_invariants_formal.py`；公共测试夹具统一复用 `tests/_helpers.py`，只测外部契约与状态结果，不锁死源码内部变量名或排版。
- **核心热路径基准**：改动图标索引、影视匹配、备份索引、存储缓存或图像转码时，独立运行 `python3 tools/benchmark.py` 确认无明显性能回退。

## 本地验证（在 `fntools/` 目录下运行）
```bash
python3 tools/test_local.py
python3 tests/test_architecture_guards.py
bash tests/test_lifecycle.sh
node tests/docker_web_patch_check.cjs
python3 tools/benchmark.py
```
