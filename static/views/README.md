# Research Hub v0.6b 视图模块约定（CONTRACT.md 10.4）

每个视图模块是一个 ES Module，**只导出一个视图对象，绝不 import app.js**（避免循环依赖）。
宿主 `app.js` 在 `VIEW_MODULES` 中登记，并把能力通过 `ctx` 注入。

```js
export const xxxView = {
  id: 'live',                 // 与 state.activeView 一致
  render(root, ctx) {},       // 同步渲染到 root（#view-root）。首次渲染时可发起异步加载，加载完成后调用 ctx.rerender()
  onEvent(evt, ctx) {},       // 可选：SSE data_changed（scope 为 chat / agents / assets 且属于当前项目时才会派发给所有模块）
  isDirty() { return false }, // 可选：存在一旦重渲染 / 刷新页面就会丢失的输入（如未发送的消息草稿）
  reset() {},                 // 可选：切换项目 / 退出登录时清空模块缓存
};
```

`ctx` 字段：
- `state`（只读使用，勿改宿主字段）、`projectSlug`、`isAdmin`、`principal`（`/api/me` 结果，含 `username` / `display_name` / `role` / `auth_type`）
- `api(path, {method, body})`：带鉴权的 JSON 请求（401 时宿主统一弹登录框；失败抛错）
- `escapeHtml`、`sanitizeHref`、`renderMarkdown`（安全 Markdown → HTML）、`formatDateTime`、`formatRelativeTime`
- `showToast(msg, type)`、`openDrawer(title, subtitle, html)` / `closeDrawer()`、`openModal(...)` / `closeModal()`、`copyText(text, label)`
- `isActive(viewId)`、`rerender()`（仅当前视图是模块视图时重渲染）、`navigate(viewId)`、`isSilent()`

规则：
- 所有插值一律 `escapeHtml`，链接一律 `sanitizeHref`；Token 绝不进入 URL、DOM 属性或 localStorage。
- 事件绑定用 root 上的事件委托，并在 render 时幂等（root 会被宿主整体替换 innerHTML，也会被其它视图复用）。
- 零可见边框（不写任何 `border*` / `outline` 可见描边），只用 `--l0`…`--l4` 明暗层级与留白；`:focus-visible` 柔和微光。
- 模块私有样式放同名 `.css`，由 `index.html` 引入；类名统一前缀（如 `.lv-` / `.ov-` / `.as-`）避免与全局样式冲突。
