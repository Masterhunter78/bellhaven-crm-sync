"""Scrape every community from the Bellhaven website.

The directory (/communities?page=N) lists names and links; each detail page has
the street address, city/state/zip, care offerings, administrator and phone.
Pages are followed until a page returns no new community links, so the scraper
does not depend on the "Page X of Y" text."""
import html
import re
import time
import urllib.error
import urllib.request

from .config import SITE

def fetch(url, tries=3):
    """A dropped connection or a 5xx is retried, so one network blip does not skip the daily run."""
    req = urllib.request.Request(url, headers={"User-Agent": "bellhaven-sync/1.0"})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8")
        except OSError as e:
            client_error = isinstance(e, urllib.error.HTTPError) and e.code < 500
            if client_error or attempt == tries - 1:
                raise
            time.sleep(2 * (attempt + 1))

def _clean(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()

def list_slugs():
    """Directory pages first, then any community linked elsewhere (the homepage
    announces new communities that are not in the directory yet)."""
    slugs, page = [], 1
    while page < 50:
        body = fetch(f"{SITE}/communities?page={page}")
        found = [s for s in re.findall(r'href="/communities/([^"?#]+)"', body) if s not in slugs]
        if not found:
            break
        slugs += found
        page += 1
    for path in ("/", "/about"):
        slugs += [s for s in re.findall(r'href="/communities/([^"?#]+)"', fetch(SITE + path)) if s not in slugs]
    return slugs

def parse_detail(slug, body):
    fields = dict(re.findall(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", body, re.S))
    name = _clean(re.search(r"<h1>(.*?)</h1>", body, re.S).group(1))
    addr = fields.get("Address", "")
    lines = [_clean(x) for x in re.split(r"<br\s*/?>", addr)]
    street = lines[0] if lines else ""
    m = re.match(r"(.+?),\s*([A-Z]{2})\s+(\d{5})", lines[-1] if len(lines) > 1 else "")
    city, state, zip_ = (m.groups() if m else ("", "", ""))
    offerings = [_clean(b) for b in re.findall(r'<span class="badge">(.*?)</span>', fields.get("Care Offerings", ""))]
    return dict(slug=slug, url=f"{SITE}/communities/{slug}", name=name, street=street, city=city,
                state=state, zip=zip_, care_offerings=offerings,
                administrator=_clean(fields.get("Administrator", "")), phone=_clean(fields.get("Phone", "")))

def scrape():
    return [parse_detail(s, fetch(f"{SITE}/communities/{s}")) for s in list_slugs()]

if __name__ == "__main__":
    import json
    print(json.dumps(scrape(), indent=1))
