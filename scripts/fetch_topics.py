#!/usr/bin/env python3
"""
作文骰 · 中外混采动态命题采集脚本（纯 Python 标准库，零第三方依赖）
- 从 FT、Monocle、The New Yorker、The Economist 及中文精选源拉取公开 RSS/Atom
- 过滤噪音与非文章条目，按来源均衡抽样并去重
- 调用 Gemini API（默认 gemini-3.5-flash-lite）或兼容 OpenAI 的接口改写为“命题材料单”
- 若未配置任何 API Key 或接口暂时不可用，自动回退为规则提取（不会中断 Action）
"""

from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 1. 信源配置（可在仓库中按需增删、开关）
# ---------------------------------------------------------------------------
FEEDS: list[dict[str, str]] = [
    # --- 海外核心 ---
    {"name": "Financial Times", "lang": "en", "default_cat": "职场经济", "url": "https://www.ft.com/?format=rss"},
    {"name": "FT Opinion", "lang": "en", "default_cat": "国际时代", "url": "https://www.ft.com/opinion?format=rss"},
    {"name": "Monocle", "lang": "en", "default_cat": "社会民生", "url": "https://monocle.com/feed/?search_format=post"},
    {"name": "The New Yorker · News", "lang": "en", "default_cat": "国际时代", "url": "https://www.newyorker.com/feed/news"},
    {"name": "The New Yorker · Culture", "lang": "en", "default_cat": "古今人文", "url": "https://www.newyorker.com/feed/culture"},
    {"name": "The Economist · This Week", "lang": "en", "default_cat": "国际时代", "url": "https://www.economist.com/rss/the_world_this_week_rss.xml"},
    {"name": "The Economist · Leaders", "lang": "en", "default_cat": "国际时代", "url": "https://www.economist.com/leaders/rss.xml"},
    # --- 中文精选（GitHub Actions 境外节点可直连） ---
    {"name": "FT中文网", "lang": "zh", "default_cat": "职场经济", "url": "https://www.ftchinese.com/rss/feed"},
    {"name": "BBC中文", "lang": "zh", "default_cat": "国际时代", "url": "https://feeds.bbci.co.uk/zhongwen/simp/rss.xml"},
    {"name": "纽约时报中文网", "lang": "zh", "default_cat": "国际时代", "url": "https://feedx.net/rss/nytimes.xml"},
    {"name": "虎嗅", "lang": "zh", "default_cat": "科技AI", "url": "https://www.huxiu.com/rss/0.xml"},
    {"name": "36氪", "lang": "zh", "default_cat": "科技AI", "url": "https://36kr.com/feed"},
]

VALID_CATS = ["科技AI", "社会民生", "职场经济", "国际时代", "古今人文"]
CST = dt.timezone(dt.timedelta(hours=8))
OUTPUT_PATH = Path("topics.json")

MAX_PER_FEED = int(os.environ.get("MAX_PER_FEED", "4"))
MAX_CANDIDATES = int(os.environ.get("MAX_CANDIDATES", "26"))
DAILY_PICK = int(os.environ.get("DAILY_PICK", "12"))
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "14"))
MAX_STORED = int(os.environ.get("MAX_STORED", "80"))
HTTP_TIMEOUT = 18

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 WritingDiceBot/1.0"
)

# 噪音过滤词（匹配标题）
NOISE_PATTERNS = [
    r"\bpodcast\b",
    r"\bcartoon\b",
    r"\bcrossword\b",
    r"\bpuzzle\b",
    r"\bquiz\b",
    r"\blive updates?\b",
    r"\bmarkets?\s+live\b",
    r"\bhoroscope\b",
    r"\bsponsored\b",
    r"\bpartnered\b",
    r"\bnewsletter\b",
    r"\bdaily cartoon\b",
    r"\bshouts & murmurs\b",
    r"\bvideo:\b",
    r"播客",
    r"漫画",
    r"直播回顾",
    r"推广",
    r"广告",
    r"抽奖",
    r"早报\s*\d",
    r"8点1氪",
    r"氪星晚报",
]
NOISE_RE = re.compile("|".join(NOISE_PATTERNS), re.IGNORECASE)

# ---------------------------------------------------------------------------
# 2. 文本清洗与时间解析
# ---------------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
MONOCLE_TAIL_RE = re.compile(r"The post .+ appeared first on Monocle\.?", re.IGNORECASE)


