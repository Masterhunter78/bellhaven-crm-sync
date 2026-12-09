"""Local review app. Run: python -m bellhaven_sync.app  then open http://localhost:8765

Every pending proposal is shown as a card that says, in plain English, what is wrong,
what will change (before -> after), and the proof behind it. Approve writes the change
to the CRM through the API; Reject records the decision so the pipeline never proposes
it again. Nothing is written without a click on Approve."""
import html
import json
import os
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

from . import apply as applier
from . import crm, match, pipeline, store
from .config import SITE, TOKEN

PORT = int(os.environ.get("PORT", 8765))

# Look of each group: label, icon, text colour, background, one-line explanation.
KINDS = {
    "chow":       ("Owner changed, old balance unpaid", "💰", "#b45309", "#fef3c7",
                   "Billing rule: these homes changed owner, and the old record has past revenue AND an unpaid balance. "
                   "Billing needs that old record kept exactly as it is, so it only gets a link to the record of the "
                   "current owner (a new record is made first if there isn't one)."),
    "reparent":   ("Wrong owner", "🏢", "#1d4ed8", "#dbeafe",
                   "These homes are on Bellhaven's website, but the CRM has another company or no company as the owner. "
                   "There is no unpaid balance with past revenue, so the record is simply moved to Bellhaven."),
    "duplicate":  ("Saved twice", "👯", "#7e22ce", "#f3e8ff",
                   "The same home is in the CRM more than once. One record is kept; each extra copy is marked as a "
                   "copy and set to Inactive. Nothing is deleted."),
    "update":     ("Outdated details", "✏️", "#0f766e", "#ccfbf1",
                   "The right record, but its name or address is out of date compared with Bellhaven's website."),
    "create":     ("Missing from CRM", "➕", "#15803d", "#dcfce7",
                   "These homes are on Bellhaven's website but have no record in the CRM, so a record is made."),
    "not_listed": ("No longer on website", "❓", "#b91c1c", "#fee2e2",
                   "The CRM says Bellhaven owns these homes, but Bellhaven's website no longer lists them."),
}
ORDER = ["chow", "reparent", "duplicate", "update", "create", "not_listed"]
FIELD = {"name": "Name", "parent_id": "Owner", "billing_street": "Street", "billing_city": "City",
         "billing_state": "State", "billing_zip": "Zip", "status": "Status", "phone": "Phone",
         "care_type": "Care type", "duplicate_of_account": "Copy of", "chow_current_account": "Link to current owner's record"}


def esc(v):
    return html.escape(str(v if v is not None else ""), quote=True)


def crm_url(account_id):
    return f"{SITE}/crm/{TOKEN}/accounts/{account_id}"


def money(v):
    return f"${v:,.0f}"


def no_hold_reason(revenue, ar):
    """Why the billing rule (past revenue AND unpaid balance) does not apply, in plain words."""
    if revenue and not ar:
        return f"It has {money(revenue)} in past revenue but nothing unpaid"
    if ar and not revenue:
        return f"It has {money(ar)} unpaid but no past revenue"
    return "It has no past revenue and nothing unpaid"


def short_owner(name):
    if not name or name == "(none)":
        return ""
    return name.replace(" (Parent Account)", "")


def nice_time(ts):
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%SZ").strftime("%b %-d, %Y at %H:%M UTC")
    except (TypeError, ValueError):
        return ts or ""


def core_name(n):
    """Name without the brand words, so 'Bellhaven of Batavia' -> 'batavia'."""
    words = match.norm_name(n).split()
    return " ".join(w for w in words if w not in {"bellhaven", "of", "at", "and"})


# ---------- plain-English explanation of a proposal ----------

