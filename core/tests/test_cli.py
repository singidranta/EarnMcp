import builtins
import getpass
import os
import stat
from argparse import Namespace

from earncore import cli
from earncore.config import load_config, template_text


def test_env_template_roundtrip(tmp_path):
    groups = cli.parse_env_template(template_text("env.example"))
    mods = [g["module"] for g in groups]
    assert mods == ["core", "telegram_nft", "markets", "creative", "services"]
    keys = {k for g in groups for k, _ in g["keys"]}
    assert {"TELEGRAM_NFT_API_ID", "SERVICES_GITHUB_TOKEN", "EARN_BOT_TOKEN"} <= keys
    p = tmp_path / ".env"
    cli.write_env(p, {"TELEGRAM_NFT_API_ID": "123", "TELEGRAM_NFT_TON_MNEMONIC": "a b c", "X_OTHER": "1"})
    back = cli.read_env(p)
    assert back["TELEGRAM_NFT_API_ID"] == "123" and back["TELEGRAM_NFT_TON_MNEMONIC"] == "a b c"
    assert back["X_OTHER"] == "1" and back["SERVICES_GITHUB_TOKEN"] == ""
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_config_edits_keep_valid_toml():
    import tomllib

    cfg = template_text("config.example.toml")
    cfg = cli.set_bot_enabled(cli.set_enabled(cfg, ["markets", "services"]), True)
    raw = tomllib.loads(cfg)
    assert raw["modules"]["enabled"] == ["markets", "services"]
    assert raw["notify"]["telegram_bot"]["enabled"] is True
    assert raw["money"]["dry_run"] is True


def test_init_interactive(tmp_path, monkeypatch):
    answers = iter([])  # plain inputs (ids) left empty
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(answers, ""))
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "SECRET123" if "OPENAI" in prompt else "")
    monkeypatch.setattr(cli, "_tty", lambda: True)
    monkeypatch.setattr(cli, "yes", lambda q, d=True: {"services": True, "creative": True}.get(
        next((m for m in cli.MODULES if f" {m} " in q), ""), False))
    for k in list(os.environ):
        if k.startswith(("CREATIVE_", "EARNMCP_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(cli, "claude_registered", lambda home: False)
    home = tmp_path / "h"
    assert cli.init(Namespace(dir=str(home), yes=False, no_claude=True)) == 0
    cfg = load_config(home / "config.toml")
    assert cfg.enabled == ["services", "creative"]
    assert cli.read_env(home / ".env")["CREATIVE_OPENAI_KEY"] == "SECRET123"

    # second run: shows saved settings and keeps them without asking keys again
    asked = []
    monkeypatch.setattr(cli, "yes", lambda q, d=True: asked.append(q) or "Continue" in q)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": (_ for _ in ()).throw(AssertionError(prompt)))
    assert cli.init(Namespace(dir=str(home), yes=False, no_claude=True)) == 0
    assert any("Continue with these settings" in q for q in asked)
    assert not any(" services " in q for q in asked)  # modules not asked again
    assert cli.read_env(home / ".env")["CREATIVE_OPENAI_KEY"] == "SECRET123"
    assert load_config(home / "config.toml").enabled == ["services", "creative"]


def test_load_config_without_file_uses_safe_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("EARNMCP_HOME", str(tmp_path / "empty"))
    cfg = load_config()
    assert cfg.dry_run is True and cfg.mode.value == "manual"


def test_claude_add_puts_name_before_env(tmp_path):
    args = cli.claude_add_args("claude", tmp_path)
    assert args[:4] == ["claude", "mcp", "add", "earnmcp"]
    assert args.index("earnmcp") < args.index("-e") < args.index("--")


def test_saved_summary_masks_secrets():
    text = cli.saved_summary(["telegram_nft"], {"TELEGRAM_NFT_API_ID": "123456",
                                               "TELEGRAM_NFT_API_HASH": "0123456789abcdef",
                                               "TELEGRAM_NFT_TON_MNEMONIC": "a b c d"}, True, False)
    assert "0123456789abcdef" not in text and "••••cdef" in text
    assert "123456" in text and "set (4 words)" in text and "logged in" in text
