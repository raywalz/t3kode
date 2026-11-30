"""Set up the bridge and the e-reader in one go:

    python3 -m t3bridge setup

Signs the bridge in to T3 (minting a token that renews itself), makes the e-reader's
token, picks an address the e-reader can reach, writes .env, installs the bridge as a
service (systemd on Linux, launchd on a Mac), checks that it answers, and installs the
plugin onto a connected e-reader. Run it again any time: it keeps what still works.
Optional features (suggested replies, voice) are added to .env by hand; see .env.example.
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import os
import platform
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

from .install import InstallError, find_koreader, install
from .t3client import T3Client, T3Error

REPO = Path(__file__).resolve().parents[2]
SCOPES = ("orchestration:read", "orchestration:operate", "filesystem:read", "diagnostics:read")
SYSTEMD_UNIT = Path.home() / ".config" / "systemd" / "user" / "t3-bridge.service"
LAUNCHD_LABEL = "rocks.t3kode.bridge"
LAUNCHD_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
LAUNCHD_LOG = Path.home() / "Library" / "Logs" / "t3kode-bridge.log"


class SetupError(Exception):
    pass


# ---- .env -------------------------------------------------------------------

def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE pairs from a dotenv file, parsed like config.load_dotenv (without
    touching os.environ)."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def env_line(key: str, value: str) -> str:
    # load_dotenv strips one pair of matching quotes, so quote values with spaces or #.
    if value and (re.search(r"[\s#'\"]", value)):
        value = '"' + value + '"' if '"' not in value else "'" + value + "'"
    return f"{key}={value}"


NEW_ENV = """\
# Written by `python3 -m t3bridge setup`; run it again to change these.
# Optional features (suggested replies, voice replies by phone) and other settings
# are explained in .env.example: copy the lines you want into this file.
"""


def write_env(path: Path, values: dict[str, str]) -> None:
    """Set keys in a dotenv file, keeping its other lines and comments. Private (0600)."""
    text = path.read_text() if path.exists() else NEW_ENV
    for key, value in values.items():
        line = env_line(key, value)
        text, n = re.subn(rf"(?m)^{re.escape(key)}=.*$", lambda _m: line, text, count=1)
        if n == 0:
            # Also replace a commented-out example ("# KEY=...") rather than adding a second one.
            text, n = re.subn(rf"(?m)^#\s*{re.escape(key)}=.*$", lambda _m: line, text, count=1)
        if n == 0:
            text = text.rstrip("\n") + "\n" + line + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---- addresses --------------------------------------------------------------

def tailscale_ip(run=subprocess.run) -> str | None:
    exe = shutil.which("tailscale") or (
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        if Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale").exists() else None)
    if not exe:
        return None
    try:
        out = run([exe, "ip", "-4"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (out.stdout or "").split():
        try:
            if ipaddress.ip_address(line) in ipaddress.ip_network("100.64.0.0/10"):
                return line
        except ValueError:
            continue
    return None


def lan_ip() -> str | None:
    """The address this machine uses to reach the network. Connecting a UDP socket sends
    nothing; it only picks the route."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
    except OSError:
        return None
    addr = ipaddress.ip_address(ip)
    if addr.is_loopback or addr in ipaddress.ip_network("100.64.0.0/10"):
        return None
    return ip


def url_for(host: str, port: str) -> str:
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


# ---- service files ----------------------------------------------------------

def systemd_unit(repo: Path, env: Path, python: str = sys.executable) -> str:
    template = (repo / "contrib" / "t3-bridge.service").read_text()
    body = template[template.index("[Unit]"):]
    body = body.replace("/usr/bin/env python3", python).replace("@REPO@/.env", str(env))
    return "# Written by `python3 -m t3bridge setup`.\n" + body.replace("@REPO@", str(repo))


def launchd_plist(repo: Path, env: Path, python: str = sys.executable, log: Path = LAUNCHD_LOG) -> str:
    args = "".join(f"\n        <string>{escape(a)}</string>" for a in (python, "-m", "t3bridge", "--env", str(env)))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>{args}
    </array>
    <key>WorkingDirectory</key>
    <string>{escape(str(repo / "bridge"))}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>ThrottleInterval</key>
    <integer>5</integer>
    <key>StandardOutPath</key>
    <string>{escape(str(log))}</string>
    <key>StandardErrorPath</key>
    <string>{escape(str(log))}</string>
