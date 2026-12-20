"""Offline checks for the WhatsApp MCP server closing a session nobody uses (app/mcp/server.py,
IdleExit). The Claude app keeps a session's process for days after its last message, each one
holding ~50 MB on the server, so a session with no tool call for MCP_IDLE_EXIT_MINUTES exits.

  1. IdleExit with a hand-moved clock: what counts as use, what never gets cut.
  2. `python -m app.mcp --fake` as a real subprocess whose stdin stays open, the way an idle Claude
     session holds it: it exits by itself, a tool call restarts the wait, a kept client stays.

    cd "Lisa flow" && python tests/run_mcp_idle.py

Layer 2 needs the `mcp` package (requirements-mcp.txt); without it, it prints SKIPPED.
Exits non-zero if any check fails."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from app.mcp.server import IdleExit, idle_from_env  # noqa: E402

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    tail = f"  ({detail})" if detail else ""
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}{tail}")
    _checks["pass" if cond else "fail"] += 1


class Closer:
    closed = False

    async def aclose(self) -> None:
        self.closed = True


async def unit_checks() -> None:
    print("IdleExit")
    now = [1000.0]
    idle = IdleExit(600, keep=("claude-ai",), clock=lambda: now[0])
    check("a new session is not due", not idle.due())
    now[0] += 599
    check("nor just under the limit", not idle.due())
    now[0] += 1
    check("due at the limit", idle.due())
    with idle:
        now[0] += 5000
        check("never while a call is in flight, however long it runs", not idle.due())
    check("a finished call restarts the wait", not idle.due())
    now[0] += 600
    check("and it is due again one limit later", idle.due())
    idle.saw("claude-code 2.1.347")
    check("a Claude Code session is closed", idle.due())
    idle.saw(None)
    check("a call with no client name keeps the one already seen", idle.client == "claude-code 2.1.347")
    idle.saw("Claude-AI 1.2")
    check("a kept client is never due", not idle.due())
    off = IdleExit(0, clock=lambda: now[0])
    now[0] += 10 ** 7
    check("0 turns it off", not off.due())

    check("the default is 180 minutes, keeping the desktop chat app",
          idle_from_env({}) == (10800.0, ("claude-ai",)))
    check("minutes and names come from the env",
          idle_from_env({"MCP_IDLE_EXIT_MINUTES": "30", "MCP_IDLE_KEEP_CLIENTS": "A, b"})
          == (1800.0, ("a", "b")))
    check("an empty keep list keeps nobody",
          idle_from_env({"MCP_IDLE_KEEP_CLIENTS": ""})[1] == ())
    check("a negative limit is off", idle_from_env({"MCP_IDLE_EXIT_MINUTES": "-1"})[0] == 0)
    check("nonsense falls back to the default",
          idle_from_env({"MCP_IDLE_EXIT_MINUTES": "soon"})[0] == 10800.0)

    exits, closer = [], Closer()
    fast = IdleExit(0.05, on_exit=lambda: exits.append(1))
    await asyncio.wait_for(fast.watch([closer]), 5)
    check("the watcher closes the services, then exits", closer.closed and exits == [1])
    never = asyncio.create_task(IdleExit(0).watch([]))
    await asyncio.sleep(0.05)
    check("with the limit off the watcher just ends", never.done())


# --- 2. the real entry point, its stdin held open -------------------------------------------------

class Session:
    """`python -m app.mcp --fake` spoken to in raw JSON lines, so stdin stays open afterwards."""

    def __init__(self, proc):
        self.proc, self.n = proc, 0

    @classmethod
    async def start(cls, minutes: str, *, client: str = "claude-code", keep=None) -> "Session":
        env = {**os.environ, "PYTHONPATH": HERE, "MCP_IDLE_EXIT_MINUTES": minutes}
        env.pop("MCP_IDLE_KEEP_CLIENTS", None)
        if keep is not None:
            env["MCP_IDLE_KEEP_CLIENTS"] = keep
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.mcp", "--fake", cwd=HERE, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        s = cls(proc)
        await s.ask("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                   "clientInfo": {"name": client, "version": "1"}})
        s.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await s.ask("tools/list", {})
        return s

    def send(self, msg: dict) -> None:
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())

    async def ask(self, method: str, params: dict) -> dict:
        self.n += 1
        self.send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        while True:
            line = await asyncio.wait_for(self.proc.stdout.readline(), 20)
            if not line:
                raise RuntimeError("the server closed its output")
            msg = json.loads(line)
            if msg.get("id") == self.n:
                return msg

    async def exited_within(self, seconds: float):
        try:
            return await asyncio.wait_for(self.proc.wait(), seconds)
        except asyncio.TimeoutError:
            return None

    async def stop(self) -> None:
        if self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()


async def stdio_checks() -> None:
    print("stdio (python -m app.mcp --fake, stdin held open)")
    try:
        import mcp  # noqa: F401
    except ImportError:
        print("  SKIPPED: the mcp package is not installed")
        return
    limit = 1.5  # seconds
    minutes = str(limit / 60)

    s = await Session.start(minutes)
    started = time.monotonic()
    code = await s.exited_within(15)
    took = time.monotonic() - started
    err = (await s.proc.stderr.read()).decode()
    check("an unused session exits by itself, cleanly", code == 0, f"code {code}")
    check("not before the limit", took >= limit - 0.5, f"{took:.1f}s")
    check("it says why on stderr, and how to come back",
          "no tool call" in err and "/mcp" in err, err.strip()[:80])
    out = await s.proc.stdout.read()
    check("nothing but protocol went to stdout", out == b"")
    await s.stop()

    s = await Session.start(minutes)
    for _ in range(3):  # 3 s of use, twice the limit
        await asyncio.sleep(1.0)
        res = await s.ask("tools/call", {"name": "find_contact", "arguments": {"query": "carla"}})
        ok = "Carla Mendes" in res["result"]["content"][0]["text"]
    check("a session in use stays up past the limit, and answers", ok and s.proc.returncode is None)
    for _ in range(3):  # pings and tool listings are not use
        await asyncio.sleep(0.4)
        if s.proc.returncode is None:
            try:
                await s.ask("ping", {})
            except Exception:
                break
    check("pings do not keep it up", await s.exited_within(15) == 0)
    await s.stop()

    s = await Session.start(minutes, client="claude-ai")
    check("the desktop chat app's session stays", await s.exited_within(limit * 2.5) is None)
    await s.stop()

    s = await Session.start(minutes, client="claude-ai", keep="")
    check("unless the keep list is emptied", await s.exited_within(15) == 0)
    await s.stop()

    s = await Session.start("0")
    check("0 minutes never closes it", await s.exited_within(limit * 2) is None)
    s.proc.stdin.close()
    check("and it still ends when the client hangs up", await s.exited_within(15) is not None)
    await s.stop()


async def main() -> int:
    await unit_checks()
    await stdio_checks()
    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
