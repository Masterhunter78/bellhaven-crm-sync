# Bellhaven CRM sync

This tool keeps the CRM's Bellhaven accounts in line with the communities on the Bellhaven website. Each day it:

1. Scrapes the website.
2. Matches every community to a CRM account.
3. Queues the changes it proposes.

A reviewer approves or rejects each change in a small local web app. Only approved changes are written back to the CRM. It uses only the Python standard library, so there is nothing to install.

## Run it

```bash
echo "BELLHAVEN_TOKEN=<your token>" > .env        # git-ignored
python3 -m bellhaven_sync.pipeline               # scrape + match + queue proposals (no CRM writes)
python3 -m bellhaven_sync.app                    # review app on http://localhost:8765
python3 -m unittest discover tests               # offline tests on a saved snapshot (includes "approve all, re-run, 0 new")
```

After changing code, run the tests, then stop and restart the review app (it does not reload by itself).

## How it is organised

| File | Job |
|---|---|
| `bellhaven_sync/scrape.py` | Walks `/communities?page=N` until a page has no new links. It also picks up communities linked from the homepage or About page; Findlay is announced on the homepage but is not in the directory. It reads each detail page for the address, care offerings, administrator and phone. |
| `bellhaven_sync/crm.py` | A small API client that handles paging. |
| `bellhaven_sync/match.py` | Matching and classification. It produces proposals plus a report of every outcome. It never writes. |
| `bellhaven_sync/store.py` | SQLite store of proposals and decisions. This is what makes re-runs safe. |
| `bellhaven_sync/apply.py` | Writes one approved proposal. It first re-checks the CRM so it never writes over a change made since the run. |
| `bellhaven_sync/app.py` | The review app: a queue with the evidence for each proposal, Approve/Reject buttons, a decision log and the match report. |
| `deploy/com.bellhaven.daily-sync.plist` | Daily 5:00 AM schedule on macOS (launchd), on the machine that runs the review app, so both share `data/sync.db`. If the Mac is asleep at 5:00, it runs on wake. Install and remove commands are inside the file. This is the setup in use. Output goes to `data/pipeline.log`. |
| `deploy/crontab.txt` | The same schedule for a Linux server (cron). |
| `.github/workflows/daily-sync.yml` | Hosted alternative. In production the decision store would move to a shared database so the app and the job see the same decisions. |

## Matching

**Normalising.** Addresses are compared after normalising them:
- Street suffixes and directions: Street→st, Avenue→ave, Pike/Pk→pike, Northwest→nw, …
- Names: Rehab→Rehabilitation, Centre→Center, Health Care→Healthcare, &→and, "the" removed.

**What counts as the same facility.** An account matches a website location if either of these holds:
- **Same street address** in the same zip, or in the same city when the zip is wrong (Portsmouth's zip is wrong in the CRM).
- **Name ≥90% similar in the same city and state.** This catches a CRM address that is a PO box (Ashtabula).

A name match alone is never enough:
- Amberly Manor in Colorado is not Amberly Manor in Hudson, OH.
- "Carlisle, PA" is not "New Carlisle, OH".
- Union Square Senior Living (Juniper Point) is at a different street with a different administrator, so it is not Bellhaven at Union Square.

The evidence for new-location proposals shows the near misses it rejected and why.

**Duplicates.** When several accounts are the same facility, one is kept. They are ranked in this order:
1. Already under Bellhaven
2. Revenue history
3. The website's administrator is a contact on the account
4. Number of contacts
5. Name similarity
6. Phone match

Every other copy gets `duplicate_of_account` set to the kept account and status `Inactive`. Two exceptions follow the billing SOP:
- A copy under another owner with revenue **and** AR is never retired. It only gets `chow_current_account` pointing to the kept account.
- If the kept account itself needs the SOP (wrong owner, revenue and AR), the copies point to the new Bellhaven account, in the same approval.

Putting "already under Bellhaven" first means a half-finished change of ownership (new Bellhaven record exists, old one not yet linked) is finished by linking, not by making a third record.

**What each outcome becomes:**

| Situation | Proposal |
|---|---|
| One account, under Bellhaven, details agree | none (confident match, listed in the report) |
| Outdated name, street or zip | update those fields |
| Wrong parent, and *not* (revenue > 0 and AR > 0) | re-parent the existing account |
| Wrong parent, revenue > 0 **and** AR > 0 | **SOP:** create a new account under Bellhaven, then set `chow_current_account` on the old one. Nothing else on the old account changes. |
| No account | create one under Bellhaven |
| Under Bellhaven but not on the website, with another owner's account at the same address | SOP again: billing hold → `chow_current_account` pointing to that account; no hold → mark as its duplicate |
| Under Bellhaven but not on the website, no other account | status `Needs Review` plus a note. The parent is left alone because the new owner is unknown. |

Every write appends a dated note to the account explaining why, except on the old account in a CHOW, which is left exactly as it was.

## Re-run safety

A proposal's id is a hash of the changes it would make.

**On a re-run:**
- An id that is already stored, whether approved, rejected or still pending, is never inserted again.
- Pending items the pipeline no longer produces are marked `superseded`. This happens when the CRM or the website changed in the meantime.
- Approved changes fix the data, so the next run finds a confident match and proposes nothing.
- A superseded item that is needed again is put back in the queue rather than lost.
- If the scrape finds no communities, or fewer than 80% of the last run's count (for example the website is down or its layout changed), the run stops without saving. Otherwise every Bellhaven account would look "not on website".
- A rejected item can be put back in the queue from the Decisions page ("Undo").
- Accounts with `duplicate_of_account` or `chow_current_account` set are no longer match candidates, so resolved records stay resolved.

**When applying an approval:**
- The app only listens on 127.0.0.1 and only accepts clicks that come from its own pages, so another website can't approve anything.
- Before writing, the app re-reads the account and refuses if it changed since the proposal was made.
- A create that already succeeded is reused, not repeated, if an approval is retried.
