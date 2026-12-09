"""Offline tests: matching on a saved snapshot, re-run safety, and the CHOW write order.
Run: python -m unittest discover tests"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["BELLHAVEN_DB"] = str(Path(tempfile.mkdtemp()) / "test.db")
from bellhaven_sync import apply as applier, match, store  # noqa: E402

SNAP = json.loads((Path(__file__).parent / "snapshot.json").read_text())


def build():
    return match.build(SNAP["locs"], SNAP["accs"], SNAP["cons"])


class FreshDB(unittest.TestCase):
    def setUp(self):
        store.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"


class MatchTests(FreshDB):
    def test_traps(self):
        props, report = build()
        by_title = {p["title"]: p for p in props}
        outcome = {r["location"]: r["outcome"] for r in report}
        # Same name, different state: a new facility, not the Colorado account.
        self.assertEqual(outcome["Amberly Manor"], "new location")
        # "Carlisle, PA" must not match "New Carlisle, OH".
        self.assertEqual(outcome["Bellhaven of Carlisle"], "new location")
        self.assertTrue(outcome["Bellhaven of New Carlisle"].startswith("confident match"))
        # Revenue + AR under the wrong parent -> SOP path, old account only gets chow_current_account.
        chow = by_title["Change of ownership: Bellhaven of Tiffin"]
        self.assertEqual([a["op"] for a in chow["actions"]], ["create", "update"])
        self.assertEqual(chow["actions"][1]["set"], {"chow_current_account": "$new"})
        # Revenue but no AR -> re-parent directly.
        self.assertIn("parent_id", by_title["Re-parent: Bellhaven Crossings of Lima"]["actions"][0]["set"])
        # Sandusky moved to Millstone: link to the existing Millstone account.
        self.assertIn("Left Bellhaven: Bellhaven of Sandusky -> Millstone Care of Sandusky", by_title)

    def test_rerun_is_safe(self):
        db = store.connect()
        props, report = build()
        first = store.save_run(db, props, report)
        store.decide(db, props[0]["id"], "rejected")
        second = store.save_run(db, *build())
        self.assertEqual(second["new"], 0)
        self.assertEqual(store.get(db, props[0]["id"])["status"], "rejected")
        self.assertEqual(first["new"], len(props))


def simulate_approve_all(accounts, proposals):
    """Apply every proposal to an in-memory copy of the CRM, the way apply.py would."""
    accs = {a["account_id"]: dict(a) for a in accounts}
    for n, p in enumerate(proposals):
        refs = {}
        for act in p["actions"]:
            if act["op"] == "create":
                new_id = f"NEW{n}"
                refs[act["ref"]] = new_id
                parent = accs[act["fields"]["parent_id"]]["name"]
                base = dict(account_id=new_id, parent_name=parent, lifetime_revenue=0, outstanding_ar=0,
                            chow_current_account="", duplicate_of_account="", note="", status="Active",
                            care_type="", phone="", created_by_candidate=True)
                accs[new_id] = {**base, **act["fields"]}
            else:
                for k, v in act["set"].items():
                    v = refs.get(v[1:], v) if isinstance(v, str) and v.startswith("$") else v
                    accs[act["account_id"]][k] = v
                    if k == "parent_id":
                        accs[act["account_id"]]["parent_name"] = accs[v]["name"]
    return list(accs.values())


class EndStateTests(FreshDB):
    def test_approving_everything_leaves_nothing_to_do(self):
        props, _ = build()
        after = simulate_approve_all(SNAP["accs"], props)
        again, report = match.build(SNAP["locs"], after, SNAP["cons"])
        self.assertEqual(again, [], [p["title"] for p in again])
        self.assertEqual(sum(r["outcome"] == "confident match" for r in report), len(SNAP["locs"]))

    def test_superseded_item_comes_back(self):
        db = store.connect()
        props, report = build()
        store.save_run(db, props, report)
        store.save_run(db, props[1:], report)          # first item missing this run -> superseded
        self.assertEqual(store.get(db, props[0]["id"])["status"], "superseded")
        store.save_run(db, props, report)              # needed again -> back in the queue
        self.assertEqual(store.get(db, props[0]["id"])["status"], "pending")


class ApplyTests(unittest.TestCase):
    def test_chow_creates_then_links(self):
        props, _ = build()
        chow = next(p for p in props if p["title"] == "Change of ownership: Bellhaven of Marietta")
        old = next(a for a in SNAP["accs"] if a["account_id"] == chow["subject"])
        calls = []
        with mock.patch.object(applier.crm, "get_account", return_value=old), \
             mock.patch.object(applier.crm, "list_accounts", return_value=SNAP["accs"]), \
             mock.patch.object(applier.crm, "create_account", side_effect=lambda f: calls.append(("create", f)) or {"account_id": "NEW1"}), \
             mock.patch.object(applier.crm, "update_account", side_effect=lambda i, f: calls.append(("update", i, f))):
            applier.apply(chow)
        self.assertEqual(calls[0][0], "create")
        self.assertEqual(calls[1], ("update", old["account_id"], {"chow_current_account": "NEW1"}))

    def test_stale_proposal_is_refused(self):
        props, _ = build()
        p = next(p for p in props if p["kind"] == "reparent")
        changed = dict(next(a for a in SNAP["accs"] if a["account_id"] == p["subject"]), parent_id="SOMEONE_ELSE")
        with mock.patch.object(applier.crm, "get_account", return_value=changed), \
             mock.patch.object(applier.crm, "update_account") as upd:
            with self.assertRaises(applier.StaleProposal):
                applier.apply(p)
            upd.assert_not_called()


def acc(**over):
    base = dict(account_id="X", name="", parent_id="", parent_name="", status="Active", note="", care_type="",
                phone="", billing_street="", billing_city="", billing_state="", billing_zip="", lifetime_revenue=0,
                outstanding_ar=0, chow_current_account="", duplicate_of_account="", created_by_candidate=False)
    return {**base, **over}


class BillingRuleTests(FreshDB):
    def _old(self, title):
        props, _ = build()
        p = next(p for p in props if p["title"] == title)
        return p, next(a for a in SNAP["accs"] if a["account_id"] == p["subject"])

    def test_half_finished_chow_is_finished_by_linking(self):
        # The new Bellhaven record exists but the old record was never linked: link it, don't make a third record.
        p, old = self._old("Change of ownership: Bellhaven of Tiffin")
        made = {**old, **p["actions"][0]["fields"], "account_id": "NEWT", "lifetime_revenue": 0, "outstanding_ar": 0,
                "parent_name": match.PARENT_NAME}
        props, _ = match.build(SNAP["locs"], SNAP["accs"] + [made], SNAP["cons"])
        mine = [x for x in props if old["account_id"] in [a.get("account_id") for a in x["actions"]]]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["kind"], "chow")
        self.assertEqual(mine[0]["actions"], [dict(op="update", account_id=old["account_id"],
                                                   expect=dict(chow_current_account=""),
                                                   set=dict(chow_current_account="NEWT"), note=None)])
        self.assertFalse(any(a["op"] == "create" for x in props for a in x["actions"]
                             if a.get("fields", {}).get("name") == made["name"]))

    def test_copy_with_billing_hold_is_never_retired(self):
        # A copy under an old owner with revenue AND AR next to a Bellhaven survivor: link only.
        props0, _ = build()
        dup_prop = next(p for p in props0 if p["kind"] == "duplicate")
        keep = dup_prop["actions"][0]["set"]["duplicate_of_account"]
        k = next(a for a in SNAP["accs"] if a["account_id"] == keep)
        other_parent = next(a for a in SNAP["accs"] if a["account_id"] != k["parent_id"] and not a["parent_id"])
        held = acc(account_id="HELD", name=k["name"], parent_id=other_parent["account_id"],
                   parent_name=other_parent["name"], billing_street=k["billing_street"], billing_city=k["billing_city"],
                   billing_state=k["billing_state"], billing_zip=k["billing_zip"], lifetime_revenue=9000,
                   outstanding_ar=500)
        props, _ = match.build(SNAP["locs"], SNAP["accs"] + [held], SNAP["cons"])
        mine = [x for x in props if x["subject"] == "HELD"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["kind"], "chow")
        self.assertEqual(mine[0]["actions"][0]["set"], {"chow_current_account": keep})

    def test_copies_of_a_chow_home_point_at_the_new_record(self):
        p, old = self._old("Change of ownership: Bellhaven of Marietta")
        copy = acc(account_id="COPY", name=old["name"], parent_id=old["parent_id"], parent_name=old["parent_name"],
                   billing_street=old["billing_street"], billing_city=old["billing_city"],
                   billing_state=old["billing_state"], billing_zip=old["billing_zip"])
        props, _ = match.build(SNAP["locs"], SNAP["accs"] + [copy], SNAP["cons"])
        chow = next(x for x in props if x["title"] == "Change of ownership: Bellhaven of Marietta")
        self.assertFalse(any(x["subject"] == "COPY" for x in props if x is not chow))
        last = chow["actions"][-1]
        self.assertEqual((last["account_id"], last["set"]),
                         ("COPY", {"duplicate_of_account": "$new", "status": "Inactive"}))
        after = simulate_approve_all(SNAP["accs"] + [copy], props)
        self.assertEqual(match.build(SNAP["locs"], after, SNAP["cons"])[0], [])


class AppTests(FreshDB):
    def test_unknown_decision_does_not_approve(self):
        from bellhaven_sync import app
        db = store.connect()
        props, report = build()
        store.save_run(db, props, report)
        with mock.patch.object(app.applier, "apply") as ap:
            r = app.Handler.decide(None, {"id": props[0]["id"], "decision": "maybe"})
        self.assertFalse(r["ok"])
        ap.assert_not_called()
        self.assertEqual(store.get(db, props[0]["id"])["status"], "pending")

    def test_report_handles_apostrophes(self):
        from bellhaven_sync import app
        _, _, _, detail = app.report_row_style("match needs fix: x", 1, [("name", "St. Mary's Home", "Bellhaven of Mary's")])
        self.assertEqual(detail, "Name: St. Mary's Home → Bellhaven of Mary's")


if __name__ == "__main__":
    unittest.main()
