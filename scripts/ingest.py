"""Unified free-first multi-platform ingestion script for knowledge-hub.

Pure Python 3.13 standard library. Uses yt-dlp / ffmpeg / ffprobe when invoked,
and delegates offline Whisper transcription to the existing douyin-notes venv
only when local transcription is needed. Paid APIs (e.g. TikHub) are strictly
off by default and only run when explicitly enabled via --use-tikhub.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
RAW_DIR = BASE_DIR / "raw"
NOTES_DIR = BASE_DIR / "notes"
TRANSCRIPTS_DIR = BASE_DIR / "transcripts"
FRAMES_DIR = BASE_DIR / "frames"
DATA_DIR = BASE_DIR / "data"
INBOX_FILE = BASE_DIR / "inbox.txt"
DB_PATH = DATA_DIR / "index.db"

WHISPER_PYTHON = pathlib.Path(r"D:\antigravity-playbook\douyin-notes\.venv\Scripts\python.exe")
TIKHUB_ENV_CANDIDATES = [
    BASE_DIR / ".env",
    pathlib.Path(r"D:\antigravity-playbook\douyin-notes\.env"),
]
TIKHUB_ENDPOINT = "https://api.tikhub.io/api/v1/douyin/app/v3/fetch_one_video_by_share_url"

MEDIA_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".mp3", ".m4a", ".wav"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm"}
DOMESTIC_PLATFORMS = {"bilibili", "douyin", "xiaohongshu"}


def init_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS items (
            item_key TEXT PRIMARY KEY,
            platform TEXT NOT NULL,
            source_url TEXT,
            title TEXT,
            note_path TEXT,
            transcript_path TEXT,
            duration_sec REAL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def is_recorded(conn: sqlite3.Connection, item_key: str) -> sqlite3.Row | tuple | None:
    return conn.execute(
        "SELECT item_key, note_path, transcript_path FROM items WHERE item_key = ?",
        (item_key,),
    ).fetchone()


def record_item(
    conn: sqlite3.Connection,
    item_key: str,
    platform: str,
    source_url: str,
    title: str,
    note_path: pathlib.Path,
    transcript_path: pathlib.Path | None,
    duration_sec: float,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO items
        (item_key, platform, source_url, title, note_path, transcript_path, duration_sec, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item_key,
            platform,
            source_url,
            title,
            str(note_path),
            str(transcript_path) if transcript_path else "",
            duration_sec,
            datetime.now().isoformat(timespec="seconds"),
        ),
    )
    conn.commit()


def detect_windows_proxy() -> str:
    """Read Windows system proxy from HKCU Internet Settings if enabled."""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return ""
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            server = str(server).strip()
            if not server:
                return ""
            if "=" in server and "://" not in server:
                # e.g. "http=127.0.0.1:7897;https=127.0.0.1:7897"
                parts = dict(p.split("=", 1) for p in server.split(";") if "=" in p)
                server = parts.get("https") or parts.get("http") or server
            if "://" not in server:
                server = f"http://{server}"
            return server
    except Exception:
        return os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or ""


def resolve_proxy(platform: str, url: str, cli_proxy: str | None, no_proxy: bool) -> str:
    if no_proxy:
        return ""
    if cli_proxy is not None:
        return cli_proxy.strip()
    if platform in DOMESTIC_PLATFORMS:
        return ""
    host = urllib.parse.urlparse(url).netloc.lower()
    if host.endswith(".cn") or "weixin.qq.com" in host or "zhihu.com" in host:
        return ""
    return detect_windows_proxy()


def classify_url(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc.lower()
    if any(d in host for d in ("youtube.com", "youtu.be")):
        return "youtube"
    if any(d in host for d in ("bilibili.com", "b23.tv")):
        return "bilibili"
    if any(d in host for d in ("douyin.com", "iesdouyin.com")):
        return "douyin"
    if any(d in host for d in ("xiaohongshu.com", "xhslink.com")):
        return "xiaohongshu"
    return "web"


def safe_filename(name: str, fallback: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:80].strip()
    return cleaned or fallback


def fmt_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def fmt_ts(seconds: int, use_hours: bool) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if use_hours or h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_srt_time(ts: str) -> int:
    m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)", ts.strip())
    if not m:
        return 0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def extract_urls_from_text(text: str) -> list[str]:
    urls = re.findall(r"https?://[^\s\"'<>]+", text)
    out: list[str] = []
    seen: set[str] = set()
    for u in urls:
        u = u.rstrip(".,;)")
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def parse_inbox_entries() -> list[dict[str, str]]:
    if not INBOX_FILE.exists():
        return []
    entries: list[dict[str, str]] = []
    for line in INBOX_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        author_m = re.search(r"【([^】]+?)(?:的作品)?】", s)
        author = author_m.group(1).strip() if author_m else "未知"
        for url in extract_urls_from_text(s):
            entries.append({"url": url, "author": author, "raw": s})
    return entries


def match_inbox_for_stem(stem: str, entries: list[dict[str, str]]) -> dict[str, str]:
    tokens = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{3,}", stem)
    best_score = 0
    best = {"author": "未知", "url": ""}
    for e in entries:
        raw_lower = e["raw"].lower()
        score = sum(len(t) for t in tokens if t.lower() in raw_lower)
        if score > best_score:
            best_score = score
            best = e
    return best if best_score >= 4 else {"author": "未知", "url": ""}


def pick_best_subtitle(info: dict[str, Any]) -> tuple[str, bool] | tuple[None, bool]:
    """Return (lang_code, is_auto) prioritizing manual subs, then en-orig/zh auto subs."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}

    manual_pref = ["zh-Hans", "zh-CN", "zh", "en", "en-orig", "en-US"]
    for lang in manual_pref:
        if lang in manual and manual[lang]:
            return lang, False
    for lang in manual:
        if lang != "live_chat" and manual[lang]:
            return lang, False

    # Prefer en-orig over generic 'en' to avoid YouTube auto-translate track 429s
    auto_pref = ["en-orig", "zh-orig", "zh-Hans", "zh-CN", "zh", "en"]
    for lang in auto_pref:
        if lang in auto and auto[lang]:
            return lang, True
    return None, False


