#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
ESXi VM Power Control
=====================
Bulk graceful shutdown / power on of VMs on one or MORE standalone ESXi 8.x hosts.

Usage
  python esxi_power.py --scan        detect powered-on VMs, all their IPv4 addresses and
                                     ICMP reachability; save per host into the config JSON
  python esxi_power.py --status      power state of all VMs + live ICMP test (all hosts)
  python esxi_power.py --off         graceful shutdown of ALL running VMs (VMware Tools only,
                                     NEVER hard power off) + ICMP verification that they went down
  python esxi_power.py --on          power on the VMs recorded by the last --scan and verify
                                     boot (Tools) + ICMP ping
  python esxi_power.py --reconfigure all parameters again, host menu: a / e N / d N
  python esxi_power.py --add-host    add another ESXi host
  python esxi_power.py --list-hosts
  python esxi_power.py --hosts esx01,esx02   only some hosts (name, address or number)
  python esxi_power.py --off --yes   skip the confirmation question

Progress display
  Every VM has its own line with ONE multi-stage progress bar:
    --on :  ON | Tools | ICMP        --off :  Shutdown | ICMP-down
  Finished stages are green (yellow = warning), the running stage fills up towards its
  timeout, a failed stage turns red. The ICMP stage exists only for VMs that normally
  answer ping (detected by --scan).

IP detection (multi-NIC VMs)
  --scan collects ALL usable IPv4 addresses of ALL NICs reported by VMware Tools
  (primary address first, link-local/loopback filtered out). The ICMP baseline pings
  every address and remembers WHICH addresses really reply ("ping_ips"). All later
  ping checks (--status / --on / --off) succeed when ANY known address answers, so a
  VM reachable only through one of several NICs no longer fails the check.

Configuration
  First run asks for parameters + credentials and stores them into a JSON file with
  the same name as the script (esxi_power.json) next to it. Next runs read the JSON
  and do not ask again. Use --reconfigure to ask again.

  If CONFIG_URL below is filled in, the configuration is loaded from there FIRST
  (read-only - never written back). If it cannot be loaded, the local JSON is used.
  Supported forms:
    https://server/path/cfg.json      (certificate is NOT verified)
    http://user:pass@server/cfg.json  (basic auth)
    \\server\share\path\cfg.json      (UNC)  or  smb://server/share/path/cfg.json
    file:///C:/cfg/cfg.json, C:\cfg\cfg.json, /etc/esxi/cfg.json  (local path)

Scan state
  Scan results (which VMs were running + their IPs/ICMP) are stored per host under
  the "state" key of the SAME JSON file (esxi_power.json) - no second file. When the
  configuration comes from a read-only CONFIG_URL, --scan still writes the "state"
  key into the local esxi_power.json next to the script (the remote JSON is never
  touched); a "state" present in the remote JSON is used as a fallback.

Requirements
  pip install pyvmomi colorama
  optional: smbprotocol (UNC config on Linux/macOS), pyperclip (clipboard paste on
            Linux if xclip/xsel/wl-paste missing)