def explain(p, accounts, renames):
    """dict(label, headline, problem, steps, records, notes). records: (title, account_id|None, rows)."""
    ev, kind = p["evidence"], p["kind"]
    acc = lambda i: accounts.get(i) or {}
    site = ev.get("website", {})

    def live_name(i, fallback=""):
        return acc(i).get("name") or fallback or i

    def rename_note(i):
        n = renames.get(i)
        return f" Another card renames “{live_name(i)}” to “{n}”." if n and n != live_name(i) else ""

    def value(field, v):
        if v in ("", None):
            return ""
        if field == "parent_id":
            return short_owner(acc(v).get("name", v)) or v
        if field in ("duplicate_of_account", "chow_current_account"):
            if v == "$new":
                return "the new Bellhaven record above"
            street = acc(v).get("billing_street")
            return live_name(v) + (f" ({street})" if street else "")
        return v

    records, notes = [], []
    has_create = any(a["op"] == "create" for a in p["actions"])
    for i, a in enumerate(p["actions"]):
        if a.get("note"):
            notes.append(a["note"])
        if a["op"] == "create":
            f = a["fields"]
            rows = [("Name", "", f["name"]), ("Owner", "", value("parent_id", f["parent_id"])),
                    ("Address", "", f"{f['billing_street']}, {f['billing_city']}, {f['billing_state']} {f['billing_zip']}"),
                    ("Phone", "", f.get("phone", "")), ("Care type", "", f.get("care_type", "")), ("Status", "", f.get("status", ""))]
            records.append(("New record", None, [r for r in rows if r[2]]))
        else:
            cur = acc(a["account_id"]) or ev.get("crm") or ev.get("duplicate") or {}
            rows = [(FIELD.get(k, k), value(k, cur.get(k, "")), value(k, v)) for k, v in a["set"].items()]
            title = ("Other copy" if i > 1 else "Old record") if has_create else "Record"
            records.append((f"{title}: {cur.get('name', a['account_id'])}", a["account_id"], rows))

    label = KINDS[kind][0]
    if kind == "chow" and has_create:
        c = ev["crm"]
        old_owner = short_owner(c["parent"]) or "no owner"
        out = dict(
            headline=f"{site['name']} moved from {old_owner} to Bellhaven",
            problem=(f"The old record (under {old_owner}) has {money(c['lifetime_revenue'])} in past revenue and "
                     f"{money(c['outstanding_ar'])} still unpaid. Billing needs that record left exactly as it is."),
            steps=[f"Make a new record for {site['name']} under Bellhaven",
                   "Add a link from the old record to the new one (called a CHOW link: change of ownership)",
                   "Change nothing else on the old record"]
                  + [f"Point the other copy “{acc(a['account_id']).get('name', a['account_id'])}” at the new record"
                     + (" (link only, it has an unpaid balance)" if "chow_current_account" in a["set"]
                        else " and set it to Inactive")
                     for a in p["actions"][2:]])
    elif kind == "chow" and ev.get("duplicate"):
        dup, keep = ev["duplicate"], ev["survivor"]
        old_owner = short_owner(dup["parent"]) or "no owner"
        label = "Copy under the old owner, balance unpaid"
        out = dict(
            headline=f"“{dup['name']}” is an old {old_owner} copy of “{live_name(keep['account_id'], keep['name'])}”",
            problem=(f"Both records are the same home. This copy has {money(dup['lifetime_revenue'])} in past revenue and "
                     f"{money(dup['outstanding_ar'])} unpaid, so billing needs it left exactly as it is."),
            steps=[f"Add a link from this record to “{live_name(keep['account_id'], keep['name'])}” (CHOW link)",
                   "Change nothing else on it"])
    elif kind == "chow":
        c, new = ev["crm"], ev["new_owner_account"]
        new_owner = short_owner(new["parent"]) or "a new owner"
        label = "Left Bellhaven, old balance unpaid"
        out = dict(
            headline=f"{c['name']} left Bellhaven and now belongs to {new_owner}",
            problem=(f"It is no longer on Bellhaven's website, and the CRM already has a {new_owner} record at the same "
                     f"address (“{new['name']}”). The old record has {money(c['lifetime_revenue'])} in past revenue and "
                     f"{money(c['outstanding_ar'])} unpaid, so billing needs it left exactly as it is."),
            steps=[f"Add a link from the old record to “{new['name']}” (CHOW link)",
                   "Change nothing else on the old record — no new record is needed"])
    elif kind == "reparent":
        c = ev["crm"]
        owner = short_owner(c["parent"])
        renamed = any("name" in a.get("set", {}) for a in p["actions"])
        out = dict(
            headline=(f"{site['name']} is filed under the wrong owner" if owner
                      else f"{site['name']} has no owner in the CRM"),
            problem=((f"The CRM says {owner} owns it" if owner else "The CRM has no owner set for it")
                     + ", but it is on Bellhaven's website. "
                     + no_hold_reason(c["lifetime_revenue"], c["outstanding_ar"])
                     + ", so the billing rule doesn't apply and the record can simply be moved."),
            steps=[f"Move it from {owner} to Bellhaven" if owner else "Set its owner to Bellhaven"]
                  + ([f"Rename “{c['name']}” to “{site['name']}”"] if renamed else [])
                  + [f"Update the {r[0].lower()} to “{r[2]}”" for r in records[0][2]
                     if r[0] not in ("Owner", "Name")])
    elif kind == "duplicate":
        dup = ev.get("duplicate") or ev.get("crm")
        keep = ev.get("survivor") or ev.get("new_owner_account")
        dup_name, keep_name = dup["name"], live_name(keep["account_id"], keep["name"])
        if dup_name == acc(keep["account_id"]).get("name", keep["name"]):  # same name: tell them apart by address
            dup_name = f"{dup_name} at {dup['address'].split(',')[0]}"
            keep_name = f"{keep_name} at {keep['address'].split(',')[0]}"
        if ev.get("new_owner_account"):
            label = "Left Bellhaven"
            out = dict(
                headline=f"{dup['name']} left Bellhaven; {short_owner(keep['parent'])} has its own record",
                problem=(f"It is no longer on Bellhaven's website, and “{keep['name']}” is the same home at the same address. "
                         + no_hold_reason(dup["lifetime_revenue"], dup["outstanding_ar"])
                         + ", so the billing rule doesn't apply and the old record is retired as a copy."),
                steps=[f"Mark “{dup['name']}” as a copy of “{keep['name']}”", "Set it to Inactive"])
        else:
            out = dict(
                headline=f"“{dup_name}” is a second copy of “{keep_name}”",
                problem=(f"Both records are the same home at {site.get('address', keep['address'])}. "
                         f"We keep “{keep_name}” and retire this copy." + rename_note(keep["account_id"])),
                steps=[f"Mark this record as a copy of “{keep_name}”", "Set it to Inactive (nothing is deleted)"])
    elif kind == "update":
        fields = [r[0].lower() for r in records[0][2]]
        out = dict(
            headline=f"{site['name']}: the CRM has an old {' and '.join(fields)}",
            problem=f"Bellhaven's website shows a newer {' and '.join(fields)} for this home.",
            steps=[f"Update the {' and '.join(fields)} to match the website"])
    elif kind == "create":
        core = core_name(site["name"])
        look = [c for c in ev.get("rejected_candidates", [])
                if core in core_name(c["name"])
                or match.difflib.SequenceMatcher(None, core, core_name(c["name"])).ratio() >= 0.7][:2]
        problem = f"No CRM record is at {site['address']}."
        if look:
            def why(c):
                where = ", ".join(c["address"].split(", ")[1:3])
                if c["address"].split(", ")[1].lower() == site["address"].split(", ")[1].lower():
                    admin = " and has a different administrator" if "administrator differs" in c.get("reason", "") else ""
                    return (f"“{c['name']}” ({short_owner(c['parent']) or 'no owner'}) is in the same town, but it is on a "
                            f"different street{admin}, so it is treated as a different home.")
                return f"“{c['name']}” in {where} has a similar name, but it is a different place."
            problem += " " + " ".join(why(c) for c in look)
        out = dict(headline=f"{site['name']} is missing from the CRM", problem=problem,
                   steps=[f"Make a record for {site['name']} under Bellhaven"])
    else:
        c = ev["crm"]
        out = dict(
            headline=f"{c['name']} is no longer on Bellhaven's website",
            problem="The CRM still says Bellhaven owns it, and we can't tell who owns it now.",
            steps=["Set its status to Needs Review so the sales team checks who owns it",
                   "Leave the owner as it is for now"])
    return dict(out, label=label, records=records, notes=notes)


