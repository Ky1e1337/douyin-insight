"""从本机浏览器直接读抖音 cookie，省掉手动 F12 复制。

为什么需要这个：``login.py`` 原来只有两条路 —— 手动复制 Cookie 头，
或者连 Chrome 的 9222 调试端口。前者对客户太麻烦，后者要求浏览器
启动时带 ``--remote-debugging-port``，客户环境通常没有。

这里直接读浏览器自己的 cookie 数据库并解密，用户只要「在浏览器里
登录着抖音」就够了，什么都不用开。

各平台加密方式不同，实测确认过的：

  macOS   AES-128-CBC，密钥 = PBKDF2-SHA1(Keychain 密码, "saltysalt", 1003)
          明文前 32 字节是 SHA256(host_key)，Chrome 较新版本加的，要跳过。
          判断依据就用这个哈希本身，不猜版本号 —— 验证过 74/74 精确命中。
  Windows AES-256-GCM，密钥来自 Local State 的 encrypted_key，
          用 DPAPI(CryptUnprotectData) 解出来。

Chrome 127+ 在 Windows 上加了 app-bound 加密（v20 前缀），
那个需要进程级校验，读不出来。遇到会明确报错让用户走手动方式。
"""

import base64
import glob
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from _aes import cbc_decrypt, gcm_decrypt, strip_pkcs7

# 每个浏览器：cookie 库路径模板 + 能否解密的说明
# 只有 Chromium 系的布局才是这个样子，Firefox 用 NSS，另说。

_MAC_BROWSERS = {
    "chrome": {
        "name": "Chrome",
        "dir": "~/Library/Application Support/Google/Chrome",
        "service": "Chrome Safe Storage",
        "account": "Chrome",
    },
    "edge": {
        "name": "Microsoft Edge",
        "dir": "~/Library/Application Support/Microsoft Edge",
        "service": "Microsoft Edge Safe Storage",
        "account": "Microsoft Edge",
    },
    "brave": {
        "name": "Brave",
        "dir": "~/Library/Application Support/BraveSoftware/Brave-Browser",
        "service": "Brave Safe Storage",
        "account": "Brave",
    },
    "vivaldi": {
        "name": "Vivaldi",
        "dir": "~/Library/Application Support/Vivaldi",
        "service": "Vivaldi Safe Storage",
        "account": "Vivaldi",
    },
    "chromium": {
        "name": "Chromium",
        "dir": "~/Library/Application Support/Chromium",
        "service": "Chromium Safe Storage",
        "account": "Chromium",
    },
    "arc": {
        "name": "Arc",
        "dir": "~/Library/Application Support/Arc/User Data",
        "service": "Arc Safe Storage",
        "account": "Arc",
    },
}

_WIN_BROWSERS = {
    "chrome": {
        "name": "Chrome",
        "dir": r"%LOCALAPPDATA%\Google\Chrome\User Data",
    },
    "edge": {
        "name": "Microsoft Edge",
        "dir": r"%LOCALAPPDATA%\Microsoft\Edge\User Data",
    },
    "brave": {
        "name": "Brave",
        "dir": r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data",
    },
}

# cookie 库里这些名字代表登录态
LOGIN_NAMES = ("sessionid", "sessionid_ss", "sid_tt")


class CookieError(RuntimeError):
    """读不出来。message 会直接展示给用户，要写人话。"""


# ---------------- 定位 cookie 数据库 ----------------

def _profiles(base, sub):
    """Chrome 的 profile 有 Default、Profile 1、Profile 2…
    返回所有存在的 Cookies 文件路径，Default 排最前。"""
    out = []
    default = os.path.join(base, "Default", sub, "Cookies")
    if os.path.exists(default):
        out.append(default)
    for p in sorted(glob.glob(os.path.join(base, "Profile *", sub, "Cookies"))):
        out.append(p)
    # 有些版本 Cookies 直接放在 profile 根目录
    alt = os.path.join(base, "Default", "Cookies")
    if sub == "Network" and os.path.exists(alt):
        out.append(alt)
    return out


def detect_browsers():
    """返回本机装了哪些浏览器：[{key, name, cookie_files, ...}]"""
    out = []
    if sys.platform == "darwin":
        for key, info in _MAC_BROWSERS.items():
            base = os.path.expanduser(info["dir"])
            if not os.path.isdir(base):
                continue
            files = _profiles(base, "Network") or _profiles(base, "")
            if files:
                out.append({"key": key, "name": info["name"],
                            "files": files, "platform": "mac", **info})
    elif sys.platform == "win32":
        for key, info in _WIN_BROWSERS.items():
            base = os.path.expandvars(info["dir"])
            if not os.path.isdir(base):
                continue
            files = _profiles(base, "Network") or _profiles(base, "")
            if files:
                out.append({"key": key, "name": info["name"],
                            "files": files, "platform": "win",
                            "base": base, **info})
    return out


# ---------------- macOS 解密 ----------------

