# 安全政策（Security Policy）

## 自托管安全基线

在将 Research Hub 部署至团队内网或公网环境时，请务必确认以下配置：

1. **公网/容器环境禁用本机免密**：监听 `0.0.0.0` 或经反向代理暴露时，务必设置 `RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH=0`，全员使用个人 Token 或独立 Agent Token。
2. **强制 HTTPS**：跨机或公网部署请使用 Caddy / Nginx / Tailscale Serve 启用 HTTPS，避免 Bearer Token 在明文链路中传输。
3. **Playground 隔离与端口白名单**：
   - `static` 模式默认下发严格沙箱 `Content-Security-Policy`（不含 `allow-same-origin`），阻止静态页读取主站凭证；
   - 如开启 `proxy` 模式，请配置 `RESEARCH_HUB_PLAYGROUND_ALLOWED_PORTS` 仅放行专用演示端口，避免暴露宿主机数据库或内部服务（无需本地反代时请设 `RESEARCH_HUB_PLAYGROUND_DISABLE_PROXY=1`）。
4. **凭据最小权限**：切勿在聊天消息、文档、任务或代码仓库中粘贴明文 Token 或密码；怀疑泄露请立即通过 `rh token revoke` 或个人菜单重置凭证。

## 漏洞报告

如发现安全漏洞，请勿在公开 Issue 中直接披露可利用细节，请通过仓库 Security Advisory（私密漏洞报告）或维护者联系通道提交复现步骤与影响面评估。
