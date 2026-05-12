#!/usr/bin/env python3
"""
Vinted Notification Monitor
---------------------------

Polls the (unofficial) Vinted catalog API for one or more saved searches,
deduplicates results against a local SQLite database, and pushes a
notification to the user's phone via Pushover whenever a new matching
item is detected.

Designed to be triggered on a schedule (launchd, cron, or systemd timer).
On each run it:

  1. Loads config.json (search definitions + Pushover credentials).
  2. Bootstraps a Vinted session by hitting the homepage so the
     `_vinted_fr_session` / `access_token_web` cookie is set.
  3. For each search:
       - calls /api/v2/catalog/items with search_text + price_to
       - filters results client-side by allowed_conditions
       - inserts new item ids into SQLite (table: seen_items)
       - for each genuinely new item, sends a Pushover push
  4. Logs everything to vinted_monitor.log next to this script.

Designed to fail soft: any exception is logged and the script exits
non-zero, but never raises out to the scheduler.

Usage:
    python3 vinted_monitor.py             # normal run
    python3 vinted_monitor.py --dry-run   # fetch + filter, but skip Pushover
    python3 vinted_monitor.py --reset     # wipe the seen_items table

Requires: requests
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlencode

import requests


SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
DB_PATH = SCRIPT_DIR / "vinted_monitor.db"
LOG_PATH = SCRIPT_DIR / "vinted_monitor.log"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging() -> logging.Logger:
    logger = logging.getLogger("vinted_monitor")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


log = setup_logging()


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise SystemExit(f"Missing config file: {CONFIG_PATH}")
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    # Light validation
    if "searches" not in cfg or not cfg["searches"]:
        raise SystemExit("config.json must define at least one search under 'searches'")
    cfg.setdefault("vinted", {})
    cfg["vinted"].setdefault("domain", "www.vinted.fr")
    cfg["vinted"].setdefault("currency", "EUR")
    cfg.setdefault("polling", {})
    cfg["polling"].setdefault("per_page", 30)
    cfg["polling"].setdefault("request_timeout_seconds", 20)
    return cfg


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------

def open_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_items (
            item_id      TEXT NOT NULL,
            search_name  TEXT NOT NULL,
            title        TEXT,
            price_amount REAL,
            price_curr   TEXT,
            condition    TEXT,
            url          TEXT,
            seen_at      TEXT NOT NULL,
            PRIMARY KEY (item_id, search_name)
        )
        """
    )
    conn.commit()
    return conn


def reset_db() -> None:
    if DB_PATH.exists():
        DB_PATH.unlink()
    log.info("Reset: deleted %s", DB_PATH)


def already_seen(conn: sqlite3.Connection, item_id: str, search_name: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM seen_items WHERE item_id = ? AND search_name = ?",
        (item_id, search_name),
    )
    return cur.fetchone() is not None


def mark_seen(conn: sqlite3.Connection, item: dict[str, Any], search_name: str) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO seen_items
        (item_id, search_name, title, price_amount, price_curr, condition, url, seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(item["id"]),
            search_name,
            item.get("title"),
            item.get("price_amount"),
            item.get("price_currency"),
            item.get("condition"),
            item.get("url"),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Vinted client
# ---------------------------------------------------------------------------

class VintedClient:
    """Thin client around Vinted's unofficial JSON API."""

    def __init__(self, domain: str, timeout: int = 20):
        self.domain = domain
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9,fr;q=0.8",
                "Referer": f"https://{domain}/",
            }
        )

    def bootstrap(self) -> None:
        """Hit the homepage so Vinted sets the session cookie."""
        url = f"https://{self.domain}/"
        r = self.session.get(url, timeout=self.timeout)
        r.raise_for_status()
        if not any(c.name.startswith(("_vinted_", "access_token_web", "v_udt")) for c in self.session.cookies):
            log.warning("No Vinted session cookie set after homepage hit; API calls may fail")

    def search(
        self,
        query: str,
        max_price: float | None,
        min_price: float | None,
        currency: str,
        per_page: int,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "search_text": query,
            "currency": currency,
            "order": "newest_first",
            "per_page": per_page,
            "page": 1,
        }
        if max_price is not None:
            params["price_to"] = max_price
        if min_price is not None and min_price > 0:
            params["price_from"] = min_price

        url = f"https://{self.domain}/api/v2/catalog/items?{urlencode(params)}"
        r = self.session.get(url, timeout=self.timeout)
        if r.status_code == 401 or r.status_code == 403:
            # Session may have expired mid-run. Re-bootstrap and retry once.
            log.info("Got %s, re-bootstrapping session and retrying", r.status_code)
            self.bootstrap()
            r = self.session.get(url, timeout=self.timeout)
        r.raise_for_status()
        data = r.json()
        return data.get("items", [])