def clean_text(raw: str | None, limit: int = 420) -> str:
    if not raw:
        return ""
    txt = html.unescape(raw)
    txt = TAG_RE.sub(" ", txt)
    txt = html.unescape(txt)
    txt = MONOCLE_TAIL_RE.sub("", txt)
    txt = WS_RE.sub(" ", txt).strip()
    if len(txt) > limit:
        txt = txt[:limit].rstrip(" ,;，；。") + "…"
    return txt


def norm_title(title: str) -> str:
    return re.sub(r"[\W_]+", "", title.lower())


def stable_id(url: str, title: str) -> str:
    key = (url.strip() or norm_title(title)).encode("utf-8")
    return hashlib.sha1(key).hexdigest()[:12]


def parse_date(date_str: str | None, now: dt.datetime) -> dt.datetime:
    if not date_str:
        return now
    s = date_str.strip()
    # RFC 2822 (RSS 2.0 pubDate)
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(CST)
    except Exception:
        pass
    # ISO 8601 (Atom updated/published)
    try:
        s_iso = s.replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(s_iso)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(CST)
    except Exception:
        return now


# ---------------------------------------------------------------------------
# 3. RSS / Atom 抓取与解析
# ---------------------------------------------------------------------------
def local_name(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def fetch_url(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return resp.read()


def parse_feed_xml(xml_bytes: bytes, feed: dict[str, str], now: dt.datetime) -> list[dict[str, Any]]:
    # 容错清理无效控制字符
    xml_text = xml_bytes.decode("utf-8", errors="replace")
    xml_text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", xml_text)
    root = ET.fromstring(xml_text.encode("utf-8"))

    cutoff = now - dt.timedelta(days=10)
    items: list[dict[str, Any]] = []

    for elem in root.iter():
        ln = local_name(elem.tag)
        if ln not in ("item", "entry"):
            continue

        title = ""
        link = ""
        summary = ""
        pub_raw = ""
        categories: list[str] = []

        for child in elem:
            cn = local_name(child.tag)
            if cn == "title" and not title:
                title = clean_text("".join(child.itertext()), 180)
            elif cn == "link" and not link:
                href = child.attrib.get("href", "").strip()
                rel = child.attrib.get("rel", "alternate").strip().lower()
                if href and rel in ("", "alternate"):
                    link = href
                elif not href and child.text:
                    link = child.text.strip()
            elif cn in ("description", "summary") and not summary:
                summary = clean_text("".join(child.itertext()), 460)
            elif cn in ("encoded", "content") and len(summary) < 60:
                alt = clean_text("".join(child.itertext()), 460)
                if len(alt) > len(summary):
                    summary = alt
            elif cn in ("pubdate", "published", "updated", "date") and not pub_raw:
                pub_raw = (child.text or "").strip()
            elif cn == "category":
                c_txt = (child.text or child.attrib.get("term") or "").strip().lower()
                if c_txt:
                    categories.append(c_txt)

        if not title or len(title) < 6:
            continue
        if NOISE_RE.search(title):
            continue
        if any(bad in categories for bad in ("radio_episode", "event", "travel_guide", "partnered_content", "podcast")):
            continue
        # 过滤 Monocle 播客 URL 或 NYT/FT 纯视频路径
        if any(seg in link.lower() for seg in ("/radio/", "/podcast/", "/video/", "/cartoons/", "/crossword")):
            continue

        pub_dt = parse_date(pub_raw, now)
        if pub_dt < cutoff:
            continue

        items.append({
            "id": stable_id(link, title),
            "source": feed["name"],
            "lang": feed["lang"],
            "default_cat": feed["default_cat"],
            "title": title,
            "summary": summary,
            "url": link,
            "date": pub_dt.strftime("%Y-%m-%d"),
            "ts": pub_dt.timestamp(),
        })

    items.sort(key=lambda x: x["ts"], reverse=True)
    return items


def collect_candidates(existing_ids: set[str], existing_titles: set[str], now: dt.datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    per_feed_buckets: list[list[dict[str, Any]]] = []
    source_status: list[dict[str, Any]] = []

    for feed in FEEDS:
        try:
            raw = fetch_url(feed["url"])
            parsed = parse_feed_xml(raw, feed, now)
            fresh: list[dict[str, Any]] = []
            seen_local: set[str] = set()
            for it in parsed:
                nt = norm_title(it["title"])
                if it["id"] in existing_ids or nt in existing_titles or nt in seen_local:
                    continue
                seen_local.add(nt)
                fresh.append(it)
                if len(fresh) >= MAX_PER_FEED:
                    break
            per_feed_buckets.append(fresh)
            source_status.append({"name": feed["name"], "lang": feed["lang"], "ok": True, "fresh": len(fresh)})
            print(f"[OK] {feed['name']}: {len(parsed)} parsed, {len(fresh)} fresh")
        except Exception as exc:
            source_status.append({"name": feed["name"], "lang": feed["lang"], "ok": False, "error": str(exc)[:120]})
            print(f"[WARN] {feed['name']} failed: {exc}")

    # 轮询均衡抽样，保证 FT / Monocle / New Yorker / Economist / 中文源均匀入池
    en_buckets = [b for b in per_feed_buckets if b and b[0]["lang"] == "en"]
    zh_buckets = [b for b in per_feed_buckets if b and b[0]["lang"] == "zh"]

    def round_robin(buckets: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        idx = 0
        while True:
            added = False
            for b in buckets:
                if idx < len(b):
                    out.append(b[idx])
                    added = True
            if not added:
                break
            idx += 1
        return out

    en_list = round_robin(en_buckets)
    zh_list = round_robin(zh_buckets)

    # 中外混采交叉排列
    candidates: list[dict[str, Any]] = []
    i = j = 0
    while len(candidates) < MAX_CANDIDATES and (i < len(en_list) or j < len(zh_list)):
        if i < len(en_list):
            candidates.append(en_list[i])
            i += 1
        if len(candidates) >= MAX_CANDIDATES:
            break
        if j < len(zh_list):
            candidates.append(zh_list[j])
            j += 1

    return candidates, source_status


# ---------------------------------------------------------------------------
# 4. AI 改写为“学校命题单”格式（支持 Gemini & OpenAI 兼容接口）
# ---------------------------------------------------------------------------
def build_editor_prompt(candidates: list[dict[str, Any]]) -> str:
    lines = []
    for idx, c in enumerate(candidates):
        desc = c["summary"][:220] if c["summary"] else "（无摘要）"
        lines.append(
            f"[{idx}] 来源:{c['source']} | 语言:{c['lang']} | 标题:{c['title']} | 摘要:{desc}"
        )
    corpus = "\n".join(lines)
    return f"""你是一位严苛且视野开阔的杂志编辑与高校写作课命题老师。
请从下面的中外新闻候选中，精选出最适合拿来训练写作思维的 {min(DAILY_PICK, len(candidates))} 条（尽量中外均衡，优先 FT、Monocle、The New Yorker、The Economist 以及有公共讨论价值的中文报道；剔除纯股价播报、公司公关稿、无争议快讯和八卦）。

将每一条改写成独立、克制、能直接拿去写议论文/杂文/记叙文/书信/演讲稿的「命题材料」。
要求：
1. 全部使用自然、平实的简体中文输出，不照搬新闻翻译腔。
2. 严禁使用套话与 AI 腔（禁用“随着科技发展”“不可否认”“值得深思”“双刃剑”“引发广泛关注”等）。
3. `text` 字段 75~125 字：先客观交代具体事件或现象，再点出里面的两难、反常识或利益冲突，最后留一个开放问题（不要替学生下结论或站队）。
4. `short` 字段 6~12 字：适合印在骰子卡片上的短标题。
5. `cat` 字段只能从这 5 个里选一个：科技AI、社会民生、职场经济、国际时代、古今人文。
6. `tension` 字段 8~18 字：概括核心矛盾，如“算法提速 vs 人类体面”。
7. `angles` 字段：给 2 条极简切入思路（每条 ≤24 字），帮写作者打开脑洞但别写成提纲。

严格只返回合法 JSON 数组，不要附加任何解释文字。数组每项格式如下：
[
  {{
    "idx": 0,
    "cat": "职场经济",
    "short": "短标题",
    "text": "背景材料与开放问题……",
    "tension": "矛盾A vs 矛盾B",
    "angles": ["角度一", "角度二"]
  }}
]

候选清单：
{corpus}
"""


def extract_json_array(raw_text: str) -> list[dict[str, Any]]:
    text = raw_text.strip()
    # 剥离可能的 ```json ... ```
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for v in data.values():
                if isinstance(v, list):
                    return v
    except Exception:
        pass
    m = re.search(r"\[[\s\S]*\]", text)
    if m:
        data = json.loads(m.group(0))
        if isinstance(data, list):
            return data
    raise ValueError("AI response did not contain a valid JSON array")


def http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], retries: int = 2) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")[:300]
            last_err = RuntimeError(f"HTTP {e.code}: {err_body}")
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(3 * (attempt + 1))
                continue
            raise last_err
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(3 * (attempt + 1))
                continue
            raise last_err
    raise last_err or RuntimeError("Unknown POST failure")


def call_gemini(prompt: str, api_key: str, model: str) -> list[dict[str, Any]]:
    # Gemini 3.5 Flash-Lite / 3.6+ 已弃用 temperature/top_p/top_k，故不传递这些采样参数
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    resp = http_post_json(url, payload, {"x-goog-api-key": api_key})
    parts = resp["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    return extract_json_array(text)


def call_openai_compatible(prompt: str, api_key: str, base_url: str, model: str) -> list[dict[str, Any]]:
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "你是一位克制、专业的写作命题编辑，只返回合法 JSON 数组。"},
            {"role": "user", "content": prompt},
        ],
    }
    resp = http_post_json(url, payload, {"Authorization": f"Bearer {api_key}"})
    text = resp["choices"][0]["message"]["content"]
    return extract_json_array(text)


