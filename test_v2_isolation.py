"""Cross-rollout isolation (security audit, 9 Nov 2026). SQLite has no row-level security: who may
reach which rollout is decided in the routes (load_project, project_scope, project_role_required).
This is the proof that stays. Rollout 2 holds one of every child object, each carrying a marker;
then every route in the URL map is tried

- as the Customer, Reseller and Contractor of rollout 1: rollout 2 and its objects are refused
  on access (403 or 404, never a 400 that a real body would turn into a 200), and the marker is
  in no reply, list, search or export, also when rollout 2's id rides in the query or the body;
- as Admin with rollout 1's address and rollout 2's object id: refused (the id alone opens nothing);
- as staff who are not on rollout 2: every write is refused on access but the ones named, with
  the reason, in STAFF_MAY.

The routes come from the URL map, so a new route is tried the day it is added. A route with a
whole-number argument this file does not know FAILS: seed a row for it in _seed, or name it in
WORKSPACE when it is not a rollout's (a template, a user). It is never skipped.

What this cannot see (the security review of 14 Nov 2026), each covered where named or not at all:
the link-token doors (guest link, calendar feed, sign-in and sign-up links: test_app, test_v2_hardening);
/api/v1 with a Bearer token (a token reads every rollout by design, docs/API_V1.md); a leak that
does not carry the marker text (a count, a date, a colour) or sits inside a PDF or a zip; who sees
what inside one rollout (the approver, the partner cut: test_v2_approver, test_app); and what mail,
digests and the weekly report carry.

Run with: python -m unittest test_v2_isolation"""
import logging
import sqlite3
from contextlib import closing
from unittest.mock import patch

import test_v18_meta as meta   # the module, not the class: a class imported by name would be collected here again
from test_app import app_module, db_module

MARK = "ZZSECRETB"
MUTATING = {"POST", "PUT", "DELETE", "PATCH"}
OUTSIDERS = ("Customer", "Reseller", "Contractor")
OFF_ROLLOUT_STAFF = ("Member", "Contributor", "Viewer")
# What staff may write on a rollout they are not on, and why. Anything else must be refused on access.
STAFF_MAY = {
    "/api/projects/<int:project_id>/watch": "their own watch flag; staff see every rollout",
    "/projects/<int:project_id>/note": "everyone but a Viewer comments on any rollout (docs/DECISIONS.md, 23 Sep 2026)",
    "/projects/<int:project_id>/intake/confirm": "a pending intake has no team yet: the create_project right decides",
    "/projects/<int:project_id>/intake/edit": "as the confirm",
}
REFUSED = (403, 404)   # no right, or not there for you
# whole-number arguments that are not a rollout's: workspace things, each behind its own permission (the golden table)
WORKSPACE = {"user_id", "template_id", "field_id", "rule_id", "link_id", "token_id", "cat_id", "partner_id", "manager_id"}
# rollout 2's id where a route might read it from the query or the body instead of the address
BORROWED = {"edit": 2, "from": 2, "project_id": 2, "project": 2, "id": 2, "pid": 2, "ids": [2], "project_ids": [2]}
PLUMBING = ("static", "spa_assets", "favicon")


