## 1. 写入逻辑与服务函数

- [x] 1.1 新增 `src/specify/priority.py`，实现 `set_change_priority(paths, change_id, priority)`：拒绝已归档、同值跳过并返回 `False`、写成功刷新 `updatedAt` 并返回 `True`，写入复用 `dump_yaml` 的原子替换。
- [x] 1.2 在该模块定义“change 不存在”和“已归档”两个继承 `SpecifyError` 的异常，供 CLI 与 Web 分别映射退出码和 HTTP 状态码。
- [x] 1.3 让 CLI 的 `change priority` 改为调用该服务函数，删除重复的 metadata 读写，保持现有输出与退出码不变。

## 2. HTTP 写接口与处理器重构

- [x] 2.1 把 `serve_review` 内嵌的 `Handler` 提升为模块级 `ReviewHandler`；项目路径与静态资源挂在 server 实例上，`Host` 校验改为从 `self.server.server_port` 推导，去掉闭包依赖。
- [x] 2.2 新增 `POST /change/priority`：读取不超过 4 KiB 的 JSON 请求体，校验 `change` 与 `priority`，成功返回 `204`，失败返回 JSON `{"error": ...}` 加 `400`/`404`/`409`/`500`。
- [x] 2.3 要求写请求为 `application/json`（否则 `415`），保留现有 `Host` 校验（否则 `403`），在已知写路由上用其他方法返回 `405`，未知路径维持 `404`。
- [x] 2.4 写失败时把 IO 错误转成可读消息，不向页面泄漏堆栈或绝对路径。

## 3. 页面入口与交互

- [x] 3.1 把 change 条目渲染成 `<li class="change-item">`：链接只负责导航，优先级徽章改为带 `data-change`/`data-priority` 的 `<button>`；归档 change 输出不可点击的 `<span>`。
- [x] 3.2 在条目的 `contextmenu` 上打开与徽章点击相同的优先级菜单；菜单单例、按锚点或光标定位、标出当前档位，支持 Esc/外部点击/滚动关闭与 ↑/↓ + Enter。
- [x] 3.3 在 `review.js` 实现 `PriorityEditor`：`fetch` POST JSON，成功时保存展开项与滚动位置后导航（筛选不匹配时去掉 `priority` 参数），失败时用 `<dialog>` 展示服务端消息且不刷新页面。
- [x] 3.4 从 `ReviewRefresh` 抽出可复用的 `saveState()`，避免成功路径复制状态保存逻辑。
- [x] 3.5 调整 `review.css`：网格从 `.change-link` 移到 `.change-item`，补徽章按钮、菜单和错误弹窗的样式，保持 P0–P4 现有配色。

## 4. 测试

- [x] 4.1 在 `tests/test_web.py` 增加 fixture：在临时端口启动真实 `ThreadingHTTPServer`，用 `http.client` 发请求，请求结束可靠关闭线程。
- [x] 4.2 覆盖写入口：成功写入并返回 `204`、同值不刷新 `updatedAt`、已归档 `409`、未知 change `404`、非法档位 `400`、非 JSON `415`、错误 Host `403`。
- [x] 4.3 覆盖只读边界：GET 页面、`/revision` 和静态资源后项目文件字节不变，并把现有 `never_writes` 断言改写为“GET 不写入”。
- [x] 4.4 增加服务函数单测：同值返回 `False`、成功刷新 `updatedAt`、归档与未知 change 抛出可区分异常。
- [x] 4.5 更新渲染断言：徽章为 `<button>` 且带调整属性、归档 change 无按钮、页面含菜单与错误弹窗节点；同步修正受侧栏结构变化影响的既有断言。

## 5. 文档与文案

- [x] 5.1 同步“本地只读”的表述：`web.py` 模块 docstring、页面 pill、README 的 Review 章节说明“除优先级外只读”。
- [x] 5.2 在 README 记录两个入口（徽章点击、条目右键）和失败时的弹窗行为，说明不做并发控制。
- [x] 5.3 用真实 Chromium 验证（`uv run --with playwright python scripts/check_web_priority.py`）：徽章与右键都能改档位、页面重新排序、筛选不匹配时仍能看到结果、归档 change 只保留标记、失败弹窗显示原因、Esc/外部点击关闭菜单、写入后保留展开项。