# ---------- HTML ----------

CSS = """
*{box-sizing:border-box}
body{font-family:Inter,-apple-system,"Segoe UI",Roboto,sans-serif;margin:0;background:#f4f6fb;color:#0f172a;font-size:15px}
a{color:#2563eb}
.top{background:linear-gradient(120deg,#13294b,#1f4a7a);color:#fff;padding:22px 0 64px}
.wrap{max-width:1040px;margin:0 auto;padding:0 24px 60px}
.top .wrap{padding-bottom:0}
.brand{display:flex;align-items:center;gap:14px}
.brand h1{font-size:22px;margin:0;font-weight:700}
.brand p{margin:2px 0 0;opacity:.8;font-size:14px}
.nav{display:flex;gap:6px;margin-top:20px;align-items:center}
.nav a{color:#fff;text-decoration:none;padding:8px 14px;border-radius:8px;opacity:.8;font-weight:500}
.nav a.on{background:rgba(255,255,255,.16);opacity:1}
.nav .sp{flex:1}
.btn{border:0;border-radius:10px;padding:10px 18px;font-weight:600;font-size:14px;cursor:pointer;font-family:inherit}
.btn:disabled{opacity:.5;cursor:default}
.btn.light{background:#fff;color:#13294b}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-top:-44px}
.stat{background:#fff;border-radius:14px;padding:16px 18px;box-shadow:0 4px 16px rgba(15,23,42,.08)}
.stat b{font-size:28px;display:block}.stat>span{color:#64748b;font-size:13px}
.how{background:#fff;border-radius:14px;padding:16px 20px;margin:18px 0;display:flex;gap:18px;align-items:center;box-shadow:0 1px 3px rgba(15,23,42,.06)}
.how div{flex:1;font-size:14px;color:#334155}.how .n{flex:none;width:28px;height:28px;border-radius:50%;background:#e0e7ff;color:#3730a3;font-weight:700;display:grid;place-items:center}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:20px 0 8px}
.chip{border:1px solid #e2e8f0;background:#fff;border-radius:999px;padding:7px 14px;font-size:13px;cursor:pointer;font-family:inherit}
.chip.on{background:#13294b;color:#fff;border-color:#13294b}
.group h2{font-size:18px;margin:28px 0 4px;display:flex;align-items:center;gap:10px}
.group .gdesc{color:#475569;font-size:14px;margin:0 0 12px;line-height:1.5}
.card{background:#fff;border-radius:16px;box-shadow:0 1px 3px rgba(15,23,42,.08);margin:0 0 16px;overflow:hidden;border-left:6px solid var(--c)}
.card .in{padding:18px 22px}
.tag{display:inline-block;font-size:12px;font-weight:600;padding:3px 10px;border-radius:999px;background:var(--bg);color:var(--c)}
.card h3{font-size:19px;margin:10px 0 6px;line-height:1.3}
.problem{color:#334155;margin:0 0 14px;line-height:1.5}
.steps{list-style:none;padding:0;margin:0 0 14px}
.steps li{padding:4px 0 4px 28px;position:relative}
.steps li:before{content:"→";position:absolute;left:4px;color:var(--c);font-weight:700}
.rec{border:1px solid #e2e8f0;border-radius:12px;margin:0 0 10px;overflow:hidden}
.rec .rh{background:#f8fafc;padding:8px 14px;font-size:13px;font-weight:600;color:#475569;display:flex;justify-content:space-between;gap:12px}
table.diff{width:100%;border-collapse:collapse;font-size:14px;table-layout:fixed}
table.diff col.f{width:28%}table.diff col.b{width:32%}
table.diff td,table.diff th{padding:8px 14px;text-align:left;border-top:1px solid #f1f5f9;vertical-align:top}
table.diff th{font-size:12px;color:#94a3b8;font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.before{color:#b91c1c;text-decoration:line-through;text-decoration-color:rgba(185,28,28,.4)}
.after{color:#15803d;font-weight:600}
.empty{color:#cbd5e1}
.note{font-size:13px;color:#64748b;margin:2px 0 8px}
details{margin:6px 0 0}
summary{cursor:pointer;color:#2563eb;font-weight:500;font-size:14px;padding:6px 0}
.proof{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:8px 0}
.pbox{background:#f8fafc;border-radius:10px;padding:10px 14px;font-size:13px}
.pbox h4{margin:0 0 6px;font-size:13px;color:#475569}
.pbox table td{padding:2px 8px 2px 0;vertical-align:top}.pbox td.k{color:#94a3b8;width:110px}
.reason{font-size:13px;color:#475569;margin:4px 0;line-height:1.5}
.actions{display:flex;gap:10px;align-items:center;background:#f8fafc;padding:14px 22px;border-top:1px solid #eef2f7}
.actions input{flex:1;padding:10px 12px;border:1px solid #e2e8f0;border-radius:10px;font-size:14px;font-family:inherit}
.ok{background:#16a34a;color:#fff}.no{background:#fff;color:#b91c1c;border:1px solid #fecaca}
.done{padding:16px 22px;font-weight:600;line-height:1.6}
.done.good{background:#f0fdf4;color:#166534}.done.bad{background:#fef2f2;color:#991b1b}.done.grey{background:#f8fafc;color:#475569}
.banner{border-radius:12px;margin-top:16px;padding:14px 18px;font-weight:600}
.banner.good{background:#f0fdf4;color:#166534}.banner.bad{background:#fef2f2;color:#991b1b}
.panel{background:#fff;border-radius:16px;box-shadow:0 1px 3px rgba(15,23,42,.08);overflow:hidden;margin-top:16px}
.panel table{width:100%;border-collapse:collapse;font-size:14px}
.panel td,.panel th{padding:10px 16px;border-top:1px solid #f1f5f9;text-align:left;vertical-align:top}
.panel th{font-size:12px;color:#94a3b8;text-transform:uppercase;letter-spacing:.04em;border-top:0}
.panel td a{display:block;font-size:13px}
.pill{font-size:12px;font-weight:600;padding:3px 10px;border-radius:999px;white-space:nowrap;display:inline-block}
.nothing{background:#fff;border-radius:16px;padding:40px;text-align:center;color:#475569;margin-top:24px}
.sub{color:#64748b;font-size:14px;margin:24px 0 0}
"""

