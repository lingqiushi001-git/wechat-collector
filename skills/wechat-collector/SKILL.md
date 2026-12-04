---
name: wechat-collector
description: 管理微信公众号 RSS 或 Atom 订阅、归档正文、导入或重建台账和检查同步结果。用户提到公众号归档、公众号同步、RSS 订阅或旧台账迁移时使用。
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

接入已有或自建订阅时，使用服务提供的 RSS 或 Atom 地址。服务与采集器在同一台机器时可使用 `http://127.0.0.1:<端口>/<订阅路径>`，本机访问要求 `network.allow_private_network` 为 `true`。已有 profile 仅在尚未保存归档目录且没有归档状态时可补设目录。若返回绑定错误，沿用原目录或新建 profile。订阅接入和配置示例见[项目说明](../../README.md#如何获取公众号-rss-源)。

### 管理已有归档

- `wechat-collector subscribe list --json` 查看订阅。
- `wechat-collector subscribe remove "<名称>" --json` 移除订阅。
- `wechat-collector import-legacy --json` 导入旧台账。迁移时先按安全守则确认导入范围，完成导入后再预演同步。
- `wechat-collector report --json` 查看归档状态和订阅进度。
- `wechat-collector rebuild-ledger --json` 从已有的 `state.json` 离线重建台账。运行前说明现有台账会按已提交状态重新生成，并按用户授权执行。

用户需要把图片和正文一起归档时，按图片本地化配置说明启用 `assets.download_images`。用 `doctor --json` 查看 `metrics.assets` 中生效的图片配置，`metrics.download_images` 仍可查看开关。同步结果出现 `IMAGE_DOWNLOAD_FALLBACK` 时，报告保留原链接的图片数量和原因。归档目录有 OneDrive 占位文件时，先等待本机下载完成再重试。[图片本地化配置说明](../../README.md#图片本地化配置说明) · [常见问题与排障](../../README.md#常见问题与排障)

出现 `WINDOW_GAP_SUSPECTED` 时，报告新旧窗口日期，供用户核对覆盖范围。

### 图片下载与存量补图

| 配置 | 默认值与范围 |
| --- | --- |
| `assets.download_images` | `false` |
| `assets.image_workers` | 4 路，整数，范围 1–8 |
| `assets.image_budget_sec` | 单篇 60 秒，范围 1–600 秒 |
| `assets.image_run_budget_sec` | 单次同步共用 300 秒，范围 1–3600 秒 |
| `assets.image_host_failure_limit` | 2 次，整数，范围 1–10 |
| `assets.image_max_retries` | 0 次，整数，范围 0–10 |

各项可通过 `WECHAT_COLLECTOR_ASSETS_*` 环境变量覆盖，例如 `WECHAT_COLLECTOR_ASSETS_IMAGE_MAX_RETRIES`。图片默认失败后直接保留原链接，重试配置独立于订阅。图片文件名按正文出现位置从 1 开始编号，下载失败的位置留空号。正文升级遇到同名但内容不同的图片时，会另存以保留旧版引用。同一来源可以用满配置的并发数。熔断按来源（origin，即协议、主机和端口）计数，触发后跳过该来源在本次同步的新请求。运行预算用尽后，后续文章直接保留原图链接。

补图前启用 `assets.download_images`，否则返回退出码 50 和 `DOWNLOAD_IMAGES_DISABLED`。运行 `wechat-collector sync --refresh-images --limit 20 --dry-run --json`，查看 `artifacts` 与 `metrics.images_refreshed`。预演不写入文件或请求图片。用户确认后，以相同参数去掉 `--dry-run` 运行。新归档和正文升级优先占用额度，余量用于本地存量文章，旧文章即使已离开订阅窗口也可补图。正式执行时报告实际补图的文章数，文件名、路径和正文质量保持不变。

| 图片降级原因码 | 含义 |
| --- | --- |
| `IMAGE_TYPE_UNSUPPORTED` | 缺少图片媒体类型和可识别的扩展名 |
| `IMAGE_TOO_LARGE` | 图片超过 10 MB |
| `IMAGE_INCOMPLETE` | 内容为空或长度与响应声明不符 |
| `IMAGE_BUDGET_EXCEEDED` | 单篇或本次同步的图片下载预算耗尽 |
| `IMAGE_HOST_CIRCUIT_OPEN` | 当前来源已触发熔断 |
| `CONNECTION_ERROR` | 连接、请求超时或读取响应时发生网络错误 |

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
