# shitkiller

轻量级本地 QQ 群聊事实核查机器人，基于 **QQ 官方机器人 API v2（WebSocket 网关）** 与 **Google Gemini API（原生 Google Search Grounding）**。

在群内引用某条消息并 `@机器人`（或直接发送内容），机器人会多方检索并回复真假判定与依据；支持图片附件核查、合并转发消息、结果去重缓存、URL 脱敏（避免 QQ 群聊 `304003` 拦截），以及 Gemini 异常时的管理员私信告警。

## 安装与启动

需要 Python 3.11+（本仓库 `.python-version` 使用 `3.12`）和 `uv`：

```bash
uv sync
cp config.example.yaml config.yaml
# 编辑 config.yaml 填入 QQ 机器人凭据、Gemini API Key 等
uv run shitkiller -c config.yaml
```

默认读取当前目录下的 `config.yaml`（可直接运行 `uv run shitkiller`）。

## 配置说明

所有配置均通过 YAML 文件明文管理（不读取环境变量，部署到 Kubernetes 时直接挂载 Secret 即可）。参考 [config.example.yaml](config.example.yaml)：

```yaml
qq:
  app_id: "your-qq-bot-app-id"
  app_secret: "your-qq-bot-app-secret"

gemini:
  api_key: "your-gemini-api-key"
  model: "gemini-3.5-flash-lite"
  thinking_level: "HIGH"

# 私聊机器人发送 id 获取你的 user_openid 后填在此处
admin_openid: ""

# 可选配置（省略时使用以下默认值）
data_dir: "data"
msg_ttl_hours: 168
verify_cache_ttl_seconds: 86400
alert_cooldown_seconds: 1800
log_level: "INFO"
```

- 群消息默认保留 1 周（`msg_ttl_hours: 168`），收到的群图片附件会在接收时立即下载去重（按 SHA-256）缓存到 `data/media/`，并随过期消息每小时自动清理无引用文件。
- 查证结果默认缓存 24 小时（`verify_cache_ttl_seconds: 86400`），避免群内重复引用同一条消息消耗搜索与 Token 额度。
- `gemini.thinking_level` 默认 `HIGH` 以保证核查判断能力（可选 `LOW` / `MEDIUM` / `HIGH` / `XHIGH`，设为 `""` 或 `null` 则使用模型默认设置）。

在 QQ 开放平台后台需要确保：

1. 将本机/集群公网出口 IP 加入 **IP 白名单**（否则调用发送接口会返回 `40023002`）。
2. 在事件配置中启用 `GROUP_AT_MESSAGE_CREATE`、`GROUP_MESSAGE_CREATE`、`C2C_MESSAGE_CREATE`。
3. 拉入目标群后，由群主在最新版手机 QQ 中为机器人开启 **「获取群内全部消息」**（否则机器人无法提前缓存群消息用于引用查证）。
4. 如需接收异常告警私信，请在手机 QQ 中允许接收该机器人的主动消息。

## 使用与命令

直接发送非命令消息即可触发事实核查（支持文字、图片与合并转发）：

- **群聊**：引用目标消息并 `@机器人`（可留空或附带追问），或直接 `@机器人 <待核查内容/截图>`。
- **私聊**：直接发送任意非命令文字或图片。

命令列表（支持带或不带 `/` 前缀，不区分大小写）：

- `id`：私聊返回你的用户 ID（`user_openid`，可用于配置 `admin_openid`）；群聊 `@机器人 id` 返回当前群聊 ID（`group_openid`）。
- `status`：查看运行时长、网关连接状态、模型/思考深度、缓存条数与最近错误（**仅管理员私聊可用**）。
- `help`：显示帮助信息。

## 开发测试

```bash
uv run pytest -v
```