JS = """
let current='all';
function filt(k,el){current=k;document.querySelectorAll('.chip').forEach(c=>c.classList.remove('on'));el.classList.add('on');
  document.querySelectorAll('.group').forEach(g=>g.style.display=(k==='all'||g.dataset.kind===k)?'':'none');}
function recount(){
  const open=document.querySelectorAll('.card.open').length;
  const set=(id,v)=>{const e=document.getElementById(id);if(e)e.textContent=v;};
  set('n-pending',open);set('n-tab',open);set('n-all',open);
  document.querySelectorAll('.group').forEach(g=>{const n=g.querySelectorAll('.card.open').length;
    set('n-g-'+g.dataset.kind,n);set('n-c-'+g.dataset.kind,n);});
}
async function decide(id,decision){
  const card=document.getElementById(id), bar=card.querySelector('.actions');
  const comment=bar.querySelector('input').value, buttons=bar.querySelectorAll('button');
  buttons.forEach(b=>b.disabled=true);
  let j;
  try{
    const r=await fetch('/api/decide',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},
      body:new URLSearchParams({id,decision,comment})});
    j=await r.json();
  }catch(e){j={ok:false,message:'Could not reach the review app. Is it still running? Nothing was changed.'};}
  const old=card.querySelector('.done.bad'); if(old) old.remove();
  if(!j.ok){bar.insertAdjacentHTML('beforebegin','<div class="done bad">⚠️ '+j.message+'</div>');
    buttons.forEach(b=>b.disabled=false);return;}
  card.classList.remove('open');
  bar.outerHTML='<div class="done '+(decision==='approve'?'good':'grey')+'">'+j.message+'</div>';
  if(decision==='approve'){const a=document.getElementById('n-approved');if(a)a.textContent=parseInt(a.textContent)+1;}
  recount();
}
"""


