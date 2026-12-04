# 微信公众号采集器

采集 RSS 2.0 和 Atom 1.0，按文章链接去重，将正文与台账归档为 Markdown。运行环境需要 Python 3.9 或更高版本，运行时仅使用标准库。

## 使用

用 Claude Code 加载当前目录时，运行 `claude --plugin-dir .`，在会话中调用 `/wechat-collector:wechat-collector`。首次使用、零安装入口和定时任务见 [Skill 说明](skills/wechat-collector/SKILL.md)。

在源码目录直接运行 `PYTHONPATH=src python3 -B -m wechat_collector`。安装后的入口为 `wechat-collector`。

```bash
wechat-collector --version
wechat-collector --data-dir "<交付目录>" init --json
wechat-collector doctor --json
wechat-collector subscribe add "示例公众号" "https://example.test/feed" --json
wechat-collector subscribe list --json
wechat-collector sync --dry-run --json
wechat-collector sync --limit 20 --json
wechat-collector report --json
```

将示例 URL 换成自己有权访问的订阅。已有 `公众号收藏记录.md` 时，先运行 `wechat-collector import-legacy --json` 导入索引。导入保留旧文档路径及文件内容。多个 profile 使用各自独立的交付目录。若一个交付目录通过云盘跨设备同步，只在一台设备上运行写入任务。

`--limit` 应用于按发布时间倒序排列的待归档条目。相同时间按文章标识排序，未知日期排在末尾。默认值 `0` 表示不限。`--dry-run` 输出 `planned` 标记，可验证订阅及预计归档路径。

## 如何获取公众号 RSS 源

只归档自己有权访问和保存的内容，遵守公众号、订阅提供方与服务所在平台的使用规则。遇到登录、验证码或访问限制时，通过服务的授权流程处理。

1. **接入已有源。** 从公众号运营方、团队内部服务或有权使用的订阅服务取得 RSS 2.0 或 Atom 1.0 的 HTTP(S) 地址。使用服务提供的订阅地址，确认它返回 RSS 或 Atom XML。
2. **接入自建源。** 让自己的订阅服务输出 RSS 或 Atom，并将它提供的地址加入采集器。例如，服务与采集器运行在同一台机器时可用 `http://127.0.0.1:8080/feed`，按实际端口和路径调整。`network.allow_private_network` 默认为 `true`，代理模式 `direct` 可直接访问本机服务。
3. **验证订阅。** 运行 `wechat-collector subscribe add "<公众号名称>" "<订阅地址>" --json`，再运行 `wechat-collector sync --dry-run --json` 查看抓取结果和预计归档的文章。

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
| `network.allow_private_network` | `WECHAT_COLLECTOR_NETWORK_ALLOW_PRIVATE_NETWORK` | `true` |
| `assets.download_images` | `WECHAT_COLLECTOR_ASSETS_DOWNLOAD_IMAGES` | `false` |
| `assets.image_workers` | `WECHAT_COLLECTOR_ASSETS_IMAGE_WORKERS` | 4，整数，范围 1–8 |
| `assets.image_budget_sec` | `WECHAT_COLLECTOR_ASSETS_IMAGE_BUDGET_SEC` | 60 秒，范围 1–600 秒 |
| `assets.image_run_budget_sec` | `WECHAT_COLLECTOR_ASSETS_IMAGE_RUN_BUDGET_SEC` | 300 秒，范围 1–3600 秒 |
| `assets.image_host_failure_limit` | `WECHAT_COLLECTOR_ASSETS_IMAGE_HOST_FAILURE_LIMIT` | 2 次，整数，范围 1–10 |
| `assets.image_max_retries` | `WECHAT_COLLECTOR_ASSETS_IMAGE_MAX_RETRIES` | 0 次，整数，范围 0–10 |
| `feeds` | `WECHAT_COLLECTOR_FEEDS` | `{}` |

`WECHAT_COLLECTOR_HOME` 和 `WECHAT_COLLECTOR_PROFILE` 可设置本机配置根和当前 profile。`feeds` 环境变量采用 JSON 对象，键为订阅名称，值为含 `url` 和 `enabled` 的对象。代理模式可选 `direct`、`system` 和 `custom`。请将含认证参数的订阅 URL 保存在本机私有配置中。

将 `network.allow_private_network` 设为 `false` 后，订阅与图片请求会检查初始目标和每次重定向，拒绝回环、私有网段、链路本地地址等非公网地址。直连模式会使用本机已校验的地址建立连接。代理模式会先通过本机解析校验目标，再由配置的代理建立连接，代理需采用相同的网络访问规则。所有 HTTP 请求最多跟随 5 次重定向。

### 图片本地化配置说明

默认保留原图链接。要为本次及后续归档的正文下载图片，将下面的 `assets` 配置合并到当前 profile 的 `config.json`，也可设置 `WECHAT_COLLECTOR_ASSETS_DOWNLOAD_IMAGES=true`。

```json
{
  "assets": {
    "download_images": true
  }
}
```

