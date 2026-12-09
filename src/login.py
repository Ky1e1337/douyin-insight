#!/usr/bin/env python3
"""导出登录态。默认全自动，读不到才退回手动。

方式 A（默认，推荐）：从本机浏览器直接读
    只要在 Chrome / Edge / Brave 里登录过 douyin.com 就行，
    不用开调试端口，也不用按 F12。
    macOS 上会弹一次 Keychain 授权框，点「允许」即可。
        python3 src/cli.py login

方式 B：手动粘贴（任何浏览器都行）
    用 Safari / Firefox，或者自动读取失败时用这个。
        python3 src/cli.py login --manual

方式 C：连调试端口的 Chrome（需要浏览器带 --remote-debugging-port）
        python3 src/login.py --auto --port 9222

三种方式都会做一次在线验证：能拿到热榜才算成功。
"""

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~/.douyin-insight")
DEFAULT_PATH = os.path.join(HOME, "cookies.json")

# 判定「是否登录」的关键 cookie。抖音有两个，命中任一即可。
LOGIN_COOKIES = ("sessionid", "sessionid_ss", "sid_tt")


def parse_cookie_string(text):
    """把 ``a=1; b=2`` 解析成 [{name, value}]。容忍换行、前缀、引号。"""
    text = (text or "").strip()
    if not text:
        return []

    # 有人会把整行 "Cookie: xxx" 一起复制进来
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1]

    # 有人复制的是 JSON
    if text.startswith("[") or text.startswith("{"):
        try:
            data = json.loads(text)
            items = data.get("cookies") if isinstance(data, dict) else data
            out = []
            for c in items or []:
                if isinstance(c, dict) and c.get("name"):
                    out.append({"name": c["name"], "value": str(c.get("value", "")),
                                "domain": c.get("domain") or ".douyin.com"})
            if out:
                return out
        except (json.JSONDecodeError, AttributeError):
            pass

    out = []
    for part in text.replace("\n", ";").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name, value = name.strip().strip('"'), value.strip().strip('"')
        if name:
            out.append({"name": name, "value": value, "domain": ".douyin.com"})
    return out


def has_login(items):
    names = {c["name"] for c in items}
    return bool(names & set(LOGIN_COOKIES))