def guess_cat(title: str, summary: str, fallback: str) -> str:
    blob = (title + " " + summary).lower()
    if any(k in blob for k in ("ai", "artificial intelligence", "chip", "semiconductor", "openai", "google", "meta", "robot", "算法", "人工智能", "模型", "芯片", "算力", "科技", "手机")):
        return "科技AI"
    if any(k in blob for k in ("tariff", "trade", "trump", "europe", "ukraine", "russia", "nato", "iran", "middle east", "外交", "关税", "大选", "制裁", "欧盟", "北约", "战争", "国际")):
        return "国际时代"
    if any(k in blob for k in ("book", "film", "movie", "museum", "art", "design", "architecture", "history", "music", "文学", "电影", "设计", "建筑", "博物馆", "书评", "历史", "文化")):
        return "古今人文"
    if any(k in blob for k in ("city", "urban", "housing", "rent", "school", "hospital", "aging", "climate", "rail", "消费", "外卖", "餐饮", "养老", "教育", "医保", "城市", "地铁", "社区")):
        return "社会民生"
    if any(k in blob for k in ("market", "economy", "rate", "bank", "fed", "job", "salary", "layoff", "inflation", "职场", "就业", "利率", "央行", "财报", "通胀", "外贸", "工资", "裁员")):
        return "职场经济"
    return fallback if fallback in VALID_CATS else "国际时代"