Password prompts show '*' and support paste via right mouse button, Ctrl+V and
Shift+Insert. Special characters via Alt codes (Alt + numpad) work on Windows.
"""

# =============================================================================
#  CONFIG SOURCE - leave empty to use only the local <script_name>.json
# =============================================================================
CONFIG_URL = r"https://nas.falco81.net/esxi_power.json"
# Optional credentials for UNC / smb:// CONFIG_URL on Linux/macOS (Windows uses
# the logged-on user's credentials automatically)
CONFIG_SMB_USER = ""
CONFIG_SMB_PASSWORD = ""
# =============================================================================

import argparse
import atexit
import base64
import codecs
import getpass
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    from colorama import Fore, Style, init as colorama_init
except ImportError:
    print("Missing module 'colorama'. Install it with:  pip install colorama")
    sys.exit(1)

try:
    from pyVim.connect import SmartConnect, Disconnect
    from pyVmomi import vim, vmodl
except ImportError:
    print("Missing module 'pyvmomi'. Install it with:  pip install pyvmomi")
    sys.exit(1)

colorama_init()

POLL_INTERVAL = 2         # seconds between power / tools / ping state checks
BAR_WIDTH = 30
SPINNER = "|/-\\"

DEFAULTS = {
    "hosts": [],              # [{"name", "host", "port", "user", "password_b64"}, ...]
    "shutdown_timeout_s": 300,    # graceful guest shutdown
    "poweron_timeout_s": 120,     # VM reaches 'poweredOn'
    "boot_timeout_s": 300,        # VMware Tools heartbeat after power on
    "ping_up_timeout_s": 300,     # guest starts answering ping (--on)
    "ping_down_timeout_s": 60,    # guest stops answering ping (--off)
    "scan_ping_tries": 2,         # ping attempts per IP during --scan
    "confirm_off": True,          # ask before shutting everything down
}


# =============================================================================
#  Output helpers
# =============================================================================
def col(text, color=""):
    return f"{color}{text}{Style.RESET_ALL}" if color else str(text)


def p_info(msg):
    print(col("[i] ", Fore.CYAN) + msg)


def p_ok(msg):
    print(col("[+] ", Fore.GREEN) + msg)


def p_warn(msg):
    print(col("[!] ", Fore.YELLOW) + msg)


def p_err(msg):
    print(col("[x] ", Fore.RED + Style.BRIGHT) + msg)


def section(title):
    print()
    print(col(f"=== {title} " + "=" * max(3, 90 - len(title)), Style.BRIGHT + Fore.CYAN))


def trunc(text, n):
    text = str(text)
    return text if len(text) <= n else text[: n - 2] + ".."


def len_visible(s):
    """Length of a string without ANSI escape sequences."""
    return len(re.sub(r"\x1b\[[0-9;]*m", "", s))


def print_table(headers, rows, align=None, indent="  "):
    """rows: list of lists; a cell is either text or (text, color)."""
    if not rows:
        print(indent + col("(no data)", Style.DIM))
        return
    norm = [[(str(c[0]), c[1]) if isinstance(c, tuple) else (str(c), "") for c in r] for r in rows]
    align = align or ["l"] + ["r"] * (len(headers) - 1)
    widths = [len(h) for h in headers]
    for r in norm:
        for i, (t, _) in enumerate(r):
            widths[i] = max(widths[i], len(t))

    def pad(t, i):
        return t.ljust(widths[i]) if align[i] == "l" else t.rjust(widths[i])

    print(indent + "  ".join(col(pad(h, i), Style.BRIGHT) for i, h in enumerate(headers)))
    print(indent + "  ".join("-" * w for w in widths))
    for r in norm:
        print(indent + "  ".join(col(pad(t, i), c) for i, (t, c) in enumerate(r)))


# =============================================================================
#  Masked password input  (* echo, paste: right click / Ctrl+V / Shift+Insert,
#  Alt codes on Windows, any Unicode character)
# =============================================================================
def _clipboard_text():
    try:
        import pyperclip
        t = pyperclip.paste()
        if t:
            return t
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes
            u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
            u32.GetClipboardData.restype = ctypes.c_void_p
            k32.GlobalLock.restype = ctypes.c_void_p
            k32.GlobalLock.argtypes = [ctypes.c_void_p]
            k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            if not u32.OpenClipboard(None):
                return ""
            try:
                h = u32.GetClipboardData(13)          # CF_UNICODETEXT
                if not h:
                    return ""
                ptr = k32.GlobalLock(h)
                try:
                    return ctypes.wstring_at(ptr) if ptr else ""
                finally:
                    k32.GlobalUnlock(h)
            finally:
                u32.CloseClipboard()
        except Exception:
            return ""
    for cmd in (["wl-paste", "-n"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "-b", "-o"], ["pbpaste"]):
        if shutil.which(cmd[0]):
            try:
                return subprocess.run(cmd, capture_output=True, timeout=3).stdout.decode("utf-8", "replace")
            except Exception:
                pass
    return ""


def masked_input(prompt):
    """Password prompt that echoes '*'. Falls back to getpass when not on a TTY."""
    if not sys.stdin.isatty():
        return getpass.getpass(prompt)
    out = sys.stdout
    out.write(prompt)
    out.flush()
    buf = []

    def add(text):
        for ch in text:
            if ch in "\r\n":
                break
            if ch.isprintable():
                buf.append(ch)
                out.write("*")
        out.flush()

    def back():
        if buf:
            buf.pop()
            out.write("\b \b")
            out.flush()

    def clear():
        while buf:
            back()

    def paste():
        t = _clipboard_text()
        add(t.splitlines()[0] if t else "")

    if os.name == "nt":
        import msvcrt
        while True:
            ch = msvcrt.getwch()          # Alt+numpad codes arrive here already composed
            if ch in ("\r", "\n"):
                break
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch == "\x08":
                back()
            elif ch == "\x16":            # Ctrl+V
                paste()
            elif ch == "\x15":            # Ctrl+U
                clear()
            elif ch in ("\x00", "\xe0"):  # special key, next char = scan code
                if msvcrt.getwch() == "R":    # Insert / Shift+Insert
                    paste()
            elif ch == "\x1b":
                continue
            else:
                add(ch)                   # right-click paste arrives as typed characters
    else:
        import select
        import termios
        import tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            tty.setraw(fd)
            while True:
                b = os.read(fd, 1)
                if not b:
                    break
                if b == b"\x1b":          # escape sequence
                    seq = b""
                    while select.select([fd], [], [], 0.05)[0] and len(seq) < 12:
                        c = os.read(fd, 1)
                        seq += c
                        if len(seq) > 1 and 0x40 <= c[0] <= 0x7E:
                            break
                    if seq in (b"[200~", b"[201~"):     # bracketed paste markers
                        continue
                    if seq.startswith(b"[2") and seq.endswith(b"~"):   # Insert / Shift+Insert
                        paste()
                    continue
                ch = dec.decode(b)
                if not ch:
                    continue
                if ch in ("\r", "\n"):
                    break
                if ch == "\x03":
                    raise KeyboardInterrupt
                if ch in ("\x7f", "\x08"):
                    back()
                elif ch == "\x16":
                    paste()
                elif ch == "\x15":
                    clear()
                else:
                    add(ch)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
    out.write("\n")
    out.flush()
    return "".join(buf)


# =============================================================================
#  ICMP ping + IPv4 detection (all NICs of a VM)
# =============================================================================
def ping(ip):
    """Send a single ICMP echo request. Returns True when the host replied."""
    if os.name == "nt":
        cmd = ["ping", "-n", "1", "-w", "1000", ip]
    else:
        cmd = ["ping", "-c", "1", "-W", "1", ip]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=5)
        if os.name == "nt":
            # On Windows, returncode 0 can also mean "Destination host
            # unreachable", so require a TTL= in the reply as well.
            out = res.stdout.decode(errors="ignore").lower()
            return res.returncode == 0 and "ttl=" in out
        return res.returncode == 0
    except Exception:
        return False


def ping_any(ips):
    """Ping the addresses one by one; returns the first IP that replied, or None."""
    for ip in ips or []:
        if ping(ip):
            return ip
    return None


IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")


def _usable_ipv4(ip):
    m = IPV4_RE.match(ip or "")
    return bool(m) and all(int(x) <= 255 for x in m.groups()) \
        and not ip.startswith(("127.", "169.254.", "0.")) and ip != "255.255.255.255"


def pick_ips(primary, nets):
    """All usable IPv4 addresses reported by VMware Tools (primary first, all NICs, no duplicates)."""
    cands = [primary] if primary else []
    for n in nets or []:
        cands.extend(n.ipAddress or [])
        ipcfg = getattr(n, "ipConfig", None)
        for a in (getattr(ipcfg, "ipAddress", None) or []):
            cands.append(a.ipAddress)
    out = []
    for ip in cands:
        if _usable_ipv4(ip) and ip not in out:
            out.append(ip)
    return out


def guest_ips(vm):
    """All usable IPv4 addresses of a VM (every NIC, primary first)."""
    g = vm.guest
    if g is None:
        return []
    return pick_ips(g.ipAddress, g.net)


def dedup(*lists):
    out = []
    for lst in lists:
        for x in lst or []:
            if x and x not in out:
                out.append(x)
    return out


# =============================================================================
#  Multi-stage, per-VM progress display
# =============================================================================
class StageBars:
    """Live multi-line display: one line per VM, one bar per VM. The bar is
    split into segments - one segment per stage (e.g. ON | Tools | ICMP).
    Finished stages are green (yellow when they ended with a warning), the
    running stage fills up as elapsed time approaches its timeout (or shows a
    moving marker when the stage has no timeout), a failed stage turns red.
    Lines are redrawn in place using ANSI cursor movement (translated by
    colorama on Windows).

    Final states: ok | warn | fail | skip  ('pending' while still running)
    """

    def __init__(self, stages_by_name):
        """stages_by_name: {vm_name: [(stage_label, timeout_or_None), ...]}"""
        self.names = list(stages_by_name.keys())
        self.stages = {n: list(v) for n, v in stages_by_name.items()}
        self.idx = {n: 0 for n in self.names}
        self.state = {n: "pending" for n in self.names}
        self.msg = {n: "" for n in self.names}
        self.warned = {n: set() for n in self.names}   # stage indices that warned
        now = time.time()
        self.start = now
        self.stage_start = {n: now for n in self.names}
        self.done_at = {}
        self.tick = 0
        self._drawn = False
        self.name_width = min(max((len(n) for n in self.names), default=10), 32)

    # ---- state control -------------------------------------------------
    def pending(self):
        return [n for n in self.names if self.state[n] == "pending"]

    def current_stage(self, name):
        i = self.idx[name]
        st = self.stages[name]
        return st[i][0] if i < len(st) else None

    def stage_timed_out(self, name):
        timeout = self.stages[name][self.idx[name]][1]
        if timeout is None:
            return False
        return (time.time() - self.stage_start[name]) > timeout

    def advance(self, name, msg="", warned=False):
        """Complete the current stage and move to the next one."""
        if warned:
            self.warned[name].add(self.idx[name])
        self.idx[name] += 1
        self.stage_start[name] = time.time()
        self.msg[name] = msg

    def complete(self, name, state, msg=""):
        """Set the final state of a VM (ok / warn / fail / skip)."""
        if self.state.get(name) == "pending":
            self.done_at[name] = time.time()
        if state == "ok":
            self.idx[name] = len(self.stages[name])
        self.state[name] = state
        self.msg[name] = msg

    def set_msg(self, name, msg):
        self.msg[name] = msg

    # ---- rendering -----------------------------------------------------
    def _bar(self, name):
        stages = self.stages[name]
        n = max(len(stages), 1)
        widths = [BAR_WIDTH // n] * n
        for i in range(BAR_WIDTH % n):
            widths[i] += 1

        st = self.state[name]
        idx = self.idx[name]
        parts = []
        for i, (_label, timeout) in enumerate(stages):
            w = widths[i]
            if st == "skip":
                parts.append(col("-" * w, Style.DIM))
            elif i < idx or st == "ok":
                parts.append(col("#" * w, Fore.YELLOW if i in self.warned[name] else Fore.GREEN))
            elif i == idx and st == "fail":
                parts.append(col("#" * w, Fore.RED + Style.BRIGHT))
            elif i == idx and st == "warn":
                parts.append(col("#" * w, Fore.YELLOW))
            elif i == idx:  # running
                if timeout:
                    frac = min((time.time() - self.stage_start[name]) / timeout, 1.0)
                    f = int(w * frac)
                    parts.append(col("#" * f, Fore.CYAN) + col("-" * (w - f), Style.DIM))
                else:
                    pos = self.tick % max(w, 1)
                    parts.append(col("-" * pos, Style.DIM) + col("#", Fore.CYAN)
                                 + col("-" * max(w - pos - 1, 0), Style.DIM))
            else:  # not reached yet
                parts.append(col("-" * w, Style.DIM))
        return col("|", Style.DIM).join(parts)

    def render(self):
        self.tick += 1
        if self._drawn:
            sys.stdout.write("\x1b[{}A".format(len(self.names)))
        for n in self.names:
            st = self.state[n]
            elapsed = int((self.done_at.get(n) or time.time()) - self.start)
            t = "{:02d}:{:02d}".format(elapsed // 60, elapsed % 60)
            if st == "pending":
                lead = col(SPINNER[self.tick % len(SPINNER)], Fore.CYAN)
                stage = self.current_stage(n)
                prefix = col(f"{stage}: ", Style.BRIGHT) if stage else ""
                text = prefix + col(self.msg[n] or "waiting ...", Style.DIM)
            elif st == "ok":
                lead = col("+", Fore.GREEN)
                text = col(self.msg[n] or "OK", Fore.GREEN)
            elif st == "warn":
                lead = col("!", Fore.YELLOW)
                text = col(self.msg[n] or "warning", Fore.YELLOW)
            elif st == "fail":
                lead = col("x", Fore.RED + Style.BRIGHT)
                stage = self.current_stage(n)
                prefix = col(f"{stage}: ", Fore.RED) if stage else ""
                text = prefix + col(self.msg[n] or "FAILED", Fore.RED + Style.BRIGHT)
            else:  # skip
                lead = col(".", Style.DIM)
                text = col(self.msg[n] or "skipped", Style.DIM)

            disp = n if len(n) <= self.name_width else n[:self.name_width - 3] + "..."
            line = " {} {:<{nw}} [{}] {}  {}".format(lead, disp, self._bar(n), t, text, nw=self.name_width)
            sys.stdout.write("\r" + line + "\x1b[K\n")
        sys.stdout.flush()
        self._drawn = True

    def finish(self):
        self.render()


# =============================================================================
#  Configuration
# =============================================================================
def script_base():
    if getattr(sys, "frozen", False):          # PyInstaller exe
        return os.path.splitext(os.path.abspath(sys.executable))[0]
    return os.path.splitext(os.path.abspath(__file__))[0]


def local_config_path():
    return script_base() + ".json"


def encode_pw(pw):
    return base64.b64encode(pw.encode("utf-8")).decode("ascii") if pw else ""


def get_password(cfg):
    if cfg.get("password"):                     # plain password allowed (e.g. remote JSON)
        return str(cfg["password"])
    if cfg.get("password_b64"):
        try:
            return base64.b64decode(cfg["password_b64"]).decode("utf-8")
        except Exception:
            return ""
    return ""


def _read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def read_config_source(src):
    """Read JSON text from http(s) / UNC / smb:// / file:// / local path (read-only)."""
    s = src.strip().strip('"')
    low = s.lower()

    # --- HTTP / HTTPS (no certificate verification) ---------------------------
    if low.startswith(("http://", "https://")):
        parts = urllib.parse.urlsplit(s)
        headers = {"User-Agent": "esxi-power-control"}
        if parts.username:
            user = urllib.parse.unquote(parts.username)
            pwd = urllib.parse.unquote(parts.password or "")
            headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{pwd}".encode()).decode()
            netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
            s = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(s, headers=headers)
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            return resp.read().decode("utf-8-sig")

    # --- file:// ----------------------------------------------------------------
    if low.startswith("file://"):
        parts = urllib.parse.urlsplit(s)
        if parts.netloc and parts.netloc.lower() != "localhost":
            s = "\\\\" + parts.netloc + urllib.parse.unquote(parts.path).replace("/", "\\")
        else:
            return _read_bytes(urllib.request.url2pathname(parts.path)).decode("utf-8-sig")

    # --- smb:// -> UNC -----------------------------------------------------------
    if s.lower().startswith("smb://"):
        parts = urllib.parse.urlsplit(s)
        s = "\\\\" + parts.hostname + urllib.parse.unquote(parts.path).replace("/", "\\")

    # --- UNC ----------------------------------------------------------------------
    if s.startswith("\\\\") or s.startswith("//"):
        unc = s.replace("/", "\\")
        if os.name == "nt":
            return _read_bytes(unc).decode("utf-8-sig")
        try:
            import smbclient  # from package smbprotocol
        except ImportError:
            raise RuntimeError("UNC path on Linux/macOS needs 'smbprotocol' (pip install smbprotocol)")
        server = unc.lstrip("\\").split("\\")[0]
        if CONFIG_SMB_USER:
            smbclient.register_session(server, username=CONFIG_SMB_USER, password=CONFIG_SMB_PASSWORD)
        with smbclient.open_file(unc, mode="rb") as fh:
            return fh.read().decode("utf-8-sig")

    # --- local path -------------------------------------------------------------
    return _read_bytes(os.path.expandvars(os.path.expanduser(s))).decode("utf-8-sig")


