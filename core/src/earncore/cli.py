"""`earnmcp` command line.

    earnmcp [serve]              run the MCP server over stdio (what Claude Code launches)
    earnmcp init                 setup wizard: config, keys, Telegram login, connect to Claude Code
    earnmcp doctor               what each module needs, in plain words
    earnmcp login telegram       log the telegram_nft module into your Telegram account
    earnmcp call <tool> k=v ...  run any module tool from the terminal
    earnmcp status | pnl [--simulated] | pending
    earnmcp approve <id> | reject <id> | stop | resume
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from earncore.config import DEFAULT_HOME, find_home, template_text
from earncore.secrets import install_log_masking, refresh_dotenv

REPO = "git+https://github.com/singidranta/EarnMcp"
MODULES = {
    "services": "paid tasks: GitHub bounties, Freelancer.com, FL.ru (works without keys)",
    "markets": "crypto market analysis and trading (data works without keys)",
    "telegram_nft": "your Telegram account + Telegram Gifts / Portals / Getgems reselling",
    "creative": "AI 3D models (Meshy/Tripo), images, stickers, selling on Gumroad",
}
SECRET_WORDS = ("KEY", "TOKEN", "HASH", "SECRET", "MNEMONIC", "PASSWORD")

# ---------------------------------------------------------------- small helpers


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _tty() -> bool:
    return sys.stdin.isatty()


def ask(question: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        ans = input(f"{question}{suffix}: ").strip()
    except EOFError:
        ans = ""
    return ans or default


def yes(question: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    try:
        ans = input(f"{question} [{d}]: ").strip().lower()
    except EOFError:
        ans = ""
    return default if not ans else ans in ("y", "yes", "д", "да")


def parse_env_template(text: str) -> list[dict[str, Any]]:
    """Groups from env.example: [{module, title, keys: [(KEY, hint)]}]."""
    groups: list[dict[str, Any]] = []
    hint = ""
    for line in text.splitlines():
        m = re.match(r"#\s*---\s*(\w+):\s*(.*)", line)
        if m:
            groups.append({"module": m.group(1), "title": m.group(2), "keys": []})
            continue
        m = re.match(r"#\s*([A-Z0-9_]+):\s*(.*)", line)
        if m:
            hint = m.group(2)
            continue
        m = re.match(r"([A-Z0-9_]+)=", line)
        if m and groups:
            groups[-1]["keys"].append((m.group(1), hint))
            hint = ""
    return groups


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip("'\"")
    return out


def write_env(path: Path, values: dict[str, str]) -> None:
    """Template layout with values filled in; unknown existing keys kept at the end."""
    lines, seen = [], set()
    for line in template_text("env.example").splitlines():
        m = re.match(r"([A-Z0-9_]+)=", line)
        if m:
            k = m.group(1)
            seen.add(k)
            v = values.get(k, "")
            line = f'{k}="{v}"' if " " in v else f"{k}={v}"
        lines.append(line)
    extra = {k: v for k, v in values.items() if k not in seen}
    if extra:
        lines += ["", "# --- other"] + [f"{k}={v}" for k, v in extra.items()]
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)


def set_enabled(config_text: str, modules: list[str]) -> str:
    lst = ", ".join(f'"{m}"' for m in modules)
    return re.sub(r"(?m)^enabled\s*=\s*\[[^\]]*\]", f"enabled = [{lst}]", config_text, count=1)


def set_bot_enabled(config_text: str, on: bool) -> str:
    return re.sub(r"(\[notify\.telegram_bot\][^\[]*?enabled\s*=\s*)(true|false)",
                  lambda m: m.group(1) + ("true" if on else "false"), config_text, count=1, flags=re.S)


def server_command() -> list[str]:
    """How Claude Code should start the server on this machine."""
    exe = Path(sys.argv[0]).resolve()
    ephemeral = any(part in str(exe) for part in ("/.cache/uv/", "/uv/cache/", "archive-v0"))
    if exe.name == "earnmcp" and exe.exists() and not ephemeral:
        return [str(exe), "serve"]
    found = shutil.which("earnmcp")
    if found and not ephemeral:
        return [found, "serve"]
    return ["uvx", "--from", REPO, "earnmcp", "serve"]


def claude_add_args(claude: str, home: Path) -> list[str]:
    # the name goes first: `-e` takes several values and would swallow it
    return [claude, "mcp", "add", "earnmcp", "-s", "user", "-e", f"EARNMCP_HOME={home}",
            "--", *server_command()]


def register_claude(home: Path) -> str:
    claude = shutil.which("claude")
    if not claude:
        cmd = " ".join(server_command())
        return (f"Claude Code CLI not found. Add the server yourself:\n"
                f"  claude mcp add earnmcp -s user -e EARNMCP_HOME={home} -- {cmd}")
    subprocess.run([claude, "mcp", "remove", "-s", "user", "earnmcp"], capture_output=True)
    r = subprocess.run(claude_add_args(claude, home), capture_output=True, text=True)
    if r.returncode != 0:
        return f"claude mcp add failed: {(r.stderr or r.stdout).strip()}"
    return "Connected to Claude Code (user scope): the earnmcp server is available in every project."


# ---------------------------------------------------------------- runtime-backed commands


def _runtime():
    from earncore.server import make_runtime
    return make_runtime()


def _coerce(v: str) -> Any:
    try:
        return json.loads(v)
    except json.JSONDecodeError:
        return v


async def call_tool(rt, name: str, args: dict[str, Any]) -> Any:
    for ctx in rt.modules.values():
        for t in ctx.tools:
            if t.name == name:
                return await t.fn(**args)
    raise SystemExit(f"no tool {name!r}; module tools: "
                     + ", ".join(t.name for c in rt.modules.values() for t in c.tools))


async def telegram_login(rt) -> bool:
    if "telegram_nft" not in rt.modules:
        print("telegram_nft module is not enabled (earnmcp init, or [modules].enabled in config.toml)")
        return False
    me = await call_tool(rt, "telegram_nft_me", {})
    if isinstance(me, dict) and me.get("logged_in"):
        print(f"Already logged in as {me.get('username') or me.get('first_name') or me.get('id')}.")
        return True
    phone = ask("Phone number in international format (e.g. +79991234567)")
    res = await call_tool(rt, "telegram_nft_login_start", {"phone": phone})
    if res.get("status") == "already_logged_in":
        print("Already logged in.")
        return True
    if res.get("status") != "code_sent":
        print(f"Telegram: {res.get('error') or res}")
        return False
    for _ in range(3):
        code = ask("Code from the Telegram app")
        res = await call_tool(rt, "telegram_nft_login_code", {"code": code})
        if res.get("status") != "error" and "error" not in res:
            break
        print(f"Telegram: {res.get('error')}")
    while res.get("status") == "password_needed":
        pw = getpass.getpass("Two-step verification password: ")
        res = await call_tool(rt, "telegram_nft_login_password", {"password": pw})
        if "error" in res:
            print(f"Telegram: {res['error']}")
            res = {"status": "password_needed"} if yes("Try again?") else res
    if res.get("status") == "logged_in":
        who = res.get("me") or {}
        print(f"✓ Logged in to Telegram as {who.get('username') or who.get('first_name') or who.get('id')}.")
        return True
    print(f"Telegram login not finished: {res.get('error') or res}")
    return False


async def doctor(rt) -> int:
    refresh_dotenv(force=True)  # show keys as they are in .env right now
    st = await rt.status()
    env = {g["module"]: g for g in parse_env_template(template_text("env.example"))}
    print(f"config: {rt.config.root / 'config.toml'}"
          f"{'' if (rt.config.root / 'config.toml').exists() else '  (missing: run earnmcp init)'}")
    print(f"money:  {'DRY RUN (nothing real happens)' if rt.config.dry_run else 'LIVE'}, "
          f"default mode {rt.config.mode.value}, kill-switch {'ON' if st['kill_switch'] else 'off'}")
    bot = rt.notifier.bot() is not None
    print(f"approvals bot: {'✓ on' if bot else '• off (approve with: earnmcp approve <id>)'}\n")
    for name, err in st["failed_modules"].items():
        print(f"✗ {name}: failed to load — {err}")
    for name, m in st["modules"].items():
        h = m["health"]
        ok = h.get("ok", False)
        print(f"{'✓' if ok else '•'} {name}  [{m['mode']}{', dry run' if m['dry_run'] else ''}]  "
              f"{len(m['tools'])} tools")
        for key, hint in env.get(name, {}).get("keys", []):
            if not os.environ.get(key):
                optional = hint.lower().startswith("optional")
                text = re.sub(r"^optional,?\s*", "", hint, flags=re.I)
                print(f"    {'(optional) ' if optional else 'needs '}{key}: {text}")
        if name == "telegram_nft" and not h.get("telegram", {}).get("logged_in"):
            print("    not logged in: earnmcp login telegram")
    return 0


# ---------------------------------------------------------------- init wizard


def mask_value(key: str, value: str) -> str:
    if not value:
        return "—"
    if "MNEMONIC" in key:
        return f"set ({len(value.split())} words)"
    if not any(w in key for w in SECRET_WORDS):
        return value  # ids are not secret
    return f"••••{value[-4:]}" if len(value) > 8 else "set"


def saved_summary(enabled: list[str], values: dict[str, str], tg_session: bool, registered: bool) -> str:
    lines = ["Saved settings:", "  modules: " + (", ".join(enabled) or "none")]
    for g in parse_env_template(template_text("env.example")):
        if g["module"] != "core" and g["module"] not in enabled:
            continue
        have = [f"{k}={mask_value(k, values[k])}" for k, _ in g["keys"] if values.get(k)]
        lines.append(f"  [{g['module']}] " + (", ".join(have) if have else "no keys"))
    bot = values.get("EARN_BOT_TOKEN") and values.get("EARN_BOT_CHAT_ID")
    lines.append(f"  approvals bot: {'on' if bot else 'off'}")
    if "telegram_nft" in enabled:
        lines.append(f"  telegram: {'logged in (session saved)' if tg_session else 'not logged in'}")
    lines.append(f"  Claude Code: {'connected' if registered else 'not connected'}")
    return "\n".join(lines)


def ask_modules(current: list[str]) -> list[str]:
    print("Which modules should Claude use?")
    return [name for name, desc in MODULES.items() if yes(f"  {name} — {desc}", name in current)]


def ask_keys(values: dict[str, str], enabled: list[str], env_path: Path) -> None:
    print("\nKeys (Enter = keep current / skip, - = delete). They are stored only in", env_path)
    for g in parse_env_template(template_text("env.example")):
        if g["module"] != "core" and g["module"] not in enabled:
            continue
        print(f"\n[{g['module']}] {g['title']}")
        for key, hint in g["keys"]:
            have = f" [{mask_value(key, values[key])}, Enter keeps it]" if values.get(key) else ""
            prompt = f"  {key} — {hint}{have}: "
            secret = any(w in key for w in SECRET_WORDS)
            try:
                v = (getpass.getpass(prompt) if secret else input(prompt)).strip()
            except EOFError:
                v = ""
            if v == "-":  # a single dash clears the key
                values.pop(key, None)
            elif v:
                values[key] = v


def claude_registered(home: Path) -> bool:
    claude = shutil.which("claude")
    if not claude:
        return False
    try:
        r = subprocess.run([claude, "mcp", "get", "earnmcp"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and f"EARNMCP_HOME={home}" in r.stdout


def init(args: argparse.Namespace) -> int:
    home = Path(args.dir).expanduser().resolve() if args.dir else \
        Path(os.environ.get("EARNMCP_HOME", DEFAULT_HOME)).expanduser()
    interactive = _tty() and not args.yes
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    cfg_path, env_path = home / "config.toml", home / ".env"
    print(f"EarnMcp setup → {home}\n")

    first_run = not cfg_path.exists()
    cfg = cfg_path.read_text() if cfg_path.exists() else template_text("config.example.toml")
    m = re.search(r"(?m)^enabled\s*=\s*\[([^\]]*)\]", cfg)
    current = re.findall(r'"(\w+)"', m.group(1)) if m else list(MODULES)
    values = read_env(env_path)
    tg_session = (home / "data" / "telegram_nft" / "telegram.session").exists()
    registered = claude_registered(home)

    keep = False
    if not first_run:
        print(saved_summary(current, values, tg_session, registered))
        keep = not interactive or yes("\nContinue with these settings?")

    if keep:
        enabled = [n for n in MODULES if n in current] or list(MODULES)
    else:
        enabled = ask_modules(current) if interactive else ([n for n in MODULES if n in current] or list(MODULES))
        if interactive:
            ask_keys(values, enabled, env_path)
    cfg = set_enabled(cfg, enabled)
    write_env(env_path, values)
    cfg = set_bot_enabled(cfg, bool(values.get("EARN_BOT_TOKEN") and values.get("EARN_BOT_CHAT_ID")))
    cfg_path.write_text(cfg)
    cfg_path.chmod(0o600)
    print(f"\n✓ {cfg_path}\n✓ {env_path} (private, chmod 600)")

    os.environ["EARNMCP_HOME"] = str(home)
    for k, v in values.items():
        if v:
            os.environ.setdefault(k, v)

    if interactive and not tg_session and "telegram_nft" in enabled and values.get("TELEGRAM_NFT_API_ID") \
            and values.get("TELEGRAM_NFT_API_HASH") and yes("\nLog in to Telegram now?"):
        asyncio.run(_with_runtime(telegram_login))

    if not args.no_claude and not registered and (not interactive or yes("\nConnect to Claude Code now?")):
        print(register_claude(home))

    print()
    asyncio.run(_with_runtime(doctor, start=False))
    print("\nDone. Open Claude Code and say «зарабатывай» (or run /mcp__earnmcp__earn).\n"
          "Everything runs as a DRY RUN until you set  [money] dry_run = false  in "
          f"{cfg_path}.\nChange keys or modules any time: earnmcp init "
          "(new keys in .env are picked up live, no restart needed)")
    return 0


async def _with_runtime(fn, start: bool = True):
    rt = _runtime()
    if start:
        await rt.start(background=False)
    try:
        return await fn(rt)
    finally:
        if start:
            await rt.stop()


# ---------------------------------------------------------------- entry point


async def _admin(args: argparse.Namespace) -> int:
    rt = _runtime()
    g = rt.guard
    if args.cmd == "status":
        _print(await rt.status())
    elif args.cmd == "doctor":
        return await doctor(rt)
    elif args.cmd == "pnl":
        _print(rt.ledger.pnl(simulated=args.simulated))
    elif args.cmd == "pending":
        _print(g.pending())
    elif args.cmd == "approve":
        await rt.start(background=False)  # modules may need live clients to execute
        try:
            _print((await g.approve(args.id)).as_dict())
        finally:
            await rt.stop()
    elif args.cmd == "reject":
        _print((await g.reject(args.id)).as_dict())
    elif args.cmd == "stop":
        g.stop("cli")
        print("kill-switch ON")
    elif args.cmd == "resume":
        g.resume()
        print("kill-switch OFF")
    elif args.cmd == "call":
        kv = dict(a.split("=", 1) for a in args.args)
        await rt.start(background=False)
        try:
            _print(await call_tool(rt, args.tool, {k: _coerce(v) for k, v in kv.items()}))
        finally:
            await rt.stop()
    elif args.cmd == "login":
        await rt.start(background=False)
        try:
            return 0 if await telegram_login(rt) else 1
        finally:
            await rt.stop()
    return 0


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="earnmcp", description="EarnMcp: MCP server for making money with Claude")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="run the MCP server over stdio (default)")
    ip = sub.add_parser("init", help="setup wizard: config, keys, Telegram login, Claude Code")
    ip.add_argument("--dir", help=f"where to keep config and data (default {DEFAULT_HOME})")
    ip.add_argument("--yes", action="store_true", help="non-interactive: defaults, no questions")
    ip.add_argument("--no-claude", action="store_true", help="don't register in Claude Code")
    sub.add_parser("doctor", help="what each module still needs")
    lp = sub.add_parser("login", help="log a module into an account")
    lp.add_argument("service", choices=["telegram"])
    cp = sub.add_parser("call", help="run a module tool: earnmcp call markets_ticker symbol=TON/USDT")
    cp.add_argument("tool")
    cp.add_argument("args", nargs="*", help="key=value (values parsed as JSON when possible)")
    sub.add_parser("status", help="modules, modes, limits, balances (JSON)")
    pp = sub.add_parser("pnl", help="profit and loss")
    pp.add_argument("--simulated", action="store_true")
    sub.add_parser("pending", help="actions waiting for your approval")
    for c in ("approve", "reject"):
        sub.add_parser(c, help=f"{c} a pending action").add_argument("id")
    sub.add_parser("stop", help="kill-switch on")
    sub.add_parser("resume", help="kill-switch off")
    args = p.parse_args(argv)

    serving = args.cmd in (None, "serve")
    # stdout belongs to the MCP protocol when serving: logs always go to stderr
    logging.basicConfig(level=logging.INFO if serving else logging.WARNING, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_log_masking()
    if serving:
        from earncore.server import serve
        serve()
    elif args.cmd == "init":
        raise SystemExit(init(args))
    else:
        raise SystemExit(asyncio.run(_admin(args)))


if __name__ == "__main__":
    main()
