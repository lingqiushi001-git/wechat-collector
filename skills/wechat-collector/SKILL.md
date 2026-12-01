---
name: wechat-collector
description: 管理微信公众号 RSS 或 Atom 订阅、归档正文、导入旧台账和检查同步结果。用户提到公众号归档、公众号同步、RSS 订阅或旧台账迁移时使用。
---

# 微信公众号采集

按插件内的[安全守则](../../rules/AGENTS.md)处理订阅和归档。使用进程退出码与 JSON 结果判断命令是否成功。

## L0 零安装运行

优先使用 `PATH` 中的 `wechat-collector`。没有全局命令时，用 Python 3.9 或更高版本运行随插件分发的源码。`<plugin_dir>` 是包含 `src/` 的插件根目录，从 `SKILL.md` 所在目录上溯两级。替换占位符后运行，其他子命令沿用同一个入口。

macOS 和 Linux

```bash
PYTHONPATH="<plugin_dir>/src" python3 -m wechat_collector doctor --json
```

Windows PowerShell

```powershell
$env:PYTHONPATH = '<plugin_dir>\src'
python -m wechat_collector doctor --json
```

### 首次使用

1. **检查配置。** 运行 `wechat-collector doctor --json`，查看当前配置（profile）、目录权限、写锁和 `metrics.sources_enabled`。有诊断错误时，先处理对应问题。`doctor` 会检查目录是否可用。通过本机配置目录下 `profiles/<profile>/config.json` 或 `config.yaml` 是否存在判断是否已初始化，无需打开配置文件。配置根目录的查找顺序见[项目说明](../../README.md#配置)。如未初始化或没有启用的订阅，只询问尚缺的归档目录、订阅名称及 RSS 或 Atom URL。已有的配置直接复用。
2. **配置并预演。** 未初始化时运行 `wechat-collector --data-dir "<归档目录>" init --json`。需新增订阅时运行 `wechat-collector subscribe add "<名称>" "<订阅 URL>" --json`。运行 `wechat-collector sync --dry-run --json`，展示预计新增条目、输出路径和告警。用户确认后运行 `wechat-collector sync --json`。如果预演指定了 `--limit`，正式同步使用相同的限制。操作同一配置时沿用相同的 `--profile <名称>` 和 `--home <本机配置根目录>`（若有指定）。

### 管理已有归档

- `wechat-collector subscribe list --json` 查看订阅。
- `wechat-collector subscribe remove "<名称>" --json` 移除订阅。
- `wechat-collector import-legacy --json` 导入旧台账。迁移时先按安全守则确认导入范围，完成导入后再预演同步。
- `wechat-collector report --json` 查看归档状态和订阅进度。

出现 `WINDOW_GAP_SUSPECTED` 时，报告新旧窗口日期，供用户核对覆盖范围。

## L1 可选定时任务

用户选择启用定时同步后，从插件根目录运行对应安装器。沿用已完成预演的本机配置和归档目录。

- macOS 使用 `bash scripts/install.sh --register-launchd`，每日 09:00 运行。非默认配置用 `--profile <名称>` 指定。
- Windows 使用 `.\scripts\install.cmd -RegisterTask -TaskTime 09:00`，在用户登录期间运行。非默认配置用 `-Profile <名称>` 指定。
- Linux 的 `bash scripts/install.sh` 安装独立命令。需要定时运行时，由本机调度器调用 `wechat-collector sync --json`。

## 退出码

| 退出码 | 状态 | 处理 |
| --- | --- | --- |
| 0 | `ok` / `no_change` | 成功或无变化，汇报条目和告警 |
| 10 | `auth_required` | 需要认证，由用户在授权渠道恢复，停止自动重试 |
| 20 | `rate_limited` | 访问限频，遵循返回的冷却时间 |
| 30 | `blocked` | 操作受阻，查看 `code` 并核对锁、状态或订阅源 |
| 40 | `partial` | 部分成功，汇报成功项和失败项。预演时依据 `planned` 标记说明计划写入内容 |
| 50 | `invalid` | 参数、配置或环境无效，查看诊断后纠正 |