def layout(body, tab, top_extra="", n_pending=None):
    if n_pending is None:
        n_pending = len(store.list_by_status(store.connect(), ["pending"]))
    tabs = [("/", f'To review (<span id=n-tab>{n_pending}</span>)', "q"), ("/decided", "Decisions", "d"),
            ("/report", "All homes", "r")]
    nav = "".join(f'<a class="{"on" if t == tab else ""}" href="{h}">{l}</a>' for h, l, t in tabs)
    return (f"<!doctype html><html><head><meta charset=utf-8><title>Bellhaven CRM check</title>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><style>{CSS}</style></head><body>"
            f"<div class=top><div class=wrap><div class=brand><div style='font-size:34px'>🏡</div><div>"
            f"<h1>Bellhaven CRM check</h1><p>Compares Bellhaven's website with the CRM and suggests fixes. "
            f"Nothing changes in the CRM until you click Approve.</p></div></div>"
            f"<div class=nav>{nav}<span class=sp></span><form method=post action=/run style=margin:0>"
            f"<button class='btn light'>↻ Check the website again</button></form></div></div></div>"
            f"<div class=wrap>{top_extra}{body}</div><script>{JS}</script></body></html>")


def stats(db, n_pending):
    run = store.latest_run(db)
    report = run["report"] if run else []
    on_site = sum(1 for r in report if not r["location"].startswith("(CRM only)"))
    ok = sum(1 for r in report if r["outcome"] == "confident match")
    approved = len(store.list_by_status(db, ["approved"]))
    tiles = [(on_site, "homes on Bellhaven's website"), (ok, "already correct in the CRM"),
             (f"<span id=n-pending>{n_pending}</span>", "fixes waiting for you"),
             (f"<span id=n-approved>{approved}</span>", "fixes approved so far")]
    return "<div class=stats>" + "".join(f"<div class=stat><b>{v}</b><span>{esc(l)}</span></div>" for v, l in tiles) + "</div>"


def proof_box(title, d):
    keep = ["name", "address", "parent", "care_offerings", "care_type", "administrator", "contacts", "phone",
            "lifetime_revenue", "outstanding_ar", "status", "url"]
    labels = {"lifetime_revenue": "past revenue", "outstanding_ar": "unpaid", "parent": "owner",
              "care_offerings": "care", "care_type": "care type"}
    rows = []
    for k in keep:
        v = d.get(k)
        if k == "parent" and k in d:
            v = short_owner(v) or "no owner"
        if v in ("", None):
            continue
        if k in ("lifetime_revenue", "outstanding_ar"):
            v = money(v)
        cell = f'<a href="{esc(v)}" target=_blank>open the website page ↗</a>' if k == "url" else esc(v)
        rows.append(f"<tr><td class=k>{esc(labels.get(k, k.replace('_', ' ')))}</td><td>{cell}</td></tr>")
    link = f' · <a href="{esc(crm_url(d["account_id"]))}" target=_blank>open in CRM ↗</a>' if d.get("account_id") else ""
    return f"<div class=pbox><h4>{esc(title)}{link}</h4><table>{''.join(rows)}</table></div>"


