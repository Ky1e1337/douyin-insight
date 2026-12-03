#!/usr/bin/env python3
"""大模型总结接口 —— 默认 DeepSeek，可换任意 OpenAI 兼容服务。

默认配置（DeepSeek）：
    base_url = https://api.deepseek.com
    model    = deepseek-chat
    key      = 环境变量 DEEPSEEK_API_KEY

换成别的（通义、Kimi、智谱、本地 Ollama、vLLM…）只要三个环境变量：

    export DOUYIN_LLM_BASE_URL=http://127.0.0.1:11434/v1
    export DOUYIN_LLM_MODEL=qwen2.5:14b
    export DOUYIN_LLM_API_KEY=ollama        # Ollama 不校验，随便填

只要对方兼容 POST {base_url}/chat/completions 就能用。

用法：
    from llm import summarize
    text = summarize(context_md, api_key="sk-...")
"""

import json
import os
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"

# 抓取数据本身不大，但 145 条视频的简报可能上万字，留足余量。
MAX_CONTEXT_CHARS = 60000


class LLMError(RuntimeError):
    pass


def _cfg(name, env_default=None):
    return os.environ.get(name) or env_default


def resolve_config(api_key=None, base_url=None, model=None):
    """解析出最终生效的配置。参数 > 环境变量 > 默认值。"""
    return {
        "base_url": (base_url
                     or _cfg("DOUYIN_LLM_BASE_URL")
                     or _cfg("OPENAI_BASE_URL")
                     or DEFAULT_BASE).rstrip("/"),
        "model": (model
                  or _cfg("DOUYIN_LLM_MODEL")
                  or _cfg("OPENAI_MODEL")
                  or DEFAULT_MODEL),
        "api_key": (api_key
                    or _cfg("DOUYIN_LLM_API_KEY")
                    or _cfg("DEEPSEEK_API_KEY")
                    or _cfg("OPENAI_API_KEY")
                    or ""),
    }


SYSTEM_PROMPT = """你是一个抖音数据分析师。用户会给你一份**真实抓取**的数据，
包含热榜、视频互动数据、以及一个「真实热度」评分结果。

你的任务：判断这批数据里哪些是**真实热度**，哪些是**被放大的**，并给出可执行结论。

必须遵守：
1. 只使用数据里出现的数字、账号名、文案。不要补充你记忆里的任何抖音信息。
2. 数据里的评分和标记是程序算出来的参考值，你可以质疑它，但要说明依据。
3. 抖音 Web 端不返回播放量和粉丝数，所以**不要**讨论「播放转粉率」这类指标。
4. 区分三件事：内容本身好看、话题真的在被讨论、数据被投放放大。这三者不同。
5. 不确定就说不确定。不要为了显得专业而编造因果。

输出结构：

# 结论
一到两句话直接回答「这批内容里真实的热度是什么」。

# 真实在讨论的话题
每个话题给：话题、支撑证据（具体数字/账号/评论）、判断理由。

# 疑似被放大的
指出具体哪条或哪类，说明是哪个信号触发的（比如讨论密度过低、转发比异常）。
如果没有，明说没有。

# 可执行建议
3 到 5 条，每条一句话，针对「我该做什么」。

# 数据局限
这次的样本有什么不能回答的。"""


def build_prompt(context_md: str, question: str = "") -> list:
    """把抓取数据包成对话消息。"""
    if len(context_md) > MAX_CONTEXT_CHARS:
        context_md = context_md[:MAX_CONTEXT_CHARS] + "\n\n（数据过长，已截断）"

    user = ["以下是本次抓取的数据：", "", context_md]
    if question:
        user += ["", f"另外，特别回答这个问题：{question}"]
    user += ["", "请按系统提示的结构输出。"]
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(user)},
    ]