def to_bool(text):
    t = str(text).strip().lower()
    if t in ("y", "yes", "true", "1", "a", "ano"):
        return True
    if t in ("n", "no", "false", "0", "ne"):
        return False
    raise ValueError(text)


def ask(label, default=None, cast=str, required=False, choices=None):
    while True:
        shown = "" if default in (None, "") else f" [{default}]"
        raw = input(col(f"  {label}{shown}: ", Fore.CYAN)).strip()
        if not raw:
            if default not in (None, ""):
                raw = str(default)
            elif required:
                p_warn("Value is required.")
                continue
            else:
                return default
        try:
            val = cast(raw)
        except (ValueError, TypeError):
            p_warn("Invalid value, try again.")
            continue
        if choices and val not in choices:
            p_warn(f"Choose one of: {', '.join(choices)}")
            continue
        return val


HOST_KEYS = ("name", "host", "port", "user", "password", "password_b64")


def normalize_hosts(cfg):
    """Migrate old single-host config (top-level host/user/password) to the 'hosts' list."""
    hosts = [dict(h) for h in (cfg.get("hosts") or []) if isinstance(h, dict) and h.get("host")]
    if not hosts and cfg.get("host"):
        hosts.append({k: cfg[k] for k in HOST_KEYS if k in cfg})
    for h in hosts:
        h.setdefault("port", 443)
        h.setdefault("user", "root")
        h.setdefault("name", h["host"])
    for k in HOST_KEYS:
        cfg.pop(k, None)
    cfg["hosts"] = hosts
    return cfg