def card(p, accounts, renames):
    k = p["kind"]
    _, icon, c, bg, _ = KINDS[k]
    x = explain(p, accounts, renames)
    recs = []
    for title, acc_id, rows in x["records"]:
        link = (f'<a href="{esc(crm_url(acc_id))}" target=_blank>open in CRM ↗</a>' if acc_id
                else "<span>will be created</span>")
        body = "".join(f"<tr><td>{esc(f)}</td>"
                       + (f"<td class=before>{esc(b)}</td>" if b else "<td><span class=empty>—</span></td>")
                       + f"<td class=after>{esc(a)}</td></tr>" for f, b, a in rows)
        recs.append(f"<div class=rec><div class=rh><span>{esc(title)}</span>{link}</div>"
                    f"<table class=diff><colgroup><col class=f><col class=b><col></colgroup>"
                    f"<tr><th>Field</th><th>Now</th><th>After you approve</th></tr>{body}</table></div>")
    notes = "".join(f"<p class=note>📝 Also saves this note on the record: “{esc(n)}”</p>" for n in x["notes"])
    ev = p["evidence"]
    boxes = [proof_box(t, ev[key]) for key, t in (
        ("website", "🌐 Bellhaven's website says"), ("crm", "🗂 The CRM record"), ("survivor", "🗂 The record we keep"),
        ("duplicate", "🗂 The copy"), ("new_owner_account", "🗂 The new owner's record")) if key in ev]
    reasons = []
    if ev.get("match_reason"):
        reasons.append(f"<b>Why it's the same home:</b> {esc(ev['match_reason'])}.")
    if ev.get("duplicate", {}).get("match_reason"):
        reasons.append(f"<b>Why it's a copy:</b> {esc(ev['duplicate']['match_reason'])}.")
    if k == "duplicate" and ev.get("survivor"):
        reasons.append("<b>Which record we keep:</b> checked in this order: already under Bellhaven, past revenue, "
                       "the website's administrator is a contact, most contacts, closest name, same phone."
                       + (f" Here the kept record wins because {esc(ev['kept_because'])}." if ev.get("kept_because") else ""))
    if ev.get("sop"):
        reasons.append(f"<b>Why this fix:</b> {esc(ev['sop'])}")
    proof = (f"<details><summary>Show the proof</summary><div class=proof>{''.join(boxes)}</div>"
             + "".join(f"<p class=reason>{r}</p>" for r in reasons) + "</details>")
    pid = esc(p["id"])
    return (f'<div class="card open" id="{pid}" style="--c:{c};--bg:{bg}"><div class=in>'
            f'<span class=tag>{icon} {esc(x["label"])}</span><h3>{esc(x["headline"])}</h3>'
            f'<p class=problem>{esc(x["problem"])}</p>'
            f'<ul class=steps>{"".join(f"<li>{esc(s)}</li>" for s in x["steps"])}</ul>'
            f'{"".join(recs)}{notes}{proof}</div>'
            f'<div class=actions><input placeholder="Note (optional), e.g. why you rejected it">'
            f'<button class="btn no" onclick="decide(\'{pid}\',\'reject\')">✕ Reject</button>'
            f'<button class="btn ok" onclick="decide(\'{pid}\',\'approve\')">✓ Approve</button></div></div>')


def load_accounts():
    """(accounts by id, error message or '')."""
    try:
        return {a["account_id"]: a for a in crm.list_accounts()}, ""
    except Exception as e:  # network or API failure
        return {}, f"Couldn't read the CRM right now ({e}). The “Now” column may be empty; try refreshing before approving."


def pending_renames(items):
    return {a["account_id"]: a["set"]["name"] for p in items for a in p["actions"]
            if a["op"] == "update" and "name" in a.get("set", {})}


def queue_page(flash=""):
    db = store.connect()
    items = store.list_by_status(db, ["pending"])
    accounts, err = load_accounts()
    if err:
        flash += f"<div class='banner bad'>⚠️ {esc(err)}</div>"
    renames = pending_renames(items)
    how = ("<div class=how><span class=n>1</span><div>Read the card: what's wrong and what will change.</div>"
           "<span class=n>2</span><div>Open “Show the proof” to compare the website and the CRM side by side.</div>"
           "<span class=n>3</span><div>Click <b>Approve</b> to fix the CRM, or <b>Reject</b> to leave it as it is.</div></div>")
    top = stats(db, len(items)) + flash
    if not items:
        body = how + "<div class=nothing><div style='font-size:40px'>🎉</div><h3>All caught up</h3>Nothing is waiting for review.</div>"
        return layout(body, "q", top, 0)
    groups = {k: sorted((p for p in items if p["kind"] == k), key=lambda p: p["title"]) for k in ORDER}
    chips = [f"<button class='chip on' onclick=\"filt('all',this)\">All (<span id=n-all>{len(items)}</span>)</button>"] + [
        f"<button class=chip onclick=\"filt('{k}',this)\">{KINDS[k][1]} {esc(KINDS[k][0])} (<span id=n-c-{k}>{len(v)}</span>)</button>"
        for k, v in groups.items() if v]
    sections = []
    for k, ps in groups.items():
        if not ps:
            continue
        label, icon, _, _, desc = KINDS[k]
        sections.append(f"<div class=group data-kind={k}><h2>{icon} {esc(label)} <span id=n-g-{k} style='color:#94a3b8;"
                        f"font-weight:500'>{len(ps)}</span></h2><p class=gdesc>{esc(desc)}</p>"
                        + "".join(card(p, accounts, renames) for p in ps) + "</div>")
    return layout(how + f"<div class=chips>{''.join(chips)}</div>" + "".join(sections), "q", top, len(items))


