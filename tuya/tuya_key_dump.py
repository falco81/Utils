#!/usr/bin/env python3
"""Interactive dump of Tuya BLE lock keys from a Smart Life / Tuya Smart account.

Single self-contained file. On start it checks the modules it needs and pip-installs
any that are missing. Then it asks for the account interactively, logs in the same
way the mobile app does, and for every device reads local_key, sec_key, uuid,
device_id, category and (for locks) ble_unlock_check. Finally it prints the keys in
plaintext and writes zigmon-tuya-keys.json into the directory you run it from.

Targets Python 3.14+ (works on 3.11+ too).

    python tuya_key_dump.py

These keys can only be read from the cloud of the account the lock is paired to;
they cannot be pulled out of the lock over BLE. Pair the lock in the app first.
The resulting JSON contains secret keys - do not share it.
"""
from __future__ import annotations

import base64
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
    "tuya_mobile": "tuya-mobile==1.2.0",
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


ensure_modules()

import asyncio  # noqa: E402

import aiohttp  # noqa: E402
from colorama import Fore, Style  # noqa: E402
from colorama import init as colorama_init  # noqa: E402

colorama_init()

C_Q = Fore.CYAN + Style.BRIGHT
C_OK = Fore.GREEN + Style.BRIGHT
C_WARN = Fore.YELLOW + Style.BRIGHT
C_ERR = Fore.RED + Style.BRIGHT
C_KEY = Fore.MAGENTA + Style.BRIGHT
C_VAL = Fore.WHITE + Style.BRIGHT
R = Style.RESET_ALL

OUT = Path.cwd() / "zigmon-tuya-keys.json"

# data center -> (mobile endpoint, default international dialling code)
REGIONS = {
    "eu": ("https://a1.tuyaeu.com/api.json", "420"),
    "us": ("https://a1.tuyaus.com/api.json", "1"),
    "cn": ("https://a1.tuyacn.com/api.json", "86"),
    "in": ("https://a1.tuyain.com/api.json", "91"),
    "sg": ("https://a1-sg.iotbing.com/api.json", "65"),
}
LOCK_HINTS = ("lock", "zamek", "zámek", "jtms", "door", "skrin", "skříň")
LOCK_CATEGORIES = {"jtmspro", "jtmsbh", "ms", "gyms", "videolock", "hotelms", "mk"}
# The mobile API does not return the Tuya category string (e.g. "jtmspro"), only a
# product id. Map product ids of known models back to their category; unknown ids
# keep the product id. Extend this as you meet new models.
PRODUCT_CATEGORY = {
    "qikdi8o7": "jtmspro",  # the WINANQE / drawer BLE locks in this account
}
DEVICE_GET = ("thing.m.device.get", "4.1")


# ---------------------------------------------------------------- helpers
def ask(label: str, default: str = "", *, secret: bool = False, options: list[str] | None = None) -> str:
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


