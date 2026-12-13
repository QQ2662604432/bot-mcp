# bot-mcp

把 Minecraft bot（`baritone-ctl` mod 的 NDJSON 控制通道）包成 **MCP 服务**，让 Agent 直接用工具驱动它、
听游戏里的聊天。写给任何新 Agent：接手先读这份。

## 它是什么

```
Agent ──MCP(stdio)──> bot-mcp/server.py ──SSH 隧道(unix socket)──> 编译机 /tmp/baritone-ctl.sock ──> baritone-ctl mod ──> 真客户端 + Baritone
```

- mod 侧协议：双向 NDJSON，协议号 777，连上先收一行 hello
- 编译机上另有命令行小工具 `~/bin/bctl`（单条 op），本服务是它的 MCP 版
- 传输：stdio（MCP 标准）；bot 的 socket 在编译机上，本服务用 `ssh -N -L <本地sock>:<远端sock>` 转发

## 跑起来

venv 在 `.venv`（mcp 2.x，`MCPServer`；老教程里的 `FastMCP` 已改名）。

```bash
cd ~/shelf/tools/bot-mcp
./.venv/bin/python3 server.py          # stdio，等 MCP 客户端来连
```

Hermes 侧已注册（`~/.hermes/config.yaml` 的 `mcp_servers.bot`），**改完要重启 Hermes 才生效**，
工具名是 `mcp_bot_*`。

环境变量（都有默认值）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `BOT_SOCK` | `/tmp/bot-mcp.sock` | 本地隧道 socket |
| `BOT_REMOTE_SOCK` | `/tmp/baritone-ctl.sock` | 编译机上的 mod socket |
| `BOT_SSH_TARGET` | `YOUR_SSH_HOST` | `~/.ssh/config` 里的别名（连接串只放在那儿，不进代码），**这里填你自己的** |
| `BOT_TIMEOUT` | `40` | 单条 op 超时秒数 |

## 工具（18 个）

**听 / 看**
- `bot_chat_read(limit, since_t)` — 读聊天记录（`since_t` 只取更新的）
- `bot_chat_wait(timeout_s, since_t)` — **等新聊天出现再返回**（"听玩家说话"的主用法）
- `bot_state()` — 位置/朝向/血量/睡着/手持/附近实体/路径状态
- `bot_blocks(contains, radius, limit)` — 扫方块，`contains` 是名字子串过滤
- `bot_block(x,y,z)` — 读一格
- `bot_inventory()` — 全部 46 格（`slot` 是 `bot_click` 用的菜单格号，`container_slot` 是背包底层格号）

**动**
- `bot_goto(x,y,z,exact)` — `exact=False` 只看 x/z
- `bot_follow(player)` — 名字或 UUID
- `bot_stop()` — 停寻路/跟随

**身体动作**（都会先做身体闸门，见下）
- `bot_look(yaw,pitch | x,y,z,face)` — 只转朝向
- `bot_use(x,y,z,face,aim,force)` — 右键方块（床/门/箱子；手里有方块就是放下）
- `bot_click(slot, click, button)` — 容器点击（穿盔甲 = `click="quick_move"`）
- `bot_switch_slot(slot)` — 切快捷栏

**说话**
- `bot_chat_send(text)` — 发聊天（`/` 开头是服务器命令）
- `bot_baritone(command)` — 发 Baritone 指令（自动补 `#`）

**会话**
- `bot_connect(address)` / `bot_respawn()` / `bot_quit()`

## 改成你自己的环境

仓库里没有硬编码的机器名或地址：SSH 别名默认是 `YOUR_SSH_HOST`（填你自己的），
socket 全在 `/tmp`，`bot_connect` 的默认地址是本地隧道口 `127.0.0.1:25565`。
真实服务器地址放在你自己的 `~/.ssh/config` 和 MCP 客户端配置里，不进仓库。

## 身体闸门（重要）

Baritone 寻路时**独占身体和朝向**。`bot_look` / `bot_use` / `bot_click` / `bot_switch_slot`
默认会先查 `state.path.active`：

- 在寻路 → 返回 `{"ok":false,"code":"body_busy"}`，**不硬抢**
- 传 `force=True` → 先 `stop_path` 再动手

踩过的坑：不设闸门时，`goto` 没走完会让 Baritone 把 `use` 里设的 yaw 覆盖掉（实测被改成 -68.8），
放床就放歪。详见 `~/shelf/experiments/baritone-study/便签.md` 的"放方块"一节。

## 返回约定

- 成功：`{"ok": true, ...mod 的原始字段}`
- 失败：`{"ok": false, "code": "...", "error": "..."}`
  code 目前有：`body_busy` / `invalid_params` / `transport`

## 现状与边界

- 已实测：18 个工具的传输层和协议层都通（initialize / tools/list / tools/call）
- **未做**：失败码还没扩到子代理建议的 8 个（缺 `unreachable`/`out_of_range`/`state_conflict` 等）；
  没有 stall 检测；没有 `task_id` / `progress`
- 聊天前缀 `[Not Secure]`：离线登录没有聊天签名，有些客户端插件会不显示未签名消息
- 许可：只包了我们自己的 mod，没有引入第三方代码
