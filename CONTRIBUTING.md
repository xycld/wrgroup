# 贡献指南（Contributing）

欢迎提交 Issue 与 Pull Request，共同完善 Research Hub。

## 本地开发环境

```bash
# 1. 安装依赖（Python >= 3.11，使用 uv）
uv sync

# 2. 启动带演示项目的本地实例
uv run rh init --demo
uv run rh serve
```

## 提交前检查

提交 PR 前请确认以下检查全部通过：

```bash
# 全量单元测试
uv run pytest -q

# 前端原生 ES Module 语法检查
for f in static/app.js static/views/*.js; do node --check "$f"; done

# 脚本语法检查
bash -n scripts/deploy.sh scripts/allow-firewall.sh
```

## 设计与安全约定

- **轻量零重依赖**：后端保持 SQLite WAL + FastAPI 极简架构，前端保持纯原生 ES Module（不引入重型打包链），`tracker.py` 保持零第三方依赖。
- **安全红线**：所有 SQL 严格参数化；Token 仅存 SHA-256 并使用恒定时间比对；前端渲染全部 HTML 转义并严守 URL 协议白名单；Playground 静态托管维持无 `allow-same-origin` 的沙箱 CSP。
- **向后兼容**：新增 MCP 能力优先收拢到 `compact` 高内聚工具的 `action`，不随意破坏既有接口契约与 SQLite 老库自动迁移。

## 开源许可

向本项目提交贡献即表示你同意你的贡献按 [Apache License 2.0](LICENSE) 协议发布。
