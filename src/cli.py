#!/usr/bin/env python3
"""抖音数据采集 + 真实热度分析。命令行入口。

子命令：
    hot       热榜
    search    关键词作品采集
    topic     按话题批量采集（能无限翻页，批量主力）
    comments  评论采集
    video     单条视频详情
    download  无水印下载
    convert   链接 / 抖音号 / sec_uid 互转
    analyze   对已采集的 JSON 做真实热度分析
    summarize 调大模型总结热度（默认 DeepSeek）
    run       一条龙：采集 → 分析 → 总结
    doctor    环境自检

数据落在 output/（CSV + JSON），cookie 在 ~/.douyin-insight/cookies.json。
"""

import argparse
import asyncio
import csv
import json
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import analyze as ana  # noqa: E402
import douyin_api as api  # noqa: E402
import llm  # noqa: E402
import login as login_mod  # noqa: E402

HOME = os.path.expanduser("~/.douyin-insight")
DEFAULT_COOKIE = os.path.join(HOME, "cookies.json")
DEFAULT_OUT = "output"


def load_env():
    """从 ~/.douyin-insight/.env 读配置，省得每次开终端都 export。

    格式就是最简单的 KEY=value，一行一个。已存在的环境变量优先，不覆盖。
    """
    path = os.path.join(HOME, ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and v and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


load_env()


# ---------------------------------------------------------------- 工具

def log(msg):
    print(msg, file=sys.stderr, flush=True)


def ensure_out(d):
    os.makedirs(d, exist_ok=True)
    return d


def write_csv(rows, path, fields=None):
    if not rows:
        return None
    fields = fields or list(rows[0].keys())
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


def write_json(obj, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    return path


def stamp():
    return api.now_cn().strftime("%Y%m%d_%H%M")


def get_client(args):
    path = args.cookie or os.environ.get("DOUYIN_COOKIE") or DEFAULT_COOKIE
    return api.Client(path)


# ---------------------------------------------------------------- 子命令

async def do_hot(args):
    async with get_client(args) as c:
        words, active = await api.hot_list(c, args.top)
    out = ensure_out(args.out)
    rows = [{**w, "heat": api.human(w["hot_value"])} for w in words]
    p1 = write_csv(rows, os.path.join(out, f"hot_{stamp()}.csv"))
    p2 = write_json({"active_time": active, "words": words},
                    os.path.join(out, f"hot_{stamp()}.json"))
    print(f"热榜 {len(words)} 条（更新于 {active}）")
    for w in words[:10]:
        print(f"  {w['rank']:>2}. {w['word']}  {api.human(w['hot_value'])}")
    for p in (p1, p2):
        if p:
            print(p)
    return words


async def do_search(args):
    async with get_client(args) as c:
        videos, topics = await api.search_videos(c, args.keyword, args.count)
    out = ensure_out(args.out)
    tag = re.sub(r'[\\/:*?"<>|\s]+', "_", args.keyword)[:30]
    p1 = write_csv(videos, os.path.join(out, f"search_{tag}_{stamp()}.csv"))
    p2 = write_json({"keyword": args.keyword, "videos": videos, "topics": topics},
                    os.path.join(out, f"search_{tag}_{stamp()}.json"))
    print(f"「{args.keyword}」{len(videos)} 条作品，发现 {len(topics)} 个话题")
    for v in sorted(videos, key=lambda x: x["digg"], reverse=True)[:10]:
        print(f"  赞{v['digg']:>8,} 评{v['comment']:>6,}  {v['author']}：{v['desc'][:36]}")
    if topics:
        print("  相关话题：" + "、".join(f"{t['name']}({t['ch_id']})" for t in topics[:5]))
    for p in (p1, p2):
        if p:
            print(p)
    return {"videos": videos, "topics": topics}


async def do_topic(args):
    async with get_client(args) as c:
        def on_page(n, got, new, total):
            log(f"  第 {n} 页：返回 {got}，新增 {new}，累计 {total}")

        videos = await api.topic_videos(
            c, args.ch_id, pages=args.pages, per_page=args.per_page,
            delay=args.delay, on_page=on_page,
        )
    out = ensure_out(args.out)
    p1 = write_csv(videos, os.path.join(out, f"topic_{args.ch_id}_{stamp()}.csv"))
    p2 = write_json({"ch_id": args.ch_id, "videos": videos},
                    os.path.join(out, f"topic_{args.ch_id}_{stamp()}.json"))
    print(f"话题 {args.ch_id}：共 {len(videos)} 条作品")
    for p in (p1, p2):
        if p:
            print(p)
    return {"videos": videos}


async def do_user(args):
    """作者主页：资料 + 作品列表。这是那个商业软件的核心功能之一。"""
    target = args.target.strip()
    sec = None
    m = re.search(r"/user/([A-Za-z0-9_\-]+)", target)
    if m:
        sec = m.group(1)
    elif target.startswith("MS4wLjAB"):
        sec = target
    else:
        async with get_client(args) as c:
            log(f"「{target}」不是主页链接，先搜索定位作者…")
            vids, _ = await api.search_videos(c, target, 20)
        from collections import Counter
        cands = Counter((v["author"], v["sec_uid"]) for v in vids if v["sec_uid"])
        if not cands:
            raise SystemExit(f"没能通过「{target}」找到作者主页")
        (name, sec), _ = cands.most_common(1)[0]
        log(f"定位到：{name}")

    async with get_client(args) as c:
        prof = await api.user_profile(c, sec)
        log(f"{prof['nickname']}｜粉丝 {api.human(prof['follower'])}｜作品 {prof['aweme_count']}")
        posts = await api.user_posts(
            c, sec, pages=args.pages, per_page=18, delay=args.delay,
            on_page=lambda n, got, new, tot: log(f"  第{n}页 返回{got} 新增{new} 累计{tot}"),
        )

    out = ensure_out(args.out)
    tag = re.sub(r'[\\/:*?"<>|\s]+', "_", prof["nickname"] or sec)[:24]
    p1 = write_csv(posts, os.path.join(out, f"user_{tag}_{stamp()}.csv"))
    p2 = write_json({"profile": prof, "posts": posts},
                    os.path.join(out, f"user_{tag}_{stamp()}.json"))
    print(f"\n{prof['nickname']}｜粉丝 {api.human(prof['follower'])}"
          f"｜主页共 {prof['aweme_count']} 作品，本次抓 {len(posts)} 条")
    if prof["signature"]:
        print(f"简介：{prof['signature'][:60]}")
    for v in sorted(posts, key=lambda x: x["digg"], reverse=True)[:10]:
        print(f"  赞{v['digg']:>8,} 评{v['comment']:>6,}  {v['desc'][:34]}")
    for p in (p1, p2):
        if p:
            print(p)
    return {"profile": prof, "posts": posts}


async def do_comments(args):
    async with get_client(args) as c:
        rows, total = await api.comments(c, args.aweme_id,
                                         limit=args.count, pages=args.pages)
    out = ensure_out(args.out)
    p = write_csv(rows, os.path.join(out, f"comments_{args.aweme_id}_{stamp()}.csv"),
                  fields=["text", "digg", "reply_count", "create", "is_author"])
    print(f"作品 {args.aweme_id}：抓到 {len(rows)} 条评论（总计 {total}）")
    for r in sorted(rows, key=lambda x: x["digg"], reverse=True)[:8]:
        print(f"  赞{r['digg']:>5,} {r['text'][:50]}")
    if p:
        print(p)
    return rows


async def do_video(args):
    async with get_client(args) as c:
        v = await api.video_detail(c, extract_id(args.target))
    print(f"{v['author']}：{v['desc'][:60]}")
    print(f"  赞 {v['digg']:,} 评 {v['comment']:,} 转 {v['share']:,} 藏 {v['collect']:,}")
    print(f"  {v['url']}")
    if v["download_url"]:
        print(f"  下载直链 {v['download_url'][:80]}…")
    return v


async def do_download(args):
    v = await do_video(args)
    if not v["download_url"]:
        raise SystemExit("这条视频没有可下载的直链")
    out = ensure_out(args.out)
    dest = os.path.join(out, f"{v['aweme_id']}.mp4")
    import urllib.request
    req = urllib.request.Request(v["download_url"], headers={
        "User-Agent": api.UA, "Referer": "https://www.douyin.com/"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=180) as r, open(dest, "wb") as f:
        total = 0
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
            total += len(chunk)
    print(f"已保存 {dest}（{total / 1024 / 1024:.1f} MB）")
    return dest


async def do_convert(args):
    """链接 / 抖音号 / sec_uid 互转。"""
    t = args.target.strip()
    m = re.search(r"/user/([A-Za-z0-9_\-]+)", t)
    if m:
        print(f"sec_uid: {m.group(1)}")
        return m.group(1)
    m = re.search(r"/(?:video|note)/(\d{15,25})", t)
    if m:
        print(f"aweme_id: {m.group(1)}")
        return m.group(1)
    if t.startswith("MS4wLjAB"):
        print(f"sec_uid: {t}")
        return t
    if t.isdigit() and len(t) >= 15:
        print(f"aweme_id: {t}")
        return t
    # 抖音号 → 用搜索找作者
    async with get_client(args) as c:
        videos, _ = await api.search_videos(c, t, 10)
    from collections import Counter
    cands = Counter((v["author"], v["sec_uid"]) for v in videos if v["sec_uid"])
    if cands:
        print("搜到的候选作者：")
        for (name, uid), n in cands.most_common(5):
            print(f"  {name}  sec_uid={uid}")
        return cands.most_common(1)[0][0][1]
    print("没找到。抖音号需要先能搜到该账号的作品。")
    return None


async def do_doctor(args):
    rows = []

    rows.append(("Python", sys.version.split()[0], True))
    try:
        import wreq  # noqa: F401
        rows.append(("wreq", "已安装", True))
    except ImportError:
        rows.append(("wreq", "未安装，跑 pip install wreq", False))

    path = args.cookie or os.environ.get("DOUYIN_COOKIE") or DEFAULT_COOKIE
    exists = os.path.exists(path)
    rows.append(("cookie 文件", path if exists else f"缺失：{path}", exists))

    logged = False
    if exists:
        try:
            _, items = api.load_cookies(path)
            logged = api.cookie_has_login(items)
            rows.append(("登录态", "已登录" if logged else "没有 sessionid，可能未登录", logged))
        except Exception as e:  # noqa: BLE001
            rows.append(("登录态", f"{type(e).__name__}: {e}", False))

    if exists and logged:
        try:
            async with get_client(args) as c:
                words, _ = await api.hot_list(c, 3)
            rows.append(("热榜接口", f"{len(words)} 条", bool(words)))
        except Exception as e:  # noqa: BLE001
            rows.append(("热榜接口", f"{type(e).__name__}: {str(e)[:60]}", False))

        try:
            async with get_client(args) as c:
                vids, _ = await api.search_videos(c, "热点", 5)
            rows.append(("搜索接口", f"{len(vids)} 条", bool(vids)))
        except Exception as e:  # noqa: BLE001
            rows.append(("搜索接口", f"{type(e).__name__}: {str(e)[:60]}", False))

    cfg = llm.resolve_config()
    has_key = bool(cfg["api_key"])
    rows.append(("大模型", f"{cfg['model']} @ {cfg['base_url']}"
                 + ("" if has_key else "（无 key，summarize 不可用）"), has_key))

    print("环境自检")
    print("=" * 60)
    for name, msg, ok in rows:
        print(f"  {'OK  ' if ok else 'FAIL'}  {name:<12} {msg}")
    print("=" * 60)
    core = all(ok for name, _, ok in rows if name in ("Python", "wreq", "cookie 文件"))
    print("核心链路：" + ("正常" if core else "有必需项未通过"))
    if not has_key:
        print()
        print("要用大模型总结，设置一个 key：")
        print("  export DEEPSEEK_API_KEY=sk-xxxx")
    return None


def do_analyze(args):
    with open(args.input, encoding="utf-8") as f:
        data = json.load(f)
    videos = data.get("videos") if isinstance(data, dict) else data
    if not videos:
        raise SystemExit("文件里没有 videos 字段")
    result = ana.analyze(videos, now_ts=api.now_cn().timestamp())
    md = ana.render_markdown(args.label or os.path.basename(args.input), result)
    out = ensure_out(args.out)
    p1 = os.path.join(out, f"analysis_{stamp()}.md")
    p2 = os.path.join(out, f"analysis_{stamp()}.json")
    with open(p1, "w", encoding="utf-8") as f:
        f.write(md)
    write_json(result, p2)
    print(md)
    print(f"\n{p1}\n{p2}")
    return {"md": md, "result": result}


async def do_run(args):
    """一条龙：话题/关键词采集 → 分析 → 大模型总结。"""
    videos = []
    label = ""

    async with get_client(args) as c:
        if args.ch_id:
            label = f"话题 {args.ch_id}"
            log(f"采集话题 {args.ch_id}，最多 {args.pages} 页")
            videos = await api.topic_videos(
                c, args.ch_id, pages=args.pages, per_page=args.per_page,
                delay=args.delay,
                on_page=lambda n, got, new, tot: log(f"  第{n}页 返回{got} 新增{new} 累计{tot}"),
            )
        elif args.keyword:
            label = f"关键词「{args.keyword}」"
            log(f"搜索「{args.keyword}」")
            videos, topics = await api.search_videos(c, args.keyword, args.count)
            # 用搜到的第一个话题继续深挖，这样才有批量
            if topics and args.deep:
                ch = topics[0]
                log(f"继续抓话题「{ch['name']}」({ch['ch_id']})")
                more = await api.topic_videos(
                    c, ch["ch_id"], pages=args.pages, per_page=args.per_page,
                    delay=args.delay,
                    on_page=lambda n, got, new, tot: log(f"  第{n}页 返回{got} 新增{new} 累计{tot}"),
                )
                seen = {v["aweme_id"] for v in videos}
                videos += [v for v in more if v["aweme_id"] not in seen]
                label += f" + 话题「{ch['name']}」"
        else:
            raise SystemExit("run 需要 --keyword 或 --ch-id")

    if not videos:
        raise SystemExit("没采到数据")

    out = ensure_out(args.out)
    write_json({"label": label, "videos": videos}, os.path.join(out, f"collect_{stamp()}.json"))

    result = ana.analyze(videos, now_ts=api.now_cn().timestamp())
    md = ana.render_markdown(label, result)
    p_md = os.path.join(out, f"analysis_{stamp()}.md")
    with open(p_md, "w", encoding="utf-8") as f:
        f.write(md)
    print(md)

    if args.summarize:
        log("调大模型总结…")
        try:
            text = llm.summarize(md, args.question)
        except llm.LLMError as e:
            log(f"大模型失败：{e}")
            return {"md": md, "llm": None}
        p_llm = os.path.join(out, f"summary_{stamp()}.md")
        with open(p_llm, "w", encoding="utf-8") as f:
            f.write(text)
        print("\n" + "=" * 60)
        print("# 大模型总结\n")
        print(text)
        print(f"\n{p_llm}")
        return {"md": md, "llm": text}

    print(f"\n{p_md}")
    return {"md": md, "llm": None}


def do_summarize(args):
    with open(args.input, encoding="utf-8") as f:
        md = f.read()
    cfg = llm.resolve_config()
    log(f"用 {cfg['model']} @ {cfg['base_url']} 总结…")
    text = llm.summarize(md, args.question)
    out = ensure_out(args.out)
    p = os.path.join(out, f"summary_{stamp()}.md")
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    print(text)
    print(f"\n{p}")
    return text


def extract_id(target):
    m = re.search(r"/(?:video|note)/(\d{15,25})", target)
    if m:
        return m.group(1)
    if target.isdigit():
        return target
    raise SystemExit(f"无法从输入解析视频 ID：{target}")


# ---------------------------------------------------------------- 解析参数

def build():
    p = argparse.ArgumentParser(
        prog="douyin-insight",
        description="抖音数据采集 + 真实热度分析",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--out", default=DEFAULT_OUT, help="输出目录（默认 output）")
        sp.add_argument("--cookie", default=None, help="cookie 文件路径")
        return sp

    sp = common(sub.add_parser("doctor", help="环境自检"))
    sp.set_defaults(func=do_doctor)

    sp = common(sub.add_parser(
        "login", help="导出登录态（默认从本机浏览器自动读）"))
    sp.add_argument("--browser", default=None,
                    help="指定浏览器：auto / chrome / edge / brave …")
    sp.add_argument("--manual", action="store_true", help="强制手动粘贴")
    sp.add_argument("--list-browsers", action="store_true",
                    help="看本机浏览器与登录态")
    sp.add_argument("--auto", action="store_true",
                    help="连调试端口的 Chrome（旧方式）")
    sp.add_argument("--port", type=int, default=9222)
    sp.add_argument("--no-verify", action="store_true")
    sp.set_defaults(func=lambda a: login_mod.main(
        ([f"--browser={a.browser}"] if a.browser else [])
        + (["--manual"] if a.manual else [])
        + (["--list-browsers"] if a.list_browsers else [])
        + (["--auto"] if a.auto else []) + ["--port", str(a.port)]
        + (["--cookie", a.cookie] if a.cookie else [])
        + (["--no-verify"] if a.no_verify else [])))

    sp = common(sub.add_parser("hot", help="热榜"))
    sp.add_argument("--top", type=int, default=50)
    sp.set_defaults(func=do_hot)

    sp = common(sub.add_parser("search", help="关键词作品采集"))
    sp.add_argument("keyword")
    sp.add_argument("--count", type=int, default=20)
    sp.set_defaults(func=do_search)

    sp = common(sub.add_parser("topic", help="按话题批量采集"))
    sp.add_argument("ch_id", help="话题 ID（search 会打印）")
    sp.add_argument("--pages", type=int, default=5)
    sp.add_argument("--per-page", type=int, default=20)
    sp.add_argument("--delay", type=float, default=1.2)
    sp.set_defaults(func=do_topic)

    sp = common(sub.add_parser("user", help="作者主页：资料 + 作品批量采集"))
    sp.add_argument("target", help="主页链接、sec_uid 或抖音号")
    sp.add_argument("--pages", type=int, default=5)
    sp.add_argument("--delay", type=float, default=1.2)
    sp.set_defaults(func=do_user)

    sp = common(sub.add_parser("comments", help="评论采集"))
    sp.add_argument("aweme_id")
    sp.add_argument("--count", type=int, default=50)
    sp.add_argument("--pages", type=int, default=2)
    sp.set_defaults(func=do_comments)

    sp = common(sub.add_parser("video", help="单条视频详情"))
    sp.add_argument("target")
    sp.set_defaults(func=do_video)

    sp = common(sub.add_parser("download", help="无水印下载"))
    sp.add_argument("target")
    sp.set_defaults(func=do_download)

    sp = common(sub.add_parser("convert", help="链接/ID 互转"))
    sp.add_argument("target")
    sp.set_defaults(func=do_convert)

    sp = common(sub.add_parser("analyze", help="分析已采集的 JSON"))
    sp.add_argument("input")
    sp.add_argument("--label", default="")
    sp.set_defaults(func=do_analyze)

    sp = common(sub.add_parser("summarize", help="大模型总结"))
    sp.add_argument("input", help="分析结果的 .md")
    sp.add_argument("--question", default="")
    sp.set_defaults(func=do_summarize)

    sp = common(sub.add_parser("run", help="采集+分析+总结 一条龙"))
    sp.add_argument("--keyword", default=None)
    sp.add_argument("--ch-id", dest="ch_id", default=None)
    sp.add_argument("--count", type=int, default=20)
    sp.add_argument("--pages", type=int, default=5)
    sp.add_argument("--per-page", type=int, default=20)
    sp.add_argument("--delay", type=float, default=1.2)
    sp.add_argument("--deep", action="store_true", default=True,
                    help="关键词搜到后继续深挖相关话题（默认开）")
    sp.add_argument("--summarize", action="store_true", help="采集完调大模型总结")
    sp.add_argument("--question", default="")
    sp.set_defaults(func=do_run)
    return p


def main(argv=None):
    args = build().parse_args(argv)
    try:
        result = args.func(args)
        if asyncio.iscoroutine(result):
            asyncio.run(result)
    except api.NotLoggedIn as e:
        print(f"\n[需要登录] {e}", file=sys.stderr)
        return 2
    except api.DouyinError as e:
        print(f"\n[抖音接口] {e}", file=sys.stderr)
        return 1
    except llm.LLMError as e:
        print(f"\n[大模型] {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
