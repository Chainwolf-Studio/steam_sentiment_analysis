#!/usr/bin/env python3
"""Enrich ONLY positively screened entries from the supplied research snapshot.

No Steam API key. Does not crawl external websites or social profiles.
Social-link absence means not found on the successfully checked Steam sources.
"""
import argparse
import base64
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import gzip
import hashlib
from html import unescape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import signal
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from marketing_rules import VERSION, classify

PLATFORMS = ("instagram", "tiktok", "x", "discord", "bluesky")
STOP = threading.Event()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def unwrap_url(value):
    value = unescape(str(value or "")).strip()
    for _ in range(4):
        p = urllib.parse.urlsplit(value)
        if p.hostname in ("steamcommunity.com", "www.steamcommunity.com") and p.path.startswith("/linkfilter"):
            query = urllib.parse.parse_qs(p.query)
            value = next(iter(query.get("u", query.get("url", [""]))), "")
        else:
            break
    p = urllib.parse.urlsplit(value)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        return ""
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path, p.query, ""))


def platform_of(url):
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower().removeprefix("www.")
    path = p.path.strip("/")
    if host == "instagram.com" and path and not path.startswith(("p/", "reel/", "explore/")):
        return "instagram"
    if host in ("tiktok.com", "m.tiktok.com") and path.startswith("@"):
        return "tiktok"
    if host in ("x.com", "twitter.com", "mobile.twitter.com") and path and not path.startswith(
            ("intent/", "share", "search", "hashtag/", "i/")) and "/status/" not in path:
        return "x"
    if host == "discord.gg" and path or host in ("discord.com", "discordapp.com") and path.startswith("invite/"):
        return "discord"
    if host == "bsky.app" and path.startswith("profile/"):
        return "bluesky"
    return None


class GameLinks(HTMLParser):
    """Restrict full-page parsing to game details and description, excluding Steam footer."""
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self, *, force=False):
        super().__init__(convert_charrefs=True)
        self.force, self.stack, self.current, self.links = force, [], None, []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        scope = self.force or "linkbar" in attrs.get("class", "").split() or any(
            a.get("id") in ("game_area_description", "aboutThisGame", "app_social_links")
            or "details_block" in a.get("class", "").split() for _, a in self.stack)
        if tag == "a" and scope:
            self.current = [unwrap_url(attrs.get("href")), ""]
        if tag not in self.VOID:
            self.stack.append((tag, attrs))

    def handle_data(self, data):
        if self.current is not None:
            self.current[1] += data

    def handle_endtag(self, tag):
        if tag == "a" and self.current is not None:
            if self.current[0]:
                self.links.append(tuple(self.current))
            self.current = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def extract_links(page, data):
    found, evidence = defaultdict(set), []
    sources = [("steam_store_page", page, False),
               ("steam_appdetails_description", data.get("detailed_description", ""), True)]
    website = unwrap_url(data.get("website"))
    if website:
        found["website"].add(website)
        evidence.append({"platform": "website", "url": website, "source": "steam_appdetails_website"})
    for source, html, force in sources:
        parser = GameLinks(force=force)
        parser.feed(html or "")
        for url, label in parser.links:
            kind = platform_of(url)
            if not kind and re.search(r"\b(?:visit\s+(?:the\s+)?website|official\s+website)\b", label, re.I):
                host = urllib.parse.urlsplit(url).hostname or ""
                if not (host == "steampowered.com" or host.endswith(".steampowered.com") or host.endswith("steamcommunity.com")):
                    kind = "website"
            if kind:
                found[kind].add(url)
                evidence.append({"platform": kind, "url": url, "source": source})
    return {p: sorted(found[p]) for p in ("website",) + PLATFORMS}, evidence


def parse_followers(xml):
    root = ET.fromstring(xml)
    if root.tag != "memberList":
        raise ValueError("invalid_member_list")
    # The root count is the group-list total; the details count may use a stale cache.
    count, details = root.findtext("memberCount"), root.findtext("groupDetails/memberCount")
    if count is None or not count.strip().isdigit():
        raise ValueError("missing_member_count")
    return {"steam_followers": int(count), "steam_followers_details_count": int(details) if details and details.strip().isdigit() else None,
            "steam_followers_count_disagreement": int(details) != int(count) if details and details.strip().isdigit() else None,
            "steam_group_id": root.findtext("groupID64")}