def _keychain_password(service, account):
    """从 Keychain 拿加密口令。会弹系统授权框，用户点「允许」即可。"""
    try:
        proc = subprocess.run(
            ["/usr/bin/security", "-q", "find-generic-password",
             "-w", "-a", account, "-s", service],
            capture_output=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        raise CookieError(f"读 Keychain 失败：{e}") from e

    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        if "could not be found" in err:
            raise CookieError(
                f"Keychain 里没有「{service}」。\n"
                f"说明这台机器上没登录过 {account}，或者浏览器从没保存过密码。\n"
                "先在浏览器里打开抖音登录一次，再回来试。"
            )
        raise CookieError(f"读 Keychain 失败（{proc.returncode}）：{err[:120]}")
    return proc.stdout.strip()


def _mac_master_key(info):
    """Chrome/Edge 在 macOS 上的 cookie 主密钥。"""
    password = _keychain_password(info["service"], info["account"])
    if not password:
        raise CookieError(f"Keychain 返回空口令（{info['service']}）")
    # macOS 上迭代 1003 次，派生 16 字节
    return hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1003, 16)


def _mac_decrypt(blob, key, host_key):
    """解一条 macOS 的 v10 cookie。

    Chrome 较新版在明文前插了 32 字节 SHA256(host_key)。
    用哈希本身判断要不要跳，比按版本号猜可靠 —— 实测 74/74 命中。
    """
    if blob[:3] not in (b"v10", b"v11"):
        return blob.decode("utf-8", "replace")

    body = strip_pkcs7(cbc_decrypt(key, b" " * 16, blob[3:]))

    if len(body) > 32 and body[:32] == hashlib.sha256(
            host_key.encode("utf-8")).digest():
        body = body[32:]

    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        # 解出来不是文本，说明密钥对不上。不要悄悄返回乱码。
        raise CookieError(
            "cookie 解密失败（密钥不匹配）。\n"
            "可能浏览器刚更新过加密方式。请改用「手动粘贴」。"
        ) from None


# ---------------- Windows 解密 ----------------

def _win_dpapi(blob):
    """调 Windows DPAPI 解出明文。ctypes 实现，不依赖 pywin32。"""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    def to_blob(data):
        buf = ctypes.create_string_buffer(data, len(data))
        return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    in_blob, _keep = to_blob(blob)
    out_blob = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0,
            ctypes.byref(out_blob)):
        raise CookieError("DPAPI 解密失败（可能是别的用户账户创建的密钥）")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def _win_master_key(base):
    """从 Local State 取 AES-256-GCM 主密钥。"""
    path = os.path.join(base, "Local State")
    if not os.path.exists(path):
        raise CookieError(f"找不到 {path}")
    try:
        data = json.loads(open(path, encoding="utf-8").read())
    except (OSError, json.JSONDecodeError) as e:
        raise CookieError(f"读 Local State 失败：{e}") from e

    enc = ((data.get("os_crypt") or {}).get("encrypted_key") or "")
    if not enc:
        raise CookieError("Local State 里没有 encrypted_key")

    raw = base64.b64decode(enc)
    # 前面 5 字节是 "DPAPI" 标记
    if raw[:5] == b"DPAPI":
        raw = raw[5:]
    return _win_dpapi(raw)


def _win_decrypt(blob, key):
    """解一条 Windows 的 v10 cookie（AES-256-GCM）。"""
    if blob[:3] == b"v20":
        raise CookieError(
            "这个浏览器的 cookie 用了 Chrome 127+ 的 app-bound 加密，"
            "无法在本机之外解密。\n请改用「手动粘贴」。"
        )
    if blob[:3] != b"v10":
        return blob.decode("utf-8", "replace")

    body = blob[3:]
    if len(body) < 28:
        raise CookieError("cookie 数据太短，格式不对")
    nonce, ct, tag = body[:12], body[12:-16], body[-16:]
    try:
        return gcm_decrypt(key, nonce, ct, tag).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as e:
        raise CookieError(f"cookie 解密失败（{e}）") from None


# ---------------- 读库 ----------------

def _copy_db(path):
    """Chrome 运行时数据库是锁着的，复制一份再读。

    连着 -wal 一起复制，否则可能拿到旧数据 —— Chrome 默认 WAL 模式，
    最新的写入可能还在 wal 里没合并。
    """
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    shutil.copy2(path, tmp)
    for suffix in ("-wal", "-shm"):
        side = path + suffix
        if os.path.exists(side):
            try:
                shutil.copy2(side, tmp + suffix)
            except OSError:
                pass
    return tmp


def _read_rows(path, domain):
    """从一个 Cookies 库里取出目标域名的全部 cookie 行。"""
    tmp = _copy_db(path)
    try:
        con = sqlite3.connect(tmp)
        try:
            rows = con.execute(
                "SELECT host_key, name, value, encrypted_value, path, "
                "       is_secure, expires_utc "
                "FROM cookies WHERE host_key LIKE ?",
                (f"%{domain}%",),
            ).fetchall()
        except sqlite3.DatabaseError as e:
            raise CookieError(f"读 cookie 库失败：{e}") from e
        finally:
            con.close()
    finally:
        for p in (tmp, tmp + "-wal", tmp + "-shm"):
            try:
                os.remove(p)
            except OSError:
                pass
    return rows


