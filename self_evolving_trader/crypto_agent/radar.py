"""Event & news radar: a risk shield, not a crystal ball.

Two inputs, both optional and both standard-library only:

* **Scheduled events** - the weekly economic calendar (Fed decisions, CPI,
  payrolls...). New entries are refused from ``radar_pre_minutes`` before a
  high-impact event until ``radar_post_minutes`` after it, because those
  minutes are when price gaps through stops.
* **Live headlines** - crypto RSS feeds scored by a small text model trained
  on what actually happened to price after past headlines
  (``research``/Kaggle ``train_news.py``). A high score means "a large move is
  more likely than usual", with no opinion on direction, so the radar only
  shrinks position size or stands aside. It never opens a trade.

Everything is fail-open with a log line: a radar that cannot reach its feeds
must not freeze the agent, and the dashboard shows when it is blind.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import math
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

log = logging.getLogger(__name__)

CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FEEDS = {
    "coindesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "cointelegraph": "https://cointelegraph.com/rss",
    "decrypt": "https://decrypt.co/feed",
    "theblock": "https://www.theblock.co/rss.xml",
}
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) self-evolving-trader/1.0"
STATE_KEY = "radar.state"


def _http_get(url: str, timeout: float = 15.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
    return data.decode(charset, errors="replace")


# ---------------------------------------------------------------- calendar
@dataclass
class Event:
    ts: int  # epoch ms, UTC
    title: str
    country: str
    impact: str


def parse_calendar(text: str) -> List[Event]:
    out: List[Event] = []
    try:
        rows = json.loads(text)
    except (ValueError, TypeError):
        return out
    for r in rows if isinstance(rows, list) else []:
        try:
            dt = datetime.fromisoformat(str(r["date"]).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            out.append(Event(int(dt.timestamp() * 1000), str(r.get("title", "")),
                             str(r.get("country", "")), str(r.get("impact", ""))))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def event_block(events: Sequence[Event], now_ms: int, pre_min: float, post_min: float,
                countries: Sequence[str], impact: str = "High") -> Optional[Event]:
    """The high-impact event whose no-entry window contains ``now``, if any."""
    for e in events:
        if e.impact != impact or (countries and e.country not in countries):
            continue
        if e.ts - pre_min * 60_000 <= now_ms <= e.ts + post_min * 60_000:
            return e
    return None


# ---------------------------------------------------------------- headlines
_TAG = re.compile(r"<[^>]*>")


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _text(el, *names) -> str:
    for n in names:
        for c in el:
            if _local(c.tag) == n:
                t = "".join(c.itertext()).strip()
                if t:
                    return t
    return ""


def _when(raw: str) -> Optional[int]:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def parse_feed(xml_text: str, source: str) -> List[Dict[str, Any]]:
    """RSS 2.0 / Atom -> [{id, source, title, ts}]. Never raises."""
    try:
        if re.search(r"<!ENTITY", xml_text or "", re.I):  # entity-expansion guard
            return []
        root = ET.fromstring((xml_text or "").strip().lstrip("﻿"))
    except ET.ParseError:
        return []
    out = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        title = html.unescape(_TAG.sub(" ", _text(el, "title"))).strip()
        title = re.sub(r"\s+", " ", title)
        if not title:
            continue
        ts = _when(_text(el, "pubdate", "published", "updated", "date"))
        out.append({"id": hashlib.sha1(title.lower().encode()).hexdigest()[:16],  # syndicated = same
                    "source": source, "title": title, "ts": ts})
    return out


class NewsScorer:
    """Pure-Python TF-IDF + logistic regression, matching sklearn's
    TfidfVectorizer(lowercase, token_pattern, ngram 1-2, sublinear_tf, l2)."""

    def __init__(self, spec: Dict[str, Any]) -> None:
        if spec.get("kind") != "tfidf_lr":
            raise ValueError("unsupported news model")
        self.spec = spec
        self.pattern = re.compile(spec["token_pattern"])
        self.lo, self.hi = spec["ngram"]
        self.terms = spec["terms"]  # term -> [idf, coef]
        self.intercept = float(spec["intercept"])
        self.block_logit = float(spec.get("block_logit", 99.0))
        self.caution_logit = float(spec.get("caution_logit", 99.0))

    @classmethod
    def load(cls, path: "str | Path") -> "NewsScorer":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def logit(self, text: str) -> float:
        toks = self.pattern.findall(text.lower())
        grams: Dict[str, int] = {}
        for n in range(self.lo, self.hi + 1):
            for i in range(len(toks) - n + 1):
                g = " ".join(toks[i:i + n])
                grams[g] = grams.get(g, 0) + 1
        weights = {}
        for g, c in grams.items():
            if g in self.terms:
                tf = 1.0 + math.log(c) if self.spec.get("sublinear_tf", True) else float(c)
                weights[g] = tf * self.terms[g][0]
        norm = math.sqrt(sum(w * w for w in weights.values())) or 1.0
        return self.intercept + sum(w / norm * self.terms[g][1] for g, w in weights.items())


# ---------------------------------------------------------------- the radar
@dataclass
class RadarView:
    block: Optional[str] = None       # reason entries are refused right now
    size_mult: float = 1.0            # < 1 shrinks new positions
    events: List[Dict[str, Any]] = field(default_factory=list)
    headlines: List[Dict[str, Any]] = field(default_factory=list)
    blind: List[str] = field(default_factory=list)  # feeds that failed


class Radar:
    def __init__(self, cfg, store=None, fetch: Callable[[str], str] = _http_get) -> None:
        self.cfg = cfg
        self.store = store
        self.fetch = fetch
        self.scorer: Optional[NewsScorer] = None
        path = getattr(cfg, "news_model_path", "") or ""
        if path:
            if not Path(path).exists():
                raise FileNotFoundError(f"news_model_path does not exist: {path}")
            self.scorer = NewsScorer.load(path)
        saved = (store.get_state(STATE_KEY) if store else None) or {}
        self.events: List[Event] = [Event(**e) for e in saved.get("events", [])]
        self.headlines: List[Dict[str, Any]] = saved.get("headlines", [])
        self.last_calendar = float(saved.get("last_calendar", 0))
        self.last_news = float(saved.get("last_news", 0))
        self.blind: List[str] = []

    def _save(self) -> None:
        if self.store:
            self.store.set_state(STATE_KEY, {
                "events": [e.__dict__ for e in self.events][-300:],
                "headlines": self.headlines[-200:],
                "last_calendar": self.last_calendar, "last_news": self.last_news})

    def refresh(self, now: Optional[float] = None) -> None:
        now = now if now is not None else time.time()
        changed = False
        if now - self.last_calendar > 6 * 3600:
            try:
                events = parse_calendar(self.fetch(CALENDAR_URL))
                if events:
                    self.events = events
                self.last_calendar = now
                changed = True
            except Exception as exc:  # fail open, but say so
                self.blind.append(f"calendar: {exc}")
                log.warning("radar: calendar unavailable: %s", exc)
        if self.scorer and now - self.last_news > 300:
            seen = {h["id"] for h in self.headlines}
            self.blind = [b for b in self.blind if b.startswith("calendar")]
            for source, url in FEEDS.items():
                try:
                    items = parse_feed(self.fetch(url), source)
                except Exception as exc:
                    self.blind.append(f"{source}: {exc}")
                    continue
                for it in items:
                    if it["id"] in seen:
                        continue
                    it["logit"] = round(self.scorer.logit(it["title"]), 4)
                    it["seen_at"] = int(now * 1000)
                    self.headlines.append(it)
                    seen.add(it["id"])
            self.last_news = now
            changed = True
        if changed:
            self._save()

    def assess(self, now_ms: Optional[int] = None) -> RadarView:
        now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        cfg = self.cfg
        countries = [c.strip() for c in str(getattr(cfg, "radar_countries", "USD")).split(",") if c.strip()]
        view = RadarView(blind=list(self.blind))
        upcoming = [e for e in self.events if e.impact == "High" and e.ts >= now_ms - 3 * 3600_000
                    and (not countries or e.country in countries)]
        view.events = [e.__dict__ for e in sorted(upcoming, key=lambda e: e.ts)[:8]]
        ev = event_block(self.events, now_ms, cfg.radar_pre_minutes, cfg.radar_post_minutes, countries)
        if ev:
            view.block = f"{ev.country} {ev.title} at {time.strftime('%H:%M UTC', time.gmtime(ev.ts / 1000))}"
        if self.scorer:
            window = cfg.radar_news_window_minutes * 60_000
            recent = [h for h in self.headlines
                      if now_ms - window <= (h.get("ts") or h.get("seen_at", 0)) <= now_ms + 60_000]
            recent.sort(key=lambda h: -h["logit"])
            view.headlines = recent[:8]
            top = recent[0]["logit"] if recent else -99.0
            if top >= self.scorer.block_logit and not view.block:
                view.block = f"headline risk: {recent[0]['title'][:90]}"
            elif top >= self.scorer.caution_logit:
                view.size_mult = 0.5
        return view
