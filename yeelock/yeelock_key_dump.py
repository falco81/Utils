#!/usr/bin/env python3
"""Interactive dump of Yeelock BLE lock keys from a Yeelock account.

Single self-contained file. On start it checks the modules it needs and pip-installs
any that are missing. Then it asks for the account interactively, logs in to the
Yeelock cloud (api.yeeloc.com) the same way the ZIGMon gateway's "Import from my
Yeelock account" does, and for every lock reads its name, serial number (the BLE
name EL_<SN> without EL_) and ble_sign_key. Finally it prints the keys in plaintext
and writes zigmon-yeelock-keys.json into the directory you run it from - the file
the gateway's Yeelock page reads under Add lock > Key file.

Targets Python 3.14+ (works on 3.11+ too).

    python yeelock_key_dump.py

The sign key can only be read from the cloud of the account the lock is paired to;
it cannot be pulled out of the lock over BLE. Pair the lock in the Yeelock app first.
The resulting JSON contains secret keys - do not share it.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

# ---------------------------------------------------------------- self-install
# import name -> pip package
REQUIRED = {
    "aiohttp": "aiohttp",
    "colorama": "colorama",
}


def ensure_modules() -> None:
    missing = {m: p for m, p in REQUIRED.items() if importlib.util.find_spec(m) is None}
    if not missing:
        return
    print(f"Missing modules: {', '.join(missing)} - installing with pip ...")
    for mod, pkg in missing.items():
        for cmd in (
            [sys.executable, "-m", "pip", "install", pkg],
            [sys.executable, "-m", "pip", "install", "--user", pkg],
            [sys.executable, "-m", "pip", "install", "--break-system-packages", pkg],
        ):
            try:
                subprocess.check_call(cmd)
                break
            except (subprocess.CalledProcessError, FileNotFoundError):
                continue
        else:
            sys.exit(f"Could not install {pkg}. Install it manually: pip install {pkg}")
    importlib.invalidate_caches()


# ---------------------------------------------------------------- the Yeelock cloud
# Exactly what the gateway's import uses (esp32/ZigmonGateway/yeelock_codes.h, yeelock_cloud.cpp; endpoints and
# fields as aso824/yeehack's fetch.py): an OAuth2 password grant, then the account's lock list.
TOKEN_URL = "https://api.yeeloc.com/oauth/access_token"
LOCKS_URL = "https://api.yeeloc.com/lock"
# The Yeelock app's own OAuth client - public constants every copy of the app (and the gateway, and yeehack) sends.
# Not a credential of yours: your phone number and password are asked for below and never stored.
CLIENT_ID = "yeeloc"
CLIENT_SECRET = "adb03414981961952ccf40a1b4031d12"

OUT_NAME = "zigmon-yeelock-keys.json"
KEY_MIN, KEY_MAX = 8, 32           # bytes of a ble_sign_key (yeelock_proto.h)

DEFAULT_ZONE = "420"               # the dialling code offered first (the "zone" the cloud wants)


# ---------------------------------------------------------------- helpers (no network: test/yeelock_key_dump_unit.py)
def form_encode(s: str) -> str:
    """application/x-www-form-urlencoded as the gateway writes it (yeelock::formEncode): A-Z a-z 0-9 - _ . * as they
    are, a space as '+', every other byte of the UTF-8 as %XX (upper case)."""
    out = []
    for b in s.encode("utf-8"):
        c = chr(b)
        if c.isascii() and (c.isalnum() or c in "-_.*"):
            out.append(c)
        elif c == " ":
            out.append("+")
        else:
            out.append("%%%02X" % b)
    return "".join(out)


def token_body(zone: str, username: str, password: str) -> str:
    """The token request's body, field for field as the gateway's (yeelock::buildTokenBody)."""
    fields = (("grant_type", "password"), ("client_id", CLIENT_ID), ("client_secret", CLIENT_SECRET),
              ("username", username), ("password", password), ("zone", zone))
    return "&".join(f"{k}={form_encode(v)}" for k, v in fields)


def valid_zone(zone: str) -> bool:
    """The country calling code: 1 to 4 digits, no '+' (yeelock::validZone)."""
    return 1 <= len(zone) <= 4 and zone.isascii() and zone.isdigit()


def valid_username(user: str) -> bool:
    """The phone number without the country code (or an e-mail address): 4-64 characters, no spaces or control
    characters (yeelock::validUsername)."""
    return 4 <= len(user) <= 64 and all(0x20 < ord(c) != 0x7F for c in user)


def valid_sn(sn: str) -> bool:
    """A serial number: 4 to 20 letters and digits (yeelock::isValidSn)."""
    return isinstance(sn, str) and 4 <= len(sn) <= 20 and sn.isascii() and sn.isalnum()


def parse_sign_key(key: object) -> bytes | None:
    """A ble_sign_key in hex (spaces, ':' and '-' ignored), 8 to 32 bytes - else None (yeelock::parseSignKey)."""
    if not isinstance(key, str):
        return None
    clean = "".join(c for c in key if c not in " :-")
    if len(clean) % 2 or not (2 * KEY_MIN <= len(clean) <= 2 * KEY_MAX):
        return None
    try:
        return bytes.fromhex(clean)
    except ValueError:
        return None


def lock_records(answer: object) -> tuple[list[dict], list[str]]:
    """The account's lock list ([{lock_name, lock_sn, ble_sign_key}], as GET /lock answers) -> the key file's records
    [{name, sn, sign_key}] (sn without EL_, the key as lower-case hex) and the serial numbers skipped (no valid key)."""
    rows = answer
    if isinstance(answer, dict):     # tolerated: a list wrapped in {"data": [...]} or {"locks": [...]}
        rows = next((answer[k] for k in ("data", "locks", "list") if isinstance(answer.get(k), list)), None)
    if not isinstance(rows, list):
        raise ValueError("the lock list is not a list")
    out, skipped, seen = [], [], set()
    for o in rows:
        if not isinstance(o, dict):
            continue
        sn = str(o.get("lock_sn") or "").strip()
        if sn.startswith("EL_"):
            sn = sn[3:]
        if not valid_sn(sn) or sn.upper() in seen:
            continue
        seen.add(sn.upper())
        key = parse_sign_key(o.get("ble_sign_key"))
        if key is None:
            skipped.append(sn)
            continue
        name = "".join(c for c in str(o.get("lock_name") or "") if c.isprintable()).strip()[:40] or f"Yeelock {sn}"
        out.append({"name": name, "sn": sn, "sign_key": key.hex()})
    return out, skipped


def key_file(records: list[dict]) -> str:
    """zigmon-yeelock-keys.json: the records as a JSON list (what the gateway's Key file tab reads)."""
    return json.dumps(records, indent=1, ensure_ascii=False)


def cloud_said(answer: object, password: str) -> str:
    """What the cloud said about a refused login - printable, at most 120 characters, never anything holding the
    password (as the gateway words it)."""
    if not isinstance(answer, dict):
        return ""
    for k in ("error_description", "message", "msg", "error"):
        v = answer.get(k)
        if isinstance(v, str) and v:
            if password and password in v:
                return ""
            return "".join(c if 32 <= ord(c) < 127 else "?" for c in v)[:120]
    return ""


def ask(label: str, default: str = "", *, secret: bool = False, options: list[str] | None = None) -> str:
    C_Q, C_WARN, R = _colors()[0], _colors()[2], _colors()[-1]
    hint = f" ({'/'.join(options)})" if options else ""
    hint += f" [{default}]" if default else ""
    while True:
        prompt = f"{C_Q}{label}{hint}: {R}"
        if secret:
            import getpass

            val = getpass.getpass(prompt).strip()
        else:
            val = input(prompt).strip()
        if not val and default:
            return default
        if not val:
            print(f"{C_WARN}  required{R}")
            continue
        if options and val.lower() not in options:
            print(f"{C_WARN}  choose one of: {', '.join(options)}{R}")
            continue
        return val


def _colors():
    """(question, ok, warn, error, key, value, reset) - colorama's once it is installed, else none."""
    try:
        from colorama import Fore, Style
    except ImportError:
        return ("",) * 7
    return (Fore.CYAN + Style.BRIGHT, Fore.GREEN + Style.BRIGHT, Fore.YELLOW + Style.BRIGHT, Fore.RED + Style.BRIGHT,
            Fore.MAGENTA + Style.BRIGHT, Fore.WHITE + Style.BRIGHT, Style.RESET_ALL)


# ---------------------------------------------------------------- main flow
async def run() -> int:
    import aiohttp

    C_Q, C_OK, C_WARN, C_ERR, C_KEY, C_VAL, R = _colors()
    out_path = Path.cwd() / OUT_NAME

    print(f"\n{C_OK}=== Yeelock BLE lock key dump ==={R}\n")
    while True:
        zone = ask("International dialling code", DEFAULT_ZONE).lstrip("+")
        if valid_zone(zone):
            break
        print(f"{C_WARN}  1 to 4 digits, without +{R}")
    while True:
        username = ask("Phone number (without the dialling code)").replace(" ", "")
        if valid_username(username):
            break
        print(f"{C_WARN}  the phone number the Yeelock app signs in with, without the dialling code{R}")
    password = ask("Yeelock password (not shown)", secret=True)

    headers = {"Accept": "application/json", "User-Agent": "ZIGMon-key-dump"}
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
        form = {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}

        async def sign_in(pw: str):
            body = token_body(zone, username, pw)
            try:
                # A form body (what works with the real cloud); a server that wants the fields as URL parameters (as
                # yeehack sends them) answers invalid_request - then, and only then, once more that way.
                async with session.post(TOKEN_URL, data=body.encode(), headers=form) as resp:
                    status, text = resp.status, await resp.text()
                if status == 400 and "invalid_request" in text:
                    async with session.post(f"{TOKEN_URL}?{body}", data=b"", headers=form) as resp:
                        status, text = resp.status, await resp.text()
            finally:
                body = ""
            try:
                answer = json.loads(text)
            except ValueError:
                answer = None
            tok = answer.get("access_token") if isinstance(answer, dict) else None
            return status, answer, (tok if isinstance(tok, str) and tok else None)

        # (5.96.1) a refused sign-in is tried once more by itself (the cloud refused a right password once and took it
        # the next time), then the password is asked again - up to three times - instead of ending at once
        token, tries = None, 0
        while token is None:
            print(f"\n{C_Q}Signing in to the Yeelock cloud ...{R}")
            try:
                status, answer, token = await sign_in(password)
                if token is None and status in (400, 401) and tries == 0:
                    await asyncio.sleep(2)
                    status, answer, token = await sign_in(password)
            except aiohttp.ClientError as e:
                print(f"{C_ERR}Could not reach api.yeeloc.com: {e.__class__.__name__}: {e}{R}")
                return 1
            if token is not None:
                break
            said = cloud_said(answer, password)
            if status in (400, 401):
                print(f"{C_ERR}Login failed: the Yeelock account rejected it (dialling code, phone number, password?){R}")
            else:
                print(f"{C_ERR}Login failed: unexpected answer from the Yeelock cloud (HTTP {status}){R}")
            if said:
                print(f"{C_WARN}The cloud said: \"{said}\" (HTTP {status}){R}")
            tries += 1
            if status not in (400, 401) or tries >= 3:
                return 1
            password = ask("Yeelock password again (not shown)", secret=True)
        password = ""
        print(f"{C_OK}Signed in.{R} Listing locks ...")

        try:
            async with session.get(LOCKS_URL, headers={"Authorization": f"Bearer {token}"}) as resp:
                status, text = resp.status, await resp.text()
        except aiohttp.ClientError as e:
            print(f"{C_ERR}Lock listing failed: {e.__class__.__name__}: {e}{R}")
            return 1
        finally:
            token = ""
        if status != 200:
            print(f"{C_ERR}The lock list could not be read (HTTP {status}){R}")
            return 1
        try:
            out, skipped = lock_records(json.loads(text))
        except ValueError as e:
            print(f"{C_ERR}Unexpected lock list from the Yeelock cloud: {e}{R}")
            return 1

    for sn in skipped:
        print(f"{C_WARN}  {sn}: the account has no sign key for it, skipped{R}")
    for e in out:
        print(f"  {C_OK}OK{R} {e['name']} [lock]")
    if not out:
        print(f"{C_WARN}No lock with a sign key in this account. Is the lock paired in the Yeelock app?{R}")
        return 1

    out_path.write_text(key_file(out))
    try:
        out_path.chmod(0o600)
    except OSError:
        pass

    # plaintext dump
    print(f"\n{C_OK}=== Keys (plaintext) ==={R}")
    for e in out:
        print(f"\n{C_KEY}{e['name']}{R}")
        print(f"  {C_KEY}{'sn':16}{R} {C_VAL}{e['sn']}{R}")
        print(f"  {C_KEY}{'ble_name':16}{R} {C_VAL}EL_{e['sn']}{R}")
        print(f"  {C_KEY}{'sign_key':16}{R} {C_VAL}{e['sign_key']}{R}")
    print(f"\n{C_OK}Saved {len(out)} lock(s) to {out_path}{R}")
    print(f"{C_WARN}The file and this output contain secret keys - do not share them.{R}")
    print(f"{C_Q}On the gateway: Yeelock > Add lock > Key file, drop {OUT_NAME} there.{R}")
    return 0


def main() -> None:
    ensure_modules()
    import asyncio

    from colorama import init as colorama_init

    colorama_init()
    try:
        sys.exit(asyncio.run(run()))
    except KeyboardInterrupt:
        print("\naborted")
        sys.exit(130)


if __name__ == "__main__":
    main()
