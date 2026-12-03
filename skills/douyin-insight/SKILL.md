---
name: douyin-insight
description: 批量采集抖音视频与评论，判断真实热度（识别刷量、铺量、异常传播），并调大模型总结。当用户要「分析抖音某个话题的真实热度」「这个热点是不是刷的」「批量抓抖音数据做分析」时使用。
---

# 抖音真实热度分析

热榜谁都能看。这个技能解决的是另一半问题：**一个话题下面，哪些热度是真的。**

## 什么时候用

- 「分析一下 XX 话题在抖音的真实热度」
- 「这个热点是不是买的」
- 「批量抓 XX 的抖音视频，看看什么在火」
- 「把抖音数据整理一下给我总结」

只是想知道今天有什么热点 → 用 `hot` 子命令就够了，不需要分析。

## 核心思路

抖音 Web 端**不返回播放量和粉丝数**（实测 145 条样本全为 0），所以不能算
「播放转粉率」这类指标。能用的只有互动结构：

| 信号 | 算法 | 异常含义 |
|---|---|---|
| 讨论密度 | 评论 / 点赞 | 低得反常 = 有人看没人想说，刷赞或内容无讨论价值 |
| 转发比 | 转发 / 点赞 | > 0.8 = 搬运号或诱导转发 |
| 收藏比 | 收藏 / 点赞 | 高而评论低 = 干货被存起来，不是热点 |
| 作者集中度 | 同作者条数 + 互动中位数 | 多条**且**互动低 = 铺量。只看条数会冤枉官媒 |

**讨论密度是最难作假的一项**：点赞可以买，评论要一个个打字。
实测正常热议话题在 0.02–0.15，低于 0.008 基本可以怀疑。

注意一个反直觉规律（145 条实测）：

```
点赞层      条数   评/赞    藏/赞    转/赞
10万+        7    0.0242   0.0094   0.0139
1-10万      35    0.0389   0.0690   0.1110
1千-1万     41    0.1020   0.1254   0.1791
1-1千       57    0.0930   0.1798   0.2547
```

点赞层级越高，讨论密度反而越低。所以**高赞 ≠ 热议**，判断必须看结构。

## 用法

```bash
S=src/cli.py

# 0. 一次性：导出登录态（交互式粘贴 cookie）
python3 $S login

# 1. 快速看热榜（不需要登录也能跑，但登录后数据更全）
python3 $S hot --top 50

# 2. 关键词采集（会顺带发现相关话题）
python3 $S search "东部战区"

# 3. 按话题批量翻页采集（批量主力，能一直翻）
python3 $S topic 1663576190351371 --pages 10

# 4. 评论采集（真实热度的关键证据）
python3 $S comments 7714696999248956672 --count 50

# 5. 一条龙：采集 → 分析 → 大模型总结
python3 $S run --keyword "东部战区" --pages 5 --summarize

# 6. 只对已有数据做分析
python3 $S analyze output/collect_20261203_1135.json

# 7. 环境自检
python3 $S doctor
```

数据落在 `output/`（CSV + JSON + Markdown 报告）。

## 大模型接口

**默认 DeepSeek**，只要设一个 key：

```bash
export DEEPSEEK_API_KEY=sk-xxxx
```

换任何 OpenAI 兼容服务，三个环境变量：

```bash
export DOUYIN_LLM_BASE_URL=http://127.0.0.1:11434/v1   # 本地 Ollama
export DOUYIN_LLM_MODEL=qwen2.5:14b
export DOUYIN_LLM_API_KEY=ollama
```

已验证：请求格式符合 `POST {base_url}/chat/completions`，错误 key 返回 401（不是 400），
配置切换即时生效。

## 技术路线

纯 HTTP，**不需要浏览器常驻、不需要 Docker**：

```
wreq（Chrome 154 的 TLS/HTTP2 指纹）
  + a_bogus 签名（纯 Python，本地算）
  + 一份 cookie
  → 抖音 Web API
```

签名代码来自 [Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API)
（Apache-2.0），未修改算法，只调整了 import 路径。见 `NOTICE`。

## 已知限制

- **主页作品列表（`aweme/post`）抓不到**：需要第二层签名 `x-secsdk-web-signature`，
  纯 HTTP 过不了，会返回 `Blocked by ArgusSecurityPlugin`。关键词、话题、评论都不受影响。
- 搜索结果单页最多 ~20 条且**不翻页**，要批量请走 `topic`。
- `related` 接口的 offset 不生效，那是推荐流，不能用来翻页。
- 抖音改版会导致签名失效。排查顺序：先跑 `doctor`，再看 `signature/abogus.py` 是否过期。

## 数据边界

只抓公开的热榜、作品元数据、评论。不抓私信、不抓用户主页隐私、不做批量私信。
采集间隔默认 1.2 秒，不要改成高频轮询。
