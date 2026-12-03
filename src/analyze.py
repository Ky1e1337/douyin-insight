#!/usr/bin/env python3
"""真实热度分析 —— 这个包的真正价值在这里。

问题：点赞数可以买，评论区可以刷。单看点赞排行，很容易把投放出来的内容
当成真热点。抖音 Web 端不返回播放量和粉丝数（实测 145 条样本全为 0），
所以不能算「播放转粉率」，只能从**互动结构**判断。

四个可观测信号，每个都有明确的异常含义：

  讨论密度  comment/digg
      低得反常（< 0.005）说明有人在看但没人想说话 —— 刷赞、或者内容本身
      没有讨论价值。真实热议话题的这个值通常在 0.02-0.15。

  转发比    share/digg
      > 1.0 说明转发的比点赞的多。正常内容不会这样；常见于搬运号、抽奖
      诱导转发、或者极强情绪动员。

  收藏比    collect/digg
      高（> 0.5）而评论低，说明是干货被存起来而不是话题被讨论。这类内容
      热度真实但不属于「热点」。

  作者集中度
      同一个账号在一个话题下占多条，是矩阵号/投放的特征。

实测参考（话题「抖音视频」，145 条样本，2026-12-03）：

  点赞层      条数   评/赞    藏/赞    转/赞
  10万+        7    0.0242   0.0094   0.0139
  1-10万      35    0.0389   0.0690   0.1110
  1千-1万     41    0.1020   0.1254   0.1791
  1-1千       57    0.0930   0.1798   0.2547

  注意这个反直觉的规律：点赞层级越高，讨论密度反而越低。所以「高赞」不等于
  「热议」，判断真实热度必须看绝对值之外的**结构**。
"""

from collections import Counter, defaultdict

# 各信号权重。这是分数的核心：点赞最便宜（能买、能刷、刷到不费劲），
# 评论最贵（要一个个打字，还要有点话说）。所以点赞只作为「规模基数」
# 小幅计入，绝不能让它主导排序。
#
# 早期版本给点赞 1.0、评论 3.0，结果 70 万赞/110 条评论的视频排在了
# 讨论密度 0.16 的视频前面 —— 那正是客户要避开的误判。
WEIGHT = {"comment": 5.0, "share": 3.0, "collect": 2.0, "digg": 0.3}

# 讨论密度的对数缩放系数。互动量跨好几个数量级，直接相乘会让大号
# 遥遥领先；对数后差距变缓，结构好的小爆款能浮上来。
DISCUSSION_BOOST = 12.0

# 判定阈值。这些是本机实测的产物，不是通用标准，按需可调。
THRESH = {
    "suspect_digg": 10000,        # 点赞超过这个数才开始怀疑
    "low_discussion": 0.005,      # 评/赞 低于此值视为「没人讨论」
    "high_share_ratio": 0.8,      # 转/赞 高于此值视为异常传播
    "high_collect_ratio": 0.5,    # 藏/赞 高于此值视为干货而非热点
    # 矩阵号：同一作者多条**且**这些条互动都偏低。只看条数是不够的 ——
    # 官方媒体一个事件发 10 条报道是正常的，那叫覆盖不叫投放。
    "matrix_min_posts": 3,
    "matrix_max_median_digg": 5000,
}

# 这些账号的"多发几条"是本职工作，不应该被当成矩阵号。
# 不追求完备，只挡掉最明显的误判。
INSTITUTION_HINTS = (
    "日报", "晚报", "新闻", "央视", "新华社", "电视台", "广播", "融媒",
    "发布", "政府", "公安", "法院", "检察", "团委", "军区", "战区",
    "军事", "网信", "观察者", "环球", "财经", "周刊", "时报",
)


def looks_institutional(name: str) -> bool:
    """名字像机构媒体/官方号。只用于减少误判，不作为免检通行证。"""
    return any(h in (name or "") for h in INSTITUTION_HINTS)


def _safe_div(a, b):
    return (a / b) if b else 0.0