</dict>
</plist>
"""


# ---- e-readers --------------------------------------------------------------

def mounted_readers(roots: list[Path] | None = None) -> list[tuple[Path, Path]]:
    """(drive, KOReader folder) for each mounted drive that has KOReader on it."""
    if roots is None:
        user = getpass.getuser()
        roots = [Path("/media") / user, Path("/run/media") / user, Path("/media"), Path("/Volumes")]
    found: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    for root in roots:
        try:
            drives = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for drive in drives:
            try:
                ko = find_koreader(drive)
            except (InstallError, OSError):
                continue
            if ko not in seen and ko != drive.resolve():  # skip a bare "plugins" folder
                seen.add(ko)
                found.append((drive, ko))
    return found


# ---- the walk-through ---------------------------------------------------------

class Setup:
    def __init__(self, env_path: Path, repo: Path = REPO, ask=input, say=print, run=subprocess.run,
                 system: str = platform.system()):
        self.env_path = env_path
        self.repo = repo
        self._ask = ask
        self.say = say
        self.run = run
        self.system = system
        self.old = read_env(env_path)
        self.new: dict[str, str] = {}

    # prompts

    def ask(self, question: str, default: str = "") -> str:
        hint = f" [{default}]" if default else ""
        try:
            answer = self._ask(f"{question}{hint} ").strip()
        except EOFError:
            raise SetupError("stopped (no input)") from None
        return answer or default

    def yes(self, question: str, default: bool = True) -> bool:
        while True:
            a = self.ask(question + (" [Y/n]" if default else " [y/N]")).lower()
            if not a:
                return default
            if a in ("y", "yes"):
                return True
            if a in ("n", "no"):
                return False

    def choose(self, question: str, options: list[str], default: int = 1) -> int:
        self.say(question)
        for i, opt in enumerate(options, 1):
            self.say(f"  {i}. {opt}")
        while True:
            a = self.ask("Choose", str(default))
            if a.isdigit() and 1 <= int(a) <= len(options):
                return int(a)

    def value(self, key: str, default: str = "") -> str:
        return self.new.get(key, self.old.get(key, default))

    # steps

    def main(self, service: bool = True, plugin: bool = True) -> None:
        if sys.version_info < (3, 12):
            raise SetupError(f"the bridge needs Python 3.12 or newer; this is {platform.python_version()}")
        self.say(f"Setting up T3 KOde. Settings go in {self.env_path}.\n")
        self.sign_in()
        self.device_token()
        url = self.address()
        write_env(self.env_path, self.new)
        self.say(f"\nSaved {self.env_path}.")
        if service:
            self.service()
            self.check_bridge()
        else:
            self.say(f"Start the bridge with: cd {self.repo / 'bridge'} && python3 -m t3bridge")
        if plugin:
            self.plugin(url)
        self.say("\nDone. On the e-reader, T3 KOde is the first item in the Tools tab.")
        self.say("Optional: suggested replies and voice replies; see .env.example and the README.")

    def sign_in(self) -> None:
        t3_url = self.value("T3_URL", "http://127.0.0.1:3773")
        token = self.value("T3_TOKEN")
        if token and self._works(t3_url, token):
            self.say("T3: the saved token still works.")
        else:
            t3 = shutil.which("t3")
            if not t3:
                self.say("Couldn't find the `t3` command, which mints the bridge's token.")
                token = self.ask("Paste a T3 token (from `t3 auth session issue --token-only`):")
                command = ""
            else:
                command = shlex.join([t3, "auth", "session", "issue",
                                      *[a for s in SCOPES for a in ("--scope", s)],
                                      "--label", "t3kode", "--ttl", "30d", "--token-only"])
                self.say("T3: minting a token for the bridge…")
                token = self._mint(command)
            if not token:
                raise SetupError("no T3 token")
            if not self._works(t3_url, token, report=True):
                raise SetupError(f"T3 at {t3_url} didn't accept the token. Is T3 running? "
                                 "(Set T3_URL in .env if it's elsewhere.)")
            self.new["T3_TOKEN"] = token
            if command:
                self.new["T3_TOKEN_COMMAND"] = command
            self.say("T3: signed in. The token renews itself before it expires.")
        if "T3_URL" not in self.old:
            self.new["T3_URL"] = t3_url

    def _mint(self, command: str) -> str:
        try:
            out = self.run(shlex.split(command), capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            raise SetupError(f"`t3 auth session issue` failed ({e.__class__.__name__})") from None
        if out.returncode != 0:
            detail = (out.stderr or out.stdout or "").strip().splitlines()
            raise SetupError(f"`t3 auth session issue` failed: {detail[-1] if detail else out.returncode}")
        lines = (out.stdout or "").strip().splitlines()
        token = lines[-1].strip() if lines else ""
        if not token or " " in token:
            raise SetupError("`t3 auth session issue` didn't print a token")
        return token

    def _works(self, t3_url: str, token: str, report: bool = False) -> bool:
        try:
            ok = bool(T3Client(t3_url, token, timeout=10).auth_session().get("authenticated"))
        except (T3Error, OSError, ValueError) as e:
            if report:
                self.say(f"  T3 said: {e}")
            return False
        if not ok and report:
            self.say("  T3 said: not authenticated")
        return ok

    def device_token(self) -> None:
        if self.value("BRIDGE_TOKEN"):
            return
        self.new["BRIDGE_TOKEN"] = secrets.token_urlsafe(24)
        self.say("E-reader: made a token for it.")

    def address(self) -> str:
        """Pick BRIDGE_HOST; return the address the e-reader uses."""
        port = self.value("BRIDGE_PORT", "8787")
        current = self.value("BRIDGE_HOST", "")
        ts, lan = tailscale_ip(self.run), lan_ip()
        options: list[tuple[str, str, str]] = []  # (label, BRIDGE_HOST, e-reader address)
        if ts:
            options.append((f"Tailscale ({ts}): works anywhere; the e-reader needs Tailscale too", ts,
                            url_for(ts, port)))
        if lan:
            options.append((f"Home Wi-Fi ({lan}): the e-reader must be on the same network", lan,
                            url_for(lan, port)))
        options.append(("A tunnel or reverse proxy with a public https:// address", "127.0.0.1", ""))
        default = next((i for i, o in enumerate(options, 1) if o[1] == current), 1)
        self.say("")
        pick = options[self.choose("How will the e-reader reach this computer?", [o[0] for o in options],
                                   default) - 1]
        host, url = pick[1], pick[2]
        if not url:
            url = self.ask("The tunnel's address (it should send to "
                           f"http://127.0.0.1:{port}):", self.old.get("BRIDGE_PUBLIC_URL", "https://"))
            if not url.startswith("https://"):
                raise SetupError("a tunnel's address starts with https://")
            url = url.rstrip("/")
            self.new["BRIDGE_PUBLIC_URL"] = url
            self.say("Keep BRIDGE_TOKEN secret: behind a public address, it's all that guards your agents.")
        elif host == lan:
            self.say("Tip: reserve this address for the computer in your router, so it doesn't change.")
        self.new["BRIDGE_HOST"] = host
        if "BRIDGE_PORT" not in self.old:
            self.new["BRIDGE_PORT"] = port
        return url

    def service(self) -> None:
        env = self.env_path.resolve()
        if self.system == "Linux" and shutil.which("systemctl"):
            unit = systemd_unit(self.repo, env)
            if SYSTEMD_UNIT.exists() and SYSTEMD_UNIT.read_text() != unit:
                if not self.yes(f"\n{SYSTEMD_UNIT} exists. Replace it?"):
                    self._systemctl("restart", "t3-bridge")
                    return
            elif not SYSTEMD_UNIT.exists() and not self.yes("\nRun the bridge as a service, so it starts "
                                                            "with the computer?"):
                return self._manual()
            SYSTEMD_UNIT.parent.mkdir(parents=True, exist_ok=True)
            SYSTEMD_UNIT.write_text(unit)
            self._systemctl("daemon-reload")
            self._systemctl("enable", "t3-bridge")
            self._systemctl("restart", "t3-bridge")
            self.say(f"Service: t3-bridge is running. Logs: journalctl --user -u t3-bridge -f")
            self._linger()
        elif self.system == "Darwin":
            if not self.yes("\nRun the bridge as a service, so it starts when you log in?"):
                return self._manual()
            LAUNCHD_PLIST.parent.mkdir(parents=True, exist_ok=True)
            LAUNCHD_LOG.parent.mkdir(parents=True, exist_ok=True)
            LAUNCHD_PLIST.write_text(launchd_plist(self.repo, env))
            domain = f"gui/{os.getuid()}"
            self.run(["launchctl", "bootout", domain, str(LAUNCHD_PLIST)], capture_output=True)
            out = self.run(["launchctl", "bootstrap", domain, str(LAUNCHD_PLIST)], capture_output=True, text=True)
            if out.returncode != 0:
                raise SetupError(f"launchctl bootstrap failed: {(out.stderr or '').strip()}")
            self.say(f"Service: {LAUNCHD_LABEL} is running. Logs: {LAUNCHD_LOG}")
        else:
            self._manual()

    def _manual(self) -> None:
        self.say(f"Start the bridge yourself: cd {self.repo / 'bridge'} && python3 -m t3bridge")
        self.ask("Press Enter once it's running.")

    def _systemctl(self, *args: str) -> None:
        out = self.run(["systemctl", "--user", *args], capture_output=True, text=True)
        if out.returncode != 0:
            raise SetupError(f"systemctl --user {' '.join(args)} failed: {(out.stderr or '').strip()}")

    def _linger(self) -> None:
        user = getpass.getuser()
        out = self.run(["loginctl", "show-user", user, "--property=Linger"], capture_output=True, text=True)
        if "Linger=yes" in (out.stdout or "") or out.returncode != 0:
            return
        if self.yes("Keep the bridge running while you're logged out (loginctl enable-linger)?"):
            self.run(["loginctl", "enable-linger", user])

    def check_bridge(self, attempts: int = 15) -> None:
        host = self.value("BRIDGE_HOST")
        url = url_for(host, self.value("BRIDGE_PORT", "8787")) + "/v1/projects"
        req = urllib.request.Request(url, headers={"authorization": f"Bearer {self.value('BRIDGE_TOKEN')}"})
        err = None
        for _ in range(attempts):
            try:
                with urllib.request.urlopen(req, timeout=5):
                    self.say(f"Bridge: answering on {url_for(host, self.value('BRIDGE_PORT', '8787'))}.")
                    return
            except urllib.error.HTTPError as e:
                err = f"HTTP {e.code}"
                if e.code < 500:
                    break
            except OSError as e:
                err = str(getattr(e, "reason", e))
            time.sleep(1)
        raise SetupError(f"the bridge didn't answer at {url} ({err}). Check its log.")

    def plugin(self, url: str) -> None:
        self.say("\nNow the e-reader. Install KOReader on it first if you haven't "
                 "(https://koreader.rocks), then connect it by USB (on a Kobo, tap Connect).")
        while True:
            a = self.ask("Press Enter when it's connected, give its drive's path, or type s to skip:")
            if a.lower() == "s":
                self.say(f"Later: cd {self.repo / 'bridge'} && python3 -m t3bridge install-plugin <drive>")
                return
            if a:
                target = Path(a).expanduser()
            else:
                found = []
                for _ in range(5):  # give the drive a moment to mount
                    found = mounted_readers()
                    if found:
                        break
                    time.sleep(1)
                if not found:
                    self.say("No e-reader with KOReader found. Is it mounted? You can also give its path.")
                    continue
                if len(found) > 1:
                    target = found[self.choose("Which one?", [str(d) for d, _ in found]) - 1][0]
                else:
                    target = found[0][0]
            try:
                dest, _settings = install(target, url, self.value("BRIDGE_TOKEN"))
            except InstallError as e:
                self.say(str(e))
                continue
            self.say(f"Installed the plugin in {dest}, set to {url}.")
            self.say("Eject the e-reader and restart KOReader.")
            return


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="t3bridge setup",
                                 description="Set up the bridge and install the plugin, step by step.")
    ap.add_argument("--env", type=Path, default=REPO / ".env",
                    help="dotenv file to write (default: .env at the repo root)")
    ap.add_argument("--no-service", action="store_true", help="don't install or restart a service")
    ap.add_argument("--no-plugin", action="store_true", help="don't install the plugin onto an e-reader")
    args = ap.parse_args(argv)
    try:
        Setup(args.env).main(service=not args.no_service, plugin=not args.no_plugin)
    except SetupError as e:
        print(f"\nsetup: {e}")
        return 1
    except KeyboardInterrupt:
        print("\nsetup: stopped")
        return 130
    return 0
