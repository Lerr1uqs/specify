## Why

优先级是排期决策，调整频率高于其他字段，但当前只有 `specify change priority <id> <P0..P4>` 一个入口。Review 页面已经按优先级排序和筛选，用户看到顺序不合适时必须切回终端。

Review 页面目前以“本地只读”作为定位：模块 docstring、页面 pill 和 README 都这样写，`tests/test_web.py` 还有一条 `never_writes` 断言。本变更故意打破这一条，但只开一个字段的写入口。

## What Changes

- 在 `specify web` 的 change 左栏条目上提供两个等价入口调整优先级：点击 P0–P4 徽章打开菜单，或在条目上右键打开同一菜单。
- 菜单包含 P0–P4 五档，标出当前档位；选择后立即写 `meta-data.yaml` 并刷新页面，左栏按新档位重新排序。
- 不做拖拽，不做并发控制，不做版本号校验：后写覆盖先写。
- 被拒绝时（已归档、change 不存在、档位非法、文件不可写）服务端返回可读原因，前端用弹窗展示，不刷新页面、不丢失当前阅读状态。
- 复用 CLI 的写入语义：已归档拒绝、同值不写、写成功刷新 `updatedAt`；CLI 与 Web 共用一个服务函数。
- 为覆盖 HTTP 层，把内嵌在 `serve_review` 里的请求处理器提升到模块级，补真实端口上的 GET/POST 测试；现有 `never_writes` 断言改为“GET 不写入”。

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `specify-cli-v1` — 增加 Web Review 的优先级调整能力，并把“只读”明确为“除优先级外的只读”。

## Impact

影响 `src/specify/web.py` 的请求处理与侧栏渲染、`src/specify/assets/review.js`、`review.css`、优先级写入逻辑的归属（从 `cli.py` 抽到共用模块）、README 与页面文案，以及 `tests/test_web.py` 的测试设施。