def verify(items, timeout=20):
    """用这份 cookie 请求一次热榜。返回 (ok, message)。"""
    header = "; ".join(f"{c['name']}={c['value']}" for c in items)
    req = urllib.request.Request(
        "https://www.douyin.com/aweme/v1/web/hot/search/list/",
        headers={
            "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/154.0.0.0 Safari/537.36"),
            "Referer": "https://www.douyin.com/",
            "Cookie": header,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        return False, f"请求失败：{type(e).__name__}: {e}"

    if data.get("status_code") not in (0, None):
        return False, f"接口返回 status_code={data.get('status_code')}"
    words = (data.get("data") or {}).get("word_list") or []
    if not words:
        return False, "热榜为空，cookie 可能无效"
    return True, f"热榜 {len(words)} 条，cookie 有效"


def save(items, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "exported_at": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(items),
        "logged_in": has_login(items),
        "cookies": items,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)   # 里面是登录凭证，别让同机其他用户读
    except OSError:
        pass
    return path


def from_cdp(port=9222):
    """从开了调试端口的 Chrome 读 cookie。需要 websocket 库或 node。"""
    # 纯 HTTP 端点拿不到 cookie，必须走 WebSocket。
    # 这里只做可用性探测，实际读取交给附带的 node 脚本（如果有）。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=3) as r:
            info = json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        return None, f"连不上 {port} 上的 Chrome：{e}"

    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cdp_cookies.js")
    if not os.path.exists(script):
        return None, "缺少 cdp_cookies.js，改用手动方式"
    import subprocess
    try:
        proc = subprocess.run(
            ["node", script, "--port", str(port)],
            capture_output=True, text=True, timeout=90,
            env=dict(os.environ, NO_PROXY="127.0.0.1,localhost",
                     no_proxy="127.0.0.1,localhost"),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return None, f"读取失败：{e}"
    out = (proc.stdout or "").strip()
    if not out:
        return None, f"脚本没输出：{(proc.stderr or '')[:120]}"
    try:
        return json.loads(out), None
    except json.JSONDecodeError:
        return None, f"输出不是 JSON：{out[:120]}"


INSTRUCTIONS = """\
请粘贴 cookie。步骤：
  1. 浏览器打开 https://www.douyin.com ，确认已经登录
  2. F12 → Network / 网络 → 刷新页面
  3. 点第一个 www.douyin.com 的请求 → Request Headers
  4. 找到 Cookie: 这一行，把冒号后面的整串复制下来
  5. 粘贴到这里，回车，然后按 Ctrl-D（Windows 按 Ctrl-Z 再回车）

粘贴（可以直接一整行，也可以只贴 name=value; name=value 部分）：
"""


def from_browser(browser="auto"):
    """从本机浏览器读 cookie。返回 (items, info) 或抛 CookieError。"""
    import browser_cookie as bc
    return bc.read_cookies("douyin.com", browser)


def main(argv=None):
    ap = argparse.ArgumentParser(description="导出抖音登录态")
    ap.add_argument("--browser", default=None,
                    help="从浏览器自动读：auto（默认）/ chrome / edge / brave …")
    ap.add_argument("--manual", action="store_true",
                    help="强制手动粘贴（跳过自动读取）")
    ap.add_argument("--list-browsers", action="store_true",
                    help="看本机有哪些浏览器、有没有登录态")
    ap.add_argument("--auto", action="store_true", help="从调试端口的 Chrome 读取（旧方式）")
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--cookie", default=None, help="保存路径")
    ap.add_argument("--no-verify", action="store_true", help="跳过在线验证")
    args = ap.parse_args(argv)

    path = args.cookie or DEFAULT_PATH

    if args.list_browsers:
        import browser_cookie as bc
        print("本机浏览器：")
        print(bc.describe())
        return 0

    items = None

    # 顺序：CDP（显式要求）→ 浏览器自动读（默认）→ 手动粘贴（兜底）
    if args.auto:
        items, err = from_cdp(args.port)
        if err:
            print(f"[调试端口读取失败] {err}", file=sys.stderr)
            print("试试自动读浏览器：python3 src/cli.py login", file=sys.stderr)
            return 1
    elif not args.manual:
        try:
            items, info = from_browser(args.browser or "auto")
            print(f"从 {info['name']} 读到 {len(items)} 个 cookie")
        except Exception as e:  # noqa: BLE001
            print(f"[自动读取没成功] {e}\n", file=sys.stderr)
            print("改用手动粘贴。", file=sys.stderr)
            items = None

    if items is None:
        print(INSTRUCTIONS)
        try:
            text = sys.stdin.read()
        except KeyboardInterrupt:
            print("\n已取消", file=sys.stderr)
            return 130
        items = parse_cookie_string(text)
        if not items:
            print("没解析出任何 cookie。确认复制的是 Cookie 那一行的值。", file=sys.stderr)
            return 1

    print(f"\n解析到 {len(items)} 个 cookie")
    if not has_login(items):
        print("⚠ 没有 sessionid / sessionid_ss，看起来是未登录状态。", file=sys.stderr)
        print("  未登录也能拿热榜，但搜索和评论会被拒绝（status_code 2483）。", file=sys.stderr)

    if not args.no_verify:
        ok, msg = verify(items)
        print(("✓ " if ok else "✗ ") + msg)
        if not ok:
            print("验证没过。cookie 可能过期了，重新登录后再导一次。", file=sys.stderr)
            return 1
    else:
        print("（已跳过验证）")

    p = save(items, path)
    print(f"\n已保存到 {p}")
    print("文件权限已设为 600，只有你自己能读。")
    print("\n下一步：python3 src/cli.py doctor")
    return 0


if __name__ == "__main__":
    sys.exit(main())
