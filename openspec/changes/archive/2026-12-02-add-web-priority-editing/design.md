## Context

`specify web` 由 `src/specify/web.py` 提供：每次请求重建 `ReviewPage` 并渲染整页，前端每 1.5 秒轮询 `/revision` 检测文件变化后整页刷新，并从 `sessionStorage` 恢复展开项与滚动位置。服务只监听 `127.0.0.1` 的临时端口，校验 `Host` 头，静态资源用白名单，当前没有 Cookie、登录或 CSRF token。

优先级保存在 change 的 `meta-data.yaml`，读侧由 `Change.priority` 提供，缺失时回退 P2；写侧只有 `specify change priority`（`cli.py`），它拒绝已归档 change、同值跳过、写成功时刷新 `updatedAt`，并通过 `dump_yaml` 原子替换文件。

左栏 change 条目当前是一条 `<a class="change-link">`，内部用 CSS grid 并排渲染优先级徽章和标题，因此徽章本身不可交互。

## Goals / Non-Goals

**Goals:**

- 在 Review 页面用两次操作完成一次优先级调整，且不需要终端。
- 让页面明确报出拒绝原因，不出现“点了没反应”。
- 让写入口只有一个实现，CLI 与 Web 行为一致。
- 用真实 HTTP 请求覆盖写入口的成功与失败分支。

**Non-Goals:**

- 不做拖拽、手工排序或任何 `order` 字段；同档内顺序仍按扫描顺序。
- 不做鉴权、登录、token、版本号、乐观锁或冲突提示。
- 不做批量调整，不允许通过 Web 修改生命周期状态、标题、任务或 delta。
- 不改变 `/revision` 轮询与整页刷新的刷新模型。

## Decisions

### 入口：徽章点击与条目右键

- 左栏 change 条目拆成 `<li class="change-item">`：`<a>` 只负责导航，优先级徽章改为独立的 `<button class="priority-badge">`。这样既避免交互元素嵌套在链接里，也让徽章可用 Tab 聚焦、用 Enter/Space 打开菜单。
- 整个条目监听 `contextmenu`，`preventDefault()` 后在同一位置打开同一个菜单；右键菜单只挂在 change 条目上，不影响页面其他区域的原生菜单。
- 页面只保留一个 `[role="menu"]` 节点，打开时按锚点或光标定位。菜单列出 P0–P4，当前档位用 `aria-checked` 标记；Esc、点击外部或滚动关闭；↑/↓ 移动，Enter 确认。
- 已归档的 change 渲染不可点击的 `<span class="priority-badge">`，与“归档即冻结”的既有语义一致；服务端仍会拒绝，前端不依赖渲染来保证只读。

### 写路径与错误分类

- 把 `specify change priority` 的写入逻辑抽成 `set_change_priority(paths, change_id, priority) -> bool`（返回是否实际写入），放在新模块 `src/specify/priority.py`，CLI 改为调用它。
- 该模块定义两个可区分的错误类型：change 不存在、change 已归档，均继承 `SpecifyError`，因此 CLI 的捕获与退出码不变。
- 同值调用不写文件、不刷新 `updatedAt`，返回 `False`；Web 端同样返回成功，因为它不需要区分。
- 写入继续使用 `dump_yaml`（内部 `atomic_write`），因此 `/revision` 轮询不会读到半个文件。

### HTTP 接口

- 新路由 `POST /change/priority`，请求体为 JSON `{"change": "<change-id>", "priority": "P0".."P4"}`，请求体上限 4 KiB。
- 成功返回 `204 No Content`；失败返回 JSON `{"error": "<人类可读原因>"}` 加状态码：非法档位或请求体 `400`、change 不存在 `404`、已归档 `409`、IO 失败 `500`。
- 已知写路由上使用 GET/其他方法返回 `405`，其他未知路径维持 `404`。
- 不引入鉴权。保留现有 `Host` 校验，并要求 `Content-Type: application/json`（不满足返回 `415`）。这只是格式约束：其他站点无法在无 CORS 预检的情况下发出 JSON 请求，因此顺带挡住跨站表单提交，而用户无需任何额外操作。
- 不校验版本号。两个标签页同时打开时后写覆盖先写，符合使用者对本地单用户工具的预期。

### 前端反馈

- 成功：先调用 `ReviewRefresh` 抽出的 `saveState()` 保存展开项与滚动位置，再导航到该 change。若当前 `priority` 筛选仍包含新档位则保留筛选，否则去掉 `priority` 参数，避免“保存成功但列表里看不到”。
- 失败：用页面已有的 `<dialog>` 机制显示服务端返回的消息，页面保持当前状态，不刷新、不丢失位置。错误弹窗只在 change 视图渲染。
- 菜单打开时不触发条目导航；点击徽章、右键、菜单项都不应冒泡成链接跳转。

### 代码设施调整

- `ReviewHandler` 从 `serve_review` 的内嵌类提升为模块级类：项目路径与静态资源挂在 server 实例上，`authority` 改为从 `self.server.server_port` 推导（去掉闭包），使测试能在临时端口启动真实服务。
- `link()` 拆分：change 条目由新的渲染函数输出 `<li>` 结构（链接 + 徽章按钮 + 右键属性），spec 条目仍复用现有链接；CSS 的网格从 `.change-link` 移到 `.change-item`。
- `review.js` 新增 `PriorityEditor` 类（菜单、POST、弹窗），并从 `ReviewRefresh` 抽出 `saveState()` 供菜单成功路径复用。

## Risks / Trade-offs

- 页面定位从“只读”变为“除优先级外只读”，README、模块 docstring、页面 pill 和 `never_writes` 测试都要同步，否则文档与实现互相矛盾。
- 徽章从 `<a>` 内部元素改成兄弟按钮，会改变现有侧栏 HTML 断言（`class="priority-badge p0">P0`）和部分 CSS 选择器，需要在同一变更内一次改完。
- 菜单依赖 JavaScript。徽章保持 `<button>` 时无 JS 只是“点击无反应”，不会破坏导航；键盘用户仍可用 Enter 打开菜单，但菜单本身的可用性只能通过手工浏览器验证。
- 写入没有并发保护：多个标签页会互相覆盖。鉴于优先级只是排期数据且本地单用户，接受该取舍。
- 右键菜单可能被浏览器或系统手势占用；徽章点击是等价入口，因此单一入口失效不阻塞使用。

## Migration Plan

无需数据迁移。缺失 `priority` 的旧 change 继续按 P2 展示，首次通过 Web 或 CLI 调整时会显式写入字段。已归档 change 不可调整，与 CLI 现状一致。