def fallback_topics(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    picked: list[dict[str, Any]] = []
    for c in candidates[:DAILY_PICK]:
        short = c["title"][:14].strip() + ("…" if len(c["title"]) > 14 else "")
        body = c["title"]
        if c["summary"]:
            body = f"{c['title']}。{c['summary'][:120]}"
        picked.append({
            "id": c["id"],
            "cat": guess_cat(c["title"], c["summary"], c["default_cat"]),
            "short": short,
            "text": body,
            "tension": "",
            "angles": [],
            "source": c["source"],
            "source_title": c["title"],
            "url": c["url"],
            "lang": c["lang"],
            "date": c["date"],
            "rewritten": False,
        })
    return picked


def rewrite_with_ai(candidates: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool, str]:
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    openai_base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip() or "https://api.openai.com/v1"
    openai_model = os.environ.get("OPENAI_MODEL", "").strip()
    preferred = os.environ.get("AI_PROVIDER", "").strip().lower()

    if not candidates:
        return [], False, "none"

    prompt = build_editor_prompt(candidates)
    ai_items: list[dict[str, Any]] | None = None
    provider = "none"

    # 决定调用顺序
    order: list[str] = []
    if preferred == "openai":
        order = ["openai", "gemini"]
    else:
        order = ["gemini", "openai"]

    for p in order:
        if p == "gemini" and gemini_key:
            try:
                print(f"[AI] Calling Gemini ({gemini_model})...")
                ai_items = call_gemini(prompt, gemini_key, gemini_model)
                provider = f"gemini:{gemini_model}"
                break
            except Exception as e:
                print(f"[WARN] Gemini call failed: {e}")
        elif p == "openai" and openai_key and openai_model:
            try:
                print(f"[AI] Calling OpenAI-compatible ({openai_model})...")
                ai_items = call_openai_compatible(prompt, openai_key, openai_base, openai_model)
                provider = f"openai:{openai_model}"
                break
            except Exception as e:
                print(f"[WARN] OpenAI-compatible call failed: {e}")
        elif p == "openai" and openai_key and not openai_model:
            print("[WARN] OPENAI_API_KEY is set but OPENAI_MODEL is empty; skipping OpenAI-compatible provider.")

    if not ai_items:
        print("[INFO] Using raw RSS fallback (no AI key configured or AI call failed).")
        return fallback_topics(candidates), False, "fallback-rss"

    merged: list[dict[str, Any]] = []
    used_idx: set[int] = set()
    for row in ai_items:
        if not isinstance(row, dict):
            continue
        try:
            idx = int(row.get("idx"))
        except Exception:
            continue
        if idx < 0 or idx >= len(candidates) or idx in used_idx:
            continue
        used_idx.add(idx)
        orig = candidates[idx]
        cat = str(row.get("cat", "")).strip()
        if cat not in VALID_CATS:
            cat = guess_cat(orig["title"], orig["summary"], orig["default_cat"])
        short = clean_text(str(row.get("short", "")), 20) or orig["title"][:12]
        text = clean_text(str(row.get("text", "")), 220)
        if not text:
            continue
        tension = clean_text(str(row.get("tension", "")), 36)
        raw_angles = row.get("angles")
        angles = [clean_text(str(a), 36) for a in raw_angles[:2]] if isinstance(raw_angles, list) else []
        angles = [a for a in angles if a]

        merged.append({
            "id": orig["id"],
            "cat": cat,
            "short": short,
            "text": text,
            "tension": tension,
            "angles": angles,
            "source": orig["source"],
            "source_title": orig["title"],
            "url": orig["url"],
            "lang": orig["lang"],
            "date": orig["date"],
            "rewritten": True,
        })

    if not merged:
        print("[WARN] AI returned empty/unusable rows; falling back to raw RSS.")
        return fallback_topics(candidates), False, "fallback-rss"

    return merged, True, provider


# ---------------------------------------------------------------------------
# 5. 读写滚动 topics.json
# ---------------------------------------------------------------------------
def load_existing() -> list[dict[str, Any]]:
    if not OUTPUT_PATH.exists():
        return []
    try:
        data = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        topics = data.get("topics", [])
        return topics if isinstance(topics, list) else []
    except Exception:
        return []


def prune_old(topics: list[dict[str, Any]], now: dt.datetime) -> list[dict[str, Any]]:
    cutoff_str = (now - dt.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    kept = [t for t in topics if str(t.get("date", "9999-99-99")) >= cutoff_str]
    kept.sort(key=lambda x: str(x.get("date", "")), reverse=True)
    return kept[:MAX_STORED]


def main() -> int:
    now = dt.datetime.now(CST)
    existing = prune_old(load_existing(), now)
    existing_ids = {str(t.get("id", "")) for t in existing}
    existing_titles = {norm_title(str(t.get("source_title", "") or t.get("short", ""))) for t in existing}

    candidates, source_status = collect_candidates(existing_ids, existing_titles, now)
    ok_feeds = sum(1 for s in source_status if s.get("ok"))

    new_topics, ai_ok, provider = rewrite_with_ai(candidates)

    # 合并去重（新产出的放最前）
    final_list: list[dict[str, Any]] = []
    seen: set[str] = set()
    for t in new_topics + existing:
        tid = str(t.get("id", ""))
        if not tid or tid in seen:
            continue
        seen.add(tid)
        final_list.append(t)
    final_list = prune_old(final_list, now)

    output = {
        "updated_at": now.isoformat(timespec="seconds"),
        "ai_rewritten": ai_ok,
        "provider": provider,
        "total_feeds_ok": ok_feeds,
        "total_feeds": len(FEEDS),
        "new_today": len(new_topics),
        "source_status": source_status,
        "topics": final_list,
    }

    OUTPUT_PATH.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[DONE] Saved {OUTPUT_PATH}: {len(new_topics)} new, {len(final_list)} total, feeds ok {ok_feeds}/{len(FEEDS)}, provider={provider}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
