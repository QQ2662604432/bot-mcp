#!/usr/bin/env python3
"""bot-mcp — drive the Minecraft bot (baritone-ctl mod) over MCP.

Transport: stdio. The bot's NDJSON control socket lives on the build machine; this
server keeps an SSH tunnel open that exposes it as a local unix socket, then speaks
the mod's protocol (777) on it.

Body discipline (see 便签 "放方块"): Baritone owns the body while it is pathing.
Body ops (use / look / click / switch_slot) therefore either refuse with
`body_busy` or, with force=True, stop pathing first — never fight Baritone for the
rotation.

Config (env):
    BOT_SOCK          local tunneled socket   (default /tmp/bot-mcp.sock)
    BOT_REMOTE_SOCK   socket on the build box (default /tmp/baritone-ctl.sock)
    BOT_SSH_TARGET    ssh host alias          (default YOUR_SSH_HOST)
    BOT_TIMEOUT       seconds per op          (default 40)
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer

SOCK = os.environ.get("BOT_SOCK", "/tmp/bot-mcp.sock")
REMOTE_SOCK = os.environ.get("BOT_REMOTE_SOCK", "/tmp/baritone-ctl.sock")
SSH_TARGET = os.environ.get("BOT_SSH_TARGET", "YOUR_SSH_HOST")
TIMEOUT = float(os.environ.get("BOT_TIMEOUT", "40"))

mcp = MCPServer("bot")
_tunnel: Optional[subprocess.Popen] = None


# ── transport ────────────────────────────────────────────────────────────────

def _tunnel_up() -> bool:
    try:
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(2)
        s.connect(SOCK)
        s.close()
        return True
    except OSError:
        return False


def _ensure_tunnel() -> None:
    """Bring the SSH unix-socket forward up if it is not already there."""
    global _tunnel
    if _tunnel is not None and _tunnel.poll() is None and _tunnel_up():
        return
    if _tunnel_up():
        return
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    _tunnel = subprocess.Popen(
        ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30",
         "-o", "ExitOnForwardFailure=yes",
         "-L", f"{SOCK}:{REMOTE_SOCK}", SSH_TARGET],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(60):
        if _tunnel_up():
            return
        if _tunnel.poll() is not None:
            raise RuntimeError("ssh tunnel exited early (is the alias '%s' reachable?)" % SSH_TARGET)
        time.sleep(0.2)
    raise RuntimeError("ssh tunnel did not come up: %s" % SOCK)


def op(payload: dict, timeout: float = TIMEOUT) -> dict:
    """One NDJSON round trip to the mod."""
    _ensure_tunnel()
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    s.connect(SOCK)
    f = s.makefile()
    hello = f.readline()
    if not hello:
        s.close()
        raise RuntimeError("no hello from the mod (is the client running?)")
    payload.setdefault("id", 1)
    s.sendall((json.dumps(payload) + "\n").encode())
    line = f.readline()
    s.close()
    if not line:
        raise RuntimeError("no reply from the mod")
    return json.loads(line)


def ok(d: Any) -> dict:
    return {"ok": True, **(d if isinstance(d, dict) else {"result": d})}


def fail(code: str, error: str) -> dict:
    return {"ok": False, "code": code, "error": error}


def _wrap(fn):
    """Turn mod errors into {ok:false, code, error} instead of raising."""
    try:
        return ok(fn())
    except Exception as e:  # noqa: BLE001 - surface everything to the caller
        return fail("transport", "%s: %s" % (type(e).__name__, e))


def _body_guard(force: bool) -> Optional[dict]:
    """Body ops must not fight Baritone for the body/rotation.

    Returns an error dict to bail with, or None when it is safe to proceed.
    """
    st = op({"op": "state"})
    path = st.get("path") or {}
    if not path.get("active"):
        return None
    if not force:
        return fail(
            "body_busy",
            "Baritone 正在寻路（mode=%s len=%s）。先调 bot_stop()，或传 force=True 让本工具先停掉它。"
            % (path.get("mode"), path.get("length")),
        )
    op({"op": "stop_path"})
    time.sleep(0.4)
    return None


# ── reading ──────────────────────────────────────────────────────────────────

@mcp.tool()
def bot_state() -> dict:
    """机器人当前状态：位置、朝向、血量、是否睡着、手持物、附近实体、路径状态。

    路径状态里 active 表示 Baritone 正在寻路；它为 true 时不要直接发身体动作
    （use/look/click/switch_slot），否则会被 Baritone 抢走朝向。
    """
    return _wrap(lambda: op({"op": "state"}))


@mcp.tool()
def bot_chat_read(limit: int = 30, since_t: int = -1) -> dict:
    """读游戏里的聊天记录（也就是"听"玩家说话）。

    limit 最多取几条（1-500），since_t 只返回 t 大于它的新消息（t 是游戏 tick
    时间戳，用 bot_chat_wait 的返回值接着往下读）。
    """
    return _wrap(lambda: op({"op": "chatlog", "limit": max(1, min(500, limit)), "since": since_t}))


@mcp.tool()
def bot_chat_wait(timeout_s: float = 30.0, since_t: int = -1) -> dict:
    """等游戏里出现新聊天（玩家说话）再返回——这是"听"的主用法。

    超时返回空列表；把返回的 last_t 传回 since_t 就能接着等下一句。
    """
    deadline = time.time() + timeout_s
    last = since_t
    while time.time() < deadline:
        r = op({"op": "chatlog", "limit": 200, "since": last})
        msgs = r.get("messages", [])
        if msgs:
            last = max(m.get("t", 0) for m in msgs)
            return ok({"messages": msgs, "last_t": last})
        time.sleep(1.0)
    return ok({"messages": [], "last_t": last, "timeout": True})


@mcp.tool()
def bot_blocks(contains: Optional[str] = None, radius: int = 6, limit: int = 100) -> dict:
    """扫机器人周围的方块。contains 是不区分大小写的名字子串过滤（如 "bed"、 "log"）。"""
    payload = {"op": "blocks", "radius": radius, "limit": limit}
    if contains:
        payload["contains"] = contains
    return _wrap(lambda: op(payload))


@mcp.tool()
def bot_block(x: int, y: int, z: int) -> dict:
    """读某一格的方块名字。"""
    return _wrap(lambda: op({"op": "block", "pos": [x, y, z]}))


@mcp.tool()
def bot_inventory() -> dict:
    """机器人的背包（全部 46 格，含盔甲栏和副手）。

    每格报 slot（bot_click 用的菜单格号）和 container_slot（0-8 快捷栏、9-35 主包、
    36 脚 / 37 腿 / 38 胸 / 39 头、40 副手）。
    """
    return _wrap(lambda: op({"op": "inventory"}))


# ── moving ───────────────────────────────────────────────────────────────────

@mcp.tool()
def bot_goto(x: int, y: int, z: int, exact: bool = False) -> dict:
    """让机器人走到某处。exact=False 只看 x/z（高度随便），exact=True 精确到那一格。"""
    return _wrap(lambda: op({"op": "goto", "pos": [x, y, z], "exact": exact}))


@mcp.tool()
def bot_follow(player: str) -> dict:
    """跟随某个玩家（名字或 UUID）。"""
    return _wrap(lambda: op({"op": "follow", "uuid": player}))


@mcp.tool()
def bot_stop() -> dict:
    """停掉寻路和跟随——身体动作（use/look/click）之前先调它。"""
    return _wrap(lambda: op({"op": "stop_path"}))


# ── body actions ─────────────────────────────────────────────────────────────

@mcp.tool()
def bot_look(yaw: Optional[float] = None, pitch: Optional[float] = None,
             x: Optional[int] = None, y: Optional[int] = None, z: Optional[int] = None,
             face: str = "up", force: bool = False) -> dict:
    """只转朝向、不发交互。给 yaw/pitch，或给一个方块坐标（x,y,z）让它看向那格。

    Baritone 在寻路时会抢朝向，所以默认拒绝（body_busy）；force=True 先停掉它。
    """
    def run() -> dict:
        guard = _body_guard(force)
        if guard:
            return guard
        payload: dict = {"op": "look"}
        if x is not None and y is not None and z is not None:
            payload["pos"] = [x, y, z]
            payload["face"] = face
        elif yaw is not None:
            payload["yaw"] = yaw
            payload["pitch"] = pitch if pitch is not None else 0.0
        else:
            return fail("invalid_params", "给 yaw/pitch，或者给 x/y/z")
        return op(payload)
    return _wrap(run)


@mcp.tool()
def bot_use(x: int, y: int, z: int, face: str = "up", aim: bool = True, force: bool = False) -> dict:
    """右键一个方块（床、门、箱子、按钮；手里有方块就是放下去）。

    aim=False 保持当前朝向（配合 bot_look 定好的方向）；force=True 时先停掉 Baritone。
    放床这类"朝向决定结果"的动作：先 bot_look，再 bot_use(aim=False)。
    """
    def run() -> dict:
        guard = _body_guard(force)
        if guard:
            return guard
        return op({"op": "use", "pos": [x, y, z], "face": face, "aim": aim})
    return _wrap(run)


@mcp.tool()
def bot_click(slot: int, click: str = "pickup", button: int = 0, force: bool = False) -> dict:
    """一次容器点击（和鼠标点背包一样）。穿盔甲 = 对着那件盔甲 click="quick_move"。

    click 可选 pickup / quick_move / swap / clone / throw / quick_craft / pickup_all。
    """
    def run() -> dict:
        guard = _body_guard(force)
        if guard:
            return guard
        return op({"op": "click", "slot": slot, "click": click, "button": button})
    return _wrap(run)


@mcp.tool()
def bot_switch_slot(slot: int, force: bool = False) -> dict:
    """切换快捷栏选中格（0-8）。"""
    def run() -> dict:
        guard = _body_guard(force)
        if guard:
            return guard
        return op({"op": "switch_slot", "slot": slot})
    return _wrap(run)


# ── talking ──────────────────────────────────────────────────────────────────

@mcp.tool()
def bot_chat_send(text: str) -> dict:
    """让机器人在游戏里说话。以 / 开头是服务器命令，以 # 开头是 Baritone 指令。

    离线登录没有聊天签名，消息在服务器日志里带 [Not Secure] 前缀。
    """
    return _wrap(lambda: op({"op": "chat", "text": text}))


@mcp.tool()
def bot_baritone(command: str) -> dict:
    """发一条 Baritone 指令（自动补 # 前缀）。例如 goto / mine oak_log / follow players / cancel / set。

    指令的回复会进聊天，用 bot_chat_read 或 bot_chat_wait 读。
    """
    cmd = command if command.startswith("#") else "#" + command
    return _wrap(lambda: op({"op": "chat", "text": cmd}))


# ── session ──────────────────────────────────────────────────────────────────

@mcp.tool()
def bot_connect(address: str = "127.0.0.1:25565") -> dict:
    """让客户端连进服务器（离线会话下 quickPlay 不触发，必须靠它）。"""
    return _wrap(lambda: op({"op": "connect", "address": address}))


@mcp.tool()
def bot_respawn() -> dict:
    """死亡后手动重生（平时 mod 会自动重生）。"""
    return _wrap(lambda: op({"op": "respawn"}))


@mcp.tool()
def bot_quit() -> dict:
    """退出游戏（客户端进程留着，随时能再 bot_connect）。"""
    return _wrap(lambda: op({"op": "quit"}))


if __name__ == "__main__":
    mcp.run()
