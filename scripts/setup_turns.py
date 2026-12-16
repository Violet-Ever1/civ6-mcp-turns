"""Install this checkout and verify the restricted MCP profile, without a game.

The diagnostics run under the local virtual environment. A temporary home,
database and working directory keep the check away from personal sessions.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = {
    "get_turn_snapshot",
    "execute_turn_plan",
    "advance_until_event",
    "get_turn_metrics",
}
ENVIRONMENT = {
    "CIV_MCP_FAIR_PLAY": "1",
    "CIV_MCP_DISABLE_WEB": "1",
    "CIV_MCP_AUTO_RECOVER": "0",
    "CIV_MCP_TELEMETRY_BUCKET": "",
    "CIV_MCP_ALERT_WEBHOOK": "",
}
PY_FLAGS = ["-I", "-B", "-X", "utf8"]


def python_path(root: Path) -> Path:
    return root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def server_entry(python: Path) -> dict:
    return {
        "command": str(python),
        "args": [*PY_FLAGS, "-m", "civ_mcp"],
        "env": ENVIRONMENT.copy(),
    }


def snippets(python: Path) -> dict[str, str]:
    entry = server_entry(python)

    def quote(value):
        return json.dumps(value, ensure_ascii=False)

    toml = "\n".join(
        [
            "[mcp_servers.civ6]",
            "command = " + quote(entry["command"]),
            "args = " + quote(entry["args"]),
            "",
            "[mcp_servers.civ6.env]",
            *(f"{key} = {quote(value)}" for key, value in entry["env"].items()),
        ]
    )
    if tomllib.loads(toml)["mcp_servers"]["civ6"] != entry:
        raise ValueError("The executable path could not be represented in TOML.")
    return {
        "toml": toml,
        "json": json.dumps(
            {"mcpServers": {"civ6": entry}}, ensure_ascii=False, indent=2
        ),
    }


def checked_root(root: Path) -> Path:
    if not (root / "uv.lock").is_file() or not (root / "pyproject.toml").is_file():
        raise RuntimeError("Extract or clone the whole repository before installing.")
    env = root / ".venv"
    if env.is_symlink() or env.is_junction():
        raise RuntimeError("Refusing a redirected .venv. Use a fresh checkout.")
    if env.exists() and (
        not env.is_dir() or (any(env.iterdir()) and not (env / "pyvenv.cfg").is_file())
    ):
        raise RuntimeError(
            "The existing .venv is not a Python environment. Use a fresh checkout."
        )
    return python_path(root)


def sync(root: Path, *, offline: bool) -> None:
    interpreter = checked_root(root)
    uv = os.environ.get("BOOTSTRAP_UV") or shutil.which("uv")
    if not uv:
        raise RuntimeError("Install uv and reopen the terminal.")
    # Pin this checkout. Never install into an unrelated active environment.
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "UV_ACTIVE",
            "VIRTUAL_ENV",
            "UV_PROJECT",
            "UV_CONFIG_FILE",
            "UV_NO_INSTALL_PROJECT",
            "UV_NO_INSTALL_WORKSPACE",
            "UV_PYTHON",
            "PYTHONPATH",
            "PYTHONHOME",
        }
    }
    env["UV_PROJECT_ENVIRONMENT"] = str(root / ".venv")
    # --no-config also ignores .python-version. Pin fresh installs to 3.12
    # and preserve an existing compatible project interpreter on upgrades.
    selected = str(interpreter) if interpreter.is_file() else "3.12"
    command = [
        uv,
        "sync",
        "--locked",
        "--no-dev",
        "--inexact",
        "--no-config",
        "--python",
        selected,
    ]
    if offline:
        command.extend(["--offline", "--no-python-downloads"])
    subprocess.run(command, cwd=root, env=env, stdout=sys.stderr, check=True)


async def probe_session(session) -> None:
    await session.initialize()
    result = await session.list_tools()
    names = [tool.name for tool in result.tools]
    if len(names) != len(TOOLS) or set(names) != TOOLS or result.next_cursor:
        raise RuntimeError(
            "Expected only the four fair-play tools. Check this installation."
        )
    response = await session.call_tool("get_turn_metrics", {"limit": 1})
    metrics = response.structured_content
    if metrics is None and not response.is_error and len(response.content) == 1:
        metrics = json.loads(response.content[0].text)
    if response.is_error or metrics != {"samples": []}:
        raise RuntimeError("The isolated SQLite metrics check failed.")


async def probe(python: Path, home: Path) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from civ_mcp.turns.state import script

    for name in ("common", "end", "orders", "poll", "report", "snapshot"):
        if not script(name).strip():
            raise RuntimeError(f"Missing Lua resource: {name}")
    db = home / "health.sqlite3"
    entry = server_entry(python)
    entry["env"].update(
        HOME=str(home),
        USERPROFILE=str(home),
        APPDATA=str(home),
        LOCALAPPDATA=str(home),
        CIV_MCP_TURN_DB=str(db),
    )
    params = StdioServerParameters(**entry, cwd=str(home))
    async with (
        asyncio.timeout(30),
        stdio_client(params) as io,
        ClientSession(*io) as session,
    ):
        await probe_session(session)
    if not db.is_file():
        raise RuntimeError("The MCP service did not create its diagnostic database.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="check existing project environment only"
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="require a cached Python and dependencies",
    )
    parser.add_argument("--format", choices=("toml", "json", "both"), default="both")
    args = parser.parse_args()
    python = checked_root(ROOT)
    if not args.check:
        sync(ROOT, offline=args.offline)
    if not python.is_file():
        raise RuntimeError("Missing project Python. Run quickstart again.")
    if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        if Path(sys.executable).absolute() == python.absolute():
            raise RuntimeError("The project Python did not activate its .venv.")
        # Only the project environment needs the MCP SDK. Bootstrap with stdlib.
        return subprocess.run(
            [
                str(python),
                *PY_FLAGS,
                str(Path(__file__).resolve()),
                "--check",
                "--format",
                args.format,
            ],
            cwd=ROOT,
            check=False,
        ).returncode

    with tempfile.TemporaryDirectory(prefix="civ-turn-check-") as folder:
        asyncio.run(probe(python, Path(folder)))
    print(
        "OK: local MCP handshake, 4 fair-play tools, 6 Lua resources, temporary SQLite. "
        "No game connection tested.",
        file=sys.stderr,
    )
    for kind, text in snippets(python).items():
        if args.format == "both":
            print(f"\n--- {kind.upper()} ---")
        if args.format in ("both", kind):
            print(text)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (
        ExceptionGroup,
        ImportError,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.CalledProcessError,
    ) as error:
        while isinstance(error, ExceptionGroup):
            error = error.exceptions[0]
        print(
            f"Setup failed: {error or type(error).__name__}. Check uv, Python 3.12 and the project path.",
            file=sys.stderr,
        )
        sys.exit(1)
