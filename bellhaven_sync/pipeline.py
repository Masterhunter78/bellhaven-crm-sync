"""Daily job: scrape the website, read the CRM, store new proposals. Never writes to the CRM.

Usage: python -m bellhaven_sync.pipeline"""
import json

from . import crm, match, scrape, store

def run():
    locations = scrape.scrape()
    # Safety check: a broken or empty scrape would make every Bellhaven account look "not on website".
    last = store.latest_run(store.connect())
    last_count = sum(1 for r in (last or {}).get("report", []) if not r["location"].startswith("(CRM only)"))
    if not locations or (last_count and len(locations) < 0.8 * last_count):
        raise RuntimeError(f"Scrape found {len(locations)} communities (last run: {last_count}). "
                           "Not saving anything; check the website and run again.")
    accounts, contacts = crm.list_accounts(), crm.list_contacts()
    proposals, report = match.build(locations, accounts, contacts)
    db = store.connect()
    counts = store.save_run(db, proposals, report)
    summary = dict(website_locations=len(locations), crm_accounts=len(accounts),
                   proposals_this_run=len(proposals), **counts)
    print(json.dumps(summary, indent=1))
    return summary

if __name__ == "__main__":
    run()
