# Cursor

## 1. 找到配置文件

| 位置 | 路径 |
| --- | --- |
| 全局（推荐） | `~/.cursor/mcp.json`（Windows: `C:\path\to\user\.cursor\mcp.json`） |
| 只给某个项目 | 项目根目录下 `.cursor/mcp.json` |

## 2. 抄这份

同目录的 [`mcp.json`](mcp.json)。两个地方必须改：地址里的 IP、`<MNEMO_TOKEN>`。

```json
{"mcpServers": {"mnemo": {
  "url": "http://127.0.0.1:7788/mcp",
  "headers": {"Authorization": "Bearer <MNEMO_TOKEN>"}
}}}
```

## 3. 重载窗口

`Ctrl+Shift+P` → `Developer: Reload Window`（macOS 用 `Cmd+Shift+P`）。

## 4. 验一下

设置 → MCP → 能看到 `mnemo`，状态是绿点，点开有 5 个工具。
然后在对话里让它「用 mnemo 把这条记下来」，能写进去就通了。

## 常见问题

- **状态一直是红的**：Cursor 里 `url` 必须能从本机访问到。服务起在 Docker 里而端口没映射出来时，`127.0.0.1:7788` 是空的。
- **工具列表是空的但显示已连接**：检查令牌是不是分区令牌（`scope` 锁了某个分区的那种）。MCP 口只认全权令牌。
- **Cursor 里看到的是别的项目的数据**：全局 `~/.cursor/mcp.json` 和项目里的 `.cursor/mcp.json` 会叠加，项目那份优先。两处别配成不同的库。