def walk(obj):
    """Yield every dict node in a nested dict/list structure."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def device_id_of(record: dict) -> str:
    return str(record.get("devId") or record.get("deviceId") or record.get("id") or "")


def find_record(response, device_id: str) -> dict | None:
    for node in walk(response):
        if device_id_of(node) == device_id and (node.get("localKey") or node.get("local_key") or node.get("uuid")):
            return node
    return None


def is_unlock_check(value: object) -> bool:
    """True if value is a well-formed cloud ble_unlock_check (19-byte record)."""
    if not isinstance(value, str) or len(value) < 24:
        return False
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, Exception):  # noqa: BLE001
        return False
    return len(raw) == 19 and raw[2:4] == b"\xff\xff" and raw[12] == 1


def extract_unlock_check(*responses) -> str:
    """Find a ble_unlock_check anywhere in the given API responses."""
    for resp in responses:
        for node in walk(resp):
            # direct field, or {"code": "ble_unlock_check", "value": ...}
            cand = node.get("ble_unlock_check")
            if is_unlock_check(cand):
                return cand
            if node.get("code") in ("ble_unlock_check", 71, "71"):
                for vk in ("value", "dpValue", "val"):
                    if is_unlock_check(node.get(vk)):
                        return node[vk]
            # a dps map like {"71": "<base64>"}
            for dk in ("dps", "dp", "status"):
                sub = node.get(dk)
                if isinstance(sub, dict) and is_unlock_check(sub.get("71")):
                    return sub["71"]
    return ""


def looks_like_lock(name: str, product_id: str, category: str) -> bool:
    hay = f"{name} {product_id} {category}".lower()
    return category in LOCK_CATEGORIES or any(h in hay for h in LOCK_HINTS)


# ---------------------------------------------------------------- main flow
async def run() -> int:
    from tuya_mobile import TuyaMobileApp, TuyaPasswordClient

    print(f"\n{C_OK}=== Tuya BLE lock key dump ==={R}\n")
    app_s = ask("App", "tuya_smart", options=["smart_life", "tuya_smart"])
    app = TuyaMobileApp.TUYA_SMART if app_s.startswith("tuya") else TuyaMobileApp.SMART_LIFE
    region = ask("Data center", "eu", options=list(REGIONS))
    endpoint, def_cc = REGIONS[region]
    email = ask("Account e-mail")
    password = ask("Password (not shown)", secret=True)
    country = ask("International dialling code", def_cc)
    scope = ask("What to dump", "locks", options=["locks", "all"])

    async with aiohttp.ClientSession() as session:
        client = TuyaPasswordClient.for_application(app, session, username=email, endpoint=endpoint)
        print(f"\n{C_Q}Signing in to {app.value} ...{R}")
        try:
            await client.login_with_password(password, country_code=country)
        except Exception as e:  # noqa: BLE001
            print(f"{C_ERR}Login failed: {e.__class__.__name__}: {e}{R}")
            if "smart_life" in app.value:
                print(f"{C_WARN}Tip: if the account was created in the 'Tuya Smart' app, choose tuya_smart.{R}")
            return 1
        print(f"{C_OK}Signed in.{R} Listing devices ...")

        # 1) discover devices across all homes
        records: dict[str, dict] = {}
        try:
            homes = await client._call("m.life.home.space.list", {})  # noqa: SLF001
            gids = {
                g.get("gid") or g.get("groupId") or g.get("homeId")
                for g in walk(homes)
                if g.get("gid") or g.get("groupId") or g.get("homeId")
            }
            for gid in gids:
                grp = await client._call("m.life.my.group.device.list", {"gid": gid}, version="2.2")  # noqa: SLF001
                for node in walk(grp):
                    did = device_id_of(node)
                    if did and (node.get("localKey") or node.get("local_key")):
                        records.setdefault(did, node)
        except Exception as e:  # noqa: BLE001
            print(f"{C_ERR}Device listing failed: {e.__class__.__name__}: {e}{R}")
            return 1
        if not records:
            print(f"{C_WARN}No devices found. Is the lock paired in this account?{R}")
            return 1

        out = []
        for did, rec in records.items():
            name = rec.get("name") or did
            category = str(rec.get("category") or "")
            product_id = str(rec.get("productId") or rec.get("product_id") or "")

            # 2) exact-device record: validated local_key + sec_key, and category/unlock check
            dev_resp = None
            try:
                dev_resp = await client._call(*DEVICE_GET, {"devId": did})  # noqa: SLF001
                drec = find_record(dev_resp, did) or {}
                category = str(drec.get("category") or category)
                product_id = str(drec.get("productId") or drec.get("product_id") or product_id)
            except Exception:  # noqa: BLE001
                pass
            dev_id = did
            try:
                cred = await client.get_device_credentials(did)
                local_key, sec_key, uuid = cred.local_key, cred.sec_key, cred.uuid
                dev_id = cred.device_id or did
                product_id = cred.product_id or product_id
            except Exception as e:  # noqa: BLE001
                local_key = rec.get("localKey") or rec.get("local_key") or ""
                sec_key = rec.get("secKey") or rec.get("sec_key") or ""
                uuid = rec.get("uuid") or ""
                if not local_key:
                    print(f"{C_WARN}  {name}: keys unavailable ({e.__class__.__name__}){R}")
                    continue

            # Resolve the category first (map a known product id to its real
            # category) so lock detection sees "jtmspro", not the product id.
            if category in LOCK_CATEGORIES or (category and category != product_id):
                category_out = category
            else:
                category_out = PRODUCT_CATEGORY.get(product_id, category or product_id)

            is_lock = looks_like_lock(name, product_id, category_out)
            if scope == "locks" and not is_lock:
                continue

            # 3) ble_unlock_check (DP 71) for locks, from status or the device record
            unlock_check = ""
            if is_lock:
                status_resp = None
                try:
                    status_resp = await client.get_device_status(did)
                except Exception:  # noqa: BLE001
                    pass
                unlock_check = extract_unlock_check(status_resp, dev_resp, rec)

            out.append({
                "name": name,
                "id": dev_id,
                "local_key": local_key,
                "sec_key": sec_key,
                "uuid": uuid,
                "category": category_out,
                "ble_unlock_check": unlock_check,
            })
            print(f"  {C_OK}OK{R} {name}{' [lock]' if is_lock else ''}")

        if not out:
            print(f"{C_WARN}Nothing to save (try 'all').{R}")
            return 1

        OUT.write_text(json.dumps(out, indent=1, ensure_ascii=False))
        try:
            OUT.chmod(0o600)
        except OSError:
            pass

        # plaintext dump
        print(f"\n{C_OK}=== Keys (plaintext) ==={R}")
        for e in out:
            print(f"\n{C_KEY}{e['name']}{R}")
            for field in ("id", "local_key", "sec_key", "uuid", "category", "ble_unlock_check"):
                v = e[field]
                print(f"  {C_KEY}{field:16}{R} {C_VAL}{v if v else '-'}{R}")
        print(f"\n{C_OK}Saved {len(out)} device(s) to {OUT}{R}")
        print(f"{C_WARN}The file and this output contain secret keys - do not share them.{R}")
        if any(not e["sec_key"] for e in out):
            print(f"{C_WARN}Some device has no sec_key - a Security V2 lock cannot be controlled without it.{R}")
        if any(looks_like_lock(e["name"], "", e["category"]) and not e["ble_unlock_check"] for e in out):
            print(f"{C_WARN}ble_unlock_check (DP 71) is empty for some lock - it appears after the "
                  f"first BLE unlock from the app.{R}")
    return 0


def main() -> None:
    try:
        sys.exit(asyncio.run(run()))
    except KeyboardInterrupt:
        print("\naborted")
        sys.exit(130)


if __name__ == "__main__":
    main()
