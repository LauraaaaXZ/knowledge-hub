# knowledge-hub（多平台统一知识库 · 默认零 API）

三层解耦的个人知识沉淀中心：**全平台统一共享 `notes/` 知识库 + 按平台插拔的免费优先采集器 + Obsidian 与单页 HTML 双视图浏览（含一键复制公众号排版）**。

## 目录结构

```text
knowledge-hub/                  ← 在 Obsidian 中直接打开此目录作为 Vault！
├── notes/                      ← 统一 Markdown 知识库（short / long / article 全混排）
│   └── _索引看板.md            ← Obsidian 首页索引与检索指令
├── html/
│   └── index.html              ← 多平台单页 HTML 看板（支持按平台/状态/标签筛选 & 一键复制公众号排版）
├── transcripts/                ← 外部逐字稿/网页全文（不塞进笔记或 HTML，防止体积膨胀）
├── raw/                        ← 手动保存的抖音/小红书/本地音视频（免费 Whisper 入口）
├── frames/                     ← 低口播视频自动提取的关键帧截图
├── prompts/                    ← 提炼与输出模板（short_card / deep_dive / wechat_digest / to_skill）
├── scripts/
│   ├── ingest.py               ← 统一采集与草稿生成脚本（纯 Python 标准库）
│   └── build_html.py           ← 多平台 HTML 看板生成器（纯 Python 标准库）
├── data/
│   └── index.db                ← SQLite 去重库
└── inbox.txt                   ← 粘贴待抓取链接（YouTube / B站 / 网页 / 抖音）
```

> **重要**：在 Obsidian 中请务必选择「打开本地仓库」→ **`D:\antigravity-playbook\knowledge-hub`**（不要只打开 `notes\` 子目录），否则笔记里的相对路径 `../transcripts/...` 会指向库外而无法点击跳转。

---

## 零 API 默认 vs. 付费 API 开关

| 平台 / 来源 | 默认零 API 路径（0 费用） | 何时才考虑显式开启付费 API？ |
| :--- | :--- | :--- |
| **YouTube / B站** | `yt-dlp` 优先抓原生/自动字幕 → 若无字幕，加 `--whisper` 走本机离线 Whisper | 几乎不用；仅 2 小时无字幕长片且不想等 CPU 转写时才考虑外部服务 |
| **抖音 / 小红书** | **严格零 API**：拦截提示你手动存视频到 `raw/`，走本机离线 Whisper | 积压 10+ 条抖音链接懒得手动存时，**手动显式加 `--use-tikhub`** 才调 TikHub |
| **网页 / 公众号** | 本机 Python 抽正文（`urllib` + `HTMLParser`）；遇反爬提示手动存文件到 `raw/` | — |
| **AI 精修与合集** | 直接在当前 Antigravity 对话中按 `prompts/` 精修或合成公众号长文（不调 DeepSeek 等外部 API） | — |

---

## 常用 PowerShell 命令（PowerShell 5.1）

```powershell
cd D:\antigravity-playbook\knowledge-hub

# 1. 抓取单条 YouTube / B站（字幕优先，自动识别 Windows 代理；B站默认直连）
D:\Programs\Python\Python313\python.exe scripts\ingest.py --url "https://www.youtube.com/watch?v=kG8AoExkX40"

# 2. 若无原生字幕、确认用本机离线 Whisper 转写（长视频会比较耗时）
D:\Programs\Python\Python313\python.exe scripts\ingest.py --url "https://www.bilibili.com/video/BVxxxxxx" --whisper

# 3. 批量处理 inbox.txt 中的链接（抖音默认跳过并提示放 raw/）
D:\Programs\Python\Python313\python.exe scripts\ingest.py --inbox

# 4. 扫描 raw/ 下的本地视频/音频，本机免费 Whisper 转写并生成 draft 草稿
D:\Programs\Python\Python313\python.exe scripts\ingest.py --raw

# 5. 刷新多平台 HTML 看板（含一键复制公众号排版）
D:\Programs\Python\Python313\python.exe scripts\build_html.py

# 6. 预演路由（不联网、不写文件，先看会走哪条路线）
D:\Programs\Python\Python313\python.exe scripts\ingest.py --dry-run --url "https://v.douyin.com/xdiXh7joZpo/"

# 7. 【付费开关】仅当你明确授权调用 TikHub API 批量拉取 inbox.txt 抖音链接时
D:\Programs\Python\Python313\python.exe scripts\ingest.py --inbox --use-tikhub
```

---

## Authorship, Open-Source Tools & Privacy Note
- **Original Engine**: Designed and built as an independent personal knowledge workflow engine (developed with AI-assisted coding) using Python standard library modules alongside open-source local tools (`yt-dlp`, local Whisper).
- **Privacy & Compliance**: Personal vault data (`raw/`, `notes/`, `transcripts/`, `data/`, `inbox.txt`) are excluded from this repository via `.gitignore`. Users are responsible for complying with applicable copyright rules and platform terms when archiving content locally.
