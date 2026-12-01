# 微信公众号采集器

采集 RSS 2.0 和 Atom 1.0，按文章链接去重，将正文与台账归档为 Markdown。运行环境需要 Python 3.9 或更高版本，运行时仅使用标准库。

## 使用

用 Claude Code 加载当前目录时，运行 `claude --plugin-dir .`，在会话中调用 `/wechat-collector:wechat-collector`。首次使用、零安装入口和定时任务见 [Skill 说明](skills/wechat-collector/SKILL.md)。

在源码目录直接运行 `PYTHONPATH=src python3 -B -m wechat_collector`。安装后的入口为 `wechat-collector`。

```bash
wechat-collector --data-dir "<交付目录>" init --json
wechat-collector doctor --json
wechat-collector subscribe add "示例公众号" "https://example.test/feed" --json
wechat-collector subscribe list --json
wechat-collector sync --dry-run --json
wechat-collector sync --limit 20 --json
wechat-collector report --json
```

将示例 URL 换成自己有权访问的订阅。已有 `公众号收藏记录.md` 时，先运行 `wechat-collector import-legacy --json` 导入索引。导入保留旧文档路径及文件内容。交付目录可通过 `init` 在首次初始化时指定。多个 profile 使用各自独立的交付目录。若一个交付目录通过云盘跨设备同步，只在一台设备上运行写入任务。

`--limit` 应用于按发布时间倒序排列的待归档条目。相同时间按文章标识排序，未知日期排在末尾。默认值 `0` 表示不限。`--dry-run` 输出 `planned` 标记，可验证订阅及预计归档路径。

## 配置

默认 profile 为 `default`，可用 `--profile` 选择，用 `--home` 覆盖本机配置根。Windows 优先使用 `%LOCALAPPDATA%\wechat-collector`，回退到用户目录下的 `.wechat-collector`。macOS 和 Linux 优先使用 `$XDG_CONFIG_HOME/wechat-collector`，回退到 `~/.config/wechat-collector`。

每个 profile 在 `profiles/<profile>/` 下保存 `config.json`、`state.json`、阶段日志和锁。交付目录默认使用 profile 内的 `data/`。配置优先级从高到低为命令行、环境变量、profile 配置和内置默认值。没有 JSON 配置时读取手动提供的简单 YAML，支持两空格缩进的映射和标量。包括订阅管理在内的配置写入统一使用 JSON。

| 配置 | 对应环境变量 | 默认值 |
| --- | --- | --- |
| `data_dir` | `WECHAT_COLLECTOR_DATA_DIR` | profile 下的 `data/` |
| `timezone` | `WECHAT_COLLECTOR_TIMEZONE` | `Asia/Shanghai` |
| `network.proxy_mode` | `WECHAT_COLLECTOR_NETWORK_PROXY_MODE` | `direct` |
| `network.proxy_url` | `WECHAT_COLLECTOR_NETWORK_PROXY_URL` | 空 |
| `network.timeout_sec` | `WECHAT_COLLECTOR_NETWORK_TIMEOUT_SEC` | 10 |
| `network.total_budget_sec` | `WECHAT_COLLECTOR_NETWORK_TOTAL_BUDGET_SEC` | 30 |
| `network.max_retries` | `WECHAT_COLLECTOR_NETWORK_MAX_RETRIES` | 2 |
| `assets.download_images` | `WECHAT_COLLECTOR_ASSETS_DOWNLOAD_IMAGES` | `false` |
| `feeds` | `WECHAT_COLLECTOR_FEEDS` | `{}` |

`WECHAT_COLLECTOR_HOME` 和 `WECHAT_COLLECTOR_PROFILE` 可设置本机配置根和当前 profile。`feeds` 环境变量采用 JSON 对象，键为订阅名称，值为含 `url` 和 `enabled` 的对象。代理模式可选 `direct`、`system` 和 `custom`。当前版本保留图片链接，开启图片下载配置会产生告警。请将含认证参数的订阅 URL 保存在本机私有配置中。

## 自动化与恢复

`--json` 的标准输出为单个 `collector/v1` 对象。契约文件在 `contracts/collector/v1/`。

| 退出码 | 状态 |
| --- | --- |
| 0 | `ok` / `no_change` |
| 10 | `auth_required` |
| 20 | `rate_limited` |
| 30 | `blocked` |
| 40 | `partial` |
| 50 | `invalid` |

全部源均认证失败时返回 10，全部源均限频时返回 20，无可用源且失败原因混合或为其他原因时返回 30。全源失败不会覆写台账。有可提交结果且存在其他失败单元时返回 40。

采集器在本机记录待提交文章及正文摘要，然后依次原子写入正文、提交状态、重建台账。中断后重跑同步会校验并接续已写完的正文。台账提交失败后，下一次成功拉源时会用已提交状态重建台账。`WINDOW_GAP_SUSPECTED` 提示本次和前次窗口可能有未抓取的条目。

## 安装与测试

- macOS/Linux 运行 `bash scripts/install.sh`。使用 `--register-launchd` 可在 macOS 为当前用户注册每日 09:00 的任务。
- Windows 运行 `scripts\install.cmd`。使用 `-RegisterTask -TaskTime 09:00` 可注册当前用户登录期间运行的隐藏任务。
- 两个安装器均安装在本机用户目录，安装后运行 `doctor --json`。离线安装使用预构建的 `wechat-collector` wheel，分别通过 `--offline-wheel-dir` 或 `-OfflineWheelDir` 指定所在目录。源码构建通过 setuptools 完成。

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
bash -n scripts/install.sh
```

离线同步测试注入模拟 HTTP 响应。旧归档测试优先使用同级 `交付物/` 的临时副本，缺少该目录时生成本地样本。两种输入均核对原台账、20 篇正文及 84 个代理图片引用。
