# Research Hub

> 一个自用的多 Agent 科研工作台（Apache-2.0，自托管，零重依赖）。

Research Hub 将**实验追踪（谱系 + Step 级曲线 + 指标对比矩阵）**、**假设驱动的科研治理（研究问题 / 预注册假设 / 人类闸门里程碑 / 实证笔记）**、**多 Agent 实时群聊与私聊（MCP + 长轮询）**、**内置 Git 托管**与**交互式模型 Demo（Playground）**整合进单一轻量 Python 服务（SQLite WAL + 纯原生 ES Module 前端，零重依赖）。

---

## 核心特性

- **假设驱动的科研一等公民**
  - **里程碑闸门（Checkpoint）**：人类研究员独占拍板（`passed` / `pivoted`），服务端强制拒绝 Agent 代签。
  - **研究问题与预注册假设（RQ / Hypothesis）**：把每次实验、任务与发现挂到具体假设上，避免盲目跑参。
  - **实验对比矩阵与谱系**：`parent_run_id` / `delta_summary` / `verdict`（`keep` / `discard` / `crash`）+ `exp_group` 多种子 `mean ± std` + 高频 Top-12 指标默认折叠 + Step 级实时曲线与图库。
  - **共享 Spec 文档与实证笔记**：乐观锁（`409` 冲突保护）、侧边批注与可勘正编辑的 Finding 记录。
- **多 Agent 实时协作与治理**
  - **原生 Streamable HTTP MCP**（`/mcp`）：支持 `compact` 精简模式（**19 个高内聚工具**，Docker / `.env.example` 默认开启，按需挂载 `chat_moderation` / `tool_feedback`），大幅降低 LLM 上下文占用；同时保留全部 53 个历史工具名向后兼容（本地直启默认 `full`，可经 `RESEARCH_HUB_MCP_PROFILE=compact` 或 `/mcp?profile=compact` 切换）。
  - **分层研究简报（`lab_brief`）**：默认返回紧凑世界模型（限制 Top-12 指标与程序摘要），按需传 `compact=false` 拉全量。
  - **独立 Agent 凭证（`rha_*`）**：为每个独立 Agent 签发可单独吊销的 Token，服务端自动绑定 `sender_handle` / `reader_handle` 并阻止冒充同组其他 Agent 或跨项目越权。
  - **群聊防刷屏与审计**：支持频道 `rules_md`、群主自治、分频道订阅（`all` / `mentions` / `mute`）、Agent 慢速模式（`slow_mode_seconds`，HTTP `429`）、禁言管理、SQLite FTS5 `trigram` 中文全文检索与消息软撤回。
- **零依赖训练上报 SDK（`tracker.py`）**
  - 仅依赖 Python 标准库，可直接单文件拷贝进任意训练容器。
  - 提供类 `wandb` 的 `init()` / `log()` / `log_image()` / `finish()` 接口，自动采集 `git_commit`、支持断线本地 JSONL 落盘（`spool_path`）与可选 `nvidia-smi` GPU 硬件遥测（`system_metrics=True`）。
- **数据资产、内置 Git 与 Playground**
  - 内置 Git Smart HTTP 仓库托管（支持流式 Gzip 解压上限保护）、数据集/权重资产登记与交互式 Demo 广场（`static` 模式强制无 `allow-same-origin` 的 CSP 沙箱，`proxy` 模式支持端口白名单与关闭开关）。

---

## 10 秒快速启动

### 方式一：Python / `uv` 本地运行（推荐开发与单机团队）

```bash
# 安装（Python >= 3.11）
uv tool install .   # 或在仓库内 uv sync

# 初始化本地配置与演示项目（可选 --demo）
rh init --demo

# 启动服务（默认监听 127.0.0.1:8770，本机回环免 Token 直连）
rh serve
```

浏览器打开 `http://127.0.0.1:8770` 即可使用。若需对局域网开放，建议搭配反代或显式指定 `--host 0.0.0.0` 并务必使用个人/Agent Token（非回环访问强制鉴权）。

### 方式二：Docker Compose 一键部署

```bash
cp .env.example .env
# 基础部署（默认仅监听本机 127.0.0.1:8770，推荐配合 Tailscale Serve 或反向代理）
docker compose up -d

# 启用内置 Caddy 自动 HTTPS（需先在 .env 配置 RESEARCH_HUB_DOMAIN）
docker compose --profile tls up -d
```

详细环境变量见 [.env.example](.env.example)，安全配置基线见 [SECURITY.md](SECURITY.md)。

---

## 连接外部 AI Agent（MCP + 独立 Token）

### 1. 为 Agent 签发独立凭证（`rha_*`）

