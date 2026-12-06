"""Live .env reload: keys added/changed/removed in .env are seen without a restart,
and real environment variables keep precedence over .env."""

import os

import pytest

from earncore import secrets
from earncore.config import load_config
from earncore.secrets import MissingSecret, get_secret, mask


@pytest.fixture
def envfile(tmp_path, monkeypatch):
    monkeypatch.setattr(secrets, "_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(secrets, "_from_dotenv", {})
    monkeypatch.setattr(secrets, "_dotenv_path", None)
    monkeypatch.setattr(secrets, "_dotenv_sig", None)
    for k in ("XRL_KEY", "XRL_OTHER", "XRL_REAL", "XRL_LATE"):
        monkeypatch.delenv(k, raising=False)
    p = tmp_path / ".env"
    yield p
    for k in ("XRL_KEY", "XRL_OTHER", "XRL_REAL", "XRL_LATE"):
        os.environ.pop(k, None)


def write(p, text):
    p.write_text(text)
    st = p.stat()  # make sure the change is visible even on coarse-mtime filesystems
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def test_add_change_remove_live(envfile):
    write(envfile, "XRL_OTHER=1\n")
    secrets.load_dotenv(envfile)
    assert get_secret("XRL_KEY", required=False) is None
    with pytest.raises(MissingSecret, match="no restart"):
        get_secret("XRL_KEY")

    write(envfile, "XRL_OTHER=1\nXRL_KEY=first-value-123\n")
    assert get_secret("XRL_KEY") == "first-value-123"

    write(envfile, "XRL_OTHER=1\nXRL_KEY='second-value-4567'\n")
    assert get_secret("XRL_KEY") == "second-value-4567"
    assert mask("token second-value-4567") == "token ***"

    write(envfile, "XRL_OTHER=1\n")
    assert get_secret("XRL_KEY", required=False) is None
    assert "XRL_KEY" not in os.environ


def test_file_created_after_start(envfile):
    secrets.load_dotenv(envfile)  # no .env yet
    assert get_secret("XRL_LATE", required=False) is None
    write(envfile, "XRL_LATE=late-value-99\n")
    assert get_secret("XRL_LATE") == "late-value-99"


def test_real_env_keeps_precedence(envfile, monkeypatch):
    monkeypatch.setenv("XRL_REAL", "from-process-env")
    write(envfile, "XRL_REAL=from-dotenv-1\n")
    secrets.load_dotenv(envfile)
    assert get_secret("XRL_REAL") == "from-process-env"
    write(envfile, "XRL_REAL=from-dotenv-2\n")
    assert get_secret("XRL_REAL") == "from-process-env"
    write(envfile, "")  # removing it from .env must not delete the real variable
    assert get_secret("XRL_REAL") == "from-process-env"


def test_set_from_outside_after_load_wins(envfile, monkeypatch):
    write(envfile, "XRL_KEY=dotenv-value-1\n")
    secrets.load_dotenv(envfile)
    assert get_secret("XRL_KEY") == "dotenv-value-1"
    monkeypatch.setenv("XRL_KEY", "set-by-someone-else")
    write(envfile, "XRL_KEY=dotenv-value-2\n")
    assert get_secret("XRL_KEY") == "set-by-someone-else"


def test_rate_limited(envfile, monkeypatch):
    monkeypatch.setattr(secrets, "_MIN_INTERVAL", 3600.0)
    write(envfile, "XRL_KEY=aaaaaa1\n")
    secrets.load_dotenv(envfile)
    write(envfile, "XRL_KEY=bbbbbb22\n")
    assert get_secret("XRL_KEY") == "aaaaaa1"  # within the interval: no re-read
    assert secrets.refresh_dotenv(force=True) is True
    assert get_secret("XRL_KEY") == "bbbbbb22"
    assert secrets.refresh_dotenv(force=True) is False  # unchanged file: nothing to do


def test_load_config_watches_dotenv(envfile, monkeypatch):
    monkeypatch.delenv("EARNMCP_DATA", raising=False)
    write(envfile, "XRL_KEY=cfg-value-1\n")
    load_config(envfile.parent / "config.toml")  # no config.toml: packaged defaults
    assert get_secret("XRL_KEY") == "cfg-value-1"
    write(envfile, "XRL_KEY=cfg-value-22\n")
    assert get_secret("XRL_KEY") == "cfg-value-22"