def host_label(h):
    return h.get("name") or h.get("host", "?")


def prompt_host(h=None):
    h = dict(h or {})
    print(col("  -- ESXi host --", Style.BRIGHT))
    h["host"] = ask("ESXi host (IP or FQDN)", h.get("host"), str, required=True)
    h["name"] = ask("Display name", h.get("name") or h["host"], str)
    h["port"] = ask("HTTPS port", h.get("port", 443), int)
    h["user"] = ask("Username", h.get("user", "root"), str, required=True)
    old_pw = get_password(h)
    while True:
        pw = masked_input(col("  Password" + (" [Enter = keep saved]" if old_pw else "") + ": ", Fore.CYAN))
        if pw or old_pw:
            break
        p_warn("Password is required.")
    h["password_b64"] = encode_pw(pw or old_pw)
    h.pop("password", None)
    return h


def print_hosts(hosts):
    if not hosts:
        print(col("  (no ESXi host configured)", Style.DIM))
    for i, h in enumerate(hosts, 1):
        print(f"  {col(str(i) + '.', Style.BRIGHT)} {host_label(h)}  ({h['user']}@{h['host']}:{h.get('port', 443)})")


def add_hosts_loop(hosts):
    """Interactive first-run style: keep asking for more ESXi hosts."""
    hosts = [dict(h) for h in hosts or []]
    if not hosts:
        print(col("\n  ESXi host #1", Style.BRIGHT + Fore.CYAN))
        hosts.append(prompt_host())
    while True:
        print(col(f"\n  Configured ESXi hosts ({len(hosts)}):", Style.BRIGHT))
        print_hosts(hosts)
        if not ask("Add another ESXi host? (y/n)", "n", to_bool):
            return hosts
        print(col(f"\n  ESXi host #{len(hosts) + 1}", Style.BRIGHT + Fore.CYAN))
        hosts.append(prompt_host())


def manage_hosts(hosts):
    hosts = [dict(h) for h in hosts or []]
    if not hosts:
        return add_hosts_loop(hosts)
    while True:
        print(col("\n  Configured ESXi hosts:", Style.BRIGHT))
        print_hosts(hosts)
        a = (ask("[a]dd, [e]dit N, [d]elete N, Enter = done", "", str) or "").strip().lower()
        if not a:
            if hosts:
                return hosts
            p_warn("At least one ESXi host is required.")
            continue
        m = re.match(r"^([aed])\s*(\d*)$", a)
        if not m:
            p_warn("Unknown choice.")
            continue
        act, num = m.group(1), int(m.group(2)) if m.group(2) else None
        if act == "a":
            hosts.append(prompt_host())
        elif num is None or not 1 <= num <= len(hosts):
            p_warn(f"Give a host number 1-{len(hosts)}, e.g. 'e 2'.")
        elif act == "e":
            hosts[num - 1] = prompt_host(hosts[num - 1])
        else:
            p_info(f"Removed {host_label(hosts.pop(num - 1))}")


def prompt_config(d):
    print()
    print(col("Configuration - enter parameters (Enter = keep value in brackets)", Style.BRIGHT))
    cfg = dict(d)
    cfg["hosts"] = manage_hosts(d.get("hosts"))
    cfg["shutdown_timeout_s"] = max(30, ask("Graceful shutdown timeout (s)", d.get("shutdown_timeout_s", 300), int))
    cfg["poweron_timeout_s"] = max(15, ask("Power-on timeout (s)", d.get("poweron_timeout_s", 120), int))
    cfg["boot_timeout_s"] = max(30, ask("Guest boot timeout - VMware Tools heartbeat (s)",
                                        d.get("boot_timeout_s", 300), int))
    cfg["ping_up_timeout_s"] = max(30, ask("ICMP ping-up timeout after power on (s)",
                                           d.get("ping_up_timeout_s", 300), int))
    cfg["ping_down_timeout_s"] = max(10, ask("ICMP ping-down timeout after shutdown (s)",
                                             d.get("ping_down_timeout_s", 60), int))
    cfg["scan_ping_tries"] = max(1, min(5, ask("Ping attempts per IP during --scan",
                                               d.get("scan_ping_tries", 2), int)))
    cfg["confirm_off"] = ask("Ask for confirmation before --off (y/n)",
                             "y" if d.get("confirm_off", True) else "n", to_bool)
    return cfg


def save_config(cfg, path):
    data = {k: v for k, v in cfg.items()
            if k not in ("password", "powered_on_vms", "last_scan", "verify_ssl", "mode")
            and not k.startswith("_")}
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        if os.name != "nt":
            os.chmod(path, 0o600)
        p_ok(f"Configuration saved to {path}")
        p_warn("Password is stored base64-obfuscated, NOT encrypted - protect the file.")
    except OSError as e:
        p_err(f"Cannot save configuration to {path}: {e}")