def clean_srt_to_transcript(
    srt_path: pathlib.Path,
    title: str,
    channel: str,
    source_url: str,
    duration_sec: float,
    chapters: list[dict[str, Any]],
) -> tuple[str, int]:
    raw_srt = srt_path.read_text(encoding="utf-8", errors="replace")
    blocks = re.split(r"\r?\n\r?\n+", raw_srt.strip())
    use_hours = duration_sec >= 3600

    entries: list[tuple[int, str]] = []
    last_lines: list[str] = []
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        ts_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), -1)
        if ts_idx == -1:
            continue
        start_sec = parse_srt_time(lines[ts_idx].split("-->")[0])
        new_parts: list[str] = []
        for tl in lines[ts_idx + 1 :]:
            t = re.sub(r"<[^>]+>", "", tl)
            t = html.unescape(t).strip()
            t = re.sub(r"\s+", " ", t)
            if not t or t in last_lines[-3:]:
                continue
            new_parts.append(t)
            last_lines.append(t)
        if new_parts:
            entries.append((start_sec, " ".join(new_parts)))

    out_lines: list[str] = [
        f"# {title}",
        f"Channel: {channel} | Duration: {fmt_duration(duration_sec)} ({int(duration_sec)}s)",
        f"URL: {source_url}",
        "",
    ]
    if chapters:
        out_lines.append("## Chapters")
        for idx, ch in enumerate(chapters, 1):
            st = int(ch.get("start_time", 0))
            out_lines.append(f"{idx}. [{fmt_ts(st, use_hours)}] ({st}s) {ch.get('title', '')}")
        out_lines.append("")

    out_lines.extend(["## Transcript", ""])

    chap_idx = 0
    cur_start: int | None = None
    cur_buf: list[str] = []

    def flush() -> None:
        nonlocal cur_start, cur_buf
        if cur_buf and cur_start is not None:
            out_lines.append(f"[{fmt_ts(cur_start, use_hours)}] ({cur_start}s) " + " ".join(cur_buf))
            out_lines.append("")
        cur_start = None
        cur_buf = []

    for sec, txt in entries:
        while chap_idx < len(chapters) and sec >= int(chapters[chap_idx].get("start_time", 0)):
            flush()
            ch = chapters[chap_idx]
            st = int(ch.get("start_time", 0))
            out_lines.append(f"### [{fmt_ts(st, use_hours)}] ({st}s) {ch.get('title', '')}")
            out_lines.append("")
            chap_idx += 1

        if cur_start is None:
            cur_start = sec
            cur_buf = [txt]
        elif sec - cur_start >= 45 or (txt.startswith(">>") and sec - cur_start >= 15):
            flush()
            cur_start = sec
            cur_buf = [txt]
        else:
            cur_buf.append(txt)

    flush()
    char_count = sum(len(t) for _, t in entries)
    return "\n".join(out_lines), char_count


