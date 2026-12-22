#!/usr/bin/env python3
"""
Lumiton Agenda Scraper
Extracts film projection events from lumiton.ar/agenda-presencial/
"""

import csv
import os
import re
from datetime import datetime
from pathlib import Path

import cloudscraper
import pytz
from bs4 import BeautifulSoup

from event_keys import event_key
from imdb_dataset import IMDbDataset
from venues import VENUES, normalize_venue, venue_slug


class FetchError(Exception):
    """The agenda page couldn't be fetched (network error, 4xx/5xx, or a
    Cloudflare challenge instead of the page)"""


# Text only found on Cloudflare challenge pages. Not "challenge-platform":
# Cloudflare's background bot-check script adds that to every normal page.
CHALLENGE_MARKERS = ("<title>Just a moment...</title>", "_cf_chl_opt")


def is_challenge_page(html: str) -> bool:
    return any(marker in html for marker in CHALLENGE_MARKERS)


# Heading of the upcoming-events list. Lumiton shows it even when the agenda is
# empty (e.g. over the summer break), so it tells an empty agenda from a redesign.
UPCOMING_HEADING = "PRÓXIMOS EVENTOS"


def event_items(soup: BeautifulSoup) -> list:
    return soup.find_all("article") or soup.find_all("div", class_=re.compile(r"event|film|agenda|post"))


def is_empty_agenda(html: str) -> bool:
    """The usual agenda page with no event <article> at all

    Articles that exist but don't parse are a layout change, not an empty
    agenda. Only <article> counts: the fallback div pattern also matches the
    page's always-present "agenda-slider".
    """
    soup = BeautifulSoup(html, "html.parser")
    has_heading = any(h.get_text(strip=True).upper() == UPCOMING_HEADING for h in soup.find_all("h2"))
    return has_heading and not soup.find("article")


