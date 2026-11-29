"""
내 리더 - 피드 수집기

feeds.yaml (+ 선택: feeds.opml) 에 있는 RSS/Atom 피드를 읽어
피드마다 최신 top_n 건만 골라 docs/data.json 으로 저장합니다.
- extra_urls: 한 피드를 여러 출처에서 모아 합치기 (같은 기사는 한 번만)
- 지난번까지 받은 기사와 합쳐서 유지 → 피드에서 기사가 빠져도 목록이 비지 않음
docs/index.html 이 이 파일을 읽어 3단 화면으로 보여줍니다.

실행:  python fetch.py
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from calendar import timegm
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import feedparser
import requests
import yaml

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "feeds.yaml"
OPML = ROOT / "feeds.opml"
OUT = ROOT / "docs" / "data.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; personal-rss-reader/1.0)",
    "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8",
}
TIMEOUT = 25


# ── 설정 읽기 ──────────────────────────────────────────────

def load_config() -> dict:
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    cfg.setdefault("top_n", 10)
    cfg.setdefault("summary_chars", 220)
    feeds = [f for f in (cfg.get("feeds") or []) if f and f.get("url")]

    # Feeder 등에서 내보낸 OPML이 있으면 합칩니다.
    # 이름이나 주소가 feeds.yaml 과 같으면 yaml 쪽을 우선합니다.
    if OPML.exists():
        names = {f.get("name", "").strip().lower() for f in feeds}
        urls = {f["url"].strip() for f in feeds}
        for f in read_opml(OPML):
            if f["url"] in urls or f["name"].strip().lower() in names:
                continue
            feeds.append(f)
            urls.add(f["url"])
            names.add(f["name"].strip().lower())

    cfg["feeds"] = feeds
    return cfg


def read_opml(path: Path) -> list[dict]:
    out = []
    try:
        tree = ET.parse(path)
    except ET.ParseError as e:
        print(f"[경고] feeds.opml 을 읽지 못했습니다: {e}", file=sys.stderr)
        return out
    for node in tree.iter("outline"):
        url = node.get("xmlUrl")
        if not url:
            continue
        out.append({
            "name": node.get("title") or node.get("text") or url,
            "url": url.strip(),
            "site": node.get("htmlUrl") or "",
        })
    return out


# ── 정리 도우미 ────────────────────────────────────────────

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    return WS_RE.sub(" ", text).strip()


def truncate(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def unwrap_link(link: str) -> str:
    """구글 알리미(google.com/url?...&url=진짜주소)·빙 뉴스(apiclick.aspx?...&url=진짜주소)
    링크를 원래 기사 주소로 풀어줍니다."""
    try:
        u = urlparse(link)
        host = u.netloc.lower()
        if (".google." in host or host.startswith("google.")) and u.path == "/url" \
                or host.endswith("bing.com") and "apiclick" in u.path:
            q = parse_qs(u.query)
            if q.get("url"):
                return q["url"][0]
    except Exception:
        pass
    return link


def entry_time(e) -> float | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        t = e.get(key)
        if t:
            return float(timegm(t))
    return None


def feed_id(name: str, url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]


def item_id(link: str, title: str) -> str:
    return hashlib.sha1((link or title).encode("utf-8")).hexdigest()[:16]


# ── 수집 ──────────────────────────────────────────────────

class _FeedLinkFinder(HTMLParser):
    """웹페이지 <head> 안의 <link rel="alternate" type="application/rss+xml"> 을 찾습니다."""

    TYPES = ("application/rss+xml", "application/atom+xml", "application/feed+json",
             "application/xml", "text/xml")

    def __init__(self):
        super().__init__()
        self.found: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        rel = a.get("rel", "").lower().split()
        typ = a.get("type", "").lower().strip()
        if "alternate" in rel and typ in self.TYPES and a.get("href"):
            self.found.append(a["href"].strip())


COMMON_PATHS = ("/feed", "/rss", "/rss.xml", "/feed.xml", "/atom.xml", "/index.xml")


def _get_feed(url: str):
    resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp, feedparser.parse(resp.content)


def _is_feed(parsed) -> bool:
    return bool(parsed.entries or parsed.version)


def discover_feed(page_url: str, resp) -> tuple[str, object] | None:
    """일반 웹페이지 주소가 들어오면 그 페이지가 알려주는 RSS 주소를 찾아 읽습니다."""
    candidates = []
    finder = _FeedLinkFinder()
    try:
        finder.feed(resp.text)
    except Exception:
        pass
    candidates += [urljoin(resp.url, h) for h in finder.found]
    root = "{0.scheme}://{0.netloc}".format(urlparse(resp.url))
    candidates += [root + p for p in COMMON_PATHS]

    seen = set()
    for c in candidates:
        if c in seen or c == page_url:
            continue
        seen.add(c)
        try:
            _, parsed = _get_feed(c)
        except Exception:
            continue
        if _is_feed(parsed) and parsed.entries:
            return c, parsed
    return None


def fix_time(ts: float | None, now: float) -> float | None:
    """시간대 표시 없이 한국 시간을 보내는 피드(예: AI타임스)는 9시간 미래로 계산됩니다.
    미래 시각이면 9시간을 빼 보고, 그래도 미래면 지금 시각으로 맞춥니다."""
    if ts is None or ts <= now + 600:
        return ts
    kst = ts - 9 * 3600
    return kst if kst <= now + 600 else now


def title_key(title: str) -> str:
    """같은 기사인지 비교하기 위한 제목 열쇠 (공백·기호 무시)."""
    return re.sub(r"[\W_]+", "", title.lower())[:60]


def strip_suffixes(title: str, suffixes: list[str]) -> str:
    for s in suffixes:
        if s and title.endswith(s):
            return title[: -len(s)].rstrip(" -|·")
    return title


def fetch_one(url: str, f: dict, summary_chars: int, now: float) -> tuple[str, dict, list[dict]]:
    resp, parsed = _get_feed(url)
    feed_url = url

    if not _is_feed(parsed):
        found = discover_feed(url, resp)
        if not found:
            raise ValueError("RSS를 찾지 못했습니다 (RSS가 없는 사이트이거나, 차단·오류 페이지를 돌려줬을 수 있음)")
        feed_url, parsed = found
        print(f"       ↳ 웹페이지에서 RSS 발견: {feed_url}")

    strip = f.get("strip_title") or []
    if isinstance(strip, str):
        strip = [strip]

    items = []
    for e in parsed.entries:
        title = clean_text(e.get("title")) or "(제목 없음)"
        title = strip_suffixes(title, strip)
        link = unwrap_link(e.get("link") or "")
        summary_raw = e.get("summary") or ""
        if not summary_raw and e.get("content"):
            summary_raw = e["content"][0].get("value", "")
        summary = clean_text(summary_raw)

        # 구글 뉴스처럼 제목 끝에 " - 언론사" 가 붙는 경우 떼어서 출처로 씁니다.
        source = ""
        src = e.get("source")
        if isinstance(src, dict) and src.get("title"):
            source = src["title"].strip()
            if title.endswith(" - " + source):
                title = title[: -len(" - " + source)].rstrip()
        # 요약이 제목을 그대로 반복할 뿐이면 비웁니다.
        if summary and (summary in title or title.startswith(summary[:30])):
            summary = ""

        ts = fix_time(entry_time(e), now)
        items.append({
            "id": item_id(link, title),
            "title": title,
            "link": link,
            "summary": truncate(summary, summary_chars),
            "source": source,
            "ts": int(ts) if ts else None,
        })

    return feed_url, parsed.feed, items


def is_redirect_link(link: str) -> bool:
    host = urlparse(link).netloc
    return host.endswith("news.google.com") or host.endswith("bing.com")


def merge_items(base: list[dict], incoming: list[dict], now: int) -> list[dict]:
    """같은 기사(제목 또는 링크가 같은 것)는 한 번만 남기고 합칩니다.
    날짜가 없는 기사는 처음 본 시각을 날짜로 씁니다."""
    by_key: dict[str, dict] = {}
    order: list[dict] = []
    for it in base:
        k = title_key(it["title"]) or it["link"]
        if k not in by_key:
            by_key[k] = it
            order.append(it)
    links = {it["link"]: it for it in order if it.get("link")}
    for it in incoming:
        k = title_key(it["title"]) or it["link"]
        old = by_key.get(k) or links.get(it.get("link"))
        if old:
            # 구글뉴스·빙 경유 링크보다 기사 원래 주소를 우선
            if is_redirect_link(old.get("link", "")) and it.get("link") and not is_redirect_link(it["link"]):
                old["link"] = it["link"]
            if not old.get("summary") and it.get("summary"):
                old["summary"] = it["summary"]
            if not old.get("ts") and it.get("ts"):
                old["ts"] = it["ts"]
            continue
        it = dict(it)
        it.setdefault("seen", now)
        if not it.get("ts"):
            it["ts"] = it["seen"]
        by_key[k] = it
        if it.get("link"):
            links[it["link"]] = it
        order.append(it)
    return order


def feed_urls(f: dict) -> list[str]:
    extra = f.get("extra_urls") or []
    if isinstance(extra, str):
        extra = [extra]
    return [f["url"]] + [u for u in extra if u]


def fetch_feed(f: dict, top_n: int, summary_chars: int, prev_items: list[dict]) -> dict:
    now = int(time.time())
    fresh: list[dict] = []
    errors: list[str] = []
    site = f.get("site", "")
    feed_url = f["url"]
    for i, url in enumerate(feed_urls(f)):
        try:
            got_url, meta, items = fetch_one(url, f, summary_chars, now)
        except Exception as ex:
            errors.append(f"{urlparse(url).netloc}: {type(ex).__name__}: {ex}"[:160])
            continue
        if i == 0:
            feed_url = got_url
            site = site or meta.get("link") or (url if got_url != url else "")
        fresh = merge_items(fresh, items, now)

    if len(errors) == len(feed_urls(f)):
        raise RuntimeError(" / ".join(errors))

    # 이번에 받은 기사 + 지난번까지 모아둔 기사를 합쳐 최신 top_n 건 유지
    # (구글 알리미처럼 피드에서 기사가 금방 빠지는 곳도 목록이 비지 않게)
    merged = merge_items(fresh, prev_items or [], now)
    merged.sort(key=lambda x: x.get("ts") or 0, reverse=True)
    return {
        "site": site,
        "feed_url": feed_url,
        "items": merged[:top_n],
        "warning": " / ".join(errors) or None,
        "fresh_count": len(fresh),
    }


def main() -> int:
    cfg = load_config()
    top_n, summary_chars = int(cfg["top_n"]), int(cfg["summary_chars"])

    previous = {}
    if OUT.exists():
        try:
            for pf in json.loads(OUT.read_text(encoding="utf-8")).get("feeds", []):
                previous[pf["id"]] = pf
        except Exception:
            pass

    now = int(time.time())
    result = []
    ok = 0
    for f in cfg["feeds"]:
        fid = feed_id(f.get("name", ""), f["url"])
        entry = {
            "id": fid,
            "name": f.get("name") or f["url"],
            "url": f["url"],
            "site": f.get("site", ""),
            "items": [],
            "error": None,
            "last_ok": None,
        }
        prev = previous.get(fid) or {}
        try:
            got = fetch_feed(f, top_n, summary_chars, prev.get("items", []))
            fresh = got.pop("fresh_count")
            entry.update(got)
            entry["last_ok"] = now
            ok += 1
            note = f" (일부 출처 실패: {got['warning']})" if got.get("warning") else ""
            print(f"[ok]   {entry['name']} — 이번에 {fresh}건 받음, 목록 {len(got['items'])}건{note}")
        except Exception as ex:  # 한 피드가 실패해도 나머지는 계속
            msg = f"{type(ex).__name__}: {ex}"[:200]
            entry["error"] = msg
            if prev:  # 직전에 받아둔 기사는 유지
                entry["items"] = prev.get("items", [])
                entry["last_ok"] = prev.get("last_ok")
                entry["site"] = entry["site"] or prev.get("site", "")
            print(f"[실패] {entry['name']} — {msg}", file=sys.stderr)
        result.append(entry)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps({"generated_at": now, "top_n": top_n, "feeds": result},
                   ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(f"\n{ok}/{len(result)}개 피드 갱신 → {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
