"""SQLite store for proposals and decisions.

A proposal's id is a hash of what it would change, so re-running the pipeline
produces the same id for the same change. Ids that already exist are never
re-inserted: approved or rejected items stay decided, and pending items stay in
the queue. Pending items the pipeline no longer produces (the CRM or website
changed) are marked superseded."""
import json
import sqlite3
from datetime import datetime, timezone

from .config import DB_PATH

SCHEMA = """
create table if not exists proposals (
  id text primary key, kind text, subject text, title text,
  actions text, evidence text,
  status text default 'pending',      -- pending | approved | rejected | failed | superseded
  first_seen text, last_seen text, decided_at text, reviewer_comment text, result text);
create table if not exists runs (
  id integer primary key autoincrement, started_at text, report text,
  new_count integer, skipped_count integer, superseded_count integer);
"""

def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")

def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db

def save_run(db, proposals, report):
    ts, new, skipped = now(), 0, 0
    ids = {p["id"] for p in proposals}
    for p in proposals:
        row = db.execute("select status from proposals where id=?", (p["id"],)).fetchone()
        if row:
            skipped += 1
            # A superseded item that is needed again goes back in the queue; decided items stay decided.
            db.execute("update proposals set status='pending', decided_at=null where id=? and status='superseded'", (p["id"],))
            db.execute("update proposals set last_seen=?, evidence=? where id=? and status='pending'",
                       (ts, json.dumps(p["evidence"]), p["id"]))
            continue
        new += 1
        db.execute("insert into proposals (id, kind, subject, title, actions, evidence, first_seen, last_seen)"
                   " values (?,?,?,?,?,?,?,?)", (p["id"], p["kind"], p["subject"], p["title"],
                                                  json.dumps(p["actions"]), json.dumps(p["evidence"]), ts, ts))
    stale = [r["id"] for r in db.execute("select id from proposals where status='pending'") if r["id"] not in ids]
    for i in stale:
        db.execute("update proposals set status='superseded', decided_at=? where id=?", (ts, i))
    db.execute("insert into runs (started_at, report, new_count, skipped_count, superseded_count) values (?,?,?,?,?)",
               (ts, json.dumps(report), new, skipped, len(stale)))
    db.commit()
    return dict(new=new, already_known=skipped, superseded=len(stale))

def get(db, pid):
    r = db.execute("select * from proposals where id=?", (pid,)).fetchone()
    return _decode(r) if r else None

def list_by_status(db, statuses):
    q = "select * from proposals where status in (%s) order by kind, title" % ",".join("?" * len(statuses))
    return [_decode(r) for r in db.execute(q, statuses)]

def decide(db, pid, status, comment="", result=None):
    db.execute("update proposals set status=?, decided_at=?, reviewer_comment=?, result=? where id=?",
               (status, now(), comment, json.dumps(result) if result is not None else None, pid))
    db.commit()

def latest_run(db):
    r = db.execute("select * from runs order by id desc limit 1").fetchone()
    return dict(r, report=json.loads(r["report"])) if r else None

def _decode(r):
    d = dict(r)
    d["actions"], d["evidence"] = json.loads(d["actions"]), json.loads(d["evidence"])
    d["result"] = json.loads(d["result"]) if d["result"] else None
    return d

def reopen(db, pid):
    """Undo a rejection: the item goes back into the review queue."""
    n = db.execute("update proposals set status='pending', decided_at=null, reviewer_comment=null "
                   "where id=? and status='rejected'", (pid,)).rowcount
    db.commit()
    return n == 1