def record_links(ids, accounts, roles=None):
    roles = roles or {}
    out = []
    for i in ids:
        name = accounts.get(i, {}).get("name", i)
        role = f" ({roles[i]})" if i in roles else ""
        out.append(f'<a href="{esc(crm_url(i))}" target=_blank title="{esc(i)}">{esc(name)}{esc(role)} ↗</a>')
    return "".join(out)


def decided_page():
    db = store.connect()
    accounts, err = load_accounts()
    decided = sorted(store.list_by_status(db, ["approved", "rejected", "superseded"]),
                     key=lambda p: p["decided_at"] or "", reverse=True)
    rows = []
    for p in decided:
        x = explain(p, accounts, {})
        _, icon, c, bg, _ = KINDS[p["kind"]]
        st = {"approved": ("✓ Approved", "#166534", "#dcfce7"), "rejected": ("✕ Rejected", "#991b1b", "#fee2e2"),
              "superseded": ("No longer needed", "#475569", "#f1f5f9")}[p["status"]]
        refs = list((p["result"] or {}).get("refs", {}).values())
        ids = list(dict.fromkeys([a["account_id"] for a in p["actions"] if a.get("account_id")] + refs))
        rows.append(f"<tr><td><span class=pill style='color:{st[1]};background:{st[2]}'>{st[0]}</span></td>"
                    f"<td><span class=pill style='color:{c};background:{bg}'>{icon} {esc(x['label'])}</span></td>"
                    f"<td>{esc(x['headline'])}<div class=reason>{esc(p['reviewer_comment'] or '')}</div></td>"
                    f"<td>{record_links(ids, accounts, {r: 'new' for r in refs})}"
                    + (f"<form method=post action=/reopen style='margin-top:6px'><input type=hidden name=id value='{esc(p['id'])}'>"
                       f"<button class='btn no' style='padding:5px 10px;font-size:12px'>↩ Undo: back to review</button></form>"
                       if p["status"] == "rejected" else "") + "</td>"
                    f"<td style='font-size:13px;color:#64748b'>{esc(nice_time(p['decided_at']))}</td></tr>")
    banner = f"<div class='banner bad'>⚠️ {esc(err)}</div>" if err else ""
    if not rows:
        return layout(banner + "<div class=nothing>No decisions yet.</div>", "d")
    return layout(banner + "<p class=sub>Everything you approved or rejected. Approved changes are already in the CRM; "
                  "click a record to see it there.</p><div class=panel><table><tr><th>Decision</th><th>Type</th><th>What</th>"
                  "<th>CRM records</th><th>When</th></tr>" + "".join(rows) + "</table></div>", "d")


def report_row_style(outcome, n_accounts, changes=None):
    """(pill text, colour, background, plain-English detail) for one row of the All homes page."""
    if outcome == "confident match":
        return "✓ Correct", "#166534", "#dcfce7", "Nothing to change."
    if outcome.startswith("confident match (+"):
        extra = n_accounts - 1
        return ("👯 Saved twice", *KINDS["duplicate"][2:4],
                f"Details are right, but {extra} extra cop{'y' if extra == 1 else 'ies'} to retire.")
    if outcome.startswith("change of ownership"):
        return ("💰 " + KINDS["chow"][0], *KINDS["chow"][2:4], "New Bellhaven record + link from the old one.")
    if outcome == "new location":
        return ("➕ " + KINDS["create"][0], *KINDS["create"][2:4], "A record will be made.")
    if outcome.startswith("sold to"):
        owner = short_owner(outcome.split("sold to ", 1)[1].split(" (")[0] + " (Parent Account)")
        how = "link from the old record" if "CHOW" in outcome else "old record retired as a copy"
        return "🚪 Left Bellhaven", "#b45309", "#fef3c7", f"Now belongs to {owner}: {how}."
    if outcome.startswith("not on website (already"):
        return ("❓ " + KINDS["not_listed"][0], *KINDS["not_listed"][2:4], "Already flagged Needs Review for the sales team.")
    if outcome.startswith("not on website"):
        return ("❓ " + KINDS["not_listed"][0], *KINDS["not_listed"][2:4], "Flag for the sales team to check.")
    changes = changes or []
    has_owner = any(field == "owner" for field, _, _ in changes)
    pretty = [f"Owner: {short_owner(old) or 'no owner'} → Bellhaven" if field == "owner"
              else f"{field.capitalize()}: {old} → {new}" for field, old, new in changes]
    extra = n_accounts - 1
    if extra:
        pretty.append(f"plus {extra} extra cop{'y' if extra == 1 else 'ies'} to retire")
    kind = "reparent" if has_owner else "update"
    return (f"{KINDS[kind][1]} {KINDS[kind][0]}", *KINDS[kind][2:4], " · ".join(pretty))