class Client:
    def __init__(self, community_delay=4.0):
        self.lock, self.next_request = threading.Lock(), {}
        self.community_delay = community_delay

    def get(self, url, *, route, delay, as_json=False):
        last_error = "unknown"
        for attempt in range(3):
            with self.lock:
                scheduled = max(time.monotonic(), self.next_request.get(route, 0))
                self.next_request[route] = scheduled + delay
            time.sleep(max(0, scheduled - time.monotonic()))
            req = urllib.request.Request(url, headers={
                "User-Agent": "SteamMarketingResearch/1.0 (+public research metadata)",
                "Accept-Language": "en-US,en;q=0.9",
                "Cookie": "birthtime=568022401; lastagecheckage=1-January-1988; wants_mature_content=1"})
            retry = 2 ** (attempt + 1)
            try:
                with urllib.request.urlopen(req, timeout=30) as response:
                    # Member XML contains user IDs. Parse in memory; never archive it.
                    content = response.read(5_000_000).decode("utf-8", errors="replace")
                    return (json.loads(content) if as_json else content), response.geturl()
            except urllib.error.HTTPError as e:
                last_error = f"HTTP_{e.code}"
                if e.code not in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"HTTP_{e.code}") from None
                value = e.headers.get("Retry-After", "")
                try:
                    retry = max(retry, float(value))
                except ValueError:
                    try:
                        retry = max(retry, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
                    except (ValueError, TypeError):
                        pass
                with self.lock:
                    self.next_request[route] = max(self.next_request.get(route, 0), time.monotonic() + retry)
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                last_error = type(e).__name__
            if attempt < 2:
                time.sleep(min(retry, 90))
        raise RuntimeError(f"request_failed_after_3_attempts:{last_error}")


def repair_followers(row, client):
    """Retry only the failed source, preserving metadata and social-link snapshots."""
    out = dict(row)
    appid = int(row["appid"])
    url = f"https://steamcommunity.com/games/{appid}/memberslistxml/?xml=1"
    out.update(followers_source_url=url, followers_checked_at_utc=now())
    try:
        xml, _ = client.get(url, route="community_xml", delay=getattr(client, "community_delay", 4.0))
        out.update(parse_followers(xml), followers_status="ok", followers_collected_at_utc=now())
        out.pop("followers_error", None)
    except (RuntimeError, ValueError, ET.ParseError) as e:
        out.update(followers_status="error", followers_error=str(e))
    return out


def collect_one(row, client, country, include_followers=True):
    appid = int(row["appid"])
    out = dict(row, collected_at_utc=now(), country=country, steam_followers=None)
    out.update(metadata_status="error", store_status="error", followers_status="error")
    data, page = {}, ""
    details_url = f"https://store.steampowered.com/api/appdetails?appids={appid}&l=english&cc={country}"
    out["metadata_source_url"] = details_url
    try:
        result, _ = client.get(details_url, route="appdetails", delay=1.7, as_json=True)
        item = result.get(str(appid), {})
        if not item.get("success"):
            raise ValueError("appdetails_unavailable")
        data = item["data"]
        out.update(metadata_status="ok", current_name=data.get("name"), app_type=data.get("type"),
                   genres="; ".join(x["description"] for x in data.get("genres", [])),
                   genre_ids="; ".join(str(x["id"]) for x in data.get("genres", [])),
                   developers="; ".join(data.get("developers", [])), publishers="; ".join(data.get("publishers", [])),
                   is_free=data.get("is_free"), price_currency=data.get("price_overview", {}).get("currency"),
                   price_initial_minor=data.get("price_overview", {}).get("initial"),
                   coming_soon=data.get("release_date", {}).get("coming_soon"),
                   current_release_date_raw=data.get("release_date", {}).get("date"),
                   early_access=any(str(x["id"]) == "70" for x in data.get("genres", [])))
    except (RuntimeError, ValueError, KeyError, TypeError) as e:
        out["metadata_error"] = str(e)
    page_url = f"https://store.steampowered.com/app/{appid}/?l=english&cc={country}"
    out["social_links_source_url"] = page_url
    try:
        page, final_url = client.get(page_url, route="store_html", delay=0.65)
        if not re.match(rf"/app/{appid}(?:/|$)", urllib.parse.urlsplit(final_url).path) or "apphub_AppName" not in page:
            raise ValueError("store_page_unavailable_or_agegate")
        out["store_status"] = "ok"
    except (RuntimeError, ValueError) as e:
        out["store_error"] = str(e)
        page = ""
    links, evidence = extract_links(page, data)
    out["link_evidence"] = evidence
    for platform, urls in links.items():
        out[platform + "_urls"] = "\n".join(urls)
        # Presence in checked sources, not verified ownership or nonexistence.
        out[platform + "_found"] = True if urls else False if out["store_status"] == out["metadata_status"] == "ok" else None
    out["link_scope"] = "Steam store page and appdetails only; account ownership/scope unverified"
    if include_followers:
        out = repair_followers(out, client)
    else:
        out["followers_status"] = "not_requested"
    out["collection_finished_at_utc"] = now()
    return out


def read_seed(path):
    raw = base64.b64decode(path.read_bytes(), validate=False)
    payload = gzip.decompress(raw)
    return json.loads(payload), hashlib.sha256(payload).hexdigest()


def refresh_review_counts(rows, client, country, db):
    """Same store-filtered definition as the supplied XLSX; do not mix with all-purchase totals."""
    for start in range(0, len(rows), 100):
        if STOP.is_set():
            break
        batch = rows[start:start + 100]
        params = {"ids": [{"appid": int(r["appid"])} for r in batch],
                  "context": {"language": "english", "country_code": country.upper()},
                  "data_request": {"include_reviews": True}}
        url = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?" + urllib.parse.urlencode(
            {"input_json": json.dumps(params, separators=(",", ":"))})
        try:
            response, _ = client.get(url, route="store_browse", delay=0.6, as_json=True)
            items = {int(x["id"]): x for x in response["response"]["store_items"]}
            for row in batch:
                item = items.get(int(row["appid"]), {})
                value = item.get("reviews", {}).get("summary_filtered", {}).get("review_count")
                record = {"current_total_reviews": value, "current_reviews_status": "store_filtered" if value is not None else "missing",
                          "reviews_collected_at_utc": now(), "reviews_source": "IStoreBrowseService/GetItems summary_filtered"}
                db.execute("INSERT OR REPLACE INTO reviews VALUES (?,?)", (int(row["appid"]), json.dumps(record)))
            db.commit()
        except (RuntimeError, ValueError, KeyError, TypeError):
            print(f"Review batch {start // 100 + 1}: unavailable; original counts remain separate", flush=True)