def score_video(v: dict, *, author_counts=None, author_median=None, now_ts=None):
    """给一条视频打「真实热度分」并给出可解释的理由。

    author_counts / author_median 是这个作者在本批样本里的条数与互动中位数，
    用来区分「机构正常覆盖」和「矩阵号铺量」。
    """
    digg = v.get("digg") or 0
    comment = v.get("comment") or 0
    share = v.get("share") or 0
    collect = v.get("collect") or 0

    discussion = _safe_div(comment, digg)
    share_ratio = _safe_div(share, digg)
    collect_ratio = _safe_div(collect, digg)

    # 有效互动量：按「成本」加权，比裸点赞更能反映真实参与
    effective = (
        comment * WEIGHT["comment"]
        + share * WEIGHT["share"]
        + collect * WEIGHT["collect"]
        + digg * WEIGHT["digg"]
    )

    # 讨论密度加成：结构好的内容应该往上浮。
    # 用对数而不是线性，避免小样本（3 赞 1 评 = 0.33）被抬到天上。
    if digg >= 100 and comment >= 10:
        import math
        effective *= 1.0 + DISCUSSION_BOOST * math.log10(1.0 + discussion * 10)

    flags, reasons = [], []

    # 1. 讨论密度异常偏低。机构号的新闻内容评论天然偏少（转发才是主要行为），
    #    但「偏少」和「几乎没有」是两件事：10 万赞配 50 条评论，机构号也一样反常。
    #    所以机构号不豁免，只是门槛放宽一档、惩罚减轻。
    institutional = looks_institutional(v.get("author"))
    floor = THRESH["low_discussion"] / 4 if institutional else THRESH["low_discussion"]
    if digg >= THRESH["suspect_digg"] and discussion < floor:
        flags.append("讨论密度异常")
        reasons.append(
            f"点赞 {digg:,} 但只有 {comment} 条评论（评/赞 {discussion:.4f}，"
            f"低于阈值 {floor:.4f}），"
            + ("即便是机构号，这个评论量也偏低" if institutional
               else "互动结构不像自然传播")
        )

    # 2. 异常转发
    if digg >= 1000 and share_ratio > THRESH["high_share_ratio"]:
        flags.append("转发异常")
        reasons.append(
            f"转发 {share:,} 接近或超过点赞 {digg:,}（转/赞 {share_ratio:.2f}），"
            "常见于搬运号或诱导转发"
        )

    # 2.5 争议型内容：评论数超过点赞数。不是造假，是另一种东西 ——
    #     对骂、追问、争议。真实热度成立，但不该和「一片叫好」混在一张榜上。
    if digg >= 200 and discussion > 1.0:
        flags.append("争议型")
        reasons.append(
            f"评论 {comment:,} 超过点赞 {digg:,}（评/赞 {discussion:.2f}），"
            "更像争议/对骂而非共鸣，需要看评论内容定性"
        )

    # 3. 干货而非热点
    if digg >= 500 and collect_ratio > THRESH["high_collect_ratio"] and discussion < 0.05:
        flags.append("干货非热点")
        reasons.append(
            f"收藏率 {collect_ratio:.2f} 高而讨论密度 {discussion:.4f} 低，"
            "内容被存起来而不是被讨论"
        )

    # 4. 矩阵号：多条 + 互动低。两个条件都要满足，单看条数会冤枉官媒。
    n_posts = (author_counts or {}).get(v.get("author"), 0)
    med = (author_median or {}).get(v.get("author"))
    if (n_posts >= THRESH["matrix_min_posts"]
            and med is not None
            and med <= THRESH["matrix_max_median_digg"]
            and not institutional):
        flags.append("矩阵号")
        reasons.append(
            f"作者「{v.get('author')}」在本批出现 {n_posts} 次，"
            f"但互动中位数只有 {med:,.0f} 赞，像铺量而非正常发布"
        )

    # 5. 时间陈旧（老内容被翻出来，不算当下热点）
    age_days = None
    if now_ts and v.get("create_ts"):
        try:
            age_days = max(0, (now_ts - int(v["create_ts"])) / 86400)
        except (TypeError, ValueError):
            pass
    # 时间衰减。这个工具回答的是「当下什么在热」，所以旧内容必须重罚 ——
    # 一条 610 天前的视频即使被推荐流回捞到 70 万赞，也不代表现在有人在讨论它。
    freshness = 1.0
    if age_days is not None:
        if age_days <= 3:
            freshness = 1.15
        elif age_days <= 7:
            freshness = 1.0
        elif age_days <= 30:
            freshness = 0.8
        elif age_days <= 90:
            freshness = 0.5
        elif age_days <= 365:
            freshness = 0.25
            reasons.append(f"发布于 {age_days:.0f} 天前，已不是当下内容")
        else:
            freshness = 0.08
            reasons.append(
                f"发布于 {age_days:.0f} 天前（{age_days/365:.1f} 年前），"
                "高赞更可能是推荐流回捞，不代表当下热度"
            )

    # 惩罚：异常项按严重程度打折。机构号打折轻一些。
    penalty = 1.0
    if "讨论密度异常" in flags:
        penalty *= 0.6 if institutional else 0.35
    if "转发异常" in flags:
        # 转/赞 > 0.8 是强信号，但如果绝对量小（几千），说明只是小圈子互相转，
        # 不是大众热度。此时惩罚更重，避免它靠比例挤进前列。
        penalty *= 0.45 if digg < 20000 else 0.7
    if "矩阵号" in flags:
        penalty *= 0.5
    if "干货非热点" in flags:
        penalty *= 0.75   # 不算假，只是不属于热点
    if "争议型" in flags:
        penalty *= 0.8    # 真实但不代表「热度」，需要人工看

    score = effective * freshness * penalty

    return {
        "score": round(score, 1),
        "effective": round(effective, 1),
        "discussion": round(discussion, 4),
        "share_ratio": round(share_ratio, 4),
        "collect_ratio": round(collect_ratio, 4),
        "freshness": freshness,
        "penalty": round(penalty, 2),
        "age_days": round(age_days, 1) if age_days is not None else None,
        "flags": flags,
        "reasons": reasons,
    }


