"""Match website locations to CRM accounts and turn the differences into proposals.

A proposal is a list of CRM actions plus the evidence a reviewer needs. Nothing in
this module writes to the CRM; see apply.py for that.

Outcomes per website location
  confident match   one account at the address, under Bellhaven, details agree -> no proposal
  needs fix         wrong parent, outdated name or address               -> "update" proposal
  change of owner   wrong parent AND revenue history AND outstanding AR  -> "chow" proposal (SOP)
  duplicates        more than one account for the same facility           -> one "duplicate" proposal per extra copy
  new location      no account for the facility                           -> "create" proposal
Outcomes per CRM account under the Bellhaven parent that is not on the website
  moved to another owner (another account exists at the same address)    -> "chow" link or "duplicate"
  otherwise                                                               -> "not_listed" (status Needs Review)
"""
import difflib
import hashlib
import json
import re

from .config import PARENT_NAME

STREET_WORDS = {
    "street": "st", "avenue": "ave", "av": "ave", "road": "rd", "lane": "ln", "boulevard": "blvd",
    "drive": "dr", "court": "ct", "place": "pl", "pk": "pike", "pke": "pike", "parkway": "pkwy",
    "highway": "hwy", "circle": "cir", "terrace": "ter", "square": "sq",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northwest": "nw", "northeast": "ne", "southwest": "sw", "southeast": "se",
}
NAME_WORDS = {"rehab": "rehabilitation", "centre": "center", "&": "and", "the": ""}
# Website care offerings -> CRM care_type values (used only when creating accounts).
CARE_TYPES = {"Short-Term Rehabilitation & Nursing": "Skilled Nursing", "Memory Support": "Memory Care",
              "Assisted Living": "Assisted Living", "Independent Living": "Independent Living"}


def norm_street(s):
    words = re.sub(r"[.,#]", " ", (s or "").lower()).split()
    return " ".join(STREET_WORDS.get(w, w) for w in words)


def norm_name(s):
    s = (s or "").lower().replace("health care", "healthcare").replace("&", " & ")
    words = re.sub(r"[^a-z0-9& ]", " ", s).split()
    return " ".join(w for w in (NAME_WORDS.get(w, w) for w in words) if w)


def name_similarity(a, b):
    return difflib.SequenceMatcher(None, norm_name(a), norm_name(b)).ratio()


def is_parent_account(a):
    return a["name"].endswith("(Parent Account)")


def same_address(loc, acc):
    """(matched, detail). Same normalized street in the same city or zip."""
    if not acc["billing_street"] or norm_street(loc["street"]) != norm_street(acc["billing_street"]):
        return False, ""
    if loc["zip"] == acc["billing_zip"]:
        return True, "same street address and zip"
    if loc["city"].lower() == acc["billing_city"].lower() and loc["state"] == acc["billing_state"]:
        return True, f"same street address and city (zip differs: {acc['billing_zip']} vs {loc['zip']})"
    return False, ""


def same_facility(loc, acc):
    """Return a reason string if acc looks like the CRM record for website location loc."""
    ok, why = same_address(loc, acc)
    if ok:
        return why
    sim = name_similarity(loc["name"], acc["name"])
    if sim >= 0.9 and loc["city"].lower() == acc["billing_city"].lower() and loc["state"] == acc["billing_state"]:
        return f"same name ({sim:.0%} similar) in the same city; street differs"
    return ""


def has_billing_hold(acc):
    """SOP: revenue history AND outstanding AR means the billing team needs the old account kept."""
    return (acc.get("lifetime_revenue") or 0) > 0 and (acc.get("outstanding_ar") or 0) > 0


def proposal(kind, subject, title, actions, evidence):
    body = json.dumps({"kind": kind, "subject": subject, "actions": actions}, sort_keys=True)
    return dict(id=hashlib.sha1(body.encode()).hexdigest()[:16], kind=kind, subject=subject,
                title=title, actions=actions, evidence=evidence)


def account_summary(a, contacts):
    names = [f"{c['name']} ({c['title']})" for c in contacts.get(a["account_id"], [])]
    return dict(account_id=a["account_id"], name=a["name"], parent=a["parent_name"] or "(none)",
                address=f"{a['billing_street']}, {a['billing_city']}, {a['billing_state']} {a['billing_zip']}",
                care_type=a["care_type"], status=a["status"], phone=a["phone"],
                lifetime_revenue=a["lifetime_revenue"], outstanding_ar=a["outstanding_ar"],
                contacts=", ".join(names) or "(none)", note=a["note"])