def chat(messages, *, api_key=None, base_url=None, model=None,
         temperature=0.3, timeout=120, max_tokens=4000):
    """调一次 chat/completions，返回正文字符串。"""
    cfg = resolve_config(api_key, base_url, model)
    if not cfg["api_key"]:
        raise LLMError(
            "没有 API key。设置环境变量即可：\n"
            "  export DEEPSEEK_API_KEY=sk-xxxx        # 默认 DeepSeek\n"
            "或换别的服务：\n"
            "  export DOUYIN_LLM_BASE_URL=... DOUYIN_LLM_MODEL=... DOUYIN_LLM_API_KEY=..."
        )

    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    req = urllib.request.Request(
        f"{cfg['base_url']}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['api_key']}",
        },
        method="POST",
    )
    # 大模型接口不能走本地代理去连 localhost 的场景，统一绕开系统代理更稳
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise LLMError(f"{cfg['base_url']} 返回 HTTP {e.code}：{detail}") from e
    except urllib.error.URLError as e:
        raise LLMError(f"连不上 {cfg['base_url']}：{e.reason}") from e
    except json.JSONDecodeError as e:
        raise LLMError(f"接口返回的不是 JSON：{e}") from e

    try:
        return body["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError) as e:
        raise LLMError(f"返回结构不认识：{json.dumps(body, ensure_ascii=False)[:300]}") from e


def summarize(context_md, question="", **kwargs):
    """便捷入口：数据 Markdown → 总结文本。"""
    return chat(build_prompt(context_md, question), **kwargs)




# ---------------------------------------------------------------- 爆款拆解

VIRAL_SYSTEM_PROMPT = """你是一个短视频爆款拆解师。用户给你一个赛道关键词，以及抖音上该关键词下的
视频样本（文案、话题标签、时长、点赞/评论/转发/收藏、发布时间）和部分热评。

你的任务**不是**判断这个词热不热，而是**拆解这个赛道里哪些视频火了、为什么火、怎么复制**。

## 你能看到什么

你只能看到：视频文案（desc）、话题标签、时长、四个互动数据、发布时间、部分评论。
你看**不到**画面、BGM、剪辑节奏、出镜人。所以：
- 不要描述"视频里画面是……"
- 不要推测镜头、配乐、转场
- 拆解只能基于**文案结构 + 数据表现 + 观众评论反应**

## 分析方法

**第一步 找爆款**：不要只看点赞绝对值。同赛道比，找出这几类：
- 绝对量高：点赞/评论显著高于样本中位数
- 效率高：单位互动里评论占比高（评/赞 > 0.05 说明真的有人在说话）
- 收藏型：藏/赞 > 0.3，说明被当工具存下来
- 传播型：转/赞 > 0.3，说明有人愿意扩散

**第二步 拆解爆款的文案**：逐条看它的文案是怎么写的：
- 前几个字是什么？（钩子）
- 有没有数字、疑问、对比、冲突、身份标签？
- 文案长度、话题标签数量、挂的是大话题还是自建话题？

**第三步 归纳打法**：把这个赛道的爆款归成 2-4 种**可复制的模板**。
每种模板要说清楚：适合什么内容、文案怎么写、靠什么拿互动。

## 输出格式（严格照这个标题层级）

# 赛道判断
一句话说清这个赛道的内容形态和流量结构（如"干货型为主，头部靠收藏，长尾靠情绪"）。

# 爆款清单
按"值得抄的程度"排序，3-6 条。每条：
- 账号 | 点赞/评论/转发/收藏 | 时长 | 发布时间
- 文案原文（完整贴出，不要概括）
- 它爆在哪：具体说哪个数据异常，或哪个文案技巧起作用

# 爆款是怎么写的
针对上面每条，分析文案结构。可以对比"同类没爆的"差在哪。

# 爆款公式
2-4 种可复制模板。每种给：
- 模板名
- 文案结构（用占位符，如"【城市】+【价格】+【反差结果】"）
- 适用内容
- 为什么有效（基于数据或评论）

# 这个赛道的机会点
基于样本里**还没被满足**的需求，或**已经失效**的打法。2-3 条。

# 要我做什么
3-5 条具体动作，每条能直接执行（不是"多研究"这种）。

# 我看不到的
明确说这次分析缺什么信息，哪些结论因此不确定。

## 硬性要求

1. 只使用数据里出现的账号、文案、数字。不要引入你记忆里的任何抖音账号或爆款案例。
2. 引用数据时保持原值，不要换算成"约"。
3. 文案原文必须完整引用，这是拆解的核心素材，不要省略号概括。
4. 不确定的判断要标明"推测"，并说明依据。
5. 不要写"建议多观察""要保持更新"这类空话。"""


def _median(nums):
    s = sorted(nums)
    n = len(s)
    if not n:
        return 0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def build_viral_prompt(keyword, videos, comments_by_video=None, hot_list=None):
    """把采集结果整理成给模型看的素材。附上派生指标，省得模型自己算。"""
    digs = [v.get("digg", 0) for v in videos]
    med_digg = _median(digs)
    med_cmt = _median([v.get("comment", 0) for v in videos])
    med_share = _median([v.get("share", 0) for v in videos])
    med_collect = _median([v.get("collect", 0) for v in videos])

    L = [f"赛道关键词：{keyword}",
         f"采集时间：{time.strftime('%Y-%m-%d %H:%M')}",
         f"样本：{len(videos)} 条视频", ""]

    L.append("## 样本中位数（用来判断哪条算爆款）")
    L.append(f"点赞 {med_digg:,.0f} · 评论 {med_cmt:,.0f} · "
             f"转发 {med_share:,.0f} · 收藏 {med_collect:,.0f}")
    L.append("")

    if hot_list:
        L.append("## 当前热榜前 15（看这个赛道有没有蹭上热榜）")
        for w in hot_list[:15]:
            L.append(f"{w.get('rank')}. {w.get('word')}")
        L.append("")

    L.append("## 视频样本（按点赞排序）")
    L.append("")
    for i, v in enumerate(sorted(videos, key=lambda x: x.get("digg", 0),
                                 reverse=True), 1):
        digg = v.get("digg", 0) or 0
        cmt = v.get("comment", 0) or 0
        shr = v.get("share", 0) or 0
        col = v.get("collect", 0) or 0
        dur = v.get("duration_ms") or 0
        tags = v.get("hashtags") or []

        flag = []
        if digg > med_digg * 3 and digg > 1000:
            flag.append("点赞超中位数3倍")
        if digg and cmt / digg > 0.05:
            flag.append("讨论活跃")
        if digg and col / digg > 0.3:
            flag.append("收藏型")
        if digg and shr / digg > 0.3:
            flag.append("传播型")
        if digg and cmt / digg < 0.005 and digg > 10000:
            flag.append("低讨论")

        L.append(f"### {i}. 【{v.get('author') or '未知'}】"
                 f"{'  ⚡' + '/'.join(flag) if flag else ''}")
        L.append(f"- 数据：赞 {digg:,} | 评 {cmt:,} | 转 {shr:,} | 藏 {col:,}")
        L.append(f"- 时长 {dur // 1000 if dur else 0} 秒 | "
                 f"发布 {v.get('create_time') or '未知'}")
        if tags:
            L.append(f"- 话题标签：{'、'.join(tags[:8])}")
        L.append(f"- 文案：{v.get('desc') or '（无文案）'}")
        L.append("")

    if comments_by_video:
        L.append("## 评论样本（看观众的真实反应）")
        L.append("")
        for vid, info in comments_by_video.items():
            cmts = info.get("comments") or []
            if not cmts:
                continue
            L.append(f"### 【{info.get('author') or vid}】"
                     f"{info.get('desc', '')[:50]}")
            for c in cmts[:10]:
                L.append(f"- 赞{c.get('digg', 0):,}  {(c.get('text') or '')[:90]}")
            L.append("")

    return "\n".join(L)


def analyze_viral(keyword, videos, comments_by_video=None, hot_list=None,
                  api_key=None, base_url=None, model=None, timeout=240):
    """一个赛道关键词 → 爆款拆解。"""
    context = build_viral_prompt(keyword, videos, comments_by_video, hot_list)
    messages = [
        {"role": "system", "content": VIRAL_SYSTEM_PROMPT},
        {"role": "user", "content": context},
    ]
    return chat(messages, api_key=api_key, base_url=base_url, model=model,
                temperature=0.5, timeout=timeout, max_tokens=4000)


# 兼容旧调用名
def analyze_hotspot(keyword, videos, comments_by_video=None, hot_list=None,
                    **kw):
    return analyze_viral(keyword, videos, comments_by_video, hot_list, **kw)
