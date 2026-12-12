# Cherry Studio

Cherry Studio 不用改文件，全在图形界面里填。**注意它有两处都能加 MCP，填错地方会以为没生效。**

## 填在哪

设置 → **MCP 服务器** → 添加 → 类型选 **HTTP**（有的版本叫「可流式 HTTP」/ `streamableHttp`）。

| 字段 | 填什么 |
| --- | --- |
| 名称 | `mnemo` |
| URL | `http://127.0.0.1:7788/mcp` |
| 请求头 | 键 `Authorization`，值 `Bearer <MNEMO_TOKEN>` |

填完先点「保存」，再把它右边那个开关打开（**开关不开等于没加**，这是最常见的坑）。

## 验一下

回到对话，助手那一栏的模型设置里勾选 `mnemo`，
然后问它「列出你能用的 mnemo 工具」。能看到 `memory_write` / `memory_recall` / `memory_search` / `memory_associate` / `memory_feedback` 五个就对了。

## 常见问题

| 现象 | 原因 |
| --- | --- |
| 开关打不开 / 一开就关 | URL 或请求头填错，客户端连不上自己会关掉。先用 `curl http://127.0.0.1:7788/health` 确认服务活着 |
| 连上了但工具是 0 个 | 请求头里少了 `Bearer ` 前缀，或者用了分区令牌 |
| 能搜但写不进 | 令牌的 `write` 是 false。换一枚读写都开的 |
| 明明是同一台机器却连不上 | Cherry Studio 装在虚拟机/WSL 里时，`127.0.0.1` 指的是那台虚拟机，不是宿主机。换成宿主机的局域网 IP |