同步会将图片保存为 `assets/images/<文章标识>/<序号>.<扩展名>`，正文用相对路径引用。图片文件名按正文出现位置从 1 开始编号，下载失败的位置留空号。正文升级遇到同名但内容不同的图片时，会另存以保留旧版引用。图片与订阅共用代理、超时和网络策略，单张上限为 10 MB，仅接受图片媒体类型或常见图片扩展名。图片重试由 `assets.image_max_retries` 独立控制，默认失败后直接保留原链接。`doctor --json` 在 `metrics.assets` 中显示生效的图片配置，并继续输出 `metrics.download_images`。

默认使用 4 路图片并发，同一来源也可以用满 4 路。单篇文章最多等待 60 秒，单次同步的图片下载共用 300 秒预算。运行预算耗尽后，后续文章直接保留原图链接。熔断按来源（origin，即协议、主机和端口）计数。连续达到配置的连接失败次数后，本次同步跳过该来源的新请求。同一主机的不同端口独立计数。

#### 为既有文章补图

启用 `assets.download_images` 后，先预演，再使用同样的范围执行。未启用时，命令以退出码 50 返回 `DOWNLOAD_IMAGES_DISABLED`。

```bash
wechat-collector sync --refresh-images --limit 20 --dry-run --json
wechat-collector sync --refresh-images --limit 20 --json
```

新归档和正文升级先占用 `--limit`，剩余额度按发布时间从新到旧扫描本地正文中的行内 Markdown 图片。即使未启用订阅、订阅窗口为空，或旧文章已经滑出窗口，也可补图。预演列出计划修改的 `artifacts`，并在 `metrics.images_refreshed` 中给出计划篇数，整个预演不写文件、不请求图片。正式执行时，该指标统计实际改写链接的篇数，原文件路径、文件名和正文质量保持不变。

#### 图片降级原因

图片下载失败时，正文保留原链接。同步在 `warnings` 中按文章给出 `IMAGE_DOWNLOAD_FALLBACK`、图片计数和原因。

| 原因码 | 含义 |
| --- | --- |
| `IMAGE_TYPE_UNSUPPORTED` | 响应缺少图片媒体类型和可识别的图片扩展名 |
| `IMAGE_TOO_LARGE` | 图片超过 10 MB |
| `IMAGE_INCOMPLETE` | 图片内容为空，或与响应声明的长度不符 |
| `IMAGE_BUDGET_EXCEEDED` | 单篇或本次同步的图片下载预算耗尽 |
| `IMAGE_HOST_CIRCUIT_OPEN` | 当前来源已触发熔断，本次同步跳过新请求 |
| `CONNECTION_ERROR` | 连接、请求超时或读取响应时发生网络错误 |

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

## 常见问题与排障

- **OneDrive 文件只有占位符。** 在 Windows 的文件资源管理器或 macOS 的访达中，将归档目录及需要读取的内容设为「始终保留在此设备上」。等待文件下载完成后，重新运行 `wechat-collector doctor --json`，再预演或重试原操作。[Windows 文件随选](https://support.microsoft.com/zh-cn/onedrive/save-disk-space-with-onedrive-files-on-demand-for-windows) · [macOS 文件随选](https://support.microsoft.com/zh-cn/onedrive/save-disk-space-with-onedrive-files-on-demand-for-mac)
- **初始化后需要补设交付目录。** 运行 `wechat-collector --data-dir "<交付目录>" init --json`。已有配置中尚未保存目录且没有 `state.json` 时会补写。指定已保存的同一目录会返回 `no_change`。已有不同目录或已有归档状态时，重新绑定会返回退出码 50，可沿用原目录或为新目录创建独立 profile。
- **台账丢失、过期或写入中断。** 运行 `wechat-collector rebuild-ledger --json`，用已有的 `state.json` 重新生成并替换 `公众号收藏记录.md`。该命令离线运行。只有旧台账且尚无状态时，先执行 `import-legacy`。
- **本机订阅源抓取失败。** 检查订阅服务是否启动，以及 `127.0.0.1` 的端口和路径是否正确。若诊断为 `PRIVATE_NETWORK_BLOCKED`，检查当前 profile 或环境变量是否关闭了私有网络访问。

## 安装与测试

- macOS/Linux 运行 `bash scripts/install.sh`。使用 `--register-launchd` 可在 macOS 为当前用户注册每日 09:00 的任务。
- Windows 运行 `scripts\install.cmd`。使用 `-RegisterTask -TaskTime 09:00` 可注册当前用户登录期间运行的隐藏任务。
- 两个安装器均安装在本机用户目录，安装后运行 `doctor --json`。离线安装使用预构建的 `wechat-collector` wheel，分别通过 `--offline-wheel-dir` 或 `-OfflineWheelDir` 指定所在目录。源码构建通过 setuptools 完成。

```bash
python3 -B -m compileall -q src tests
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
bash -n scripts/install.sh
```

同步测试使用模拟响应和本地 HTTP 夹具。旧归档测试优先使用同级 `交付物/` 的临时副本，缺少该目录时生成本地样本。两种输入均核对原台账、20 篇正文及 84 个代理图片引用。