class IsolationTestCase(meta.GoldenRoutesTestCase):
    test_roles_by_routes_match_the_golden_table = None   # that table is test_v18_meta's; only its world is borrowed

    @staticmethod
    def _fill(db, table, **given):
        """One row with every NOT NULL column filled, so a new column does not break the seed."""
        values = {}
        for _, name, kind, notnull, default, pk in db.execute(f"PRAGMA table_info({table})"):   # a table named below, never input
            if pk:
                continue
            if name in given:
                values[name] = given[name]
            elif notnull and default is None:
                values[name] = 1 if "INT" in (kind or "").upper() else MARK
        return db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values())).lastrowid

    def _seed(self):
        """Rollout 2 and one of each thing that hangs off a rollout. Returns {route argument: id}."""
        self.new_project(name=MARK + " name", client=MARK + " client")
        self.client.post("/projects/2/tasks", data={"title": MARK + " task"})
        self.client.post("/projects/2/note", data={"note": MARK + " note"})
        with closing(self.raw_db()) as db:
            one = lambda sql: db.execute(sql).fetchone()[0]   # noqa: E731
            self.assertEqual(one(f"SELECT id FROM projects WHERE name = '{MARK} name'"), 2)
            ids = {
                "task_id": one("SELECT id FROM tasks WHERE project_id = 2"),
                "note_id": one("SELECT id FROM status_notes WHERE project_id = 2 ORDER BY id DESC"),
                "stage_id": one("SELECT id FROM project_stages WHERE project_id = 2 ORDER BY id"),
                "participant_id": one("SELECT id FROM project_participants WHERE project_id = 2"),
            }
            db.execute("PRAGMA foreign_keys = OFF")
            ids["raid"] = self._fill(db, "raid_items", project_id=2, title=MARK + " raid")
            ids["scope"] = self._fill(db, "scope_items", project_id=2, title=MARK + " scope")
            ids["milestone_id"] = self._fill(db, "milestones", project_id=2, name=MARK + " milestone")
            ids["doc_id"] = self._fill(db, "documents", project_id=2, filename=MARK + " doc", stored_name=MARK, review_status="accepted")
            ids["lesson_id"] = self._fill(db, "lessons", project_id=2)
            ids["approval_id"] = self._fill(db, "stage_approvals", project_id=2, status="pending")
            ids["suggestion_id"] = self._fill(db, "ai_suggestions", project_id=2, status="open")
            ids["job_id"] = self._fill(db, "ai_jobs", project_id=2, status="queued")
            self._fill(db, "signoffs", project_id=2, version=1, status="sent")
            ids["version"], ids["index"] = 1, 0
            db.commit()
        return ids

    def _address(self, rule, method, project_id, ids):
        """The rule's address for this rollout and rollout 2's objects; None when it has nothing to do with a rollout."""
        values = {}
        for arg in rule.arguments:
            whole = type(rule._converters[arg]).__name__ == "IntegerConverter"
            if arg == "project_id":
                values[arg] = project_id
            elif arg == "item_id" and "project_id" in rule.arguments:
                values[arg] = ids["raid"] if "/raid/" in rule.rule else ids["scope"]
            elif arg in ids:
                values[arg] = ids[arg]
            elif whole and (arg in WORKSPACE or ("project_id" not in rule.arguments and arg in ("stage_id", "item_id"))):
                values[arg] = 1   # a template's stage, a contact: its own permission guards it, in the golden table
            elif whole:
                self.fail(f"{method} {rule.rule}: <{arg}> is unknown here. Seed a row for it in _seed so the route is tried against "
                          "another rollout's object, or add it to WORKSPACE if it is not a rollout's.")
            elif "project_id" in rule.arguments:
                values[arg] = "x"   # a name inside a rollout (an AI feature's key)
            else:
                return None   # a link token or a file name: no object id to borrow
        return self.adapter.build(rule.endpoint, values, method=method)

    def _try(self, role, url, method, body=None):
        """(status, was the marker in the reply) as this role; anything it changed is put back."""
        from flask.testing import FlaskClient
        client = FlaskClient(app_module.app, app_module.app.response_class)
        client.set_cookie("session", self.cookies[role][0])
        # Accept JSON: a form route's flash-and-redirect comes back as 200 or 400, so a write that worked cannot hide in a 302
        kwargs = {"headers": {"X-CSRF-Token": self.cookies[role][1], "Accept": "application/json"}}
        if method in MUTATING:
            kwargs["json"] = body or {}
        response = client.open(url, method=method, **kwargs)
        status, leaked = response.status_code, MARK.encode() in response.get_data()
        response.close()
        if method != "GET":
            with closing(sqlite3.connect(db_module.DB_PATH)) as live:
                self.snapshot.backup(live)
        return status, leaked

    def test_another_rollouts_rows_are_out_of_reach(self):
        import requests
        self.cookies = self._world()
        ids = self._seed()
        self.snapshot = sqlite3.connect(":memory:")
        self.addCleanup(self.snapshot.close)
        with closing(self.raw_db()) as live:
            live.backup(self.snapshot)
        self.adapter = app_module.app.url_map.bind("localhost")
        rules = sorted(((m, r) for r in app_module.app.url_map.iter_rules() for m in r.methods - {"HEAD", "OPTIONS"}
                        if r.endpoint not in PLUMBING), key=lambda x: (x[1].rule, x[0]))
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)
        wrong, tried = [], {"outsider on rollout 2": 0, "outsider lists": 0, "id under another address": 0, "staff write": 0}
        found, shown = [], 0
        offline = patch.object(requests.sessions.Session, "request", side_effect=requests.ConnectionError("offline in tests"))
        with offline, patch("graph.send_mail", return_value=(False, "offline")):
            for method, rule in rules:
                on_rollout = "project_id" in rule.arguments
                children = [a for a in rule.arguments if a != "project_id"]
                child = any(a in ids or a == "item_id" for a in children)
                if on_rollout or any(a in ids for a in children):
                    url = self._address(rule, method, 2, ids)
                    if url:
                        for role in OUTSIDERS:
                            status, leaked = self._try(role, url, method)
                            tried["outsider on rollout 2"] += 1
                            ok = REFUSED + ((401,) if rule.rule.startswith("/api/v1/") else ())   # Bearer only: a session is no key
                            if status not in ok or leaked:
                                wrong.append(f"{role} {method} {url}: {status}{', the marker is in the reply' if leaked else ''}")
                        if method in MUTATING and rule.rule not in STAFF_MAY and not rule.rule.startswith("/api/v1/"):
                            for role in OFF_ROLLOUT_STAFF:
                                status, _ = self._try(role, url, method)
                                tried["staff write"] += 1
                                if status not in REFUSED:   # a 400 is an empty body, not a refusal: a real one might write
                                    wrong.append(f"{role}, not on the rollout, {method} {url}: {status} (refuse it on access, or name it in STAFF_MAY with the reason)")
                        if on_rollout and child and (method == "GET" or rule.rule.endswith(("/toggle", "/edit", "/delete", "/rename"))):
                            found.append((f"{method} {url}", self._try("Admin", url, method)[0]))   # control: the right person does get there
                elif not rule.arguments:   # no id in the address: bare, then with rollout 2's id in the query or the body
                    from urllib.parse import urlencode
                    asks = [rule.rule, rule.rule + "?" + urlencode(BORROWED, doseq=True)] if method == "GET" else [rule.rule]
                    for role in OUTSIDERS:
                        for url in asks:
                            status, leaked = self._try(role, url, method, BORROWED)
                            tried["outsider lists"] += 1
                            if leaked:
                                wrong.append(f"{role} {method} {url}: {status}, the marker is in the reply")
                    if method == "GET":
                        shown += self._try("Admin", rule.rule, method)[1]
                if on_rollout and child:
                    url = self._address(rule, method, 1, ids)   # rollout 1's address, rollout 2's object
                    status, leaked = self._try("Admin", url, method)
                    tried["id under another address"] += 1
                    if status < 400 or leaked:
                        wrong.append(f"Admin {method} {url} (rollout 2's object under rollout 1): {status}{', the marker is in the reply' if leaked else ''}")
            for role in OUTSIDERS:   # the search, asked for the marker itself
                status, _ = self._try(role, f"/api/search?q={MARK}", "GET")
                with app_module.app.test_client() as c:
                    c.set_cookie("session", self.cookies[role][0])
                    hits = c.get(f"/api/search?q={MARK}").get_json()
                if status != 200 or any(hits.get(k) for k in ("projects", "tasks", "mentions")):
                    wrong.append(f"{role} search for the marker: {status} {hits}")
            own = [self._try("Customer", u, "GET")[0] for u in ("/api/projects/1", "/api/projects/1/flow")]
            admin_search = app_module.app.test_client()
            admin_search.set_cookie("session", self.cookies["Admin"][0])
            admin_hits = admin_search.get(f"/api/search?q={MARK}").get_json()
        self.assertEqual(wrong, [], "\n" + "\n".join(wrong))
        # the controls: a test that could not see a leak would pass for the wrong reason
        self.assertEqual(own, [200, 200], "the Customer reaches their own rollout")
        self.assertGreaterEqual(len(found), 10, found)
        self.assertEqual([f for f in found if f[1] == 404 and "/download" not in f[0]], [], "Admin finds rollout 2's objects at rollout 2's address")
        self.assertGreaterEqual(shown, 8, "the lists do carry rollout 2's marker for someone who may see it")
        self.assertTrue(admin_hits["projects"], "the search does find the marker for Admin")
        form = admin_search.get("/api/project-form?edit=2")
        self.assertIn(MARK.encode(), form.get_data(), "an id in the query does open rollout 2 for someone who may edit it")
        for what, n in tried.items():
            self.assertGreater(n, 20, f"{what}: only {n} requests were tried")