def load_config(args):
    """Returns (cfg, readonly_source_flag)."""
    cfg, readonly = None, False
    local = local_config_path()

    if CONFIG_URL.strip():
        try:
            cfg = json.loads(read_config_source(CONFIG_URL))
            readonly = True
            p_ok(f"Configuration loaded (read-only) from {CONFIG_URL}")
            if args.reconfigure:
                p_warn("--reconfigure ignored: CONFIG_URL has priority and is read-only.")
        except Exception as e:
            p_warn(f"Cannot load CONFIG_URL ({e}) - falling back to local configuration.")
            cfg = None

    if cfg is None and not args.reconfigure and os.path.isfile(local):
        try:
            with open(local, encoding="utf-8-sig") as fh:
                cfg = json.load(fh)
            p_ok(f"Configuration loaded from {local}")
        except Exception as e:
            p_warn(f"Local configuration {local} is unreadable ({e}).")
            cfg = None

    if cfg is None:
        existing = {}
        if os.path.isfile(local):
            try:
                with open(local, encoding="utf-8-sig") as fh:
                    existing = json.load(fh)
            except Exception:
                existing = {}
        cfg = prompt_config(normalize_hosts({**DEFAULTS, **existing}))
        save_config(cfg, local)
        cfg["_readonly"] = False
        return cfg, False

    had_old_format = "host" in cfg and not cfg.get("hosts")
    merged = normalize_hosts({**DEFAULTS, **cfg})
    changed = had_old_format
    if had_old_format:
        p_info("Old single-host configuration converted to the multi-host format.")
        if not readonly and not args.add_host:          # treat as first run of the multi-host version
            merged["hosts"] = add_hosts_loop(merged["hosts"])
    if args.add_host:
        if readonly:
            p_warn("--add-host ignored: configuration comes from read-only CONFIG_URL.")
        else:
            merged["hosts"] = manage_hosts(merged["hosts"] + [prompt_host()])
            changed = True
    if not merged["hosts"]:
        p_warn("No ESXi host configured.")
        merged["hosts"] = manage_hosts([])
        changed = True
    for h in merged["hosts"]:
        if not get_password(h):
            h["password_b64"] = encode_pw(masked_input(
                col(f"  Password for {h['user']}@{host_label(h)}: ", Fore.CYAN)))
            changed = True
    if changed:
        if readonly:
            p_info("Missing values entered interactively - remote config is read-only, nothing saved.")
        else:
            save_config(merged, local)
    merged["_readonly"] = readonly
    return merged, readonly


def select_hosts(hosts, wanted):
    if not wanted:
        return hosts
    want = [w.strip().lower() for x in wanted for w in x.split(",") if w.strip()]
    sel = [h for i, h in enumerate(hosts, 1)
           if host_label(h).lower() in want or h["host"].lower() in want or str(i) in want]
    missing = [w for w in want if not any(w in (host_label(h).lower(), h["host"].lower(), str(i))
                                          for i, h in enumerate(hosts, 1))]
    if missing:
        p_warn(f"Unknown host(s) ignored: {', '.join(missing)}")
    return sel