def location_summary(loc):
    return dict(name=loc["name"], address=f"{loc['street']}, {loc['city']}, {loc['state']} {loc['zip']}",
                care_offerings=", ".join(loc["care_offerings"]), administrator=loc["administrator"],
                phone=loc["phone"], url=loc["url"])


def build(locations, accounts, contacts_list):
    """Return (proposals, report). report lists every classification, including no-change matches."""
    parent = next(a for a in accounts if a["name"] == PARENT_NAME)
    pid = parent["account_id"]
    by_id = {a["account_id"]: a for a in accounts}
    contacts = {}
    for c in contacts_list:
        if c.get("is_active", True):
            contacts.setdefault(c["account_id"], []).append(c)
    # Accounts already resolved by an earlier decision are not candidates: duplicates point to
    # their survivor and CHOW accounts point to the current account.
    live = [a for a in accounts if not is_parent_account(a)
            and not a["duplicate_of_account"] and not a["chow_current_account"]]
    proposals, report, used = [], [], set()

    def admin_matches(loc, acc):
        return any(c["name"].lower() == loc["administrator"].lower() for c in contacts.get(acc["account_id"], []))

    for loc in locations:
        matches = [(a, why) for a in live if (why := same_facility(loc, a))]
        site = location_summary(loc)
        if not matches:
            near = [a for a in live if name_similarity(loc["name"], a["name"]) >= 0.75
                    or (a["billing_city"].lower() == loc["city"].lower() and name_similarity(loc["name"], a["name"]) >= 0.45)]
            evidence = dict(website=site, why="No CRM account at this address or with this name in this city.",
                            rejected_candidates=[dict(account_summary(a, contacts),
                                                      reason=f"name {name_similarity(loc['name'], a['name']):.0%} similar but "
                                                             f"different address ({a['billing_street']}, {a['billing_city']}, {a['billing_state']})"
                                                             + ("; administrator differs" if not admin_matches(loc, a) else ""))
                                                 for a in near])
            fields = dict(name=loc["name"], parent_id=pid, billing_street=loc["street"], billing_city=loc["city"],
                          billing_state=loc["state"], billing_zip=loc["zip"], phone=loc["phone"], status="Active",
                          care_type=CARE_TYPES.get(loc["care_offerings"][0], "") if loc["care_offerings"] else "")
            proposals.append(proposal("create", loc["slug"], f"New location: {loc['name']} ({loc['city']}, {loc['state']})",
                                      [dict(op="create", ref="new", fields=fields,
                                            note=f"Created from Bellhaven website listing {loc['url']}")], evidence))
            report.append(dict(location=loc["name"], outcome="new location", accounts=[]))
            continue

        # Pick the surviving record when several accounts describe the same facility.
        # A record already under Bellhaven wins first: if a copy under the old owner has a billing
        # hold, it is linked to that record (CHOW) instead of creating yet another account.
        def rank(item):
            a, _ = item
            return (-(a["parent_id"] == pid), -(a["lifetime_revenue"] > 0), -admin_matches(loc, a),
                    -len(contacts.get(a["account_id"], [])), -name_similarity(loc["name"], a["name"]),
                    -(a["phone"] == loc["phone"]), a["account_id"])
        rules = ["is already under Bellhaven", "has past revenue", "has the website's administrator as a contact",
                 "has more contacts", "has the name closest to the website", "has the website's phone number"]
        matches.sort(key=rank)
        survivor, survivor_why = matches[0]
        used.update(a["account_id"] for a, _ in matches)
        acc_ev = [dict(account_summary(a, contacts), match_reason=why) for a, why in matches]

        fixes, reasons, changes = {}, [], []
        def change(field, label, old, new):
            fixes[field] = new
            reasons.append(f"{label} '{old}' -> '{new}'")
            changes.append((label, old, new))
        if survivor["name"] != loc["name"]:
            change("name", "name", survivor["name"], loc["name"])
        if norm_street(survivor["billing_street"]) != norm_street(loc["street"]):
            change("billing_street", "street", survivor["billing_street"], loc["street"])
        if survivor["billing_zip"] != loc["zip"]:
            change("billing_zip", "zip", survivor["billing_zip"], loc["zip"])
        if survivor["billing_city"].lower() != loc["city"].lower():
            change("billing_city", "city", survivor["billing_city"], loc["city"])
        if survivor["status"] != "Active":
            change("status", "status", survivor["status"], "Active")
        wrong_parent = survivor["parent_id"] != pid
        if wrong_parent:
            reasons.append(f"parent '{survivor['parent_name'] or '(none)'}' -> '{PARENT_NAME}'")
            changes.append(("owner", survivor["parent_name"] or "", PARENT_NAME))
        chow_create = wrong_parent and has_billing_hold(survivor)

        # Extra copies of the same facility. When the survivor itself goes through the CHOW SOP, the
        # copies must point at the new Bellhaven record, so their writes join that proposal.
        target = "$new" if chow_create else survivor["account_id"]
        target_label = "the new Bellhaven record" if chow_create else f"{survivor['account_id']} ({loc['name']})"
        copy_actions = []
        for dup, why in matches[1:]:
            a_key, b_key = rank(matches[0]), rank((dup, why))
            decided = next((rules[i] for i in range(len(rules)) if a_key[i] != b_key[i]), None)
            kept_because = (f"it {decided}" if decided else
                            "all records tie on every rule (no revenue, contacts or Bellhaven parent), so the lowest id is kept")
            ev = dict(website=site, survivor=account_summary(survivor, contacts),
                      duplicate=dict(account_summary(dup, contacts), match_reason=why), kept_because=kept_because)
            if dup["parent_id"] != pid and has_billing_hold(dup):
                # SOP: an old-owner record with revenue and unpaid AR is never retired, only linked.
                ev["sop"] = (f"This copy is under {dup['parent_name'] or 'no owner'} and has ${dup['lifetime_revenue']:,} in past "
                             f"revenue and ${dup['outstanding_ar']:,} unpaid, so billing needs it kept as it is. It only "
                             f"gets a link to {target_label}.")
                act = dict(op="update", account_id=dup["account_id"], expect=dict(chow_current_account=""),
                           set=dict(chow_current_account=target), note=None)
                kind, title = "chow", f"Change of ownership: {dup['name']} -> {survivor['name']}"
            else:
                left = [c["name"] for c in contacts.get(dup["account_id"], [])]
                act = dict(op="update", account_id=dup["account_id"],
                           expect=dict(duplicate_of_account="", status=dup["status"]),
                           set=dict(duplicate_of_account=target, status="Inactive"),
                           note=f"Duplicate of {target_label}, {loc['street']}. Marked by Bellhaven website sync."
                                + (f" Contacts still on this record, move by hand: {', '.join(left)}." if left else ""))
                kind, title = "duplicate", f"Duplicate: {dup['name']} -> {survivor['name']}"
            if chow_create:
                copy_actions.append(act)
            else:
                proposals.append(proposal(kind, dup["account_id"], title, [act], ev))

        if not fixes and not wrong_parent:
            outcome = "confident match" + (f" (+{len(matches) - 1} duplicate)" if len(matches) > 1 else "")
            report.append(dict(location=loc["name"], outcome=outcome, accounts=[a["account_id"] for a, _ in matches]))
            continue

        ev = dict(website=site, crm=acc_ev[0], match_reason=survivor_why, changes=reasons)
        if chow_create:
            # SOP: keep the old account exactly as it is, create a new one under Bellhaven, link them.
            ev["sop"] = (f"The old record has ${survivor['lifetime_revenue']:,} in past revenue and ${survivor['outstanding_ar']:,} "
                         "unpaid. When both are above zero, billing needs the old record kept as it is, so a new Bellhaven "
                         "record is made and the old one only gets a link to it."
                         + (f" The {len(copy_actions)} other cop{'y' if len(copy_actions) == 1 else 'ies'} of this home "
                            "are pointed at the new record in the same step." if copy_actions else ""))
            fields = dict(name=loc["name"], parent_id=pid, billing_street=loc["street"], billing_city=loc["city"],
                          billing_state=loc["state"], billing_zip=loc["zip"], phone=loc["phone"] or survivor["phone"],
                          care_type=survivor["care_type"], status="Active")
            actions = [dict(op="create", ref="new", fields=fields,
                            note=f"Change of ownership: replaces {survivor['account_id']} ({survivor['name']}, "
                                 f"formerly under {survivor['parent_name'] or 'no parent'}). Old account kept for billing."),
                       dict(op="update", account_id=survivor["account_id"],
                            expect=dict(parent_id=survivor["parent_id"], chow_current_account=""),
                            set=dict(chow_current_account="$new"), note=None)] + copy_actions
            proposals.append(proposal("chow", survivor["account_id"], f"Change of ownership: {loc['name']}", actions, ev))
            report.append(dict(location=loc["name"], outcome="change of ownership (SOP: new account)",
                               accounts=[a["account_id"] for a, _ in matches]))
        else:
            if wrong_parent:
                fixes["parent_id"] = pid
                ev["sop"] = (f"Past revenue ${survivor['lifetime_revenue']:,}, unpaid ${survivor['outstanding_ar']:,}. "
                             "The billing rule only applies when both are above zero, so the record can simply be moved.")
            expect = {k: survivor[k] for k in fixes}
            kind = "reparent" if wrong_parent else "update"
            proposals.append(proposal(kind, survivor["account_id"],
                                      f"{'Re-parent' if wrong_parent else 'Fix'}: {survivor['name']}"
                                      + (f" -> {loc['name']}" if "name" in fixes else ""),
                                      [dict(op="update", account_id=survivor["account_id"], expect=expect, set=fixes,
                                            note="Updated from Bellhaven website: " + "; ".join(reasons))], ev))
            report.append(dict(location=loc["name"], outcome="match needs fix: " + "; ".join(reasons),
                               changes=changes, accounts=[a["account_id"] for a, _ in matches]))

    # Accounts still under the Bellhaven parent that the website no longer lists.
    for a in live:
        if a["parent_id"] != pid or a["account_id"] in used:
            continue
        others = [o for o in live if o["account_id"] != a["account_id"] and o["parent_id"] != pid
                  and o["billing_street"] and norm_street(o["billing_street"]) == norm_street(a["billing_street"])
                  and o["billing_zip"] == a["billing_zip"]]
        ev = dict(crm=account_summary(a, contacts),
                  why="Under the Bellhaven parent but not listed anywhere on the Bellhaven website.")
        if others:
            new = others[0]
            ev["new_owner_account"] = account_summary(new, contacts)
            if has_billing_hold(a):
                ev["sop"] = (f"The home now has a record under its new owner ({new['name']}). The old record has "
                             f"${a['lifetime_revenue']:,} in past revenue and ${a['outstanding_ar']:,} unpaid, so billing needs "
                             f"it kept as it is; it only gets a link to the new owner's record.")
                actions = [dict(op="update", account_id=a["account_id"], expect=dict(chow_current_account=""),
                                set=dict(chow_current_account=new["account_id"]), note=None)]
                proposals.append(proposal("chow", a["account_id"], f"Left Bellhaven: {a['name']} -> {new['name']}", actions, ev))
                report.append(dict(location=f"(CRM only) {a['name']}", outcome=f"sold to {new['parent_name']} (CHOW link)",
                                   accounts=[a["account_id"], new["account_id"]]))
            else:
                ev["sop"] = "No unpaid balance with past revenue, so this old Bellhaven record is retired as a copy of the new owner's record."
                actions = [dict(op="update", account_id=a["account_id"], expect=dict(duplicate_of_account="", status=a["status"]),
                                set=dict(duplicate_of_account=new["account_id"], status="Inactive"),
                                note=f"Facility no longer Bellhaven; current account is {new['account_id']} ({new['name']}).")]
                proposals.append(proposal("duplicate", a["account_id"], f"Left Bellhaven: {a['name']} -> {new['name']}", actions, ev))
                report.append(dict(location=f"(CRM only) {a['name']}", outcome=f"sold to {new['parent_name']} (duplicate)",
                                   accounts=[a["account_id"], new["account_id"]]))
        elif a["status"] == "Needs Review":
            report.append(dict(location=f"(CRM only) {a['name']}", outcome="not on website (already flagged Needs Review)",
                               accounts=[a["account_id"]]))
        elif a["status"] != "Inactive":
            ev["sop"] = ("We don't know who owns it now, so the owner is left as is and the record is flagged "
                         "Needs Review for the sales team to check.")
            actions = [dict(op="update", account_id=a["account_id"], expect=dict(status=a["status"]),
                            set=dict(status="Needs Review"),
                            note="No longer listed on the Bellhaven website; ownership needs to be confirmed.")]
            proposals.append(proposal("not_listed", a["account_id"], f"Not on website: {a['name']} ({a['billing_city']}, {a['billing_state']})", actions, ev))
            report.append(dict(location=f"(CRM only) {a['name']}", outcome="not on website -> Needs Review",
                               accounts=[a["account_id"]]))
    return proposals, report