def normalize_item(raw: dict[str, Any], domain: str) -> dict[str, Any]:
    """Pull out the fields we actually care about from a Vinted item payload."""
    # Price can come as nested object {amount: "12.5", currency_code: "EUR"} or flat.
    price = raw.get("price")
    price_amount: float | None = None
    price_currency: str | None = None
    if isinstance(price, dict):
        try:
            price_amount = float(price.get("amount")) if price.get("amount") is not None else None
        except (TypeError, ValueError):
            price_amount = None
        price_currency = price.get("currency_code")
    elif isinstance(price, (int, float, str)):
        try:
            price_amount = float(price)
        except (TypeError, ValueError):
            price_amount = None
        price_currency = raw.get("currency")

    # Condition / status — Vinted exposes this as `status` (translated string).
    condition = raw.get("status") or raw.get("condition") or ""

    # URL — sometimes "url" is present; otherwise build from id + slug.
    url = raw.get("url")
    if not url:
        item_id = raw.get("id")
        slug = raw.get("slug") or ""
        if item_id:
            url = f"https://{domain}/items/{item_id}-{slug}".rstrip("-")

    return {
        "id": raw.get("id"),
        "title": raw.get("title") or "(no title)",
        "price_amount": price_amount,
        "price_currency": price_currency,
        "condition": condition,
        "url": url,
        "brand": raw.get("brand_title") or (raw.get("brand") or {}).get("title") if isinstance(raw.get("brand"), dict) else raw.get("brand_title"),
        "size": raw.get("size_title"),
    }


def passes_filters(item: dict[str, Any], allowed_conditions: Iterable[str], max_price: float | None) -> bool:
    if max_price is not None and item.get("price_amount") is not None:
        if item["price_amount"] > max_price:
            return False
    if allowed_conditions:
        cond = (item.get("condition") or "").strip().lower()
        allowed = {c.strip().lower() for c in allowed_conditions}
        if cond and cond not in allowed:
            return False
        # If condition is empty we let it through rather than drop silently;
        # Vinted occasionally omits status on freshly listed items.
    return True


# ---------------------------------------------------------------------------
# Notifiers
# ---------------------------------------------------------------------------

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"


def send_pushover(user_key: str, app_token: str, title: str, message: str, url: str | None) -> bool:
    if not user_key or "REPLACE_WITH" in user_key or not app_token or "REPLACE_WITH" in app_token:
        log.warning("Pushover credentials not configured; skipping notification")
        return False
    payload = {
        "token": app_token,
        "user": user_key,
        "title": title[:250],
        "message": message[:1000],
    }
    if url:
        payload["url"] = url
        payload["url_title"] = "Open on Vinted"
    try:
        r = requests.post(PUSHOVER_URL, data=payload, timeout=15)
        if r.status_code != 200:
            log.error("Pushover error %s: %s", r.status_code, r.text[:300])
            return False
        return True
    except requests.RequestException as e:
        log.error("Pushover request failed: %s", e)
        return False


def send_ntfy(server: str, topic: str, title: str, message: str, url: str | None) -> bool:
    if not topic or "REPLACE_WITH" in topic:
        log.warning("ntfy topic not configured; skipping notification")
        return False
    server = (server or "https://ntfy.sh").rstrip("/")
    endpoint = f"{server}/{topic}"
    headers = {
        "Title": title[:250].encode("utf-8").decode("latin-1", errors="ignore"),
        "Priority": "default",
        "Tags": "shopping_bags",
    }
    if url:
        headers["Click"] = url
        headers["Actions"] = f"view, Open on Vinted, {url}, clear=true"
    try:
        r = requests.post(
            endpoint,
            data=message.encode("utf-8"),
            headers=headers,
            timeout=15,
        )
        if r.status_code >= 300:
            log.error("ntfy error %s: %s", r.status_code, r.text[:300])
            return False
        return True
    except requests.RequestException as e:
        log.error("ntfy request failed: %s", e)
        return False


def send_notification(notifier_cfg: dict[str, Any], title: str, message: str, url: str | None) -> bool:
    kind = (notifier_cfg.get("type") or "ntfy").lower()
    if kind == "ntfy":
        ncfg = notifier_cfg.get("ntfy") or {}
        return send_ntfy(
            server=ncfg.get("server") or "https://ntfy.sh",
            topic=ncfg.get("topic") or "",
            title=title,
            message=message,
            url=url,
        )
    if kind == "pushover":
        pcfg = notifier_cfg.get("pushover") or {}
        return send_pushover(
            user_key=pcfg.get("user_key") or "",
            app_token=pcfg.get("app_token") or "",
            title=title,
            message=message,
            url=url,
        )
    log.error("Unknown notifier type %r — supported: ntfy, pushover", kind)
    return False


