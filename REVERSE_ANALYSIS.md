# rf-log-mcp 0.1.0 逆向分析报告

## 结论

该 wheel 未混淆、未编译为本机扩展，也不只包含 `.pyc` 字节码，而是直接携带完整 Python 源码。因此本目录中的 `rf_log_mcp/` 即为无损恢复的可读源码，不需要反编译。

- 原文件：`rf_log_mcp-0.1.0-py3-none-any.whl`
- wheel SHA-256：`D88380C10B476A33C4384344CE56FAD37C2C3CAEAB22675C5B2B5C73A40EF54B`
- Python 源文件：17 个
- `RECORD` 校验：21/21 条通过，0 条不匹配
- AST 语法检查：17/17 个源文件通过
- 控制台入口：`rf-log-mcp = rf_log_mcp.__main__:main`
- Python 要求：`>=3.10`
- 依赖：`mcp>=1.20.0,<2`、`pydantic>=2.11.0,<3`、`robotframework>=7.2,<8`

## 功能与调用链

这是一个基于 FastMCP 的 Robot Framework 日志分析 stdio server。

```text
MCP Host
  -> rf_log_mcp.__main__:main
  -> FastMCP stdio server
  -> RfLogService
       -> probe_input（格式、生成器版本、schema 检查）
       -> Robot Framework ExecutionResult（解析 XML/JSON）
       -> NormalizedRun（统一领域模型）
       -> RunStore（SQLite 持久化和内存 LRU）
       -> summary / failure_path / step_window / message search
```

对外 MCP Tools：

1. `parse_result(path, force_rebuild=False)`：解析 `.xml` 或 `.json`，以内容 SHA-256 去重并写入 SQLite。
2. `get_view(run_id, view, selector, cursor, budget, page_size)`：生成 `summary`、`failure_path` 或 `step_window`。
3. `search_messages(run_id, query, level, limit, cursor)`：对已索引消息执行参数化 SQLite `LIKE` 查询。

对外 MCP Resources：

- `rf://runs/{run_id}/summary`
- `rf://runs/{run_id}/tests/{test_id}`

## 模块说明

| 模块 | 作用 |
|---|---|
| `server/app.py` | FastMCP 注册、服务编排、错误响应、stdio 启动 |
| `parsers/gating.py` | 文件类型、XML schema、Robot/Rebot 生成器版本预检 |
| `parsers/result_adapter.py` | 使用 Robot Framework API 遍历结果并生成统一节点/消息模型 |
| `views.py` | 摘要、失败链、步骤窗口、搜索结果、游标及 token 预算裁剪 |
| `storage/sqlite_store.py` | SQLite schema、旧库迁移、内容去重、视图缓存、消息检索 |
| `domain/models.py` | dataclass 领域对象 |
| `domain/schemas.py` | MCP 输出的 Pydantic schema |

## 数据存储

默认数据库为启动进程当前目录下的 `.rf_log_mcp/store.sqlite3`，可由环境变量 `RF_LOG_MCP_DB` 覆盖。主要表为：

- `runs`：来源信息、内容哈希和完整规范化结果 JSON。
- `tests`：测试用例索引。
- `messages`：日志消息索引。
- `view_cache`：按 run/view/selector/budget 缓存失败路径视图。

同一结果文件依据 SHA-256 复用 run；`force_rebuild=True` 会保留 run id，重建相关测试、消息和视图缓存。

## 静态安全审计

未发现以下高风险行为：

- 网络连接或外发请求；
- 子进程、Shell 或系统命令执行；
- `eval` / `exec`；
- pickle 等危险反序列化；
- 动态下载或安装；
- 任意文件写入（配置的 SQLite 数据库除外）。

SQL 查询使用占位符，消息搜索还显式转义 `%`、`_` 和反斜杠，未发现直接 SQL 注入点。

### 值得关注的问题

1. **任意本地结果文件读取能力**：`parse_result` 接受绝对路径，未限制允许目录。它只接受 `.xml`/`.json`，但拥有 MCP 调用权的一方仍可让进程读取其系统权限可访问的任意同后缀文件。应在不完全可信的 MCP 宿主中配置允许目录。
2. **敏感日志明文落盘**：源路径、测试消息、失败信息和完整规范化 payload 都写入 SQLite；Robot 日志中的令牌、口令或业务数据不会自动脱敏。
3. **缺少输入大小限制**：JSON 预检使用 `json.load` 整体载入，随后 Robot Framework 再解析一次；XML 也先完整 `iterparse`，再交给 Robot Framework 解析。超大或恶意文件可能造成高 CPU、内存或磁盘消耗。
4. **异常覆盖不完整**：MCP tools 只捕获自定义 `RfLogMcpError`。权限错误、编码错误、普通 I/O 错误、SQLite 错误等可能直接传播为服务端异常。
5. **版本门禁不完全一致**：依赖明确限制 `robotframework<8`，XML 门禁也仅接受 6.x/7.x；但 JSON 门禁接受所有 `>=7.2` 的生成器，包括 8.x 及未来版本。这可能导致门禁通过、实际解析器不兼容。
6. **默认数据库路径依赖 CWD**：从不同工作目录启动会生成不同数据库，容易造成缓存分散或数据落盘位置不可预期。
7. **资源接口错误未结构化**：tools 会把自定义异常转成错误 payload，但两个 MCP resources 直接调用 service，找不到 run/test 时会抛异常，行为不一致。
8. **游标无签名**：游标只是 base64 JSON offset。它不构成代码执行风险，但调用者可以任意构造巨大 offset；应考虑限制 offset，避免异常大值造成低效查询。

## 恢复源码的运行方式

在本目录创建 Python 3.10+ 虚拟环境并安装声明依赖后，可直接运行：

```powershell
python -m rf_log_mcp
```

如需把恢复目录重新构造成可开发项目，还需要补建 `pyproject.toml`；wheel 本身不包含原仓库的测试、构建配置、锁文件、Git 历史和提交信息，这些内容无法从该制品中无损恢复。

## 可信边界判断

从当前静态证据看，它是一个功能单一的本地 Robot Framework 日志索引与查询服务，没有发现明显恶意载荷。更现实的风险来自 MCP 的本地文件读取权限、日志敏感信息持久化和超大输入资源消耗，而不是远程控制或代码执行。