def analyze(videos, *, comments_by_video=None, now_ts=None):
    """对一批视频做整体分析，返回可直接渲染的报告结构。"""
    if not videos:
        return {
            "total": 0, "authors": 0, "verdict": "没有数据",
            "top": [], "suspect": [], "topic_stats": {}, "author_top": [],
        }

    author_counts = Counter(v.get("author") for v in videos)

    # 每个作者在本批样本里的互动中位数：用来判断「多条」到底是覆盖还是铺量
    by_author = defaultdict(list)
    for v in videos:
        by_author[v.get("author")].append(v.get("digg") or 0)
    author_median = {}
    for name, digs in by_author.items():
        srt = sorted(digs)
        n = len(srt)
        author_median[name] = srt[n // 2] if n % 2 else (srt[n // 2 - 1] + srt[n // 2]) / 2

    enriched = []
    for v in videos:
        info = score_video(v, author_counts=author_counts,
                           author_median=author_median, now_ts=now_ts)
        enriched.append({**v, "heat": info})

    enriched.sort(key=lambda x: x["heat"]["score"], reverse=True)

    # 话题整体指标
    total_digg = sum(v.get("digg") or 0 for v in videos)
    total_comment = sum(v.get("comment") or 0 for v in videos)
    total_share = sum(v.get("share") or 0 for v in videos)
    total_collect = sum(v.get("collect") or 0 for v in videos)

    topic_stats = {
        "total_digg": total_digg,
        "total_comment": total_comment,
        "total_share": total_share,
        "total_collect": total_collect,
        "discussion": round(_safe_div(total_comment, total_digg), 4),
        "share_ratio": round(_safe_div(total_share, total_digg), 4),
        "collect_ratio": round(_safe_div(total_collect, total_digg), 4),
        "authors": len(author_counts),
        "videos_per_author": round(len(videos) / max(1, len(author_counts)), 2),
    }

    # 整体健康度：讨论密度是核心
    d = topic_stats["discussion"]
    if d >= 0.05:
        verdict = "讨论活跃，热度真实"
    elif d >= 0.02:
        verdict = "有真实讨论，热度中等"
    elif d >= 0.008:
        verdict = "讨论偏少，热度可能被放大"
    else:
        verdict = "互动结构异常，高度怀疑刷量"

    suspect = [v for v in enriched if v["heat"]["flags"]]
    suspect.sort(key=lambda x: x["heat"]["score"], reverse=True)

    return {
        "total": len(videos),
        "authors": len(author_counts),
        "verdict": verdict,
        "top": enriched[:20],
        "suspect": suspect[:10],
        "topic_stats": topic_stats,
        "author_top": author_counts.most_common(5),
        "author_median": author_median,
        "comments": comments_by_video or {},
    }


def render_markdown(topic_label, result, *, top_n=10):
    """把分析结果渲染成给人看 / 给模型读的 Markdown。"""
    st = result["topic_stats"]
    L = []
    L.append(f"# 真实热度分析 · {topic_label}")
    L.append("")
    L.append(f"**样本**：{result['total']} 条视频 / {result['authors']} 个作者　"
             f"**判断**：{result['verdict']}")
    L.append("")
    L.append("## 整体互动结构")
    L.append("")
    L.append(f"- 总点赞 {st['total_digg']:,}　总评论 {st['total_comment']:,}")
    L.append(f"- 讨论密度（评/赞）{st['discussion']:.4f}　"
             f"转发比 {st['share_ratio']:.4f}　收藏比 {st['collect_ratio']:.4f}")
    L.append(f"- 平均每个作者 {st['videos_per_author']} 条")
    L.append("")
    L.append("> 讨论密度是最难作假的一项：点赞可以买，评论要一个个打字。")
    L.append("> 实测正常热议话题在 0.02-0.15；低于 0.008 基本可以怀疑。")
    L.append("")

    if result["author_top"]:
        L.append("## 发得最多的账号")
        L.append("")
        med = result.get("author_median") or {}
        for name, cnt in result["author_top"]:
            m = med.get(name)
            mark = ""
            if (cnt >= THRESH["matrix_min_posts"] and m is not None
                    and m <= THRESH["matrix_max_median_digg"]
                    and not looks_institutional(name)):
                mark = f"  ← 疑似铺量（中位 {m:,.0f} 赞）"
            elif looks_institutional(name) and cnt >= THRESH["matrix_min_posts"]:
                mark = "  （机构号，多发属正常）"
            L.append(f"- {name}：{cnt} 条{mark}")
        L.append("")

    L.append(f"## 真实热度 Top {min(top_n, len(result['top']))}")
    L.append("")
    for i, v in enumerate(result["top"][:top_n], 1):
        h = v["heat"]
        L.append(f"{i}. **{v['author']}** — 真实热度分 **{h['score']:,.0f}**"
                 + (f"（{'、'.join(h['flags'])}）" if h["flags"] else ""))
        L.append(f"   {v['desc'][:70] or '（无文案）'}")
        L.append(f"   赞 {v['digg']:,} · 评 {v['comment']:,} · 转 {v['share']:,} · 藏 {v['collect']:,}"
                 f" · 评/赞 {h['discussion']:.4f} · 发布 {v.get('create_time') or '未知'}")
        L.append(f"   {v['url']}")
        L.append("")

    if result["suspect"]:
        L.append("## ⚠ 需要人工复核")
        L.append("")
        for v in result["suspect"]:
            h = v["heat"]
            L.append(f"- **{v['author']}**（{'、'.join(h['flags'])}）")
            for r in h["reasons"]:
                L.append(f"  - {r}")
            L.append(f"  - {v['url']}")
        L.append("")

    # 评论样本
    for vid, cmts in (result.get("comments") or {}).items():
        if not cmts:
            continue
        L.append(f"## 评论样本（{vid}）")
        L.append("")
        for c in cmts[:8]:
            mark = "【作者】" if c.get("is_author") else ""
            L.append(f"- {mark}赞{c['digg']:,} {(c['text'] or '')[:60]}")
        L.append("")

    L.append("---")
    L.append("")
    L.append("说明：以上分数由互动结构与时间衰减算出，不涉及内容语义判断。"
             "标 ⚠ 的条目是「结构异常」，不等于一定造假，需要人工看内容确认。"
             "抖音 Web 端不返回播放量和粉丝数，所以本报告不使用这两项。")
    return "\n".join(L)
