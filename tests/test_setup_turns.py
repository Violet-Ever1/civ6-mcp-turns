"""Quickstart stays in this checkout and probes only local MCP metrics."""

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "setup_turns", ROOT / "scripts" / "setup_turns.py"
)
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


def test_snippets_have_the_same_absolute_python_and_restricted_profile(tmp_path):
    path = deploy.python_path(tmp_path / "游戏 & King's Library 🚢")
    snippets = deploy.snippets(path)
    entry = tomllib.loads(snippets["toml"])["mcp_servers"]["civ6"]
    assert entry == json.loads(snippets["json"])["mcpServers"]["civ6"]
    assert entry["command"] == str(path)
    assert entry["args"][-2:] == ["-m", "civ_mcp"]
    assert "-I" in entry["args"]
    assert entry["env"]["CIV_MCP_FAIR_PLAY"] == "1"
    for key in ("CIV_MCP_TELEMETRY_BUCKET", "CIV_MCP_ALERT_WEBHOOK"):
        assert not entry["env"][key]


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    for file in ("uv.lock", "pyproject.toml"):
        (root / file).touch()
    return root


def test_sync_pins_project_and_uses_frozen_inputs(checkout, monkeypatch):
    called = []

    def command(args, **options):
        called.append((args, options))

    monkeypatch.setattr(subprocess, "run", command)
    for key in (
        "UV_ACTIVE",
        "UV_PROJECT_ENVIRONMENT",
        "VIRTUAL_ENV",
        "UV_PROJECT",
        "UV_CONFIG_FILE",
    ):
        monkeypatch.setenv(key, "other")
    monkeypatch.setenv("BOOTSTRAP_UV", "uv")
    deploy.sync(checkout, offline=True)
    ((args, options),) = called
    assert args[:3] == ["uv", "sync", "--locked"]
    assert args[args.index("--python") + 1] == "3.12"
    assert all(
        flag in args for flag in ("--offline", "--inexact", "--no-python-downloads")
    )
    assert options["check"] and options["cwd"] == checkout and not options.get("shell")
    env = options["env"]
    assert env["UV_PROJECT_ENVIRONMENT"] == str(checkout / ".venv")
    assert all(
        key not in env
        for key in ("UV_ACTIVE", "VIRTUAL_ENV", "UV_PROJECT", "UV_CONFIG_FILE")
    )
    assert os.environ["VIRTUAL_ENV"] == "other"


def test_existing_project_python_is_preserved(checkout, monkeypatch):
    py = deploy.python_path(checkout)
    py.parent.mkdir(parents=True)
    py.touch()
    (checkout / ".venv" / "pyvenv.cfg").touch()
    commands = []
    monkeypatch.setattr(subprocess, "run", lambda args, **_: commands.append(args))
    monkeypatch.setenv("BOOTSTRAP_UV", "uv")
    deploy.sync(checkout, offline=False)
    assert "--offline" not in commands[0]
    assert commands[0][commands[0].index("--python") + 1] == str(py)


def test_refuse_unrelated_folder_and_incomplete_checkout(checkout):
    env = checkout / ".venv"
    env.mkdir()
    (env / "owner").write_text("untouched", encoding="utf8")
    with pytest.raises(RuntimeError, match="existing"):
        deploy.sync(checkout, offline=True)
    assert (env / "owner").read_text(encoding="utf8") == "untouched"
    (checkout / "uv.lock").unlink()
    with pytest.raises(RuntimeError, match="whole repository"):
        deploy.checked_root(checkout)


def test_check_only_never_installs(checkout, monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", checkout)
    monkeypatch.setattr(
        deploy, "sync", lambda *_a, **_kw: pytest.fail("unexpected installation")
    )
    monkeypatch.setattr(sys, "argv", ["setup_turns.py", "--check"])
    with pytest.raises(RuntimeError, match="Missing project Python"):
        deploy.main()


def test_broken_interpreter_stops_without_recursively_spawning(checkout, monkeypatch):
    py = deploy.python_path(checkout)
    py.parent.mkdir(parents=True)
    py.touch()
    (checkout / ".venv" / "pyvenv.cfg").touch()
    monkeypatch.setattr(deploy, "ROOT", checkout)
    monkeypatch.setattr(sys, "argv", ["setup_turns.py", "--check"])
    monkeypatch.setattr(sys, "executable", str(py))
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("recursion"))
    with pytest.raises(RuntimeError, match="did not activate"):
        deploy.main()


@pytest.mark.parametrize(
    "mode",
    ["ok", "text", "missing", "legacy", "cursor", "metrics_error", "not_isolated"],
)
def test_probe_only_reads_empty_metrics(mode):
    calls = []

    class Session:
        async def initialize(self):
            calls.append("init")

        async def list_tools(self):
            calls.append("list")
            names = sorted(deploy.TOOLS)
            if mode == "missing":
                names.pop()
            if mode == "legacy":
                names.append("run_lua")
            return SimpleNamespace(
                tools=[SimpleNamespace(name=name) for name in names],
                next_cursor="more" if mode == "cursor" else None,
            )

        async def call_tool(self, name, args):
            assert name == "get_turn_metrics" and args == {"limit": 1}
            calls.append(name)
            return SimpleNamespace(
                is_error=mode == "metrics_error",
                content=[SimpleNamespace(text='{"samples":[]}')],
                structured_content=None
                if mode == "text"
                else {"samples": [{}] if mode == "not_isolated" else []},
            )

    if mode in ("ok", "text"):
        asyncio.run(deploy.probe_session(Session()))
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(deploy.probe_session(Session()))
    assert calls == ["init", "list"] + (
        [] if mode in ("legacy", "missing", "cursor") else ["get_turn_metrics"]
    )


def test_live_stdio_health_uses_disposable_profile(tmp_path, monkeypatch):
    # Starts only the stdio server. It never queries a game or opens FireTuner.
    home = tmp_path / "isolated"
    home.mkdir()
    untouched = tmp_path / "existing.sqlite3"
    monkeypatch.setenv("CIV_MCP_TURN_DB", str(untouched))
    monkeypatch.setenv("CIV_MCP_FAIR_PLAY", "0")
    asyncio.run(deploy.probe(Path(sys.executable), home))
    assert (home / "health.sqlite3").is_file()
    assert (home / ".civ6-mcp" / "heartbeat.json").is_file()
    assert not untouched.exists()