def read_cookies(domain="douyin.com", browser=None):
    """读指定浏览器（默认自动挑第一个有抖音登录态的）的 cookie。

    返回 (items, info)：items 是 [{name, value, domain, path}]，
    info 说明取自哪个浏览器，方便给用户看。
    """
    browsers = detect_browsers()
    if not browsers:
        raise CookieError(
            "没找到支持的浏览器。\n"
            "支持 Chrome / Edge / Brave / Vivaldi / Chromium / Arc。\n"
            "用别的浏览器（比如 Firefox、Safari）请走「手动粘贴」。"
        )

    if browser and browser != "auto":
        picked = [b for b in browsers if b["key"] == browser]
        if not picked:
            names = "、".join(b["name"] for b in browsers)
            raise CookieError(f"没找到 {browser}。本机可用：{names}")
        browsers = picked

    errors = []
    for info in browsers:
        try:
            items = _read_from(info, domain)
        except CookieError as e:
            errors.append(f"{info['name']}：{e}")
            continue
        if items:
            return items, info

    detail = "\n".join(errors) if errors else "各浏览器里都没有抖音的 cookie"
    raise CookieError(
        f"没读到抖音 cookie。\n{detail}\n\n"
        "请确认：1) 在这个浏览器里登录过 douyin.com；"
        "2) 登录后没有清除过 cookie。"
    )


def _read_from(info, domain):
    """从单个浏览器里读出并解密 cookie。"""
    # 密钥只算一次，别每个 profile 都去问 Keychain（会反复弹窗）
    if info["platform"] == "mac":
        key = _mac_master_key(info)
        decrypt = lambda blob, host: _mac_decrypt(blob, key, host)  # noqa: E731
    else:
        key = _win_master_key(info["base"])
        decrypt = lambda blob, host: _win_decrypt(blob, key)  # noqa: E731

    raw = {}
    for path in info["files"]:
        for host_key, name, value, enc, cpath, secure, expires in _read_rows(
                path, domain):
            if not name:
                continue
            val = value or ""
            if not val and enc:
                try:
                    val = decrypt(enc, host_key)
                except CookieError:
                    raise
                except Exception as e:  # noqa: BLE001
                    raise CookieError(f"解密 {name} 失败：{e}") from e
            if not val:
                continue
            # 同名 cookie 可能出现在多个 domain 下。
            # 优先保留宽域（.douyin.com），接口请求时就是按这个带的。
            prev = raw.get(name)
            # 已经存了宽域（.douyin.com）就别用窄域覆盖；
            # 反过来要覆盖（窄 → 宽）。之前这里写反了，导致一条都存不进去。
            if prev is not None and (prev["domain"].startswith(".")
                                     or not host_key.startswith(".")):
                continue
            raw[name] = {
                "name": name,
                "value": val,
                "domain": host_key,
                "path": cpath or "/",
                "secure": bool(secure),
                "expires": expires or 0,
            }

    items = list(raw.values())
    if not items:
        return []
    # 按名字排序，输出稳定，方便对比两次导出
    items.sort(key=lambda c: c["name"])
    return items


def has_login(items):
    return bool({c["name"] for c in items} & set(LOGIN_NAMES))


def describe():
    """给 CLI / GUI 用的一行说明，列出本机浏览器及是否有登录态。"""
    lines = []
    for info in detect_browsers():
        try:
            items = _read_from(info, "douyin.com")
        except CookieError as e:
            lines.append(f"  {info['name']}: 读取失败（{str(e).splitlines()[0][:60]}）")
            continue
        if not items:
            lines.append(f"  {info['name']}: 没有抖音 cookie")
        elif has_login(items):
            lines.append(f"  {info['name']}: ✓ 已登录（{len(items)} 条）")
        else:
            lines.append(f"  {info['name']}: 有 {len(items)} 条，但没有登录态")
    return "\n".join(lines) if lines else "  （没检测到支持的浏览器）"


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="从浏览器读取抖音 cookie")
    ap.add_argument("--browser", default="auto", help="chrome / edge / brave …")
    ap.add_argument("--domain", default="douyin.com")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--list", action="store_true", help="只看本机有哪些浏览器")
    args = ap.parse_args(argv)

    if args.list:
        print("本机浏览器：")
        print(describe())
        return 0

    try:
        items, info = read_cookies(args.domain, args.browser)
    except CookieError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({"browser": info["name"], "cookies": items},
                         ensure_ascii=False, indent=2))
    else:
        print(f"来自 {info['name']}，{len(items)} 条，"
              f"登录态 {'有' if has_login(items) else '无'}")
        for c in items:
            if c["name"] in LOGIN_NAMES + ("ttwid", "msToken", "UIFID_TEMP"):
                print(f"  {c['name']:14} = {c['value'][:24]}…")
    return 0


if __name__ == "__main__":
    sys.exit(main())
