"""Thin client for the CRM sandbox API."""
import json
import urllib.error
import urllib.parse
import urllib.request

from .config import API, TOKEN

class CRMError(Exception):
    pass

def _call(method, path, body=None, params=None):
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise CRMError(f"{method} {path} -> {e.code}: {e.read().decode()[:300]}") from None

def _all(path):
    rows, page = [], 1
    while True:
        r = _call("GET", path, params={"page": page, "page_size": 100})
        rows += r["data"]
        if len(rows) >= r["total"] or not r["data"]:
            return rows
        page += 1

def list_accounts():
    return _all("/accounts")

def list_contacts():
    return _all("/contacts")

def get_account(account_id):
    return _call("GET", f"/accounts/{account_id}")

def update_account(account_id, fields):
    return _call("PATCH", f"/accounts/{account_id}", fields)

def create_account(fields):
    return _call("POST", "/accounts", fields)