def write_draft_note(
    title: str,
    platform: str,
    author: str,
    duration_str: str,
    duration_bucket: str,
    source_url: str,
    transcript_rel: str,
    extra_hints: str = "",
) -> pathlib.Path:
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    safe = safe_filename(title, "untitled_note")
    note_path = NOTES_DIR / f"{safe}.md"
    batch = datetime.now().strftime("%Y-%m-%d")
    prompt_hint = "prompts/deep_dive.md" if duration_bucket in {"long", "article"} else "prompts/short_card.md"
    safe_title = title.replace('"', '\\"')
    safe_author = author.replace('"', '\\"')

    content = f"""---
title: "{safe_title}"
platform: "{platform}"
author: "{safe_author}"
duration: "{duration_str}"
duration_bucket: "{duration_bucket}"
status: "draft"
batch: "{batch}"
content_type: "待提炼"
watch_advice: "待精修"
tags: ["待标签"]
tldr: "待按 {prompt_hint} 精修提炼"
source_url: "{source_url}"
transcript_file: "{transcript_rel}"
---

## L1 · 决策头（待精修）
- **核心结论**：待按 `{prompt_hint}` 通读外部全文后提炼。
{extra_hints}
## L2 · 结构化提炼（待精修）
- 占位草稿，请使用 `{prompt_hint}` 精修并将 `status` 改为 `"done"`。

## L3 · 溯源原文
- 外部逐字稿 / 原文：[{pathlib.Path(transcript_rel).name}]({transcript_rel})
"""
    note_path.write_text(content, encoding="utf-8")
    return note_path


