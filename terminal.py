#!/usr/bin/env python3
"""Interactive control terminal for the Discord message logger.

Run this file, or use a one-shot command:

    python terminal.py            # interactive menu
    python terminal.py start      # bring the logger online
    python terminal.py stop
    python terminal.py restart
    python terminal.py status
    python terminal.py logs
    python terminal.py config

Secrets live in .env, which is excluded from git. The terminal never prints
full tokens or webhook URLs.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

# --------------------------------------------------------------------------- paths

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
EXAMPLE_FILE = BASE_DIR / ".env.example"
LOGGER_SCRIPT = BASE_DIR / "logger.py"

LOGS_DIR = BASE_DIR / "logs"
RUNTIME_DIR = BASE_DIR / ".runtime"
PID_FILE = RUNTIME_DIR / "logger.pid"
STATE_FILE = RUNTIME_DIR / "state.json"
OUT_LOG = LOGS_DIR / "logger.out.log"
ERR_LOG = LOGS_DIR / "logger.err.log"

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)

DEFAULTS = {
    "DISCORD_TOKEN": "",
    "WATCH_GUILD_ID": "",
    "WEBHOOK_URL": "",
    "MIRROR_CHANNEL_ID": "",
    "MIRROR_CHANNEL_NAME": "bbg-general",
    "MIRROR_WEBHOOK_URL": "",
}

WEBHOOK_RE = re.compile(
    r"^https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w.-]+/?$"
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)

# --------------------------------------------------------------------------- style

if os.name == "nt":
    os.system("")  # enable ANSI colours in the Windows console

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def bold(text: str) -> str:
    return paint(text, "1")


def dim(text: str) -> str:
    return paint(text, "2")


def green(text: str) -> str:
    return paint(text, "32")


def red(text: str) -> str:
    return paint(text, "31")


def yellow(text: str) -> str:
    return paint(text, "33")


def cyan(text: str) -> str:
    return paint(text, "36")


def clear_screen() -> None:
    if not sys.stdout.isatty():
        return
    if os.name == "nt":
        os.system("cls")
    else:
        sys.stdout.write("\033[H\033[J")
        sys.stdout.flush()


# --------------------------------------------------------------------------- .env


def read_env() -> dict[str, str]:
    values = dict(DEFAULTS)
    if not ENV_FILE.is_file():
        return values
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def ensure_env_file() -> None:
    if ENV_FILE.is_file():
        return
    if EXAMPLE_FILE.is_file():
        shutil.copyfile(EXAMPLE_FILE, ENV_FILE)
    else:
        ENV_FILE.write_text(
            "# Local secrets — never commit this file.\n"
            + "\n".join(f"{key}={value}" for key, value in DEFAULTS.items())
            + "\n",
            encoding="utf-8",
        )


def env_set(key: str, value: str) -> None:
    ensure_env_file()
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(key)}\s*=")
    replaced = False
    for index, line in enumerate(lines):
        if pattern.match(line):
            lines[index] = f"{key}={value}"
            replaced = True
            break
    if not replaced:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"{key}={value}")

    payload = "\n".join(lines).rstrip() + "\n"
    temp = BASE_DIR / ".env.tmp"
    temp.write_text(payload, encoding="utf-8")
    os.replace(temp, ENV_FILE)
    if os.name != "nt":
        try:
            os.chmod(ENV_FILE, 0o600)
        except OSError:
            pass


def mask_secret(value: str, head: int = 8, tail: int = 4) -> str:
    value = (value or "").strip()
    if not value:
        return "not set"
    if len(value) <= head + tail + 3:
        return "•" * len(value)
    return f"{value[:head]}…{value[-tail:]}"


def mask_webhook(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return "not set"
    match = re.search(r"/webhooks/(\d+)/", url)
    if not match:
        return "invalid URL"
    return f"https://discord.com/api/webhooks/{match.group(1)}/••••••••"


def validate_config(values: dict[str, str]) -> list[str]:
    problems: list[str] = []

    if not (values.get("DISCORD_TOKEN") or "").strip():
        problems.append("DISCORD_TOKEN is empty")

    guild = (values.get("WATCH_GUILD_ID") or "").strip()
    if not guild.isdigit() or int(guild) <= 0:
        problems.append("WATCH_GUILD_ID must be a numeric Discord server ID")

    webhook = (values.get("WEBHOOK_URL") or "").strip()
    if not webhook:
        problems.append("WEBHOOK_URL is empty")
    elif not WEBHOOK_RE.match(webhook):
        problems.append("WEBHOOK_URL does not look like a Discord webhook URL")

    mirror_webhook = (values.get("MIRROR_WEBHOOK_URL") or "").strip()
    if mirror_webhook and not WEBHOOK_RE.match(mirror_webhook):
        problems.append("MIRROR_WEBHOOK_URL is invalid (leave it empty to disable the mirror)")

    mirror_channel = (values.get("MIRROR_CHANNEL_ID") or "").strip()
    if mirror_channel and not mirror_channel.isdigit():
        problems.append("MIRROR_CHANNEL_ID must be numeric or empty")

    return problems


# --------------------------------------------------------------------------- process


def read_pid() -> Optional[int]:
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
        )
        return str(pid).encode() in result.stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def running() -> tuple[bool, Optional[int]]:
    pid = read_pid()
    if pid is None:
        return False, None
    if pid_alive(pid):
        return True, pid
    cleanup_runtime()
    return False, None


def cleanup_runtime() -> None:
    for path in (PID_FILE, STATE_FILE):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def uptime_text(pid: Optional[int]) -> str:
    state = read_state()
    if not pid or state.get("pid") != pid or not state.get("started_at"):
        return "unknown"
    try:
        started = datetime.fromisoformat(state["started_at"])
    except ValueError:
        return "unknown"
    delta = datetime.now(timezone.utc) - started
    seconds = max(0, int(delta.total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def rotate_logs() -> None:
    for path in (ERR_LOG, OUT_LOG):
        try:
            if path.is_file() and path.stat().st_size > 5 * 1024 * 1024:
                backup = path.with_name(path.name + ".1")
                try:
                    backup.unlink()
                except FileNotFoundError:
                    pass
                path.replace(backup)
        except OSError:
            pass


def start_logger(wait: float = 2.0) -> bool:
    ensure_env_file()
    values = read_env()
    problems = validate_config(values)
    if problems:
        print(red("Cannot start — configuration is incomplete:"))
        for problem in problems:
            print(f"  - {problem}")
        print(dim("\nUse options 7-12 in the menu to fill these in (or edit .env)."))
        return False

    active, pid = running()
    if active:
        print(yellow(f"Logger is already running (pid {pid})."))
        return True

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    rotate_logs()

    stdout_handle = open(OUT_LOG, "ab", buffering=0)
    stderr_handle = open(ERR_LOG, "ab", buffering=0)
    kwargs: dict = {
        "cwd": str(BASE_DIR),
        "stdin": subprocess.DEVNULL,
        "stdout": stdout_handle,
        "stderr": stderr_handle,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True

    try:
        process = subprocess.Popen(
            [sys.executable, "-u", str(LOGGER_SCRIPT)], **kwargs
        )
    except OSError as exc:
        print(red(f"Could not launch the logger: {exc}"))
        return False
    finally:
        stdout_handle.close()
        stderr_handle.close()

    PID_FILE.write_text(str(process.pid), encoding="utf-8")
    STATE_FILE.write_text(
        json.dumps(
            {
                "pid": process.pid,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "python": sys.executable,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    if wait:
        time.sleep(wait)
    if process.poll() is not None:
        print(red("The logger exited immediately. Recent log:"))
        for line in tail_lines(ERR_LOG, 15):
            print(f"  {line}")
        cleanup_runtime()
        return False

    print(green(f"Logger started (pid {process.pid})."))
    print(dim("Gateway connection usually takes 30-45 seconds. Option 6 follows the log."))
    return True


def stop_logger() -> bool:
    active, pid = running()
    if not active or pid is None:
        cleanup_runtime()
        print(yellow("Logger is not running."))
        return True

    success = False
    if os.name == "nt":
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
        )
        success = result.returncode == 0
    else:
        import signal

        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(40):
                if not pid_alive(pid):
                    break
                time.sleep(0.2)
            else:
                os.kill(pid, signal.SIGKILL)
            success = True
        except OSError:
            success = False

    time.sleep(0.5)
    cleanup_runtime()
    if success:
        print(green("Logger stopped."))
    else:
        print(red(f"Could not stop process {pid}. It may have already exited."))
    return success


def restart_logger() -> bool:
    active, _ = running()
    if active:
        print(dim("Stopping..."))
        if not stop_logger():
            return False
        time.sleep(1.0)
    print(dim("Starting..."))
    return start_logger()


# --------------------------------------------------------------------------- logs


def tail_lines(path: Path, count: int) -> list[str]:
    if not path.is_file():
        return []
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            block = 8192
            data = b""
            while size > 0 and data.count(b"\n") <= count:
                step = min(block, size)
                size -= step
                handle.seek(size)
                data = handle.read(step) + data
        return data.decode("utf-8", errors="replace").splitlines()[-count:]
    except OSError:
        return []


def print_recent_log(count: int = 40) -> None:
    lines = tail_lines(ERR_LOG, count)
    label = "logger.err.log"
    if not lines:
        lines = tail_lines(OUT_LOG, count)
        label = "logger.out.log"
    print(bold(f"\n  Last {count} lines of {label}:\n"))
    if not lines:
        print(dim("  (no log output yet)"))
        return
    for line in lines:
        if " ERROR " in line or line.startswith("ERROR"):
            print(red("  " + line))
        elif " WARNING " in line or line.startswith("WARNING"):
            print(yellow("  " + line))
        else:
            print("  " + line)


def follow_log() -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    handles = []
    for path, label in ((ERR_LOG, "err"), (OUT_LOG, "out")):
        try:
            handle = path.open("r", encoding="utf-8", errors="replace")
            handle.seek(0, os.SEEK_END)
            handles.append((handle, label))
        except OSError:
            continue

    if not handles:
        print(red("\n  No log files yet — start the logger first."))
        return

    print(bold("\n  Following logs — press Ctrl+C to return to the menu.\n"))
    try:
        while True:
            wrote = False
            for handle, label in handles:
                while True:
                    line = handle.readline()
                    if not line:
                        break
                    wrote = True
                    text = line.rstrip("\n")
                    if " ERROR " in text or text.startswith("ERROR"):
                        print(red(f"  [{label}] {text}"))
                    elif " WARNING " in text or text.startswith("WARNING"):
                        print(yellow(f"  [{label}] {text}"))
                    else:
                        print(f"  [{label}] {text}")
            if not wrote:
                time.sleep(0.4)
    except KeyboardInterrupt:
        print(dim("\n  Stopped following."))
    finally:
        for handle, _ in handles:
            try:
                handle.close()
            except OSError:
                pass


# --------------------------------------------------------------------------- config UI


def prompt_restart() -> None:
    active, _ = running()
    if active and confirm("Restart the logger now to apply this?", default=True):
        restart_logger()


def edit_token() -> None:
    values = read_env()
    print(f"\n  Current token: {dim(mask_secret(values.get('DISCORD_TOKEN', '')))}")
    print(dim("  Stored in .env (excluded from git)."))
    new_value = input("  New Discord token (blank to cancel): ").strip()
    if not new_value:
        print(dim("  Cancelled."))
        return
    if new_value.count(".") != 2 or len(new_value) < 50:
        print(yellow("  That does not look like a Discord token (expected 3 dot-separated parts)."))
        if not confirm("  Save it anyway?", default=False):
            print(dim("  Cancelled."))
            return
    env_set("DISCORD_TOKEN", new_value)
    print(green("  Token saved to .env."))
    prompt_restart()


def edit_webhook(key: str, label: str, allow_empty: bool = False) -> None:
    values = read_env()
    current = values.get(key, "")
    print(f"\n  Current {label}: {dim(mask_webhook(current))}")
    hint = " (blank to cancel" + (", '-' to disable" if allow_empty else "") + ")"
    new_value = input(f"  New webhook URL{hint}: ").strip()
    if not new_value:
        print(dim("  Cancelled."))
        return
    if new_value == "-" and allow_empty:
        env_set(key, "")
        print(green(f"  {label} cleared — the mirror is disabled."))
        prompt_restart()
        return
    if not WEBHOOK_RE.match(new_value):
        print(red("  Invalid webhook URL. Expected https://discord.com/api/webhooks/<id>/<token>"))
        return
    env_set(key, new_value.rstrip("/"))
    print(green(f"  {label} saved to .env."))
    prompt_restart()


def edit_id(key: str, label: str, allow_empty: bool = False) -> None:
    values = read_env()
    current = values.get(key, "")
    print(f"\n  Current {label}: {current or dim('not set')}")
    new_value = input("  New ID (digits only, blank to cancel): ").strip()
    if not new_value:
        print(dim("  Cancelled."))
        return
    if not new_value.isdigit():
        print(red("  That is not a numeric Discord ID."))
        return
    env_set(key, new_value)
    print(green(f"  {label} saved to .env."))
    prompt_restart()


def edit_mirror_name() -> None:
    values = read_env()
    current = values.get("MIRROR_CHANNEL_NAME", "bbg-general")
    print(f"\n  Current mirror channel name: {current}")
    new_value = input("  New channel name (blank to cancel): ").strip()
    if not new_value:
        print(dim("  Cancelled."))
        return
    env_set("MIRROR_CHANNEL_NAME", new_value)
    print(green("  Mirror channel name saved to .env."))
    prompt_restart()


def show_config() -> None:
    values = read_env()
    problems = validate_config(values)
    print(bold("\n  Configuration\n"))
    rows = [
        ("Token", mask_secret(values.get("DISCORD_TOKEN", ""))),
        ("Watch guild", values.get("WATCH_GUILD_ID", "") or "not set"),
        ("Log webhook", mask_webhook(values.get("WEBHOOK_URL", ""))),
        ("Mirror webhook", mask_webhook(values.get("MIRROR_WEBHOOK_URL", ""))),
        ("Mirror channel ID", values.get("MIRROR_CHANNEL_ID", "") or "name-only detection"),
        ("Mirror channel name", values.get("MIRROR_CHANNEL_NAME", "bbg-general")),
    ]
    for label, value in rows:
        print(f"  {label:<20} {value}")

    print(f"\n  File                 {ENV_FILE}")
    ignored = git_ignores_env()
    if ignored is True:
        print(green("  Git status           .env is ignored (safe to publish)"))
    elif ignored is False:
        print(red("  Git status           WARNING: .env is NOT ignored — do not commit it"))
    else:
        print(dim("  Git status           no git repository detected here"))

    if problems:
        print(yellow("\n  Needs attention:"))
        for problem in problems:
            print(yellow(f"    - {problem}"))
    else:
        print(
            green("\n  Configuration is present.")
            + dim("  Use option 16 to test the token and webhooks.")
        )


def git_ignores_env() -> Optional[bool]:
    if not shutil.which("git"):
        return None
    result = subprocess.run(
        ["git", "-C", str(BASE_DIR), "check-ignore", "-q", ".env"],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def fetch_json(url: str, token: Optional[str] = None) -> dict:
    headers = {"User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = token
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=15) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}


def api_error(exc: urllib.error.HTTPError) -> str:
    try:
        detail = json.loads(exc.read()).get("message", "")
    except (ValueError, OSError):
        detail = ""
    return f"HTTP {exc.code}" + (f" — {detail}" if detail else "")


def test_connections() -> None:
    values = read_env()
    print(bold("\n  Connection test\n"))

    token = (values.get("DISCORD_TOKEN") or "").strip()
    if not token:
        print(red("  Token           not set"))
    else:
        try:
            data = fetch_json("https://discord.com/api/v10/users/@me", token)
            print(
                green(
                    f"  Token           OK — {data.get('username')} ({data.get('id')})"
                )
            )
        except urllib.error.HTTPError as exc:
            print(red(f"  Token           rejected ({api_error(exc)})"))
        except Exception as exc:
            print(red(f"  Token           could not test ({exc})"))

    guild_id = (values.get("WATCH_GUILD_ID") or "").strip()
    if token and guild_id.isdigit():
        try:
            data = fetch_json(
                f"https://discord.com/api/v10/guilds/{guild_id}", token
            )
            print(green(f"  Server          OK — {data.get('name')}"))
        except urllib.error.HTTPError as exc:
            print(red(f"  Server          not accessible ({api_error(exc)})"))
        except Exception as exc:
            print(red(f"  Server          could not test ({exc})"))

    webhooks = (
        ("Log webhook", "WEBHOOK_URL"),
        ("Mirror webhook", "MIRROR_WEBHOOK_URL"),
    )
    for label, key in webhooks:
        url = (values.get(key) or "").strip()
        if not url:
            print(dim(f"  {label:<15} not set"))
            continue
        if not WEBHOOK_RE.match(url):
            print(red(f"  {label:<15} invalid URL"))
            continue
        try:
            data = fetch_json(url)
            print(
                green(
                    f"  {label:<15} OK — channel {data.get('channel_id')}"
                )
            )
        except urllib.error.HTTPError as exc:
            print(red(f"  {label:<15} {api_error(exc)}"))
        except Exception as exc:
            # Never echo the URL here: it contains the webhook token.
            print(red(f"  {label:<15} could not test ({type(exc).__name__})"))


def clear_logs() -> None:
    if not confirm("Delete all current log output?", default=False):
        print(dim("  Cancelled."))
        return
    for path in (ERR_LOG, OUT_LOG):
        try:
            path.write_text("", encoding="utf-8")
        except OSError as exc:
            print(red(f"  Could not clear {path.name}: {exc}"))
            return
    print(green("  Logs cleared."))


def open_folder() -> None:
    if os.name == "nt":
        os.startfile(str(BASE_DIR))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.run(["open", str(BASE_DIR)], check=False)
    else:
        subprocess.run(["xdg-open", str(BASE_DIR)], check=False)
    print(dim("  Opened the project folder."))


# --------------------------------------------------------------------------- UI


def confirm(prompt: str, default: bool = False) -> bool:
    suffix = " [Y/n] " if default else " [y/N] "
    answer = input(prompt + suffix).strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes")


def print_banner() -> None:
    print()
    print(cyan("=" * 64))
    print(cyan("  DISCORD MESSAGE LOGGER") + dim("  ·  control terminal"))
    print(cyan("=" * 64))


def print_status() -> None:
    values = read_env()
    active, pid = running()
    problems = validate_config(values)

    if active:
        state = green("● ONLINE") + f"  pid {pid}  ·  up {uptime_text(pid)}"
    else:
        state = red("● OFFLINE")

    print(f"  Status          {state}")

    token = values.get("DISCORD_TOKEN", "")
    print(f"  Token           {dim(mask_secret(token))}")
    print(f"  Log webhook     {dim(mask_webhook(values.get('WEBHOOK_URL', '')))}")
    mirror = values.get("MIRROR_WEBHOOK_URL", "")
    print(
        "  Mirror webhook  "
        + (dim(mask_webhook(mirror)) if mirror else dim("disabled"))
    )
    print(f"  Watch guild     {values.get('WATCH_GUILD_ID', '') or dim('not set')}")
    print(
        "  Mirror channel  "
        f"{values.get('MIRROR_CHANNEL_ID', '') or dim('name-only')}"
        f"  {dim(values.get('MIRROR_CHANNEL_NAME', 'bbg-general'))}"
    )

    if problems:
        print("  Configuration   " + yellow(f"incomplete ({len(problems)} problem(s))"))
    else:
        print("  Configuration   " + green("present") + dim("  ·  test with 16"))


def print_menu() -> None:
    items = [
        ("1", "Start logger  (bring online)"),
        ("2", "Stop logger"),
        ("3", "Restart logger"),
        ("4", "Status"),
        ("5", "Recent log"),
        ("6", "Follow log live  (Ctrl+C to return)"),
        ("7", "Change Discord token"),
        ("8", "Change delete/edit webhook"),
        ("9", "Change mirror webhook"),
        ("10", "Change watch guild ID"),
        ("11", "Change mirror channel ID"),
        ("12", "Change mirror channel name"),
        ("13", "Show configuration"),
        ("14", "Clear logs"),
        ("15", "Open project folder"),
        ("16", "Test connections  (token + webhooks)"),
        ("0", "Exit"),
    ]
    print()
    for number, label in items:
        if number == "0":
            print(dim("  0) " + label))
        else:
            print(f"  {number:>2}) {label}")


def interactive() -> int:
    ensure_env_file()
    clear_screen()
    print_banner()
    print(dim("  Secrets are stored in .env and never printed in full."))

    actions = {
        "1": start_logger,
        "2": stop_logger,
        "3": restart_logger,
        "4": lambda: None,
        "5": print_recent_log,
        "6": follow_log,
        "7": edit_token,
        "8": lambda: edit_webhook("WEBHOOK_URL", "delete/edit webhook"),
        "9": lambda: edit_webhook("MIRROR_WEBHOOK_URL", "mirror webhook", allow_empty=True),
        "10": lambda: edit_id("WATCH_GUILD_ID", "watch guild"),
        "11": lambda: edit_id("MIRROR_CHANNEL_ID", "mirror channel"),
        "12": edit_mirror_name,
        "13": show_config,
        "14": clear_logs,
        "15": open_folder,
        "16": test_connections,
    }

    while True:
        clear_screen()
        print_banner()
        print_status()
        print_menu()
        try:
            choice = input(bold("\n  Select > ")).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n" + dim("  Bye."))
            return 0

        if choice in ("0", "q", "quit", "exit"):
            print(dim("  Bye."))
            return 0

        action = actions.get(choice)
        if action is None:
            print(yellow("  Unknown option."))
            time.sleep(0.8)
            continue

        try:
            action()
        except KeyboardInterrupt:
            print(dim("\n  Cancelled."))
        except Exception as exc:  # keep the terminal alive on unexpected errors
            print(red(f"  Unexpected error: {exc}"))

        if choice != "6":
            try:
                input(dim("\n  Press Enter to return to the menu..."))
            except (EOFError, KeyboardInterrupt):
                print()
                return 0


# --------------------------------------------------------------------------- CLI


USAGE = """Usage:
  python terminal.py              interactive menu
  python terminal.py start        start the logger (detached)
  python terminal.py stop         stop the logger
  python terminal.py restart      restart the logger
  python terminal.py status       print status
  python terminal.py logs         print the last 40 log lines
  python terminal.py config       print the masked configuration
  python terminal.py test         test the token, server, and webhooks"""


def main(argv: list[str]) -> int:
    command = argv[0].strip().lower() if argv else ""

    if not command:
        if not sys.stdin.isatty():
            print(USAGE)
            return 1
        return interactive()

    if command == "start":
        return 0 if start_logger() else 1
    if command == "stop":
        return 0 if stop_logger() else 1
    if command == "restart":
        return 0 if restart_logger() else 1
    if command == "status":
        print_banner()
        print_status()
        return 0
    if command == "logs":
        print_recent_log()
        return 0
    if command == "config":
        show_config()
        return 0
    if command == "test":
        print_banner()
        test_connections()
        return 0
    if command in ("menu", "terminal"):
        return interactive()

    print(USAGE)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