# =============================================================================
#  Scan state  (the "state" key of the SAME JSON file - no second file)
# =============================================================================
def _read_local_json():
    local = local_config_path()
    if not os.path.isfile(local):
        return {}
    try:
        with open(local, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def init_state(cfg, readonly):
    """Attach the scan state to cfg['state']. --scan always writes into the LOCAL
    JSON, so with a read-only CONFIG_URL the local file wins and a 'state' inside
    the remote JSON is only the fallback."""
    if readonly:
        st = _read_local_json().get("state") or cfg.get("state") or {}
    else:
        st = cfg.get("state") or {}
    if not isinstance(st, dict):
        st = {}
    st.setdefault("hosts", {})
    cfg["state"] = st
    return st


def save_state(cfg, readonly):
    """Write the scan state back into the same JSON file. With a read-only
    CONFIG_URL only the 'state' key of the LOCAL esxi_power.json is updated -
    the remote JSON is never touched."""
    local = local_config_path()
    if not readonly:
        save_config(cfg, local)
        return
    data = _read_local_json()
    data["state"] = cfg["state"]
    try:
        with open(local, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        if os.name != "nt":
            os.chmod(local, 0o600)
        p_ok(f"Scan state saved to {local} (configuration itself stays on CONFIG_URL)")
    except OSError as e:
        p_err(f"Cannot save scan state to {local}: {e}")


def host_state(state, h):
    return state.setdefault("hosts", {}).setdefault(h["host"], {})


def normalize_saved_vms(entries):
    """Saved VM list -> [{'name', 'ips': [..], 'icmp', 'ping_ips': [..]}, ...].
    'icmp': True = normally answers ping, False = normally does NOT answer,
    None = unknown. Also accepts the older single-ip formats."""
    out = []
    for e in entries or []:
        if isinstance(e, str):
            out.append({"name": e, "ips": [], "icmp": None, "ping_ips": []})
        elif isinstance(e, dict) and e.get("name"):
            ips = [x for x in (e.get("ips") or ([e["ip"]] if e.get("ip") else [])) if x]
            icmp = e.get("icmp", None)
            ping_ips = [x for x in (e.get("ping_ips") or (ips if icmp else [])) if x]
            out.append({"name": e["name"], "ips": ips, "icmp": icmp, "ping_ips": ping_ips})
    return out


def migrate_legacy_state(cfg, state, readonly):
    """Move scan data from older formats into cfg['state']: the top-level
    'powered_on_vms' of the old single-host config, and the former side file
    <script_name>_state.json (merged, can be deleted afterwards)."""
    changed = False
    legacy = cfg.pop("powered_on_vms", None)
    stamp = cfg.pop("last_scan", None)
    if legacy and cfg.get("hosts"):
        hs = host_state(state, cfg["hosts"][0])
        if not hs.get("vms"):
            hs["vms"], hs["last_scan"] = legacy, stamp
            p_info(f"Migrated the saved VM list from the old config format "
                   f"(host {cfg['hosts'][0]['host']}).")
            changed = True
    old = script_base() + "_state.json"
    if os.path.isfile(old):
        try:
            with open(old, encoding="utf-8-sig") as fh:
                data = json.load(fh)
            for hostkey, hs_old in (data.get("hosts") or {}).items():
                hs = state.setdefault("hosts", {}).setdefault(hostkey, {})
                if not hs.get("vms") and hs_old.get("vms"):
                    hs.update(hs_old)
                    changed = True
            p_info(f"Merged the former side state file {old} - you can delete it.")
        except Exception as e:
            p_warn(f"Old state file {old} is unreadable ({e}) - ignored.")
    if changed:
        save_state(cfg, readonly)


# =============================================================================
#  vSphere helpers
# =============================================================================
def connect(cfg):
    host = cfg["host"].strip().replace("https://", "").replace("http://", "").strip("/")
    kwargs = dict(host=host, user=cfg["user"], pwd=get_password(cfg), port=int(cfg.get("port", 443)))
    try:
        si = SmartConnect(disableSslCertValidation=True, **kwargs)
    except TypeError:                          # older pyVmomi
        si = SmartConnect(sslContext=ssl._create_unverified_context(), **kwargs)
    atexit.register(Disconnect, si)
    return si


def connect_host(h):
    """Connect one ESXi host. Returns context dict (with 'error' on failure)."""
    ctx = {"cfg": h, "label": host_label(h), "error": None}
    try:
        si = connect(h)
        about = si.RetrieveContent().about
        vms = get_all_vms(si)
        on = sum(1 for v in vms if is_powered_on(v))
        ctx.update(si=si, product=about.fullName,
                   summary=f"{len(vms)} VMs, {on} powered on")
    except vim.fault.InvalidLogin:
        ctx["error"] = f"invalid username or password for {h['user']}@{h['host']}"
    except vim.fault.NoPermission as e:
        ctx["error"] = f"no permission: {e.msg}"
    except vmodl.MethodFault as e:
        ctx["error"] = f"vSphere API error: {e.msg}"
    except Exception as e:
        ctx["error"] = f"connection failed: {type(e).__name__}: {e}"
    return ctx


def connect_all(hosts):
    p_info(f"Connecting to {len(hosts)} ESXi host(s): {', '.join(host_label(h) for h in hosts)} ...")
    with ThreadPoolExecutor(max_workers=min(8, len(hosts))) as ex:
        ctxs = list(ex.map(connect_host, hosts))
    for c in ctxs:
        if c["error"]:
            p_err(f"{c['label']}: {c['error']}")
        else:
            p_ok(f"{c['label']}: {c['product']} - {c['summary']}")
    return ctxs


def get_all_vms(si):
    content = si.RetrieveContent()
    view = content.viewManager.CreateContainerView(content.rootFolder, [vim.VirtualMachine], True)
    vms = list(view.view)
    view.Destroy()
    return vms


def is_powered_on(vm):
    return vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOn


def tools_running(vm):
    return vm.guest is not None and vm.guest.toolsRunningStatus == "guestToolsRunning"


# =============================================================================
#  Actions
# =============================================================================
def action_scan(ctx, cfg, state):
    si = ctx["si"]
    p_info(f"Scanning VMs on {ctx['label']} ...")
    vms = get_all_vms(si)
    running = sorted((v for v in vms if is_powered_on(v)), key=lambda v: v.name.lower())

    entries = [{"name": vm.name, "ips": guest_ips(vm), "icmp": None, "ping_ips": []} for vm in running]

    # ICMP baseline: ping EVERY IPv4 address of every running VM and remember
    # which addresses really reply. This decides whether (and over which IPs)
    # ping checks run during --on / --off.
    to_ping = [e for e in entries if e["ips"]]
    tries = int(cfg.get("scan_ping_tries", 2))
    if to_ping:
        p_info("ICMP baseline test (all IPv4 addresses of every running VM):")
        bars = StageBars({e["name"]: [("ICMP", None)] for e in to_ping})
        for e in to_ping:
            bars.set_msg(e["name"], "queued ({})".format(", ".join(e["ips"])))
        bars.render()
        for e in to_ping:
            replying = []
            for ip in e["ips"]:
                bars.set_msg(e["name"], f"pinging {ip} ...")
                bars.render()
                for _ in range(tries):
                    if ping(ip):
                        replying.append(ip)
                        break
            e["ping_ips"] = replying
            e["icmp"] = bool(replying)
            if replying:
                bars.complete(e["name"], "ok", "ICMP OK via {}".format(", ".join(replying)))
            else:
                bars.complete(e["name"], "warn",
                              "ICMP blocked ({} IPv4 tested)".format(len(e["ips"])))
            bars.render()
        bars.finish()

    hs = host_state(state, ctx["cfg"])
    hs["vms"] = entries
    hs["last_scan"] = time.strftime("%Y-%m-%d %H:%M:%S")

    print()
    p_ok(f"Scan complete on {ctx['label']}: {len(vms)} VM(s) total, {len(entries)} powered on.")
    rows = []
    for e in entries:
        if not e["ips"]:
            icmp_cell = ("unknown (no IP / Tools?)", Fore.YELLOW)
        elif e["icmp"]:
            icmp_cell = ("OK via " + ", ".join(e["ping_ips"]), Fore.GREEN)
        else:
            icmp_cell = ("blocked", Fore.YELLOW)
        rows.append([trunc(e["name"], 34), ("ON", Fore.GREEN),
                     trunc(", ".join(e["ips"]) or "-", 44), icmp_cell])
    print_table(["VM", "State", "IPv4 (all NICs)", "ICMP"], rows, ["l", "l", "l", "l"])
    if any(e["icmp"] is not True for e in entries):
        p_warn("VMs marked 'blocked/unknown' will have ping checks SKIPPED during --on and --off.")


def action_status(ctx, cfg, state):
    si = ctx["si"]
    vms = get_all_vms(si)
    if not vms:
        p_warn("No virtual machines found on this host.")
        return
    hs = (state.get("hosts") or {}).get(ctx["cfg"]["host"]) or {}
    saved = {e["name"]: e for e in normalize_saved_vms(hs.get("vms"))}

    def _rank(vm):
        s = vm.runtime.powerState
        if s == vim.VirtualMachinePowerState.poweredOn:
            return 0
        if s == vim.VirtualMachinePowerState.suspended:
            return 1
        return 2

    # primary sort: state (ON, SUSPENDED, OFF), secondary: VM name
    vms_sorted = sorted(vms, key=lambda v: (_rank(v), v.name.lower()))

    # Live ICMP test: all powered-on VMs, ALL their IPv4 addresses, in parallel.
    # A VM passes when ANY of its addresses replies.
    ping_res = {}   # vm.name -> replying ip or None
    targets = [(vm.name, guest_ips(vm)) for vm in vms_sorted if is_powered_on(vm) and guest_ips(vm)]
    if targets:
        p_info("Live ICMP test (all IPv4 addresses of every running VM, in parallel):")
        bars = StageBars({n: [("ICMP", None)] for n, _ in targets})
        for n, ips in targets:
            bars.set_msg(n, "pinging {} ...".format(", ".join(ips)))
        bars.render()

        def _one(t):
            n, ips = t
            return n, ping_any(ips)

        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = [pool.submit(_one, t) for t in targets]
            while True:
                all_done = True
                for f in futs:
                    if f.done():
                        n, ip = f.result()
                        if n not in ping_res:
                            ping_res[n] = ip
                            if ip:
                                bars.complete(n, "ok", f"reply from {ip}")
                            else:
                                e = saved.get(n)
                                if e and e["icmp"] is False:
                                    bars.complete(n, "warn", "no reply (expected - ICMP blocked)")
                                else:
                                    bars.complete(n, "fail", "no reply on any IPv4")
                    else:
                        all_done = False
                bars.render()
                if all_done:
                    break
                time.sleep(0.3)
        bars.finish()
        print()

    rows = []
    for vm in vms_sorted:
        s = vm.runtime.powerState
        if s == vim.VirtualMachinePowerState.poweredOn:
            st = ("ON", Fore.GREEN)
        elif s == vim.VirtualMachinePowerState.poweredOff:
            st = ("OFF", Fore.RED)
        else:
            st = ("SUSPENDED", Fore.YELLOW)
        ips = guest_ips(vm)
        tools = ("running", Fore.GREEN) if tools_running(vm) else ("not running", Fore.YELLOW)
        if vm.name in ping_res:
            ip = ping_res[vm.name]
            if ip:
                pc = (f"OK ({ip})", Fore.GREEN)
            else:
                e = saved.get(vm.name)
                if e and e["icmp"] is False:
                    pc = ("no reply (expected)", Fore.YELLOW)
                else:
                    pc = ("no reply", Fore.RED + Style.BRIGHT)
        else:
            pc = ("-", Style.DIM)
        rows.append([trunc(vm.name, 34), st, trunc(", ".join(ips) or "-", 44), tools, pc])
    print_table(["VM", "State", "IPv4 (all NICs)", "VMware Tools", "Ping"], rows,
                ["l", "l", "l", "l", "l"])
    on = sum(1 for vm in vms_sorted if is_powered_on(vm))
    p_info(f"{on} of {len(vms)} VM(s) powered on. Last scan: {hs.get('last_scan') or 'never'}")


def plan_off(ctx):
    vms = get_all_vms(ctx["si"])
    running = [v for v in vms if is_powered_on(v)]
    ctx["shut_list"] = [v for v in running if tools_running(v)]
    ctx["no_tools"] = [v for v in running if not tools_running(v)]


def off_execute(ctx, cfg, state):
    """Graceful shutdown of ctx['shut_list'] - one multi-stage bar per VM:
    Shutdown [| ICMP-down]. The ICMP-down stage waits until ALL addresses that
    replied during the last --scan go silent; VMs with icmp != True skip it."""
    shutdown_t = int(cfg.get("shutdown_timeout_s", 300))
    down_t = int(cfg.get("ping_down_timeout_s", 60))
    hs = (state.get("hosts") or {}).get(ctx["cfg"]["host"]) or {}
    saved = {e["name"]: e for e in normalize_saved_vms(hs.get("vms"))}

    ping_ips = {}   # vm.name -> [ips that replied at scan]
    for vm in ctx["shut_list"]:
        e = saved.get(vm.name)
        if e and e["icmp"] is True and e["ping_ips"]:
            ping_ips[vm.name] = e["ping_ips"]

    active = []
    for vm in ctx["shut_list"]:
        try:
            vm.ShutdownGuest()
            active.append(vm)
        except Exception as e:
            p_err(f"Failed to request shutdown of '{vm.name}': {e}")
    if not active:
        p_err("No shutdown requests were accepted.")
        return

    p_info("Shutting down (graceful via VMware Tools; stages: Shutdown | ICMP-down):")
    stages = {}
    for vm in active:
        s = [("Shutdown", shutdown_t)]
        if vm.name in ping_ips:
            s.append(("ICMP-down", down_t))
        stages[vm.name] = s
    bars = StageBars(stages)
    for vm in active:
        bars.set_msg(vm.name, "guest shutting down ...")
    bars.render()

    while bars.pending():
        for vm in active:
            if bars.state[vm.name] != "pending":
                continue
            stage = bars.current_stage(vm.name)
            if stage == "Shutdown":
                if not is_powered_on(vm):
                    if vm.name in ping_ips:
                        bars.advance(vm.name, "waiting for {} to stop replying ...".format(
                            ", ".join(ping_ips[vm.name])))
                    else:
                        bars.complete(vm.name, "ok", "powered off (ICMP check skipped)")
                elif bars.stage_timed_out(vm.name):
                    bars.complete(vm.name, "fail", "timeout - still running (no hard off)")
            elif stage == "ICMP-down":
                ips = ping_ips[vm.name]
                alive = ping_any(ips)
                if alive is None:
                    bars.complete(vm.name, "ok",
                                  "powered off, {} silent".format(", ".join(ips)))
                elif bars.stage_timed_out(vm.name):
                    bars.complete(vm.name, "fail",
                                  f"off but {alive} STILL replies - IP conflict / stale ARP?")
        bars.render()
        if bars.pending():
            time.sleep(POLL_INTERVAL)
    bars.finish()

    for vm in ctx["no_tools"]:
        p_warn(f"'{vm.name}' was skipped (VMware Tools not running).")
    n_ok = sum(1 for n in bars.names if bars.state[n] == "ok")
    n_fail = sum(1 for n in bars.names if bars.state[n] == "fail")
    print()
    if n_fail or ctx["no_tools"]:
        p_warn(f"{ctx['label']}: shutdown finished with warnings: {n_ok} ok, {n_fail} failed, "
               f"{len(ctx['no_tools'])} skipped (no Tools).")
    else:
        p_ok(f"{ctx['label']}: all {n_ok} VM(s) shut down gracefully and verified.")


def action_off(good, cfg, state, assume_yes):
    for c in good:
        plan_off(c)
    total = sum(len(c["shut_list"]) for c in good)
    any_running = total or any(c["no_tools"] for c in good)
    if not any_running:
        p_ok("No VMs are powered on on the selected host(s). Nothing to do.")
        return

    for c in good:
        print()
        print("  " + col(c["label"], Style.BRIGHT + Fore.WHITE)
              + col(f"  ({c['cfg']['host']})", Style.DIM))
        if c["shut_list"]:
            p_warn(f"{len(c['shut_list'])} VM(s) will be shut down gracefully (via VMware Tools):")
            for vm in c["shut_list"]:
                print("    " + col(vm.name, Fore.GREEN))
        if c["no_tools"]:
            p_err("These VM(s) have no running VMware Tools and will be SKIPPED "
                  "(no hard power off is ever performed):")
            for vm in c["no_tools"]:
                print("    " + col(vm.name, Fore.RED))
        if not c["shut_list"] and not c["no_tools"]:
            print(col("    (no running VMs)", Style.DIM))

    if not total:
        p_err("Nothing can be shut down gracefully. Aborting.")
        return
    print()
    if cfg.get("confirm_off", True) and not assume_yes:
        if not ask(f"Shut down {total} VM(s) on {sum(1 for c in good if c['shut_list'])} host(s)? (y/n)",
                   "n", to_bool):
            p_info("Aborted by user.")
            return

    for c in good:
        if not c["shut_list"] and not c["no_tools"]:
            continue
        section(f"SHUTDOWN - {c['label']}")
        if c["shut_list"]:
            off_execute(c, cfg, state)
        else:
            for vm in c["no_tools"]:
                p_warn(f"'{vm.name}' was skipped (VMware Tools not running).")


def action_on(ctx, cfg, state):
    poweron_t = int(cfg.get("poweron_timeout_s", 120))
    boot_t = int(cfg.get("boot_timeout_s", 300))
    up_t = int(cfg.get("ping_up_timeout_s", 300))
    hs = (state.get("hosts") or {}).get(ctx["cfg"]["host"]) or {}
    saved = normalize_saved_vms(hs.get("vms"))
    if not saved:
        p_warn(f"No VM list recorded for {ctx['label']}. Run --scan first (while the VMs are running).")
        return
    saved_by_name = {e["name"]: e for e in saved}
    p_info("VMs recorded by last scan ({}): {}".format(
        hs.get("last_scan") or "unknown time", ", ".join(e["name"] for e in saved)))

    vms_by_name = {vm.name: vm for vm in get_all_vms(ctx["si"])}
    targets = []
    for e in saved:
        vm = vms_by_name.get(e["name"])
        if vm is None:
            p_err(f"VM '{e['name']}' from the last scan was not found on the host - skipping.")
        else:
            targets.append(vm)
    if not targets:
        p_ok("Nothing to power on.")
        return

    for vm in targets:
        if not is_powered_on(vm):
            try:
                vm.PowerOnVM_Task()
            except Exception as e:
                p_err(f"Failed to power on '{vm.name}': {e}")

    # One bar per VM with stages: ON | Tools [| ICMP]. The ICMP stage exists
    # only for VMs that normally answer ping (icmp == True from the last scan).
    p_info("Powering on (stages: ON | Tools | ICMP):")
    stages, do_ping = {}, {}
    for vm in targets:
        e = saved_by_name.get(vm.name)
        do_ping[vm.name] = bool(e and e["icmp"] is True)
        s = [("ON", poweron_t), ("Tools", boot_t)]
        if do_ping[vm.name]:
            s.append(("ICMP", up_t))
        stages[vm.name] = s
    bars = StageBars(stages)
    for vm in targets:
        bars.set_msg(vm.name, "powering on ...")
    bars.render()

    def _candidates(vm):
        """Ping candidates: addresses that replied at scan first, then the live
        addresses from Tools (may be new after a DHCP change), then all scanned."""
        e = saved_by_name.get(vm.name) or {}
        return dedup(e.get("ping_ips"), guest_ips(vm), e.get("ips"))

    def _enter_icmp(vm, warned=False):
        note = " (no Tools report)" if warned else ""
        if not do_ping[vm.name]:
            bars.complete(vm.name, "warn" if warned else "ok", f"up{note} - ICMP check skipped")
            return
        cands = _candidates(vm)
        if not cands:
            bars.complete(vm.name, "warn", f"up{note} - no known IP, ping skipped")
            return
        bars.advance(vm.name, "waiting for ping reply ({}) ...".format(", ".join(cands[:3])),
                     warned=warned)

    while bars.pending():
        for vm in targets:
            if bars.state[vm.name] != "pending":
                continue
            stage = bars.current_stage(vm.name)
            if stage == "ON":
                if is_powered_on(vm):
                    bars.advance(vm.name, "guest booting, waiting for Tools ...")
                elif bars.stage_timed_out(vm.name):
                    bars.complete(vm.name, "fail", "did not power on in time")
            elif stage == "Tools":
                if tools_running(vm):
                    _enter_icmp(vm, warned=False)
                elif bars.stage_timed_out(vm.name):
                    _enter_icmp(vm, warned=True)      # still try ICMP without Tools
            elif stage == "ICMP":
                warned = bool(bars.warned[vm.name])
                note = " (no Tools report)" if warned else ""
                ip = ping_any(_candidates(vm))
                if ip:
                    bars.complete(vm.name, "warn" if warned else "ok",
                                  f"up, ping {ip} OK{note}")
                elif bars.stage_timed_out(vm.name):
                    bars.complete(vm.name, "fail",
                                  f"no ping reply on any known IPv4{note}")
        bars.render()
        if bars.pending():
            time.sleep(POLL_INTERVAL)
    bars.finish()

    n_ok = sum(1 for n in bars.names if bars.state[n] == "ok")
    n_warn = sum(1 for n in bars.names if bars.state[n] == "warn")
    n_fail = sum(1 for n in bars.names if bars.state[n] == "fail")
    print()
    if n_fail == 0 and n_warn == 0:
        p_ok(f"{ctx['label']}: power on finished - all {n_ok} VM(s) verified up.")
    else:
        p_warn(f"{ctx['label']}: power on finished: {n_ok} ok, {n_warn} with warnings, {n_fail} failed.")


# =============================================================================
#  Main
# =============================================================================
def main():
    ap = argparse.ArgumentParser(
        description="Bulk graceful power management of VMs on one or more standalone ESXi hosts")
    act = ap.add_mutually_exclusive_group()
    act.add_argument("--scan", action="store_true",
                     help="detect powered-on VMs, all IPv4 addresses and ICMP reachability; save per host")
    act.add_argument("--status", action="store_true", help="power state of all VMs + live ICMP test")
    act.add_argument("--off", action="store_true",
                     help="graceful shutdown of all running VMs (Tools only) + ICMP-down verification")
    act.add_argument("--on", action="store_true",
                     help="power on VMs from the last --scan and verify boot + ICMP ping")
    ap.add_argument("--reconfigure", action="store_true", help="ask for all parameters again (local JSON)")
    ap.add_argument("--add-host", action="store_true", help="add an ESXi host to the configuration")
    ap.add_argument("--list-hosts", action="store_true", help="list configured ESXi hosts and exit")
    ap.add_argument("--hosts", action="append", metavar="NAME",
                    help="act only on these hosts (name, address or number; comma separated or repeated)")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation question before --off")
    args = ap.parse_args()

    print(col("ESXi VM Power Control", Style.BRIGHT + Fore.MAGENTA))
    cfg, readonly = load_config(args)
    state = init_state(cfg, readonly)
    migrate_legacy_state(cfg, state, readonly)

    if args.list_hosts:
        print_hosts(cfg["hosts"])
        return 0
    action = "scan" if args.scan else "status" if args.status else "off" if args.off \
        else "on" if args.on else None
    if action is None:
        if args.reconfigure or args.add_host:
            p_info("Configuration updated. Run again with --scan / --status / --off / --on.")
            return 0
        ap.print_help()
        return 2

    hosts = select_hosts(cfg["hosts"], args.hosts)
    if not hosts:
        p_err("No ESXi host selected.")
        return 2
    ctxs = connect_all(hosts)
    good = [c for c in ctxs if not c["error"]]
    if not good:
        if not readonly:
            p_info("Fix credentials with --reconfigure (menu: e N = edit host N).")
        return 2

    if action == "scan":
        for c in good:
            section(f"SCAN - {c['label']}")
            action_scan(c, cfg, state)
        save_state(cfg, readonly)
    elif action == "status":
        for c in good:
            section(f"STATUS - {c['label']}")
            action_status(c, cfg, state)
    elif action == "off":
        action_off(good, cfg, state, args.yes)
    elif action == "on":
        for c in good:
            section(f"POWER ON - {c['label']}")
            action_on(c, cfg, state)

    return 1 if any(c["error"] for c in ctxs) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print()
        p_warn("Interrupted.")
        sys.exit(130)