def get_media_duration(media_path: pathlib.Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0


def extract_keyframes(video_path: pathlib.Path, out_dir: pathlib.Path, duration_sec: float) -> list[pathlib.Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    count = 4 if duration_sec <= 60 else 6
    step = max(duration_sec / (count + 1), 1.0)
    frames: list[pathlib.Path] = []
    for i in range(1, count + 1):
        ts = min(step * i, max(duration_sec - 0.5, 0.0))
        out_jpg = out_dir / f"frame_{i:02d}_{int(ts)}s.jpg"
        cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            f"{ts:.2f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(out_jpg),
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if out_jpg.exists():
            frames.append(out_jpg)
    return frames


def transcribe_local_media(
    media_path: pathlib.Path,
    conn: sqlite3.Connection,
    platform_override: str = "local",
    source_url: str = "",
    author_override: str = "",
    title_override: str = "",
    whisper_model: str = "small",
    force: bool = False,
) -> pathlib.Path | None:
    if not WHISPER_PYTHON.exists():
        print(f"[ERROR] 未找到 Whisper Python 环境: {WHISPER_PYTHON}")
        return None

    file_hash = sha256_file(media_path)
    item_key = f"file:{file_hash}"
    existing = is_recorded(conn, item_key)
    if existing and not force and existing[1] and pathlib.Path(existing[1]).exists():
        print(f"[SKIP] 已转写过本地文件: {media_path.name}")
        return pathlib.Path(existing[1])

    duration_sec = get_media_duration(media_path)
    entries = parse_inbox_entries()
    matched = match_inbox_for_stem(media_path.stem, entries)
    author = author_override or matched.get("author") or "未知"
    url = source_url or matched.get("url") or ""
    title = title_override or re.sub(r"[_-]?(1080p|720p|4k|hd|mp4|douyin)$", "", media_path.stem, flags=re.I).strip() or media_path.stem

    print(f"[WHISPER] 离线转写 ({whisper_model}): {media_path.name} ({fmt_duration(duration_sec)})")
    with tempfile.TemporaryDirectory() as tmpdir:
        wav_path = pathlib.Path(tmpdir) / "audio.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(media_path), "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", str(wav_path)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        inline_py = (
            "import json, sys, whisper; "
            f"m = whisper.load_model({whisper_model!r}); "
            "r = m.transcribe(sys.argv[1], fp16=False); "
            "print(json.dumps(r.get('segments', []), ensure_ascii=False))"
        )
        res = subprocess.run(
            [str(WHISPER_PYTHON), "-c", inline_py, str(wav_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if res.returncode != 0:
            print(f"[FAIL] Whisper 转写失败: {res.stderr[-300:]}")
            return None
        segments = json.loads(res.stdout.strip() or "[]")

    use_hours = duration_sec >= 3600
    lines = [
        f"# {title}",
        f"Source: {media_path.name} | Duration: {fmt_duration(duration_sec)} ({int(duration_sec)}s)",
        f"URL: {url or 'local'}",
        "",
        "## Transcript",
        "",
    ]
    char_count = 0
    for seg in segments:
        txt = str(seg.get("text", "")).strip()
        if not txt:
            continue
        char_count += len(txt)
        st = int(float(seg.get("start", 0.0)))
        lines.append(f"[{fmt_ts(st, use_hours)}] ({st}s) {txt}")

    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    transcript_name = f"local_{file_hash[:8]}.txt"
    transcript_path = TRANSCRIPTS_DIR / transcript_name
    transcript_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    extra_hints = ""
    if media_path.suffix.lower() in VIDEO_EXTS and (char_count < 60 or (duration_sec > 0 and char_count / duration_sec < 0.8)):
        fdir = FRAMES_DIR / safe_filename(media_path.stem, file_hash[:8])
        frames = extract_keyframes(media_path, fdir, duration_sec)
        if frames:
            extra_hints = f"- **低口播提示**：已抽取 {len(frames)} 张关键帧至 `frames/{fdir.name}/`，精修时请一并查看。\n"

    bucket = "long" if duration_sec >= 900 else "short"
    note_path = write_draft_note(
        title=title,
        platform=platform_override,
        author=author,
        duration_str=fmt_duration(duration_sec),
        duration_bucket=bucket,
        source_url=url,
        transcript_rel=f"../transcripts/{transcript_name}",
        extra_hints=extra_hints,
    )
    record_item(conn, item_key, platform_override, url, title, note_path, transcript_path, duration_sec)
    print(f"[OK] 已生成本地转写草稿: {note_path}")
    return note_path


def ingest_ytdlp(
    url: str,
    platform: str,
    proxy: str,
    conn: sqlite3.Connection,
    allow_whisper: bool,
    whisper_model: str,
    force: bool,
) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_root = DATA_DIR / "_tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=tmp_root) as tmpdir:
        tmp = pathlib.Path(tmpdir)
        base_cmd = ["yt-dlp"]
        if proxy:
            base_cmd.extend(["--proxy", proxy])

        info_cmd = base_cmd + [
            "--skip-download",
            "--write-info-json",
            "-o",
            str(tmp / "%(id)s.%(ext)s"),
            url,
        ]
        print(f"[YT-DLP] 获取元数据 ({platform}): {url}")
        res = subprocess.run(info_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode != 0:
            print(f"[FAIL] 获取元数据失败: {res.stderr.strip()[-400:]}")
            return

        info_files = list(tmp.glob("*.info.json"))
        if not info_files:
            print("[FAIL] 未生成 .info.json")
            return
        info = json.loads(info_files[0].read_text(encoding="utf-8"))
        vid = str(info.get("id") or sha256_text(url)[:10])
        item_key = f"{platform}:{vid}"

        existing = is_recorded(conn, item_key)
        if existing and not force and existing[1] and pathlib.Path(existing[1]).exists():
            print(f"[SKIP] 已入库: {item_key} -> {existing[1]}")
            return

        title = str(info.get("title") or vid)
        channel = str(info.get("channel") or info.get("uploader") or "未知")
        duration_sec = float(info.get("duration") or 0)
        chapters = info.get("chapters") or []
        canonical_url = str(info.get("webpage_url") or url)

        lang, is_auto = pick_best_subtitle(info)
        if not lang:
            if not allow_whisper:
                print(
                    f"[SKIP/NO-SUBS] {title} 无原生字幕；默认不自动下载音频跑本地 Whisper。\n"
                    f"  如需下载音频转写，请追加 --whisper 重新运行。"
                )
                return
            RAW_DIR.mkdir(parents=True, exist_ok=True)
            audio_out = RAW_DIR / f"{safe_filename(title, vid)}.%(ext)s"
            dl_cmd = base_cmd + ["-x", "--audio-format", "mp3", "-o", str(audio_out), canonical_url]
            print(f"[YT-DLP] 无字幕，已开启 --whisper，正在下载音频...")
            dl_res = subprocess.run(dl_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if dl_res.returncode != 0:
                print(f"[FAIL] 下载音频失败: {dl_res.stderr.strip()[-400:]}")
                return
            mp3 = RAW_DIR / f"{safe_filename(title, vid)}.mp3"
            if mp3.exists():
                transcribe_local_media(
                    mp3,
                    conn=conn,
                    platform_override=platform,
                    source_url=canonical_url,
                    author_override=channel,
                    title_override=title,
                    whisper_model=whisper_model,
                    force=force,
                )
            return

        sub_flag = "--write-auto-sub" if is_auto else "--write-sub"
        sub_cmd = base_cmd + [
            "--skip-download",
            sub_flag,
            "--sub-lang",
            lang,
            "--sleep-subtitles",
            "2",
            "--convert-subs",
            "srt",
            "-o",
            str(tmp / "%(id)s.%(ext)s"),
            canonical_url,
        ]
        print(f"[YT-DLP] 拉取{'自动' if is_auto else '人工'}字幕 ({lang})...")
        sub_res = subprocess.run(sub_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        srt_files = list(tmp.glob("*.srt"))
        if sub_res.returncode != 0 or not srt_files:
            print(f"[FAIL] 字幕拉取失败: {sub_res.stderr.strip()[-400:]}")
            return

        cleaned_txt, _ = clean_srt_to_transcript(
            srt_files[0],
            title=title,
            channel=channel,
            source_url=canonical_url,
            duration_sec=duration_sec,
            chapters=chapters,
        )
        TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
        transcript_name = f"{platform}_{vid}.txt"
        transcript_path = TRANSCRIPTS_DIR / transcript_name
        transcript_path.write_text(cleaned_txt, encoding="utf-8")

        bucket = "long" if duration_sec >= 900 else "short"
        note_path = write_draft_note(
            title=title,
            platform=platform,
            author=channel,
            duration_str=fmt_duration(duration_sec),
            duration_bucket=bucket,
            source_url=canonical_url,
            transcript_rel=f"../transcripts/{transcript_name}",
            extra_hints=f"- **字幕来源**：`{lang}`（{'自动字幕，精修时注意核对专有名词与说话人' if is_auto else '人工字幕'}）。\n",
        )
        record_item(conn, item_key, platform, canonical_url, title, note_path, transcript_path, duration_sec)
        print(f"[OK] 已生成草稿笔记: {note_path}")


class _ArticleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.in_title = False
        self.title_parts: list[str] = []
        self.blocks: list[str] = []
        self.cur: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "nav", "header", "footer", "aside"}:
            self.skip_depth += 1
        elif t == "title":
            self.in_title = True
        elif self.skip_depth == 0 and t in {"p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre"}:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "nav", "header", "footer", "aside"}:
            self.skip_depth = max(0, self.skip_depth - 1)
        elif t == "title":
            self.in_title = False
        elif self.skip_depth == 0 and t in {"p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre"}:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data.strip())
        elif self.skip_depth == 0:
            cleaned = re.sub(r"\s+", " ", data)
            if cleaned.strip():
                self.cur.append(cleaned.strip())

    def _flush(self) -> None:
        if self.cur:
            line = " ".join(self.cur).strip()
            if line:
                self.blocks.append(line)
            self.cur = []


def ingest_web(url: str, proxy: str, conn: sqlite3.Connection, force: bool) -> None:
    item_key = f"web:{sha256_text(url)[:12]}"
    existing = is_recorded(conn, item_key)
    if existing and not force and existing[1] and pathlib.Path(existing[1]).exists():
        print(f"[SKIP] 网页已入库: {url}")
        return

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=25) as resp:
            raw_bytes = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            page_html = raw_bytes.decode(charset, errors="replace")
    except Exception as exc:
        print(f"[FAIL] 网页抓取失败 ({exc})；如遇反爬/登录墙，请手动保存网页或正文到 raw\\。")
        return

    parser = _ArticleParser()
    parser.feed(page_html)
    parser._flush()
    body_text = "\n\n".join(parser.blocks)
    if len(body_text) < 200:
        print("[WARN] 提取正文过短（可能为 JS 渲染或反爬页面），建议在浏览器另存正文后再处理。")
        return

    title = " ".join(parser.title_parts).strip() or urllib.parse.urlparse(url).netloc
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    transcript_name = f"web_{sha256_text(url)[:8]}.txt"
    transcript_path = TRANSCRIPTS_DIR / transcript_name
    transcript_path.write_text(f"# {title}\nURL: {url}\n\n{body_text}\n", encoding="utf-8")

    note_path = write_draft_note(
        title=title,
        platform="web",
        author=urllib.parse.urlparse(url).netloc,
        duration_str="文章",
        duration_bucket="article",
        source_url=url,
        transcript_rel=f"../transcripts/{transcript_name}",
    )
    record_item(conn, item_key, "web", url, title, note_path, transcript_path, 0.0)
    print(f"[OK] 已生成网页文章草稿: {note_path}")


def load_tikhub_key() -> str:
    if os.environ.get("TIKHUB_API_KEY"):
        return os.environ["TIKHUB_API_KEY"].strip()
    for env_path in TIKHUB_ENV_CANDIDATES:
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    if k.strip() == "TIKHUB_API_KEY":
                        return v.strip().strip("\"'")
    return ""


def ingest_douyin_tikhub(url: str, conn: sqlite3.Connection, whisper_model: str, force: bool) -> None:
    api_key = load_tikhub_key()
    if not api_key or api_key == "你的TikHub_API_Key":
        print("[ERROR] 未找到 TIKHUB_API_KEY，无法调用 TikHub。")
        return
    api_url = f"{TIKHUB_ENDPOINT}?share_url={urllib.parse.quote(url, safe='')}"
    req = urllib.request.Request(api_url, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        print(f"[FAIL] TikHub API 请求失败: {exc}")
        return

    detail = payload.get("data", {}).get("aweme_detail") or payload.get("data", {})
    aweme_id = str(detail.get("aweme_id") or "")
    desc = (detail.get("desc") or "").strip()
    author = (detail.get("author") or {}).get("nickname") or "未知"
    video = detail.get("video") or {}
    play_list = (video.get("play_addr") or {}).get("url_list") or (video.get("download_addr") or {}).get("url_list") or []
    if not play_list:
        print(f"[WARN] 未找到无水印视频流: {url}")
        return

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    mp4_path = RAW_DIR / f"{safe_filename(desc, aweme_id or 'douyin')}.mp4"
    downloaded = False
    for media_url in play_list:
        try:
            vreq = urllib.request.Request(media_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(vreq, timeout=60) as vresp:
                data = vresp.read()
            if len(data) > 10000:
                mp4_path.write_bytes(data)
                downloaded = True
                break
        except Exception:
            continue
    if not downloaded:
        print(f"[FAIL] 抖音视频流下载失败: {url}")
        return

    print(f"[TIKHUB-OK] 已保存无水印视频: {mp4_path.name} (@{author})")
    transcribe_local_media(
        mp4_path,
        conn=conn,
        platform_override="douyin",
        source_url=url,
        author_override=author,
        title_override=desc or mp4_path.stem,
        whisper_model=whisper_model,
        force=force,
    )


def handle_url(url: str, args: argparse.Namespace, conn: sqlite3.Connection | None) -> None:
    platform = classify_url(url)
    proxy = resolve_proxy(platform, url, args.proxy, args.no_proxy)

    if args.dry_run:
        if platform in {"youtube", "bilibili"}:
            route = "yt-dlp 免费字幕优先" + ("（无字幕则 --whisper 离线转写）" if args.whisper else "（无字幕则跳过，不自动跑 Whisper）")
        elif platform in {"douyin", "xiaohongshu"}:
            route = "TikHub API（已显式开启 --use-tikhub）" if (args.use_tikhub and platform == "douyin") else "严格零 API 拦截：提示手动保存视频到 raw\\ 后走免费 Whisper"
        else:
            route = "本机 Python 免费抓取网页正文"
        print(f"[DRY-RUN] platform={platform} | proxy={proxy or 'direct'} | route={route} | url={url}")
        return

    assert conn is not None
    if platform in {"youtube", "bilibili"}:
        ingest_ytdlp(url, platform, proxy, conn, args.whisper, args.whisper_model, args.force)
    elif platform in {"douyin", "xiaohongshu"}:
        if args.use_tikhub and platform == "douyin":
            ingest_douyin_tikhub(url, conn, args.whisper_model, args.force)
        else:
            print(
                f"[ZERO-API GATE] 检测到 {platform} 链接: {url}\n"
                f"  默认不调用任何付费 API。免费路径：请把视频下载保存到 {RAW_DIR}\\ 后运行：\n"
                f"  D:\\Programs\\Python\\Python313\\python.exe scripts\\ingest.py --raw\n"
                + ("  若积压大量抖音链接需批量拉取，可显式追加 --use-tikhub。" if platform == "douyin" else "")
            )
    else:
        ingest_web(url, proxy, conn, args.force)


def handle_raw(args: argparse.Namespace, conn: sqlite3.Connection | None) -> None:
    if not RAW_DIR.exists():
        print(f"[INFO] raw\\ 目录尚不存在: {RAW_DIR}")
        return
    files = sorted(p for p in RAW_DIR.iterdir() if p.is_file() and p.suffix.lower() in MEDIA_EXTS)
    if not files:
        print(f"[INFO] {RAW_DIR} 里暂无待转写音视频。")
        return
    for p in files:
        if args.dry_run:
            print(f"[DRY-RUN] route=本地离线 Whisper ({args.whisper_model}) | file={p.name}")
            continue
        assert conn is not None
        transcribe_local_media(p, conn=conn, whisper_model=args.whisper_model, force=args.force)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="knowledge-hub 统一免费优先采集脚本")
    p.add_argument("--url", action="append", default=[], help="直接指定待抓取链接（可多次传入）")
    p.add_argument("--inbox", action="store_true", help="读取并处理 inbox.txt 中的全部链接")
    p.add_argument("--raw", action="store_true", help="扫描 raw\\ 下本地音视频并用离线 Whisper 转写")
    p.add_argument("--proxy", default=None, help="手动指定代理，如 http://127.0.0.1:7897")
    p.add_argument("--no-proxy", action="store_true", help="强制禁用代理直连")
    p.add_argument("--whisper", action="store_true", help="YouTube/B站无字幕时允许下载音频并走本机 Whisper")
    p.add_argument("--whisper-model", default="small", help="本地 Whisper 模型大小（默认 small）")
    p.add_argument("--use-tikhub", action="store_true", help="【显式付费开关】允许调用 TikHub API 拉取抖音链接")
    p.add_argument("--force", action="store_true", help="忽略 SQLite 去重记录强制重新处理")
    p.add_argument("--dry-run", action="store_true", help="仅预演路由与代理决策，不联网不写文件")
    return p


def main() -> None:
    args = build_parser().parse_args()
    urls = list(args.url)
    if args.inbox:
        urls.extend(e["url"] for e in parse_inbox_entries())

    if not urls and not args.raw:
        print("[INFO] 未指定 --url / --inbox / --raw，请查看 --help。")
        return

    conn = None if args.dry_run else init_db()
    try:
        for u in urls:
            handle_url(u, args, conn)
        if args.raw:
            handle_raw(args, conn)
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    main()