def export_results(seed, db, output, digest, include_followers=True):
    output.mkdir(parents=True, exist_ok=True)
    enriched = {appid: json.loads(payload) for appid, payload in db.execute("SELECT appid,payload FROM results")}
    reviews = {appid: json.loads(payload) for appid, payload in db.execute("SELECT appid,payload FROM reviews")}
    rows = []
    for original in seed["candidates"]:
        if original["selection_status"] != "included":
            continue
        appid = int(original["appid"])
        row = dict(original)
        row.update(enriched.get(appid, {"metadata_status": "pending", "store_status": "pending", "followers_status": "pending"}))
        row.update(reviews.get(appid, {"current_total_reviews": None, "current_reviews_status": "missing"}))
        if not include_followers:
            row = {k: v for k, v in row.items() if "followers" not in k}
        rows.append(row)
    shared = defaultdict(set)
    for r in rows:
        for platform in ("website",) + PLATFORMS:
            for u in r.get(platform + "_urls", "").splitlines():
                shared[u.rstrip("/")].add(r["appid"])
    for r in rows:
        r["shared_link_warning"] = any(len(shared[u.rstrip("/")]) > 1 for platform in ("website",) + PLATFORMS
                                        for u in r.get(platform + "_urls", "").splitlines())
    with (output / "steam_marketing.jsonl").open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    manifest = {"exported_at_utc": now(), "seed_sha256": digest, "screening_version": VERSION,
                "source": seed["source"], "selection_counts": dict(Counter(r["selection_status"] for r in seed["candidates"])),
                "selected": len(rows), "processed": len(enriched),
                "metadata_ok": sum(r.get("metadata_status") == "ok" for r in rows),
                "followers_ok": sum(r.get("followers_status") == "ok" for r in rows),
                "pending": sum(int(r["appid"]) not in enriched for r in rows),
                "followers_error_counts": dict(Counter(r.get("followers_error", "unknown") for r in rows if r.get("followers_status") == "error")),
                "scope": "Only positive rule-screened candidates. Labels require human validation. Missing is not zero.",
                "links_scope": "Only published Steam links; no external websites crawled; account ownership unverified.",
                "review_count_definition": "summary_filtered; original and current snapshots are separate"}
    manifest["followers_requested"] = include_followers
    if not include_followers:
        manifest.pop("followers_ok", None)
        manifest.pop("followers_error_counts", None)
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    # Preserve the existing project's openpyxl export convention for unattended Actions.
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    book = Workbook()
    summary = book.active
    summary.title = "Ghid"
    summary.append(["Câmp", "Explicație"])
    for pair in [
        ("Selecție", "Doar included este îmbogățit; reguli conservative, nu adnotare umană. Verifică Selecție."),
        ("Surse", "Steam store/appdetails și recenzii summary_filtered; urmăritorii sunt opționali."),
        ("Linkuri", "found=false înseamnă negăsit în sursele Steam verificate. Nu înseamnă inexistență."),
        ("Conturi comune", "shared_link_warning marchează aceeași adresă la mai multe jocuri. Verifică joc/studio/publisher."),
        ("Valori lipsă", "Celule goale, cu stare pending/error/missing; nu sunt transformate în zero."),
        ("Recenzii", "original_total_reviews este snapshotul sursă. current_total_reviews este o colectare nouă separată."),
        ("Followers", "steam_followers folosește memberList/memberCount. Se păstrează și groupDetails/memberCount; cache-urile pot diferi."),
        ("Moment", "Datele și țara sunt păstrate per joc/sursă. Nicio numărătoare de urmăritori sociali externi."),
        ("Progres", f"Selectate {len(rows)}; procesate {len(enriched)}; urmăritori disponibili {manifest.get('followers_ok', 'necolectați')}."),
    ]:
        if pair[0] == "Followers" and not include_followers:
            continue
        summary.append(pair)
    first = ["appid", "name", "release_date", "ai_disclosure", "selection_status", "selection_reason", "selection_evidence",
             "genres", "steam_followers", "steam_followers_details_count", "steam_followers_count_disagreement",
             "website_urls", "website_found", "instagram_urls", "instagram_found", "tiktok_urls", "tiktok_found",
             "x_urls", "x_found", "discord_urls", "discord_found", "bluesky_urls", "bluesky_found", "shared_link_warning",
             "developers", "publishers", "app_type", "early_access", "is_free", "price_currency", "price_initial_minor",
             "original_total_reviews", "original_collected_at_utc", "current_total_reviews", "current_reviews_status",
             "reviews_collected_at_utc", "metadata_status", "store_status", "followers_status", "collected_at_utc",
             "followers_collected_at_utc", "followers_checked_at_utc", "collection_finished_at_utc", "country", "store_url", "followers_source_url",
             "metadata_source_url", "social_links_source_url", "metadata_error", "store_error", "followers_error"]
    if not include_followers:
        first = [k for k in first if "followers" not in k]
    def add_sheet(name, records, fields):
        sheet = book.create_sheet(name)
        sheet.append(fields)
        for row_index, record in enumerate(records, 2):
            sheet.append([record.get(k) for k in fields])
            for cell in sheet[row_index]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"  # Never execute formulas from scraped content.
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        for j, field in enumerate(fields, 1):
            sheet.column_dimensions[get_column_letter(j)].width = 85 if field in ("ai_disclosure", "selection_evidence") else 45 if "url" in field else 25
        sheet.auto_filter.ref = sheet.dimensions
        return sheet
    add_sheet("Jocuri marketing", rows, first)
    add_sheet("Selecție", seed["candidates"], ["appid", "name", "selection_status", "selection_reason", "selection_evidence", "ai_disclosure"])
    link_rows = []
    for r in rows:
        for e in r.get("link_evidence", []):
            link_rows.append(dict(appid=r["appid"], name=r["name"], shared_app_count=len(shared[e["url"].rstrip("/")]), **e))
    add_sheet("Surse linkuri", link_rows, ["appid", "name", "platform", "url", "source", "shared_app_count"])
    for sheet in book:
        sheet.freeze_panes = "A2"
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="17476B")
        sheet.row_dimensions[1].height = 32
    summary.column_dimensions["A"].width = 24
    summary.column_dimensions["B"].width = 110
    for row in summary:
        for c in row:
            c.alignment = Alignment(vertical="top", wrap_text=True)
    tmp = output / "steam_marketing.tmp.xlsx"
    book.save(tmp)
    tmp.replace(output / "steam_marketing.xlsx")
    print(json.dumps(manifest, ensure_ascii=False), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--seed", type=Path, default=Path("data/steam_marketing_seed.json.gz.b64"))
    p.add_argument("--output-dir", type=Path, default=Path("output/marketing"))
    p.add_argument("--country", default="ro", choices=("ro", "us", "gb"))
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--workers", type=int, default=4, choices=range(1, 9))
    p.add_argument("--max-seconds", type=int, default=12000)
    p.add_argument("--retry-errors", action="store_true")
    p.add_argument("--skip-followers", action="store_true", help="Collect without follower requests")
    p.add_argument("--repair-followers", action="store_true", help="After new games, retry only failed follower sources")
    p.add_argument("--followers-only", action="store_true", help="Retry failed followers without collecting new games")
    p.add_argument("--community-delay", type=float, default=4.0, help="Minimum seconds between community requests")
    p.add_argument("--export-only", action="store_true")
    args = p.parse_args()
    if args.limit < 0 or args.max_seconds < 0 or args.community_delay < 1.1:
        p.error("limit and max-seconds must be nonnegative")
    if args.skip_followers and (args.followers_only or args.repair_followers):
        p.error("--skip-followers cannot be combined with follower repair modes")
    seed, digest = read_seed(args.seed)
    # Detect edited seeds/rules before issuing any network requests.
    for r in seed["candidates"]:
        if r["selection_status"] != classify(r["ai_disclosure"])["selection_status"]:
            raise ValueError("Seed/rule mismatch: regenerate the seed before collecting")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(args.output_dir / "steam_marketing.sqlite3")
    db.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS results(appid INTEGER PRIMARY KEY,payload TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS reviews(appid INTEGER PRIMARY KEY,payload TEXT)")
    for key, value in [("seed_sha256", digest), ("country", args.country), ("screening_version", VERSION)]:
        old = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if old and old[0] != value:
            raise ValueError(f"Use a separate output-dir: {key} changed")
        db.execute("INSERT OR IGNORE INTO settings VALUES (?,?)", (key, value))
    db.commit()
    selected = [r for r in seed["candidates"] if r["selection_status"] == "included"]
    done = {appid: json.loads(payload) for appid, payload in db.execute("SELECT appid,payload FROM results")}
    required_statuses = ("metadata_status", "store_status") + (() if args.skip_followers else ("followers_status",))
    pending = [r for r in selected if int(r["appid"]) not in done or args.retry_errors and any(
        done[int(r["appid"])].get(k) != "ok" for k in required_statuses)]
    if args.limit:
        pending = pending[:args.limit]
    client, started = Client(args.community_delay), time.monotonic()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: STOP.set())
    try:
        if not args.export_only:
            print(f"Selected {len(selected)}; pending this run {len(pending)}", flush=True)
            if not args.followers_only:
                refresh_review_counts(pending, client, args.country, db)

            def run_phase(records, task, label):
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    iterator = iter(records)
                    active = {}
                    def submit():
                        if STOP.is_set() or time.monotonic() - started >= args.max_seconds:
                            return
                        row = next(iterator, None)
                        if row is not None:
                            active[pool.submit(task, row)] = row
                    for _ in range(args.workers):
                        submit()
                    count = 0
                    while active:
                        finished, _ = wait(active, timeout=1, return_when=FIRST_COMPLETED)
                        for future in finished:
                            row = active.pop(future)
                            try:
                                result = future.result()
                            except Exception as e:
                                result = dict(row, followers_status="error", followers_error=type(e).__name__)
                                if label == "new games":
                                    result.update(metadata_status="error", store_status="error", metadata_error=type(e).__name__)
                            db.execute("INSERT OR REPLACE INTO results VALUES (?,?)", (int(row["appid"]), json.dumps(result, ensure_ascii=False)))
                            db.commit()
                            count += 1
                            if count % 25 == 0 or count == len(records):
                                print(f"{label} [{count}/{len(records)}] saved; AppID {row['appid']}", flush=True)
                            if not STOP.is_set() and time.monotonic() - started < args.max_seconds:
                                submit()
                    print(f"{label}: saved {count}/{len(records)} in this run", flush=True)
            if not args.followers_only:
                run_phase(pending, lambda r: collect_one(r, client, args.country, include_followers=not args.skip_followers), "new games")
            if args.repair_followers or args.followers_only:
                latest = {appid: json.loads(payload) for appid, payload in db.execute("SELECT appid,payload FROM results")}
                repairs = [latest[int(r["appid"])] for r in selected if int(r["appid"]) in latest
                           and latest[int(r["appid"])].get("followers_status") != "ok"]
                if args.limit:
                    repairs = repairs[:args.limit]
                print(f"Failed follower sources eligible for repair: {len(repairs)}", flush=True)
                run_phase(repairs, lambda r: repair_followers(r, client), "followers repair")
    finally:
        export_results(seed, db, args.output_dir, digest, include_followers=not args.skip_followers)
        db.close()


if __name__ == "__main__":
    main()
