# douyin-insight

> 作者：[Ky1e1337](https://github.com/Ky1e1337)　·　抖音数据采集 + 爆款拆解桌面工具

macOS 桌面工具，给做抖音运营/内容的人用。四个功能：

| 功能 | 干什么 |
|---|---|
| **关键词获客** | 关键词搜作品 → 采评论 → 按评论关键词 + IP 属地筛出意向用户，导出 CSV |
| **作品链接采集** | 关键词批量下载 / 贴链接下载 / 贴主页链接自动展开前 N 页 |
| **主页作品** | 按主页链接或抖音号批量抓作品，可同时下载全部视频 |
| **爆款拆解** | 输入赛道关键词，AI 拆解这个赛道哪些视频火了、文案怎么写、能复制成什么模板 |

纯 HTTP 实现，**不需要浏览器常驻，不需要 Docker**。打包成 .app 后客户机不用装 Python。

## 安装

```bash
pip install wreq
```

唯一第三方依赖，有预编译 wheel，不需要编译器。

## 配置（一次就好）

```bash
python3 src/cli.py login
```

默认从本机浏览器直接读，**不用按 F12，也不用开调试端口** —— 只要在
Chrome / Edge / Brave / Vivaldi / Chromium / Arc 里登录过 douyin.com 就行。
macOS 首次会弹一次钥匙串授权框，点「允许」。

想看本机哪个浏览器有登录态：

```bash
python3 src/cli.py login --list-browsers
```

用 Safari / Firefox，或者自动读取失败时，走手动：

```bash
python3 src/cli.py login --manual
```

浏览器打开 douyin.com 登录 → F12 → Network → 刷新 → 点第一个
`www.douyin.com` 请求 → 复制 Request Headers 里的 `Cookie:` 整行值 → 粘到终端。

两种方式都会先在线验证（能拿到热榜才算通过），再存到
`~/.douyin-insight/cookies.json`（权限 600）。

界面里也一样：右上角「设置登录」→「从浏览器自动获取」。

要用大模型总结，建一个 `~/.douyin-insight/.env`：

```bash
DEEPSEEK_API_KEY=sk-xxxx
```

## 功能一览

| 命令 | 作用 | 输出 |
|---|---|---|
| `user` | 作者主页：资料 + 作品批量采集 | CSV + JSON |
| `search` | 关键词作品采集 | CSV + JSON |
| `topic` | 按话题批量采集（可无限翻页） | CSV + JSON |
| `comments` | 评论采集 | CSV |
| `hot` | 热榜 | CSV + JSON |
| `video` | 单条视频详情 | 终端 |
| `download` | 无水印下载 | MP4 |
| `convert` | 主页链接 / sec_uid / 作品链接互转 | 终端 |
| `run` | 采集 + 真实热度分析 + 大模型总结 | MD + JSON |
| `analyze` | 对已有 JSON 做分析 | MD + JSON |
| `doctor` | 环境自检 | 终端 |

## 常用命令

```bash
S=src/cli.py

# 作者主页批量采集（拿到粉丝数 + 全部作品）
python3 $S user "https://www.douyin.com/user/MS4wLjABAAAA..." --pages 10
python3 $S user "东部战区" --pages 5          # 也接受抖音号/昵称，自动搜索定位

# 关键词作品采集（会顺带发现相关话题）
python3 $S search "东部战区"

# 按话题批量（批量主力，能一直翻）
python3 $S topic 1663576190351371 --pages 20

# 评论采集
python3 $S comments 7714643258420301096 --count 50 --pages 2

# 无水印下载
python3 $S download "https://www.douyin.com/video/7714643258420301096"

# 链接互转
python3 $S convert "https://www.douyin.com/user/MS4wLjABAAAA..."
```

## 实测能力

```
主页面板：东部战区｜粉丝 706.2万｜作品 2139
  第1页 返回21 新增21 累计21
  第2页 返回18 新增18 累计39
话题翻页：8 页累计 145 条（去重后）
评论：单条视频 20-50 条/页，带点赞数和作者标识
```

## 真实热度分析（附带功能）

如果客户要判断「这个热点是不是刷的」，用 `run`：

```bash
python3 $S run --keyword "东部战区" --pages 5 --summarize
```

原理：抖音 Web 端不返回播放量和粉丝数，只能看互动结构。

```
有效互动 = 评论×5 + 转发×3 + 收藏×2 + 点赞×0.3
         × (1 + 12·log10(1 + 讨论密度×10))
         × 时间衰减（3天内1.15 / 1.7年前0.08）
         × 异常惩罚
```

四个信号：

- **讨论密度**（评论/点赞）—— 最难作假。低于 0.008 可怀疑。
- **转发比**（转发/点赞）—— > 0.8 是搬运或诱导转发。
- **收藏比**（收藏/点赞）—— 高而评论低是干货，不属于热点。
- **作者集中度** —— 多条**且**互动低才是铺量（只看条数会冤枉官媒）。

实测规律：**点赞层级越高，讨论密度反而越低**，所以高赞 ≠ 热议。

## 技术实现

```
wreq（Chrome 154 TLS + HTTP2 指纹）
  + a_bogus 签名（主页/详情等还多一层 x-secsdk-web-signature）
  + 一份 cookie
  → 抖音 Web API
```

第二层签名算法很朴素：

```
sig = md5(f"{uifid}_{timestamp}_{SALT}_{query}")
```

没有它，`aweme/post`、`aweme/detail` 会返回 `403 Blocked by ArgusSecurityPlugin`。

签名代码来自 [Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API)
（Apache-2.0）。见 `NOTICE`。

## 已知限制

- 关键词搜索单页 ~20 条且不翻页。要批量请用 `user` 或 `topic`。
- `related` 接口 offset 不生效，那是推荐流。
- 抖音改版会导致签名失效。排查：先跑 `doctor`，再看 `src/signature/`。

## 数据边界

只抓公开数据。不抓私信、不抓用户隐私。采集间隔默认 1.2 秒，不要改成高频轮询。

---

## 作者

**Ky1e1337** — [https://github.com/Ky1e1337](https://github.com/Ky1e1337)

本项目基于以下开源工作：

- **a_bogus / x-secsdk-web-signature 签名实现**：来自
  [Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API)，
  Apache-2.0 许可，见 `NOTICE` 与 `LICENSE`
- **wreq**：Rust 实现的 TLS/HTTP2 指纹库

其余代码由作者编写。