def report_page():
    run = store.latest_run(store.connect())
    if not run:
        return layout("<div class=nothing>No checks have run yet.</div>", "r")
    accounts, err = load_accounts()
    rows = []
    for r in run["report"]:
        pill, c, bg, detail = report_row_style(r["outcome"], len(r["accounts"]), r.get("changes"))
        roles = ({r["accounts"][0]: "kept", **{a: "copy" for a in r["accounts"][1:]}}
                 if len(r["accounts"]) > 1 and "sold to" not in r["outcome"] else {})
        rows.append(f"<tr><td><b>{esc(r['location'].replace('(CRM only) ', ''))}</b></td>"
                    f"<td><span class=pill style='color:{c};background:{bg}'>{esc(pill)}</span>"
                    f"<div class=reason>{esc(detail)}</div></td>"
                    f"<td>{record_links(r['accounts'], accounts, roles) or '<span class=empty>none yet</span>'}</td></tr>")
    banner = f"<div class='banner bad'>⚠️ {esc(err)}</div>" if err else ""
    return layout(banner + f"<p class=sub>Last checked {esc(nice_time(run['started_at']))}. Every home on Bellhaven's website, "
                  f"plus Bellhaven records in the CRM that the website no longer lists. This shows what the check found; "
                  f"the CRM only changes when you approve a fix.</p>"
                  "<div class=panel><table><tr><th>Home</th><th>What we found</th><th>CRM records</th></tr>"
                  + "".join(rows) + "</table></div>", "r")


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, status=200, ctype="text/html; charset=utf-8"):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        url = urlparse(self.path)
        try:
            if url.path == "/":
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                flash = ""
                if "new" in q:
                    flash = (f"<div class='banner good'>↻ Checked again: {esc(q['new'])} new suggestions, "
                             f"{esc(q.get('known', 0))} already known, {esc(q.get('gone', 0))} no longer needed.</div>")
                elif "error" in q:
                    flash = f"<div class='banner bad'>⚠️ The check could not finish: {esc(q['error'])}</div>"
                self._send(queue_page(flash))
            elif url.path == "/decided":
                self._send(decided_page())
            elif url.path == "/report":
                self._send(report_page())
            else:
                self._send("Not found", 404)
        except Exception as e:
            self._send(f"<p>Something went wrong: {esc(e)}</p><p><a href='/'>Back</a></p>", 500)

    def _same_origin(self):
        src = self.headers.get("Origin") or self.headers.get("Referer") or ""
        host = urlparse(src).netloc
        return host in (f"localhost:{PORT}", f"127.0.0.1:{PORT}")

    def do_POST(self):
        if not self._same_origin():
            return self._send("Forbidden: requests must come from the review app itself.", 403)
        length = int(self.headers.get("Content-Length", 0))
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
        path = urlparse(self.path).path
        if path == "/run":
            try:
                s = pipeline.run()
                return self._redirect("/?" + urlencode(dict(new=s["new"], known=s["already_known"], gone=s["superseded"])))
            except Exception as e:
                return self._redirect("/?" + urlencode(dict(error=str(e)[:200])))
        if path == "/reopen":
            store.reopen(store.connect(), form.get("id", ""))
            return self._redirect("/decided")
        if path == "/api/decide":
            try:
                result = self.decide(form)
            except Exception as e:
                result = dict(ok=False, message=f"⚠️ {esc(e)}")
            return self._send(json.dumps(result), ctype="application/json")
        self._send("Not found", 404)

    def decide(self, form):
        db = store.connect()
        p = store.get(db, form.get("id", ""))
        if not p or p["status"] != "pending":
            return dict(ok=False, message="This suggestion was already decided. Refresh the page.")
        comment = form.get("comment", "")
        if form.get("decision") not in ("approve", "reject"):
            return dict(ok=False, message="Unknown decision. Refresh the page and try again.")
        if form.get("decision") == "reject":
            store.decide(db, p["id"], "rejected", comment)
            return dict(ok=True, message="✕ Rejected. Nothing was changed in the CRM, and this won't be suggested again.")
        try:
            result = applier.apply(p)
        except (applier.StaleProposal, crm.CRMError, OSError) as e:
            msg = str(e)
            return dict(ok=False, message=esc(msg) if msg.startswith("Partly saved") else f"Not saved: {esc(msg)}")
        store.decide(db, p["id"], "approved", comment, result)
        accounts, _ = load_accounts()
        refs = list(result["refs"].values())
        ids = list(dict.fromkeys([a["account_id"] for a in p["actions"] if a.get("account_id")] + refs))
        links = " · ".join(f'<a href="{esc(crm_url(i))}" target=_blank>see “{esc(accounts.get(i, {}).get("name", i))}”'
                           f'{" (new)" if i in refs else ""} in the CRM ↗</a>' for i in ids)
        return dict(ok=True, message=f"✓ Approved and saved to the CRM. {links}")

    def log_message(self, fmt, *args):
        pass


def main():
    print(f"Review app on http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
