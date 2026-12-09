"""Write an approved proposal to the CRM. Only the review app calls this.

Before writing, each touched account is re-read and compared with the values the
proposal expected. If someone changed the account since the pipeline ran, the
write is refused and the reviewer is told to re-run the pipeline."""
from datetime import date

from . import crm

class StaleProposal(Exception):
    pass

def _with_note(existing, text):
    line = f"[Bellhaven sync {date.today().isoformat()}] {text}"
    return f"{existing}\n{line}" if existing else line

def _find_existing_create(fields):
    """If an earlier approval created this account but failed afterwards, reuse it instead of creating twice."""
    for a in crm.list_accounts():
        if (a.get("created_by_candidate") and not a.get("duplicate_of_account") and a.get("status") != "Inactive"
                and a["name"] == fields["name"]
                and a["billing_zip"] == fields["billing_zip"] and a["parent_id"] == fields["parent_id"]):
            return a
    return None

def apply(proposal):
    """Run the proposal's actions in order. Returns a log of what was written."""
    log, refs = [], {}
    for act in proposal["actions"]:
        if act["op"] != "update":
            continue
        current = crm.get_account(act["account_id"])
        for k, v in act.get("expect", {}).items():
            if (current.get(k) or "") != (v or ""):
                raise StaleProposal(f"{act['account_id']}.{k} is now {current.get(k)!r}, expected {v!r}. Re-run the pipeline.")
    try:
        _run(proposal, log, refs)
    except Exception as e:
        if log:  # something was already written; say so, a retry reuses it
            raise crm.CRMError(f"Partly saved ({'; '.join(log)}), then failed: {e}. Click Approve again to finish.") from e
        raise
    return dict(log=log, refs=refs)

def _run(proposal, log, refs):
    for act in proposal["actions"]:
        if act["op"] == "create":
            fields = dict(act["fields"])
            existing = _find_existing_create(fields)
            if existing:
                refs[act["ref"]] = existing["account_id"]
                log.append(f"reused account {existing['account_id']} created earlier")
                continue
            if act.get("note"):
                fields["note"] = _with_note("", act["note"])
            created = crm.create_account(fields)
            refs[act["ref"]] = created["account_id"]
            log.append(f"created {created['account_id']} {fields['name']}")
        else:
            fields = {k: refs.get(v[1:], v) if isinstance(v, str) and v.startswith("$") else v
                      for k, v in act["set"].items()}
            if act.get("note"):
                fields["note"] = _with_note(crm.get_account(act["account_id"]).get("note", ""), act["note"])
            crm.update_account(act["account_id"], fields)
            log.append(f"updated {act['account_id']}: " + ", ".join(f"{k}={v}" for k, v in fields.items() if k != "note"))
