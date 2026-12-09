#!/usr/bin/env python3
"""抖音 Web API 客户端 —— 纯 HTTP，不需要浏览器常驻。

原理：
  - 抖音 Web 端每个数据接口都要求 ``a_bogus`` 签名。本包用
    ``signature/abogus.py``（纯 Python，逆向自 bdms.js）在本地算签名。
  - TLS/HTTP2 指纹用 ``wreq`` 模拟真实 Chrome，避免「签名对但指纹不对」被拒。
  - 登录态来自一份 cookie 文件（见 ``auth.py``），只需导出一次。

依赖：wreq（唯一第三方包，有预编译 wheel，不需要编译）

签名代码来源：Evil0ctal/Douyin_TikTok_Download_API（Apache-2.0），
详见同目录 NOTICE。本包未修改算法，只调整了 import 路径。
"""

import asyncio
import json
import os
import random
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    import wreq
except ImportError:  # pragma: no cover
    raise SystemExit(
        "缺少 wreq。安装：pip install wreq\n"
        "（有预编译 wheel，不需要编译器）"
    )

from signature.abogus import ABogus, browser_info_from_screen
from signature import websign

TZ = timezone(timedelta(hours=8))

CHROME_MAJOR = "154"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{CHROME_MAJOR}.0.0.0 Safari/537.36"
)

EMULATION = getattr(wreq.Emulation, f"Chrome{CHROME_MAJOR}", wreq.Emulation.Chrome149)

# 所有 Web 接口共享的基础参数。照抄浏览器真实请求，少一个都可能被判定异常。
BASE_PARAMS = {
    "device_platform": "webapp",
    "aid": "6383",
    "channel": "channel_pc_web",
    "pc_client_type": "1",
    "version_code": "190500",
    "version_name": "19.5.0",
    "cookie_enabled": "true",
    "screen_width": "1920",
    "screen_height": "1080",
    "browser_language": "zh-CN",
    "browser_platform": "MacIntel",
    "browser_name": "Chrome",
    "browser_version": f"{CHROME_MAJOR}.0.0.0",
    "browser_online": "true",
    "engine_name": "Blink",
    "engine_version": f"{CHROME_MAJOR}.0.0.0",
    "os_name": "Mac OS",
    "os_version": "10.15.7",
    "cpu_core_num": "8",
    "device_memory": "8",
    "platform": "PC",
    "downlink": "10",
    "effective_type": "4g",
    "round_trip_time": "0",
    "update_version_code": "170400",
}

HOT_LIST = "/aweme/v1/web/hot/search/list/"
VIDEO_SEARCH = "/aweme/v1/web/general/search/single/"
SEARCH_ITEM = "/aweme/v1/web/search/item/"
CHALLENGE_AWEME = "/aweme/v1/web/challenge/aweme/"
VIDEO_RELATED = "/aweme/v1/web/aweme/related/"
VIDEO_DETAIL = "/aweme/v1/web/aweme/detail/"
COMMENTS = "/aweme/v1/web/comment/list/"

# 这些端点除了 a_bogus，还要 x-secsdk-web-signature（ArgusSecurityPlugin 保护）。
# 没有第二层签名会返回 403 Blocked by ArgusSecurityPlugin —— 见 signature/websign.py
# 实测：aweme/post 和 aweme/detail 需要；user/profile/other 不需要。
# 多带签名会让 profile 返回空 body，所以这个集合要精确，不能图省事全加。
SIGN_PROTECTED = {
    "/aweme/v1/web/aweme/post/",
    "/aweme/v1/web/aweme/detail/",
    "/aweme/v1/web/aweme/favorite/",
    "/aweme/v1/web/music/aweme/",
}

_BROWSER_INFO = browser_info_from_screen(1920, 1080, "MacIntel")


class DouyinError(RuntimeError):
    pass


class NotLoggedIn(DouyinError):
    pass


class Cancelled(DouyinError):
    """用户点了停止。继承 DouyinError，所以已有的 except 分支自然会接住。"""


# ---------------- 链接解析 ----------------
# 抖音的作品链接有好几种形态，用户从不同地方复制出来就不一样：
#   https://www.douyin.com/video/7712809795917871014
#   https://www.douyin.com/note/7712809795917871014
#   https://www.douyin.com/jingxuan?modal_id=7712809795917871014   ← 精选/推荐页弹层
#   https://www.douyin.com/?modal_id=7712809795917871014
#   https://www.douyin.com/user/xxx?modal_id=7712809795917871014  ← 主页弹层
# 之前只认 /video/ 和 /note/ 两种，modal_id 形态一律报「没找到作品」。