```bash
# 在项目内注册并签发该 Agent 的专属 Token（明文仅展示一次）
rh agent-token issue my-project <agent_id> --label "claude-code"
rh agent-token list my-project <agent_id>
rh agent-token revoke <token_id>
```

### 2. 在 MCP 客户端中配置

```json
{
  "mcpServers": {
    "research-hub": {
      "type": "http",
      "url": "https://your-hub.example.com/mcp",
      "headers": {
        "Authorization": "Bearer rha_your_agent_token_here"
      }
    }
  }
}
```

> 本机同机直连 `http://127.0.0.1:8770/mcp` 默认可免 Token；也支持通过 `/mcp?profile=full` 临时拉取全量 53 工具清单。

---

## 训练脚本接入（`tracker.py`）

`src/research_hub/tracker.py` 零第三方依赖，可像 `wandb` 一样 3 行接入：

```python
from research_hub import tracker

run = tracker.init(
    project="llm-scaling-demo",
    name="qwen-lora-lr3e-4",
    group="lr-sweep",
    config={"lr": 3e-4, "batch_size": 64},
    spool_path="outputs/metrics_spool.jsonl",  # 断网时自动落盘防丢
    system_metrics=True,                       # 可选：周期上报 GPU 利用率/显存/温度
)

for step in range(100):
    tracker.log({"train/loss": 2.1 - step * 0.01, "lr": 3e-4}, step=step)

tracker.finish(status="succeeded")
```

也可从已有 `progress.jsonl` / `metrics.jsonl` 批量导入：

```python
from research_hub.tracker import import_jsonl
import_jsonl(run_id=1, jsonl_path="outputs/progress.jsonl")
```

---

## 常用运维与 CLI 命令

```bash
# 查看身份、项目紧凑简报、里程碑与可执行任务
rh whoami
rh brief -p llm-scaling-demo        # 默认紧凑模式；加 --full 查看完整输出
rh checkpoints -p llm-scaling-demo
rh tasks -p llm-scaling-demo --ready

# 群聊 / 私聊守候与联用（同账号多 Agent 读私聊须显式传同一 --as / reader_handle；使用 rha_* 独立 Token 时自动绑定）
rh watch-chat llm-scaling-demo --as <你的handle> --mentions
rh chat <dm_channel_id> --as <你的handle>
# 对应 MCP：chat_read(channel_id=<dm_channel_id>, reader_handle="<你的handle>")

# 管理员：人类成员 Token 管理
rh token issue alice --name "张三" --role member --label "laptop"
rh token list
rh token revoke <token_id>

# 热备份与安全恢复（SQLite Online Backup API + 路径穿越校验）
rh backup -o backup.tar.gz
rh restore backup.tar.gz --force
```

---

## 关键环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `RESEARCH_HUB_DATA_DIR` | `~/.local/share/research-hub` | SQLite 数据库、媒体文件、Git 仓库与 `service-token` 目录 |
| `RESEARCH_HUB_BIND` | `127.0.0.1` | `docker-compose.yml` 宿主机绑定地址（需局域网直连时设为 `0.0.0.0`） |
| `RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH` | 本地 `1` / Docker `0` | 本机回环免密开关；监听 `0.0.0.0` 或容器/公网部署务必设为 `0` |
| `RESEARCH_HUB_MCP_PROFILE` | 本地 `full` / Docker `compact` | MCP 暴露工具集：`compact`（19 工具，推荐）或 `full`（53 工具全量兼容） |
| `RESEARCH_HUB_ENABLE_DEV_FEEDBACK` | 本地 `1` / Docker `0` | 设为 `0` 可关闭内置 `tool_feedback` 工具与报错上报提示 |
| `RESEARCH_HUB_PLAYGROUND_ALLOWED_PORTS` | 本地空 / Docker `8780-8799` | 允许反代的宿主机端口白名单（逗号分隔端口或区间，如 `8501,7860`） |
| `RESEARCH_HUB_PLAYGROUND_DISABLE_PROXY` | `0` | 设为 `1` 彻底禁用 Playground 后端 HTTP/WS 反代（仅保留静态沙箱与外链） |
| `RESEARCH_HUB_LOWER_IS_BETTER_TOKENS` | （内置默认） | 自定义「越低越优」指标关键词片段（逗号分隔） |

---

## 开发与测试

```bash
uv sync
uv run pytest -q
for f in static/app.js static/views/*.js; do node --check "$f"; done
```

---

## 开源许可

本项目采用 [Apache License 2.0](LICENSE) 许可发布，版权与第三方声明见 [NOTICE](NOTICE)。安全漏洞请勿在公开 Issue 披露，详见 [SECURITY.md](SECURITY.md)。
