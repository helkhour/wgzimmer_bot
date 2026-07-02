#!/usr/bin/env python3
"""
WGZimmer Zurich room alert bot.

Searches wgzimmer.ch for rooms in Zurich Stadt, filters:
- rent <= MAX_RENT_CHF
- start date >= MIN_START_DATE
- transit time to Zurich HB <= MAX_COMMUTE_MINUTES
Then sends new matches to Telegram and remembers already-sent listings in SQLite.

Run once:
    python wgzimmer_bot.py --once

Run as a long-lived process with two checks per day:
    python wgzimmer_bot.py
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from typing import Iterable, Optional
from urllib.parse import urljoin

import requests
from apscheduler.schedulers.blocking import BlockingScheduler
from bs4 import BeautifulSoup
from dotenv import load_dotenv

BASE_URL = "https://www.wgzimmer.ch"
SEARCH_URL = "https://www.wgzimmer.ch/en/wgzimmer/search/mate/ch/zurich-stadt.html?wc_language=en"
TRANSPORT_API_URL = "https://transport.opendata.ch/v1/connections"
ZURICH_HB = "Zürich HB"

LOG = logging.getLogger("wgzimmer-bot")


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    telegram_chat_id: str
    min_start_date: dt.date
    max_rent_chf: int = 700
    max_commute_minutes: int = 20
    timezone: str = "Europe/Zurich"
    db_path: str = "seen_listings.sqlite3"
    check_hours: tuple[int, int] = (7, 19)
    check_minute: int = 30
    max_detail_pages: int = 120
    request_delay_seconds: float = 1.2
    user_agent: str = "Mozilla/5.0 (compatible; personal-wgzimmer-alert-bot/1.0; +https://wgzimmer.ch)"


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def load_config() -> Config:
    load_dotenv()
    missing = [
        key
        for key in ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
        if not os.getenv(key)
    ]
    if missing:
        raise SystemExit(
            "Missing environment variables: "
            + ", ".join(missing)
            + ". Copy .env.example to .env and fill them in."
        )

    min_start_raw = os.getenv("MIN_START_DATE", "2026-09-01")
    return Config(
        telegram_bot_token=os.environ["TELEGRAM_BOT_TOKEN"],
        telegram_chat_id=os.environ["TELEGRAM_CHAT_ID"],
        min_start_date=dt.date.fromisoformat(min_start_raw),
        max_rent_chf=int(os.getenv("MAX_RENT_CHF", "700")),
        max_commute_minutes=int(os.getenv("MAX_COMMUTE_MINUTES", "20")),
        timezone=os.getenv("TZ", "Europe/Zurich"),
        db_path=os.getenv("DB_PATH", "seen_listings.sqlite3"),
        check_hours=tuple(int(x) for x in os.getenv("CHECK_HOURS", "7,19").split(",")),
        check_minute=int(os.getenv("CHECK_MINUTE", "30")),
        max_detail_pages=int(os.getenv("MAX_DETAIL_PAGES", "120")),
        request_delay_seconds=float(os.getenv("REQUEST_DELAY_SECONDS", "1.2")),
        user_agent=os.getenv("USER_AGENT", "Mozilla/5.0 (compatible; personal-wgzimmer-alert-bot/1.0)"),
    )


@dataclass
class Listing:
    url: str
    title: str = "WGZimmer listing"
    rent_chf: Optional[int] = None
    start_date: Optional[dt.date] = None
    address: Optional[str] = None
    commute_minutes: Optional[int] = None
    snippet: str = ""

    @property
    def uid(self) -> str:
        # WGZimmer listing URLs contain stable UUIDs in /wglink/...; if not, use full URL.
        m = re.search(r"/wglink/(?:[a-z]{2}/)?([0-9a-fA-F-]{20,})/", self.url)
        return m.group(1) if m else self.url


def connect_db(cfg: Config) -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sent_alerts (
            uid TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def was_sent(conn: sqlite3.Connection, listing: Listing) -> bool:
    row = conn.execute("SELECT 1 FROM sent_alerts WHERE uid = ?", (listing.uid,)).fetchone()
    return row is not None


def mark_sent(conn: sqlite3.Connection, listing: Listing) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO sent_alerts(uid, url, sent_at, payload_json) VALUES (?, ?, ?, ?)",
        (
            listing.uid,
            listing.url,
            dt.datetime.now(dt.timezone.utc).isoformat(),
            json.dumps(dataclasses.asdict(listing), default=str, ensure_ascii=False),
        ),
    )
    conn.commit()


def make_session(cfg: Config) -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": cfg.user_agent,
            "Accept-Language": "en,de;q=0.9,fr;q=0.8",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
    )
    return s


def fetch(session: requests.Session, url: str) -> str:
    LOG.info("Fetching %s", url)
    response = session.get(url, timeout=25)
    response.raise_for_status()
    text = response.text
    lower = text.lower()
    if "recaptcha" in lower or "captcha" in lower:
        raise RuntimeError(
            "WGZimmer returned a CAPTCHA/reCAPTCHA page. This bot will not bypass it. "
            "Try again later or use WGZimmer's official app notifications."
        )
    return text


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


def soup_text(soup: BeautifulSoup) -> str:
    return "\n".join(clean_text(x) for x in soup.get_text("\n").splitlines() if clean_text(x))


def extract_listing_links(search_html: str) -> list[str]:
    soup = BeautifulSoup(search_html, "html.parser")
    links: set[str] = set()

    for a in soup.select("a[href]"):
        href = a.get("href", "")
        full = urljoin(BASE_URL, href)
        if is_probable_listing_url(full):
            links.add(full.split("#", 1)[0])

    # Fallback: regex in raw HTML/text. WGZimmer detail URLs often contain /wglink/...
    for match in re.finditer(r"https?://www\.wgzimmer\.ch/[^\"'\s<>]+", search_html):
        full = match.group(0)
        if is_probable_listing_url(full):
            links.add(full.split("#", 1)[0])

    return sorted(links)


def is_probable_listing_url(url: str) -> bool:
    if "wgzimmer.ch" not in url:
        return False
    if "/wglink/" in url and "zurich-stadt" in url:
        return True
    # Older/alternate listing URL format:
    if "/wgzimmer/search/mate/ch/zurich-stadt/" in url and url.endswith(".html"):
        return True
    return False


def parse_date(value: str) -> Optional[dt.date]:
    value = clean_text(value)
    # Accept 1.9.2026, 01/09/2026, 1-9-2026
    m = re.search(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\b", value)
    if not m:
        return None
    day, month, year = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if year < 100:
        year += 2000
    try:
        return dt.date(year, month, day)
    except ValueError:
        return None


def parse_int_money(value: str) -> Optional[int]:
    if not value:
        return None
    raw = re.sub(r"[^0-9]", "", value)
    if not raw:
        return None
    amount = int(raw)
    # Avoid accidental parsing of years/dates as prices.
    if 100 <= amount <= 10000:
        return amount
    return None


def parse_from_url(url: str) -> tuple[Optional[dt.date], Optional[int]]:
    # Example from search result: .../zurich-stadt/1-8-2026-800-zurich-stadt.html
    m = re.search(r"/(\d{1,2})-(\d{1,2})-(\d{4})-(\d{3,5})-zurich-stadt\.html", url)
    if not m:
        return None, None
    try:
        start = dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        start = None
    rent = parse_int_money(m.group(4))
    return start, rent


def extract_title(soup: BeautifulSoup, fallback: str) -> str:
    for selector in ["h1", "h2", "title"]:
        tag = soup.select_one(selector)
        if tag and clean_text(tag.get_text()):
            title = clean_text(tag.get_text())
            title = re.sub(r"\s+[-|].*$", "", title).strip()
            return title[:120]
    return fallback


def extract_rent(text: str) -> Optional[int]:
    patterns = [
        r"Rent\s*sFr\.?\s*([0-9'’`,.\s]+)",
        r"Rent\s*CHF\s*([0-9'’`,.\s]+)",
        r"(?:CHF|sFr\.?)\s*([0-9'’`,.\s]+)",
        r"([0-9'’`,.\s]+)\s*(?:CHF|sFr\.?)",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            amount = parse_int_money(m.group(1))
            if amount is not None:
                return amount
    return None


def extract_start_date(text: str) -> Optional[dt.date]:
    patterns = [
        r"Starting from\s*([0-9]{1,2}[./-][0-9]{1,2}[./-][0-9]{2,4})",
        r"Available from\s*([0-9]{1,2}[./-][0-9]{1,2}[./-][0-9]{2,4})",
        r"Start(?:ing)?\s*(?:day|date)?\s*:?\s*([0-9]{1,2}[./-][0-9]{1,2}[./-][0-9]{2,4})",
        r"From\s*([0-9]{1,2}[./-][0-9]{1,2}[./-][0-9]{2,4})",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            parsed = parse_date(m.group(1))
            if parsed:
                return parsed
    return None


def extract_address(soup: BeautifulSoup, text: str) -> Optional[str]:
    # 1) Structured markup, if present.
    for attr in ["streetAddress", "addressLocality", "address"]:
        tag = soup.find(attrs={"itemprop": attr})
        if tag and clean_text(tag.get_text()):
            candidate = clean_text(tag.get_text())
            if "zürich" in candidate.lower() or "zurich" in candidate.lower() or re.search(r"\b80\d{2}\b", candidate):
                return normalize_zurich_address(candidate)

    # 2) Lines with Swiss ZIP code or Zurich district, often enough for transit routing.
    lines = [clean_text(line) for line in text.splitlines() if clean_text(line)]
    for i, line in enumerate(lines):
        joined = " ".join(lines[i : i + 3])
        if re.search(r"\b80\d{2}\b", joined) and re.search(r"z[uü]rich", joined, re.IGNORECASE):
            return normalize_zurich_address(joined)

    # 3) Look around the Address section.
    for i, line in enumerate(lines):
        if line.lower() == "address":
            block = " ".join(lines[i + 1 : i + 8])
            if "Zurich" in block or "Zürich" in block or "City" in block:
                # This may be only "State Zurich (City)"; still not enough to route accurately.
                if re.search(r"\b80\d{2}\b", block) or re.search(r"strasse|weg|platz|gasse|allee|ring", block, re.IGNORECASE):
                    return normalize_zurich_address(block)

    # 4) Last resort: known Zurich district from text is too vague; return None.
    return None


def normalize_zurich_address(address: str) -> str:
    address = clean_text(address)
    if "switzerland" not in address.lower() and "schweiz" not in address.lower():
        address += ", Switzerland"
    return address


def parse_listing_detail(url: str, detail_html: str) -> Listing:
    soup = BeautifulSoup(detail_html, "html.parser")
    text = soup_text(soup)
    start_from_url, rent_from_url = parse_from_url(url)

    title = extract_title(soup, "WGZimmer listing")
    rent = extract_rent(text) or rent_from_url
    start_date = extract_start_date(text) or start_from_url
    address = extract_address(soup, text)

    snippet = " ".join(text.split())[:280]
    return Listing(
        url=url,
        title=title,
        rent_chf=rent,
        start_date=start_date,
        address=address,
        snippet=snippet,
    )


def parse_swiss_duration(duration: str) -> Optional[int]:
    """
    transport.opendata.ch duration format example: 00d00:43:00.
    Returns duration in minutes.
    """
    if not duration:
        return None

    match = re.match(r"(?P<days>\d+)d(?P<hours>\d+):(?P<minutes>\d+):(?P<seconds>\d+)", duration)
    if not match:
        return None

    days = int(match.group("days"))
    hours = int(match.group("hours"))
    minutes = int(match.group("minutes"))

    return days * 24 * 60 + hours * 60 + minutes


def get_commute_minutes_to_zurich_hb(origin_address: str) -> Optional[int]:
    """Use transport.opendata.ch transit duration. Returns minutes or None."""
    params = {
        "from": origin_address,
        "to": ZURICH_HB,
        "limit": 1,
    }
    try:
        r = requests.get(TRANSPORT_API_URL, params=params, timeout=20)
        r.raise_for_status()
        data = r.json()
    except requests.RequestException as exc:
        LOG.warning("Swiss public transport API failed for %s: %s", origin_address, exc)
        return None

    connections = data.get("connections") or []
    if not connections:
        return None
    duration = connections[0].get("duration")
    return parse_swiss_duration(duration)


def passes_static_filters(listing: Listing, cfg: Config) -> bool:
    if listing.rent_chf is None or listing.rent_chf > cfg.max_rent_chf:
        return False
    if listing.start_date is None or listing.start_date < cfg.min_start_date:
        return False
    # The search URL is already Zurich Stadt, but keep a sanity check.
    if "zurich-stadt" not in listing.url and listing.address:
        low = listing.address.lower()
        if not ("zürich" in low or "zurich" in low):
            return False
    return True


def format_listing_message(listing: Listing, cfg: Config) -> str:
    start = listing.start_date.isoformat() if listing.start_date else "unknown"
    address = listing.address or "address not found"
    commute = f"{listing.commute_minutes} min to Zürich HB" if listing.commute_minutes is not None else "commute unknown"
    return (
        "🏠 New WGZimmer match\n\n"
        f"<b>{html.escape(listing.title)}</b>\n"
        f"Rent: <b>{listing.rent_chf} CHF</b> / month\n"
        f"Start: <b>{start}</b>\n"
        f"Commute: <b>{commute}</b>\n"
        f"Address: {html.escape(address)}\n\n"
        f"{html.escape(listing.snippet[:220])}…\n\n"
        f"{html.escape(listing.url)}"
    )


def send_telegram(cfg: Config, text: str) -> None:
    endpoint = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage"
    payload = {
        "chat_id": cfg.telegram_chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    r = requests.post(endpoint, data=payload, timeout=20)
    r.raise_for_status()


def scrape_and_alert(cfg: Config) -> int:
    session = make_session(cfg)
    conn = connect_db(cfg)
    search_html = fetch(session, SEARCH_URL)
    links = extract_listing_links(search_html)
    LOG.info("Found %d candidate links", len(links))

    sent_count = 0
    checked = 0
    for url in links[: cfg.max_detail_pages]:
        # Fast prefilter from URL where possible.
        start_hint, rent_hint = parse_from_url(url)
        if rent_hint is not None and rent_hint > cfg.max_rent_chf:
            continue
        if start_hint is not None and start_hint < cfg.min_start_date:
            continue

        time.sleep(cfg.request_delay_seconds)
        try:
            detail_html = fetch(session, url)
            listing = parse_listing_detail(url, detail_html)
        except Exception as exc:  # keep one bad listing from killing the run
            LOG.warning("Skipping %s because parsing/fetching failed: %s", url, exc)
            continue

        checked += 1
        if not passes_static_filters(listing, cfg):
            continue
        if was_sent(conn, listing):
            continue

        if not listing.address:
            LOG.info("Candidate matches price/date but no address found: %s", listing.url)
            continue

        listing.commute_minutes = get_commute_minutes_to_zurich_hb(listing.address)
        if listing.commute_minutes is None:
            LOG.info("Candidate matches price/date but commute could not be verified: %s", listing.url)
            continue
        if listing.commute_minutes > cfg.max_commute_minutes:
            continue

        message = format_listing_message(listing, cfg)
        send_telegram(cfg, message)
        mark_sent(conn, listing)
        sent_count += 1
        LOG.info("Sent alert: %s", listing.url)

    LOG.info("Run complete: checked %d detail pages, sent %d alerts", checked, sent_count)
    return sent_count


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Run one check and exit")
    parser.add_argument("--debug", action="store_true", help="Verbose logs")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    cfg = load_config()

    if args.once:
        scrape_and_alert(cfg)
        return 0

    scheduler = BlockingScheduler(timezone=cfg.timezone)
    for hour in cfg.check_hours:
        scheduler.add_job(
            scrape_and_alert,
            "cron",
            args=[cfg],
            hour=hour,
            minute=cfg.check_minute,
            max_instances=1,
            coalesce=True,
        )
    LOG.info(
        "Bot started. It will check at %s:%02d %s every day.",
        ",".join(str(h) for h in cfg.check_hours),
        cfg.check_minute,
        cfg.timezone,
    )
    scheduler.start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