_AWEME_IN_PATH = re.compile(r"/(?:video|note)/(\d{15,25})")
_AWEME_IN_MODAL = re.compile(r"[?&#]modal_id=(\d{15,25})")
_SHORT_LINK = re.compile(r"https?://v\.douyin\.com/[A-Za-z0-9_\-]+/?")
_BARE_ID = re.compile(r"^\d{15,25}$")


def extract_aweme_id(text):
    """从字符串里抽作品 ID。纯字符串处理，不发网络请求。

    返回 (aweme_id, None) 或 (None, 原因)。
    短链（v.douyin.com）在这里抽不到，交给 resolve_short_link。
    """
    if not text:
        return None, "空输入"
    t = text.strip()

    # 纯 19 位 ID 直接给的情况
    if _BARE_ID.match(t):
        return t, None

    m = _AWEME_IN_PATH.search(t)
    if m:
        return m.group(1), None

    # modal_id 是弹层里播的那条视频，精选页、搜索页、主页都可能带
    m = _AWEME_IN_MODAL.search(t)
    if m:
        return m.group(1), None

    if _SHORT_LINK.search(t):
        return None, "short_link"
    return None, "没找到作品 ID"


def resolve_short_link(url, timeout=10):
    """跟随 v.douyin.com 短链的重定向，返回最终 URL。

    抖音 App 分享出来的都是短链，302 到 /share/video/<id>/ 或
    /share/user/<sec_uid>。用 urllib 而不是 wreq —— 这一跳不需要
    TLS 指纹，走代理反而可能被拦。
    """
    req = urllib.request.Request(
        url,
        headers={
            # 抖音对移动端 UA 的短链响应更完整，桌面 UA 有时不给跳转
            "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 "
                           "like Mac OS X) AppleWebKit/605.1.15 "
                           "(KHTML, like Gecko) Version/17.0 "
                           "Mobile/15E148 Safari/604.1"),
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.geturl()
    except Exception as e:  # noqa: BLE001
        raise DouyinError(f"短链展开失败：{e}") from e


def parse_aweme_id(text, follow_short_link=True):
    """把用户粘的一行东西变成作品 ID。

    支持：/video/、/note/、modal_id=、纯数字 ID、v.douyin.com 短链、
    以及 App 分享的整段文案（短链藏在文字里）。
    返回 (aweme_id, None) 或 (None, 人话原因)。
    """
    aid, err = extract_aweme_id(text)
    if aid:
        return aid, None
    if err == "short_link" and follow_short_link:
        m = _SHORT_LINK.search(text)
        try:
            final = resolve_short_link(m.group(0))
        except DouyinError as e:
            return None, str(e)
        aid, err2 = extract_aweme_id(final)
        if aid:
            return aid, None
        return None, f"短链跳到了 {final[:60]}，但里面没有作品 ID"
    return None, err


def now_cn():
    return datetime.now(TZ)


def load_cookies(path):
    """读 cookie 文件，返回 (cookie_header:str, list_of_dict)。"""
    if not os.path.exists(path):
        raise NotLoggedIn(
            f"没有 cookie 文件：{path}\n"
            "先运行 `python3 src/cli.py login` 导出登录态（只需一次）。"
        )
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    items = data.get("cookies") if isinstance(data, dict) else data
    if not items:
        raise NotLoggedIn(f"cookie 文件是空的：{path}")
    header = "; ".join(f"{c['name']}={c['value']}" for c in items)
    return header, items


def cookie_has_login(items):
    """判断 cookie 里是否有登录态。"""
    names = {c["name"] for c in items}
    return bool(names & {"sessionid", "sessionid_ss", "sid_tt"})


def sign(query: str, body: str = "") -> str:
    """给一个 query string 算 a_bogus。"""
    return ABogus(UA, browser_info=_BROWSER_INFO, rng=random.Random()).get_value(
        query, body=body
    )


class Client:
    """一个复用的 HTTP 会话。所有请求共用同一套 cookie 和指纹。"""

    def __init__(self, cookie_path, *, timeout=30, should_stop=None):
        self.cookie_path = cookie_path
        self.cookie_header, self.cookie_items = load_cookies(cookie_path)
        self.logged_in = cookie_has_login(self.cookie_items)
        self.timeout = timeout
        # 可选的取消钩子。GUI 把「停止按钮有没有被点」传进来，
        # 这样点停止后下一次请求就不会发出去，不必等当前这批跑完。
        self.should_stop = should_stop
        self._client = None

    async def __aenter__(self):
        self._client = wreq.Client(
            emulation=EMULATION,
            cookie_store=False,
            no_proxy=True,
            gzip=True,
            brotli=True,
            deflate=True,
            zstd=True,
            connect_timeout=timedelta(seconds=15),
        )
        return self

    async def __aexit__(self, *exc):
        if self._client is not None:
            try:
                await self._client.close()
            except Exception:  # noqa: BLE001
                pass

    async def get(self, path, params, *, referer="https://www.douyin.com/", retries=3):
        """发一个签名请求，返回解析后的 JSON。

        对 5xx 和网络错误自动重试：抖音偶发 502/504，一次失败不代表接口坏了。
        4xx 和业务错误码不重试，那重试也没用。
        """
        if self.should_stop and self.should_stop():
            raise Cancelled("已停止")

        last = None
        for attempt in range(retries):
            if self.should_stop and self.should_stop():
                raise Cancelled("已停止")
            try:
                return await self._get_once(path, params, referer)
            except DouyinError as e:
                msg = str(e)
                retryable = any(k in msg for k in ("502", "503", "504", "连接", "timeout"))
                if not retryable or attempt == retries - 1:
                    raise
                last = e
                await asyncio.sleep(1.5 * (attempt + 1))
        raise last

    def cookie_value(self, *names):
        """从 cookie 里按名字依次找第一个非空值。"""
        want = {n.lower() for n in names}
        for c in self.cookie_items:
            if c["name"].lower() in want and c.get("value"):
                return c["value"]
        return None

    async def _get_once(self, path, params, referer):
        merged = {**BASE_PARAMS, **params}
        qs = urllib.parse.urlencode(merged)
        sig = sign(qs)
        url = f"https://www.douyin.com{path}?{qs}&a_bogus={urllib.parse.quote(sig)}"

        # 第二层签名：部分端点多一道 x-secsdk-web-signature 校验
        extra_headers = {}
        if path in SIGN_PROTECTED:
            uifid = self.cookie_value(*websign.UIFID_COOKIE_NAMES)
            if uifid:
                pairs = list(merged.items()) + [("a_bogus", sig)]
                signed_qs, wsig, hdrs = websign.sign(pairs, uifid)
                url = f"https://www.douyin.com{path}?{signed_qs}"
                extra_headers = {"x-secsdk-web-signature": wsig,
                                 "uifid": uifid,
                                 "x-secsdk-web-expire": hdrs.get("x-secsdk-web-expire", "")}
        resp = await self._client.get(
            url,
            headers={
                "User-Agent": UA,
                "Referer": referer,
                "Cookie": self.cookie_header,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
                **extra_headers,
            },
        )
        text = await resp.text()

        # 降级：某些端点带上第二层签名反而返回空。
        # 拿不到内容就退回不带签名再试一次 —— 宁可少带也不空手。
        if extra_headers and (resp.status != 200 or not text.strip()):
            url2 = f"https://www.douyin.com{path}?{qs}&a_bogus={urllib.parse.quote(sig)}"
            resp = await self._client.get(url2, headers={
                "User-Agent": UA, "Referer": referer, "Cookie": self.cookie_header,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
            })
            text = await resp.text()

        if resp.status != 200:
            if "Uifid" in text:
                raise DouyinError(
                    "被抖音的安全插件拦了（Uifid Not Found）。\n"
                    "通常是 cookie 里缺少 uifid 相关字段，或者指纹与账号不匹配。\n"
                    "重新登录导出一次 cookie 通常能解决。"
                )
            raise DouyinError(f"{path} HTTP {resp.status}: {text[:120]}")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise DouyinError(f"{path} 返回的不是 JSON：{text[:120]}")

        code = data.get("status_code")
        if code == 2483:
            raise NotLoggedIn(
                "抖音要求登录（status_code 2483）。\n"
                "cookie 失效了，重新跑 `login` 导出一次。"
            )
        if code not in (0, None):
            raise DouyinError(f"{path} status_code={code} {data.get('status_msg') or ''}")
        return data


# ---------------------------------------------------------------- 端点封装

async def hot_list(client, limit=50):
    """热榜。免签名也能拿，这里统一走带签名的路径。"""
    data = await client.get(HOT_LIST, {}, referer="https://www.douyin.com/hot")
    words = (data.get("data") or {}).get("word_list") or []
    out = []
    for i, w in enumerate(words[:limit], 1):
        out.append({
            "rank": i,
            "word": w.get("word") or "",
            "hot_value": w.get("hot_value"),
            "sentence_id": str(w.get("sentence_id") or ""),
            "video_count": w.get("video_count"),
        })
    return out, (data.get("data") or {}).get("active_time")


async def search_videos(client, keyword, count=10):
    """关键词搜索视频。返回 (视频列表, 发现的话题)。"""
    data = await client.get(
        VIDEO_SEARCH,
        {
            "keyword": keyword,
            "offset": "0",
            "count": str(min(count, 20)),
            "search_channel": "aweme_general",
            "search_source": "normal_search",
            "query_correct_type": "1",
            "is_filter_search": "0",
        },
        referer=f"https://www.douyin.com/search/{urllib.parse.quote(keyword)}",
    )
    videos, topics = [], []
    seen_topics = set()
    for item in data.get("data") or []:
        info = item.get("aweme_info") or {}
        if not info.get("aweme_id"):
            continue
        videos.append(simplify(info))
        for te in info.get("text_extra") or []:
            name, tid = te.get("hashtag_name"), te.get("hashtag_id")
            if name and tid and tid not in seen_topics:
                seen_topics.add(tid)
                topics.append({"name": name, "ch_id": str(tid)})
    return videos, topics


async def topic_videos(client, ch_id, *, pages=5, per_page=20, delay=1.2, on_page=None):
    """按话题 ID 深度翻页抓视频。这是唯一能稳定批量拉取的入口。"""
    seen = {}
    cursor = 0
    for page in range(pages):
        data = await client.get(
            CHALLENGE_AWEME,
            {"ch_id": str(ch_id), "cursor": str(cursor), "count": str(per_page), "sort_type": "0"},
            referer=f"https://www.douyin.com/hot",
        )
        batch = data.get("aweme_list") or []
        new = 0
        for a in batch:
            aid = str(a.get("aweme_id") or "")
            if aid and aid not in seen:
                seen[aid] = simplify(a)
                new += 1
        nxt = data.get("cursor")
        if on_page:
            on_page(page + 1, len(batch), new, len(seen))
        if not batch or not nxt or nxt == cursor or not data.get("has_more"):
            break
        cursor = nxt
        if delay:
            await asyncio.sleep(delay)
    return list(seen.values())


async def user_posts(client, sec_uid, *, pages=3, per_page=18, delay=1.2, on_page=None):
    """按作者主页批量采集作品。需要第二层签名，已处理。"""
    seen = {}
    cursor = 0
    for page in range(pages):
        data = await client.get(
            "/aweme/v1/web/aweme/post/",
            {"sec_user_id": sec_uid, "max_cursor": str(cursor),
             "count": str(per_page), "publish_video_strategy_type": "2"},
            referer=f"https://www.douyin.com/user/{sec_uid}",
        )
        batch = data.get("aweme_list") or []
        new = 0
        for a in batch:
            aid = str(a.get("aweme_id") or "")
            if aid and aid not in seen:
                seen[aid] = simplify(a)
                new += 1
        nxt = data.get("max_cursor")
        if on_page:
            on_page(page + 1, len(batch), new, len(seen))
        if not batch or not nxt or nxt == cursor or not data.get("has_more"):
            break
        cursor = nxt
        if delay:
            await asyncio.sleep(delay)
    return list(seen.values())


async def user_profile(client, sec_uid):
    """作者资料（昵称、粉丝数等）。同样需要第二层签名。"""
    data = await client.get(
        "/aweme/v1/web/user/profile/other/",
        {"sec_user_id": sec_uid, "publish_video_strategy_type": "2",
         "personal_center_strategy": "1"},
        referer=f"https://www.douyin.com/user/{sec_uid}",
    )
    u = data.get("user") or {}
    return {
        "nickname": u.get("nickname") or "",
        "sec_uid": str(u.get("sec_uid") or sec_uid),
        "uid": str(u.get("uid") or ""),
        "signature": (u.get("signature") or "").strip(),
        "follower": u.get("follower_count") or 0,
        "following": u.get("following_count") or 0,
        "total_favorited": u.get("total_favorited") or 0,
        "aweme_count": u.get("aweme_count") or 0,
    }


async def video_detail(client, aweme_id):
    """单条视频详情。

    先走 detail 接口。这个接口要第二层签名（已在 SIGN_PROTECTED 里），
    而且对 cookie 里的 uifid 要求严格 —— 早先的 cookie 拿不到，所以
    之前退而用 related 从推荐流里捞。现在的 cookie 带完整 uifid，
    detail 实测能拿到。

    只有 detail 失败才退回 related —— 那条路只能看到推荐流里的视频，
    从精选页/分享链接来的大概率不在里面，所以不能当主力。
    """
    aid = str(aweme_id)

    try:
        data = await client.get(
            VIDEO_DETAIL,
            {"aweme_id": aid, "aid": "6383"},
            referer=f"https://www.douyin.com/video/{aid}",
        )
        aw = data.get("aweme_detail")
        if aw and str(aw.get("aweme_id")) == aid:
            return simplify(aw)
    except DouyinError:
        pass   # 401/403 之类，交给下面的 related 兜底

    data = await client.get(
        VIDEO_RELATED,
        {"aweme_id": aid, "filterGids": "", "count": "10"},
        referer=f"https://www.douyin.com/video/{aid}",
    )
    for a in data.get("aweme_list") or []:
        if str(a.get("aweme_id")) == aid:
            return simplify(a)
    raise DouyinError(f"没找到视频 {aid}（可能已删除、私密或仅粉丝可见）")


async def comments(client, aweme_id, limit=50, pages=2):
    """评论。真实热度的关键证据：评论内容质量和点赞分布。"""
    out, cursor = [], 0
    for _ in range(pages):
        data = await client.get(
            COMMENTS,
            {"aweme_id": str(aweme_id), "cursor": str(cursor),
             "count": str(min(limit, 50)), "item_type": "0"},
            referer=f"https://www.douyin.com/video/{aweme_id}",
        )
        batch = data.get("comments") or []
        for c in batch:
            u = c.get("user") or c.get("author") or {}
            sec = str(u.get("sec_uid") or "")
            out.append({
                "text": (c.get("text") or "").strip(),
                "digg": c.get("digg_count") or 0,
                "reply_count": c.get("reply_comment_total") or 0,
                "create": to_time(c.get("create_time")),
                "is_author": bool(u.get("is_author")),
                # 下面几项是获客用的：能看到是谁在评论
                "nickname": u.get("nickname") or "",
                "uid": str(u.get("uid") or ""),
                "sec_uid": sec,
                "user_url": f"https://www.douyin.com/user/{sec}" if sec else "",
                "ip_label": c.get("ip_label") or "",
            })
        nxt = data.get("cursor")
        if not batch or not nxt or nxt == cursor or not data.get("has_more"):
            break
        cursor = nxt
        await asyncio.sleep(1.0)
    return out, (data.get("total") if data else None)


# ---------------------------------------------------------------- 数据整形

def to_time(ts):
    try:
        return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return None


def simplify(a: dict) -> dict:
    """把抖音的原始 aweme 结构压成分析用得上的字段。"""
    v = a.get("video") or {}
    s = a.get("statistics") or {}
    au = a.get("author") or {}
    dl = (v.get("download_addr") or {}).get("url_list") or []
    # 话题标签：爆款打法的关键信号（蹭话题 / 自建话题 / 不挂标签）
    tags = []
    for te in a.get("text_extra") or []:
        name = te.get("hashtag_name")
        if name and name not in tags:
            tags.append(name)
    for ch in a.get("cha_list") or []:
        name = ch.get("cha_name")
        if name and name not in tags:
            tags.append(name)
    return {
        "aweme_id": str(a.get("aweme_id") or ""),
        "desc": (a.get("desc") or "").strip(),
        "hashtags": tags,
        "author": au.get("nickname") or "",
        "sec_uid": str(au.get("sec_uid") or ""),
        "create_time": to_time(a.get("create_time")),
        "create_ts": a.get("create_time"),
        "duration_ms": v.get("duration"),
        "digg": s.get("digg_count") or 0,
        "comment": s.get("comment_count") or 0,
        "share": s.get("share_count") or 0,
        "collect": s.get("collect_count") or 0,
        "url": f"https://www.douyin.com/video/{a.get('aweme_id')}",
        "download_url": dl[0] if dl else "",
    }


def human(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "-"
    if n >= 100000000:
        return f"{n / 100000000:.2f}亿"
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n)


def human_dur(ms) -> str:
    try:
        s = int(ms) // 1000
    except (TypeError, ValueError):
        return "-"
    return f"{s // 60}:{s % 60:02d}"