class LumitonScraper:
    """Scrapes film events from Lumiton's agenda page"""

    BASE_URL = "https://lumiton.ar/agenda-presencial/"
    TIMEZONE = pytz.timezone("America/Argentina/Buenos_Aires")

    def __init__(self, session=None, imdb: IMDbDataset | None = None):
        self.events = []
        self.empty_agenda = False
        # Venue texts not in venues.py (of events kept), for the workflow to report
        self.unknown_venues: set[str] = set()
        # Events seen but skipped (unparseable); while any, _merge doesn't
        # treat unlisted showings as moved, since they may just be these
        self.parse_failures = 0
        self.scraper = session or self._new_session()
        self.imdb = imdb or IMDbDataset()

    @staticmethod
    def _new_session():
        return cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "mobile": False})

    @staticmethod
    def _browser_session():
        from browser_session import BrowserSession

        return BrowserSession()

    def close(self):
        """Close the HTTP session (or browser, after a fallback)"""
        self.scraper.close()

    def fetch_page(self) -> str:
        """Fetch the HTML content of the agenda page"""
        try:
            response = self.scraper.get(self.BASE_URL, timeout=30)
            response.raise_for_status()
        except Exception as e:
            raise FetchError(f"Failed to fetch page: {e}") from e
        if is_challenge_page(response.text):
            raise FetchError(f"Got a Cloudflare challenge instead of {self.BASE_URL}")
        return response.text

    def fetch_page_with_retry(self) -> str:
        """fetch_page, retried once with a headed browser after a FetchError

        Cloudflare blocks cloudscraper from datacenter IPs (403); a headed
        browser gets through. The browser then also fetches detail pages.
        Only fetch failures are retried; anything else (a bug, a page
        that parses to nothing) fails at once.
        """
        try:
            return self.fetch_page()
        except FetchError as e:
            print(f"Warning: {e}; retrying with a browser")
        self.scraper.close()
        self.scraper = self._browser_session()
        return self.fetch_page()

    def parse_events(self, html: str) -> list[dict]:
        """Parse HTML and extract event information"""
        soup = BeautifulSoup(html, "html.parser")
        events = []

        for item in event_items(soup):
            try:
                event = self._extract_event_data(item)
                if event:
                    events.append(event)
            except Exception as e:
                print(f"Warning: Failed to parse event: {e}")
                self.parse_failures += 1
                continue

        return events

    def _fetch_time_from_detail_page(self, url: str) -> str | None:
        """Fetch event detail page and extract time if available

        Returns the time, "" if a real event page shows no time, or None if
        the time is unknown: page unreachable, or a 200 response that isn't
        an event page (e.g. a challenge page), so a known time is kept.
        """
        if not url:
            return None

        try:
            if url.startswith("/"):
                url = "https://lumiton.ar" + url

            print(f"Fetching time from detail page: {url}")
            response = self.scraper.get(url, timeout=10)
            response.raise_for_status()

            soup = BeautifulSoup(response.text, "html.parser")

            if not soup.find(class_="g-event-section-evento"):
                print(f"Warning: {url} doesn't look like an event page; time unknown")
                return None

            hora_elem = soup.find(class_="g-event-hora")
            if hora_elem:
                time_text = hora_elem.get_text(" ", strip=True)
                time_match = re.search(r"(\d{1,2}:\d{2})", time_text)
                if time_match:
                    return time_match.group(1)

            return ""

        except Exception as e:
            print(f"Warning: Could not fetch time from detail page {url}: {e}")

        return None

    def _extract_event_data(self, item) -> dict | None:
        """Extract individual event data from HTML element"""
        event = {}

        title_elem = item.find("h3")
        if title_elem:
            event["title"] = title_elem.get_text(" ", strip=True)

        date_attr = item.get("data-date")
        if date_attr:
            try:
                event["date"] = datetime.strptime(date_attr, "%Y-%m-%d").date().isoformat()
            except ValueError:
                print(f"Warning: Unexpected data-date format: {date_attr!r}")

        fecha_elem = item.find(class_="g-event-fecha")
        if fecha_elem:
            fecha_text = fecha_elem.get_text(" ", strip=True)
            time_match = re.search(r"(\d{1,2}:\d{2})", fecha_text)
            if time_match:
                event["time"] = time_match.group(1)

        venue_elem = item.find("span", class_="font-semibold")
        if venue_elem:
            venue_text = venue_elem.get_text(" ", strip=True)
            event["venue"] = self._normalize_venue(venue_text)

        link_elem = item.find("a", href=True)
        if link_elem:
            event["url"] = link_elem["href"]

        desc_elem = item.find("p", class_="line-clamp-3")
        if desc_elem:
            event["description"] = re.sub(r"\s+", " ", desc_elem.get_text(" ", strip=True))

        if not (event.get("title") and event.get("venue")):
            return None

        if not event.get("date"):
            print(f"Warning: Skipping '{event['title']}': no usable date")
            self.parse_failures += 1
            return None

        if event["venue"] not in VENUES:
            self.unknown_venues.add(event["venue"])

        if not event.get("time") and event.get("url"):
            detail_time = self._fetch_time_from_detail_page(event["url"])
            if detail_time is not None:
                event["time"] = detail_time

        event["rating"] = ""
        event["duration"] = ""
        event["imdb_id"] = ""

        return event

    def _normalize_venue(self, venue_text: str) -> str:
        """Normalize venue name to standard format"""
        venue = normalize_venue(venue_text)
        if venue is None:
            print(
                f"Warning: Unknown venue '{venue_text}': its events only go to all_events "
                f"(add it to scraper/venues.py for a per-venue calendar)"
            )
            return venue_text
        return venue

    def scrape(self) -> list[dict]:
        """Main scraping method"""
        print("Fetching page...")
        html = self.fetch_page_with_retry()

        print("Parsing events...")
        self.events = self.parse_events(html)

        print(f"Found {len(self.events)} events")
        if not self.events and is_empty_agenda(html):
            print("Warning: the agenda lists no upcoming events")
            self.empty_agenda = True
        elif not self.events:
            # Not a challenge page (fetch_page checks), so most likely a
            # redesign: fail the run instead of publishing stale calendars
            raise RuntimeError(f"No events parsed from {self.BASE_URL}; the page layout may have changed")
        return self.events

    def _load_existing_csv(self, filepath: Path) -> list[dict]:
        """Load existing CSV rows

        Read errors are fatal: carrying on with an empty history would
        overwrite the CSV with only the fresh scrape.
        """
        if not filepath.exists():
            return []
        with open(filepath, encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def _merge(self, existing_rows: list[dict], fresh_events: list[dict]) -> list[dict]:
        """Merge a fresh scrape into the existing rows

        Rows are grouped by event_key (URL, date, venue). Each group in the
        fresh scrape replaces that group's upcoming rows, so showings that
        were removed or retimed disappear instead of lingering as duplicates.
        Showings that already took place are kept even if the site stopped
        listing them. Groups not in the fresh scrape are kept as they are,
        except moved showings (see _moved_groups), whose upcoming rows are
        dropped.

        Known values are carried over: a time the scrape couldn't determine
        (detail page unreachable) from the old row, but only when exactly one
        old time slot is left over and one fresh showing lacks a time (else
        it's a guess between showings), the old rows of a moved showing
        included; rating/duration from any row with the same URL.
        """
        now = datetime.now(self.TIMEZONE)
        known_imdb = {}
        for row in existing_rows:
            if row.get("url") and (row.get("rating") or row.get("duration")):
                # Prefer a row that also has the IMDb ID (older rows may not)
                current = known_imdb.get(row["url"])
                if current is None or (row.get("imdb_id") and not current.get("imdb_id")):
                    known_imdb[row["url"]] = row

        fresh_groups: dict[str, list[dict]] = {}
        for event in fresh_events:
            fresh_groups.setdefault(event_key(event), []).append(event)
        existing_groups: dict[str, list[dict]] = {}
        for row in existing_rows:
            existing_groups.setdefault(event_key(row), []).append(row)

        moved_from = self._moved_groups(existing_groups, fresh_groups, now)
        moved_rows = {id(r) for old_key in moved_from.values() for r in self._upcoming(existing_groups[old_key], now)}

        replacements: dict[str, list[dict]] = {}
        for key, group in fresh_groups.items():
            old_group = existing_groups.get(key, [])
            if key in moved_from:
                old_group = self._upcoming(existing_groups[moved_from[key]], now)
            fresh_times = {e["time"] for e in group if e.get("time")}
            unmatched_old = [r for r in old_group if r.get("time") not in fresh_times]

            untimed = [e for e in group if "time" not in e]
            if len(untimed) == 1 and len(unmatched_old) == 1:
                untimed[0]["time"] = unmatched_old[0].get("time", "")
            for event in group:
                event.setdefault("time", "")
                self._carry_over_fields(event, known_imdb.get(event.get("url")))
                self._enrich_with_imdb(event)

            # Old showings not in the fresh scrape: keep those that already happened
            kept_times = {e.get("time") for e in group}
            past = [r for r in old_group if r.get("time") not in kept_times and self._has_started(r, now)]
            replacements[key] = past + group

        # Keep row order stable: a replaced group takes the place of its
        # first existing row; new groups are appended
        merged, placed = [], set()
        for row in existing_rows:
            key = event_key(row)
            if key not in replacements:
                if id(row) not in moved_rows:
                    merged.append(row)
            elif key not in placed:
                merged.extend(replacements[key])
                placed.add(key)
        for key, group in replacements.items():
            if key not in placed:
                merged.extend(group)
        return merged

    def _moved_groups(
        self, existing_groups: dict[str, list[dict]], fresh_groups: dict[str, list[dict]], now: datetime
    ) -> dict[str, str]:
        """Pair each new showing (date/venue not stored before) with the stored
        upcoming showing of the same URL that the scrape no longer lists:
        that's a showing the site moved. Returns {new key: old key}.

        Only real moves pair up: an unlisted showing with no new showing of
        its URL (e.g. one that failed to parse) is kept. Nearest dates pair
        first. Nothing pairs if the scrape skipped unparseable events.
        """
        if self.parse_failures:
            return {}
        new_by_url: dict[str, list[str]] = {}
        for key, group in fresh_groups.items():
            url = group[0].get("url")
            if url and key not in existing_groups:
                new_by_url.setdefault(url, []).append(key)
        orphans_by_url: dict[str, list[str]] = {}
        for key, rows in existing_groups.items():
            url = rows[0].get("url")
            if url in new_by_url and key not in fresh_groups and self._upcoming(rows, now):
                orphans_by_url.setdefault(url, []).append(key)

        def day(group: list[dict]) -> datetime:
            return datetime.strptime(group[0]["date"], "%Y-%m-%d")

        pairs: dict[str, str] = {}
        for url, orphans in orphans_by_url.items():
            candidates = sorted(
                (abs((day(fresh_groups[new]) - day(existing_groups[old])).days), new, old)
                for new in new_by_url[url]
                for old in orphans
            )
            for _, new, old in candidates:
                if new not in pairs and old not in pairs.values():
                    pairs[new] = old
        return pairs

    def _upcoming(self, rows: list[dict], now: datetime) -> list[dict]:
        """Rows with a readable start that hasn't passed (unreadable ones are
        never treated as upcoming, so never dropped as moved)"""
        return [r for r in rows if (start := self._start(r)) is not None and start > now]

    def _start(self, row: dict) -> datetime | None:
        try:
            start = datetime.strptime(f"{row.get('date')} {row.get('time') or '23:59'}", "%Y-%m-%d %H:%M")
        except ValueError:
            return None
        return self.TIMEZONE.localize(start)

    def _has_started(self, row: dict, now: datetime) -> bool:
        """Whether a stored showing's start time has passed"""
        start = self._start(row)
        return start is not None and start <= now

    @staticmethod
    def _carry_over_fields(event: dict, known: dict | None):
        """Reuse rating/duration already stored for the same URL (same film)"""
        if known and not (event.get("rating") or event.get("duration")):
            event["rating"] = known.get("rating", "")
            event["duration"] = known.get("duration", "")
            event["imdb_id"] = known.get("imdb_id", "")

    def _enrich_with_imdb(self, event: dict) -> dict:
        """Fill rating and duration from IMDb if neither is known

        Both values are taken from the same match, so a row never mixes the
        rating of one film with the runtime of another. Without a confident
        match, whatever was already known is kept.
        """
        # Only look up rows with neither value: filling one field from a new
        # match could pair it with a different film's other value
        if event.get("rating") or event.get("duration"):
            return event

        if not event.get("title"):
            return event

        imdb_data = self.imdb.get_movie_info(event["title"], event.get("description", ""))
        if imdb_data.get("rating") or imdb_data.get("duration"):
            event["rating"] = imdb_data["rating"]
            event["duration"] = imdb_data["duration"]
            event["imdb_id"] = imdb_data["imdb_id"]

        return event

    def save_to_csv(self, output_dir: Path):
        """Save events to CSV files, preserving historical events"""
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        # A confirmed empty agenda still saves, so stale upcoming showings are dropped
        if not self.events and not self.empty_agenda:
            print("No events to save")
            return

        fieldnames = ["title", "date", "time", "venue", "url", "description", "rating", "duration", "imdb_id"]

        combined_file = output_dir / "all_events.csv"
        existing_rows = self._load_existing_csv(combined_file)
        if self.empty_agenda:
            # _merge keeps groups the scrape didn't list; an empty agenda lists
            # nothing, so drop every upcoming showing and keep the past ones
            upcoming = {id(r) for r in self._upcoming(existing_rows, datetime.now(self.TIMEZONE))}
            merged_events = [r for r in existing_rows if id(r) not in upcoming]
        else:
            merged_events = self._merge(existing_rows, self.events)

        self._write_csv(combined_file, merged_events, fieldnames)
        print(f"Saved combined events to {combined_file} (total: {len(merged_events)}, scraped: {len(self.events)})")

        # Venue files are views of the combined file
        for venue in VENUES:
            venue_file = output_dir / f"{venue_slug(venue)}.csv"
            venue_events = [e for e in merged_events if e.get("venue") == venue]
            # Always rewrite, so a venue whose events are gone doesn't keep stale rows
            self._write_csv(venue_file, venue_events, fieldnames)
            print(f"Saved {venue} events to {venue_file} (total: {len(venue_events)})")

    def _write_csv(self, filepath: Path, events: list[dict], fieldnames: list[str]):
        """Write events to CSV file with LF line endings, atomically"""
        tmp_path = filepath.with_suffix(filepath.suffix + ".tmp")
        with open(tmp_path, "w", newline="\n", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore", lineterminator="\n")
            writer.writeheader()
            writer.writerows(events)
        os.replace(tmp_path, filepath)


def main():
    """Main entry point"""
    scraper = LumitonScraper()

    scraper.scrape()

    data_dir = Path(__file__).parent.parent / "data"
    scraper.save_to_csv(data_dir)

    print("\nScraping completed successfully!")


if __name__ == "__main__":
    main()
