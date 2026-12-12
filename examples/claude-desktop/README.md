# Claude Desktop

## 1. 找到配置文件

| 系统 | 路径 |
| --- | --- |
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` |
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |

文件不存在就新建一个。**里面已经有别的内容的话，只把 `mnemo` 这一段加进 `mcpServers`，不要把整个文件覆盖掉。**

## 2. 抄这份

同目录的 [`claude_desktop_config.json`](claude_desktop_config.json)，把 `<MNEMO_TOKEN>` 换成你的令牌。

```json
{"mcpServers": {"mnemo": {
  "url": "http://127.0.0.1:7788/mcp",
  "headers": {"Authorization": "Bearer <MNEMO_TOKEN>"}
}}}
```

## 3. 完全退出再开

Claude Desktop 只在启动时读配置，**托盘里也要退干净**（Windows 右下角图标右键退出；macOS 用 Cmd+Q，不是关窗口）。

## 4. 验一下

输入框左边的锤子图标里能看到 `mnemo` 和它下面 5 个工具
（`memory_write` / `memory_recall` / `memory_search` / `memory_associate` / `memory_feedback`），就是接上了。

## 如果你的版本不认 `url` 字段

早一些的版本只接受本地进程（`command` / `args`）。那种只能用 stdio 模式：

```json
{"mcpServers": {"mnemo": {
  "command": "python",
  "args": ["-m", "mnemo.cli", "mcp"],
  "env": {"MNEMO_DATA_DIR": "F:\\path\\to\\data", "MNEMO_MODEL_DIR": "F:\\path\\to\\models"}
}}}
```

**这条路的代价要说清楚**：stdio 模式是**直接读本机那个数据库文件**，不走 HTTP，也不连你起在别的机器上的服务。
也就是说，只有当「记忆库和 Claude Desktop 在同一台机器、且指向同一个 data 目录」时才对得上；
否则你会得到一个空库，写进去的记忆在别处看不到。能用 `url` 就用 `url`。