def format_notification(item: dict[str, Any], search_name: str) -> tuple[str, str]:
    price = item.get("price_amount")
    curr = item.get("price_currency") or ""
    price_str = f"{price:.2f} {curr}".strip() if price is not None else "?"
    cond = item.get("condition") or "—"
    brand = item.get("brand") or ""
    title = item["title"]
    push_title = f"Vinted: {title[:80]}"
    body_lines = [
        f"{title}",
        f"Price: {price_str}",
        f"Condition: {cond}",
    ]
    if brand:
        body_lines.append(f"Brand: {brand}")
    body_lines.append(f"Search: {search_name}")
    return push_title, "\n".join(body_lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(dry_run: bool = False) -> int:
    cfg = load_config()
    domain = cfg["vinted"]["domain"]
    currency = cfg["vinted"]["currency"]
    per_page = int(cfg["polling"]["per_page"])
    timeout = int(cfg["polling"]["request_timeout_seconds"])

    # Notifier config — supports both legacy top-level "pushover" key and new "notifier" block.
    notifier_cfg = cfg.get("notifier")
    if notifier_cfg is None:
        # Backward compatibility: older config.json had a top-level "pushover" key.
        notifier_cfg = {"type": "pushover", "pushover": cfg.get("pushover", {})}

    client = VintedClient(domain=domain, timeout=timeout)
    try:
        client.bootstrap()
    except requests.RequestException as e:
        log.error("Failed to bootstrap Vinted session: %s", e)
        return 2

    conn = open_db()
    total_new = 0
    is_first_run_per_search: dict[str, bool] = {}

    # Detect first-run-per-search so we don't blast 30 notifications on first launch.
    for search in cfg["searches"]:
        cur = conn.execute(
            "SELECT COUNT(*) FROM seen_items WHERE search_name = ?",
            (search["name"],),
        )
        is_first_run_per_search[search["name"]] = cur.fetchone()[0] == 0

    for search in cfg["searches"]:
        name = search["name"]
        query = search["query"]
        max_price = search.get("max_price")
        min_price = search.get("min_price")
        allowed = search.get("allowed_conditions") or []
        first_run = is_first_run_per_search[name]

        log.info(
            "Search %r: query=%r max_price=%s conditions=%s first_run=%s",
            name, query, max_price, allowed, first_run,
        )

        try:
            raw_items = client.search(
                query=query,
                max_price=max_price,
                min_price=min_price,
                currency=currency,
                per_page=per_page,
            )
        except requests.RequestException as e:
            log.error("Search %r failed: %s", name, e)
            continue
        except ValueError as e:
            log.error("Search %r returned invalid JSON: %s", name, e)
            continue

        log.info("Search %r: %d raw results", name, len(raw_items))

        new_count = 0
        for raw in raw_items:
            item = normalize_item(raw, domain)
            if not item.get("id"):
                continue
            item_id = str(item["id"])

            if already_seen(conn, item_id, name):
                continue

            if not passes_filters(item, allowed, max_price):
                # Still mark as seen so we don't re-evaluate it forever.
                mark_seen(conn, item, name)
                continue

            mark_seen(conn, item, name)
            new_count += 1

            if first_run:
                # First time we see this search — backfill silently.
                continue

            title, body = format_notification(item, name)
            if dry_run:
                log.info("[DRY-RUN] Would push: %s | %s | %s", title, item.get("url"), body.replace("\n", " · "))
            else:
                ok = send_notification(notifier_cfg, title, body, item.get("url"))
                if ok:
                    log.info("Pushed new item %s: %s", item_id, item["title"])
                else:
                    log.warning("Failed to push new item %s: %s", item_id, item["title"])

        log.info("Search %r: %d new items%s", name, new_count, " (silent backfill)" if first_run else "")
        total_new += new_count

        # Be gentle between searches.
        time.sleep(1)

    log.info("Run finished: %d new items across %d searches", total_new, len(cfg["searches"]))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Vinted notification monitor")
    parser.add_argument("--dry-run", action="store_true", help="Skip Pushover; log what would be sent")
    parser.add_argument("--reset", action="store_true", help="Delete the local seen_items DB before running")
    args = parser.parse_args()

    if args.reset:
        reset_db()

    try:
        rc = run(dry_run=args.dry_run)
    except SystemExit:
        raise
    except Exception as e:
        log.exception("Unhandled error: %s", e)
        rc = 3
    sys.exit(rc)


if __name__ == "__main__":
    main()
