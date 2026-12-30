import io
import json
import time
import os
import re
import secrets
import sqlite3
import tempfile
from datetime import datetime
import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from flask.testing import FlaskClient
import werkzeug.security

# Q1: production uses Werkzeug's default 1,000,000 iterations; lowering it in
# tests only cuts password hashing out of test setup without touching app code.
werkzeug.security.DEFAULT_PBKDF2_ITERATIONS = 1000

# the first admin's password (db.init_db makes a random one otherwise, review A22)
os.environ.setdefault("ODIN_ADMIN_PASSWORD", "changeme")
import app as app_module
import db as db_module
import security as app_module_security

# Passwords must now satisfy security.password_problem (12+ chars, mixed).
STRONG_PASSWORD = "Correct-Horse-9"


SWITCHES = ("notify_email_enabled", "notify_teams_enabled", "notify_teams_chat_enabled", "onedrive_mirror_uploads_enabled", "guest_links_enabled")


class CSRFTestClient(FlaskClient):
    """Test client that carries the CSRF token, like a real browser would.

    The app rejects any state-changing request without a valid token. Rather
    than hand-editing every POST in this suite, read the token straight out of
    the session on each call — which also survives login, since logging in
    deliberately clears the session (session-fixation defence) and mints a new
    token on the next render.
    """

    def post(self, *args, **kwargs):
        # JSON callers (the React API) send the token as X-CSRF-Token instead;
        # injecting a form field there would be an error in Werkzeug's client.
        if "json" in kwargs:
            headers = dict(kwargs.get("headers") or {})
            if "X-CSRF-Token" not in headers:
                with self.session_transaction() as sess:
                    headers["X-CSRF-Token"] = sess.setdefault("_csrf_token", secrets.token_urlsafe(32))
                kwargs["headers"] = headers
            return super().post(*args, **kwargs)
        data = kwargs.get("data")
        # Many routes are POSTed with no body at all (delete/disconnect
        # buttons), so default to an empty dict rather than skipping those.
        if data is None:
            data = {}
        if isinstance(data, dict) and "_csrf" not in data:
            with self.session_transaction() as sess:
                token = sess.get("_csrf_token")
                if not token:
                    token = secrets.token_urlsafe(32)
                    sess["_csrf_token"] = token
            data["_csrf"] = token
            kwargs["data"] = data
        resp = super().post(*args, **kwargs)
        # New staff must set their own password at first sign-in — right for
        # production, noise for tests that create a user only to act as them.
        # The forced change itself is tested with the flag set explicitly.
        if args and args[0] == "/users" and isinstance(data, dict) and data.get("username"):
            with sqlite3.connect(db_module.DB_PATH) as con:
                con.execute("UPDATE users SET must_change_password = 0 WHERE username = ?", (data["username"],))
        return resp


app_module.app.test_client_class = CSRFTestClient
app_module.app.config["SEND_MAIL_INLINE"] = True   # routes.auth.mail_after_reply sends before the reply, so a test sees the mail




STUB_DIST = tempfile.mkdtemp()
with open(os.path.join(STUB_DIST, "index.html"), "w") as _fh:
    _fh.write('<!doctype html><script>/*theme*/</script><div id="root" data-spa></div>')


def flashed(client):
    """The flashes a route left for the next page: the React app reads them
    from /api/session, so a test does too."""
    return " ".join(client.get("/api/session").get_json()["messages"])


def drain_outbox():
    """Send the queued mail and Teams messages now, as the scheduler's outbox
    worker does (services/outbox.py): a test that asserts a message went out
    drains inside its patch of graph / teams_bot."""
    from services.outbox import drain
    with app_module.app.app_context():
        drain()


def settle_seed_admin():
    """The seed admin is flagged must_change_password — right for production,
    noise for tests that just need a logged-in admin. Clear it here; the
    forced-change behaviour has its own tests."""
    con = sqlite3.connect(db_module.DB_PATH)
    con.execute("UPDATE users SET must_change_password = 0")
    con.commit(); con.close()
    # Pages answer with the React shell: a stub, so tests never depend on a local build.
    app_module.app.config["SPA_DIST"] = STUB_DIST


def isolate_uploads(test):
    """Point every upload path at a throwaway directory for one test.

    routes/projects.py did `from db import UPLOAD_DIR`, so it holds the value
    bound at import time — reassigning db_module.UPLOAD_DIR alone never reached
    it, and every test run wrote real files into the repo's uploads/ folder.
    Patching both bindings keeps tests off real data, which matters most for
    cleanup_soft_deletes: it deletes directories for projects absent from the
    database, and a test database plus the real uploads directory is a
    combination that deletes real files.
    """
    import routes.projects as projects_module
    tmp = tempfile.mkdtemp()
    db_module.UPLOAD_DIR = tmp
    patcher = patch.object(projects_module, "UPLOAD_DIR", tmp)
    patcher.start()
    test.addCleanup(patcher.stop)
    data = patch.object(db_module, "DATA_DIR", tempfile.mkdtemp())   # template logos (brand/) and the like
    data.start()
    test.addCleanup(data.stop)
    av = patch.object(db_module, "AVATAR_DIR", tempfile.mkdtemp())
    av.start()
    test.addCleanup(av.stop)
    # graph.py opens the database by its own path: point it at this test's
    # database, never the developer's odin.db
    import graph
    g = patch.object(graph, "DB_PATH", db_module.DB_PATH)
    g.start()
    test.addCleanup(g.stop)
    return tmp


class PMSTestCase(unittest.TestCase):
    def setUp(self):
        fd, db_module.DB_PATH = tempfile.mkstemp()
        os.close(fd)
        os.remove(db_module.DB_PATH)  # init_db must see a fresh path to seed the admin user
        isolate_uploads(self)
        app_module.init_db()
        settle_seed_admin()
        self.client = app_module.app.test_client()

    def tearDown(self):
        os.unlink(db_module.DB_PATH)

    def login(self, client=None):
        client = client or self.client
        return client.post("/login", data={"username": "admin", "password": "changeme"})

    def test_login_required_redirects_to_login(self):
        resp = self.client.get("/board")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

    def test_login_success_reaches_board(self):
        self.login()
        resp = self.client.get("/board")
        self.assertEqual(resp.status_code, 200)

    def test_create_project_and_stage_change_logs_note(self):
        self.login()
        self.client.post(
            "/projects/new",
            data={
                "po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"),
                "name": "Test Proj", "client": "Test Client", "delivery_mode": "Distribution/MSSP",
            },
        )
        self.assertIn("Test Proj", [r["name"] for r in self.client.get("/api/projects").get_json()["rows"]])

        self.client.post("/api/projects/1/stage", json={"stage": "Kickoff", "note": "started work"})
        self.assertIn("started work", [n["note"] for n in self.client.get("/api/projects/1").get_json()["notes"]])
        self.assertEqual(self.client.get("/api/projects/1/flow").get_json()["stage"], "Kickoff")

    def test_stale_filter_only_shows_stale_projects(self):
        self.login()
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Stale Proj", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Fresh Proj", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        old = (app_module.datetime.utcnow() - app_module.timedelta(days=30)).isoformat()
        db = sqlite3.connect(db_module.DB_PATH)
        db.execute("UPDATE projects SET updated_at = ? WHERE id = 1", (old,))
        db.commit()
        db.close()
        names = [r["name"] for r in self.client.get("/api/projects?view=stale").get_json()["rows"]]
        self.assertIn("Stale Proj", names)
        self.assertNotIn("Fresh Proj", names)

    def test_guest_link_works_without_login_bad_token_404s(self):
        self.login()
        self.client.post(
            "/projects/new",
            data={
                "po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"),
                "name": "Guest Proj", "client": "C",
                "delivery_mode": "Outsourced", "outsourcer_name": "Vendor X",
            },
        )
        match = re.search(r"/guest/([\w-]+)", self.client.get("/api/projects/1").get_json()["guest_links"]["vendor"])
        self.assertIsNotNone(match, "guest link not offered on the project")
        token = match.group(1)

        anon_client = app_module.app.test_client()
        resp_ok = anon_client.get(f"/guest/{token}")
        self.assertEqual(resp_ok.status_code, 200)
        resp_bad = anon_client.get("/guest/not-a-real-token")
        self.assertEqual(resp_bad.status_code, 404)

    def test_new_user_can_log_in(self):
        self.login()
        self.client.post(
            "/users", data={"name": "New User", "username": "newuser", "password": STRONG_PASSWORD}
        )
        new_client = app_module.app.test_client()
        resp = new_client.post("/login", data={"username": "newuser", "password": STRONG_PASSWORD})
        self.assertEqual(resp.status_code, 302)
        resp = new_client.get("/board")
        self.assertEqual(resp.status_code, 200)

    def test_project_delete_removes_it(self):
        self.login()
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Temp", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        self.client.post("/projects/1/delete")
        self.assertNotIn("Temp", [r["name"] for r in self.client.get("/api/projects").get_json()["rows"]])

    def test_viewer_cannot_write_but_can_read(self):
        self.login()
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Viewer Test", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        self.client.post(
            "/users", data={"name": "Vera Viewer", "username": "vera", "password": STRONG_PASSWORD, "role": "Viewer"}
        )
        viewer_client = app_module.app.test_client()
        viewer_client.post("/login", data={"username": "vera", "password": STRONG_PASSWORD})

        resp = viewer_client.get("/projects/1")
        self.assertEqual(resp.status_code, 200)

        resp = viewer_client.post("/api/projects/1/stage", json={"stage": "Kickoff"})
        self.assertEqual(resp.status_code, 403)
        resp = viewer_client.get("/projects/new")
        self.assertEqual(resp.status_code, 403)
        resp = viewer_client.get("/settings")
        self.assertEqual(resp.status_code, 403)
        resp = viewer_client.get("/users")
        self.assertEqual(resp.status_code, 403)

    def test_member_cannot_access_settings_or_users(self):
        self.login()
        self.client.post(
            "/users", data={"name": "Mo Member", "username": "mo", "password": STRONG_PASSWORD, "role": "Member"}
        )
        member_client = app_module.app.test_client()
        member_client.post("/login", data={"username": "mo", "password": STRONG_PASSWORD})

        resp = member_client.get("/settings")
        self.assertEqual(resp.status_code, 403)
        resp = member_client.get("/users")
        self.assertEqual(resp.status_code, 403)
        # but can still do normal project work
        resp = member_client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Member Proj", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        self.assertEqual(resp.status_code, 302)

    def test_deactivated_user_cannot_log_in(self):
        self.login()
        self.client.post(
            "/users", data={"name": "Gone", "username": "gone", "password": STRONG_PASSWORD, "role": "Member"}
        )
        db = sqlite3.connect(db_module.DB_PATH)
        db.row_factory = sqlite3.Row
        user_id = db.execute("SELECT id FROM users WHERE username = 'gone'").fetchone()["id"]
        db.close()
        self.client.post(f"/users/{user_id}/active", data={"active": "0"})

        fresh_client = app_module.app.test_client()
        resp = fresh_client.post("/login", data={"username": "gone", "password": STRONG_PASSWORD})
        self.assertEqual(resp.status_code, 200)  # re-renders login with flash, no redirect
        resp = fresh_client.get("/board")
        self.assertEqual(resp.status_code, 302)  # never actually logged in

    def test_settings_stage_rename_cascades_to_projects(self):
        self.login()
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Stage Test", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        stages = [s["name"] for t in self.client.get("/api/settings").get_json()["templates"] for s in t["stages"]]
        self.assertIn("PO Received", stages)

        db = sqlite3.connect(db_module.DB_PATH)
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT id FROM project_stages WHERE project_id = 1 AND name = 'PO Received'").fetchone()
        db.close()
        self.client.post(f"/projects/1/stages/{row['id']}/rename", data={"name": "PO In Hand"})

        names = [s["name"] for s in self.client.get("/api/projects/1/flow").get_json()["stages"]]
        self.assertIn("PO In Hand", names)
        self.assertNotIn("PO Received", names)

    def test_settings_stage_delete_blocked_when_in_use(self):
        self.login()
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "In Use", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        db = sqlite3.connect(db_module.DB_PATH)
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT id FROM project_stages WHERE project_id = 1 AND name = 'PO Received'").fetchone()
        db.close()
        self.client.post(f"/projects/1/stages/{row['id']}/delete")

        db = sqlite3.connect(db_module.DB_PATH)
        db.row_factory = sqlite3.Row
        still_there = db.execute("SELECT 1 FROM project_stages WHERE project_id = 1 AND name = 'PO Received'").fetchone()
        db.close()
        self.assertIsNotNone(still_there)


class IntegrationNotificationTestCase(unittest.TestCase):
    def setUp(self):
        fd, db_module.DB_PATH = tempfile.mkstemp()
        os.close(fd)
        os.remove(db_module.DB_PATH)
        isolate_uploads(self)
        app_module.init_db()
        settle_seed_admin()
        self.client = app_module.app.test_client()
        self.client.post("/login", data={"username": "admin", "password": "changeme"})
        self.client.post("/account/email", data={"email": "admin@example.com", "password": "changeme"})

    def tearDown(self):
        os.unlink(db_module.DB_PATH)

    def enable_notifications(self):
        with app_module.app.test_request_context():
            app_module.set_setting("policy.notify_email_enabled", "1")
            app_module.set_setting("policy.notify_teams_enabled", "1")
            app_module.set_setting("policy.onedrive_mirror_uploads_enabled", "1")

    @patch("app.graph.send_mail", return_value=(True, None))
    @patch("app.graph.send_teams_message", return_value=(True, None))
    def test_notifications_skipped_when_toggles_off(self, mock_teams, mock_mail):
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Quiet Proj", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        self.client.post("/api/projects/1/stage", json={"stage": "Kickoff"})
        mock_mail.assert_not_called()
        mock_teams.assert_not_called()

    @patch("app.graph.send_mail", return_value=(True, None))
    @patch("app.graph.send_teams_message", return_value=(True, None))
    def test_notifications_fire_when_toggles_on(self, mock_teams, mock_mail):
        self.enable_notifications()
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Loud Proj", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        drain_outbox()
        mock_mail.assert_not_called()      # the creator is the owner: never mailed about their own act (D12)
        mock_teams.assert_called_once()

        mock_mail.reset_mock()
        mock_teams.reset_mock()
        self.client.post("/api/projects/1/stage", json={"stage": "Kickoff"})
        drain_outbox()
        mock_mail.assert_not_called()      # the owner moved it: nobody else is on the project, and no one is told of their own act
        mock_teams.assert_called_once()    # the channel still hears

    @patch("app.graph.send_mail", return_value=(False, "simulated Graph outage"))
    @patch("app.graph.send_teams_message", return_value=(False, "simulated Graph outage"))
    def test_notification_failure_does_not_break_request(self, mock_teams, mock_mail):
        self.enable_notifications()
        resp = self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Resilient Proj", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("Resilient Proj", [r["name"] for r in self.client.get("/api/projects").get_json()["rows"]])

    @patch("app.graph.upload_file", return_value=(True, None))
    def test_document_upload_mirrors_to_onedrive_when_enabled(self, mock_upload):
        self.enable_notifications()
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Doc Proj", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        mock_upload.reset_mock()  # creation itself also mirrors the bundled Client PO upload
        self.client.post(
            "/projects/1/documents",
            data={"category": "Client PO", "file": (io.BytesIO(b"%PDF-1.4 fake pdf bytes"), "po.pdf")},
            content_type="multipart/form-data",
        )
        mock_upload.assert_called_once()
        args, _kwargs = mock_upload.call_args
        self.assertIn("po.pdf", args[1])

    @patch("app.graph.upload_file")
    def test_document_upload_does_not_mirror_when_disabled(self, mock_upload):
        self.client.post(
            "/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Doc Proj 2", "client": "C", "delivery_mode": "Distribution/MSSP"}
        )
        self.client.post(
            "/projects/1/documents",
            data={"category": "Client PO", "file": (io.BytesIO(b"%PDF-1.4 fake pdf bytes"), "po2.pdf")},
            content_type="multipart/form-data",
        )
        mock_upload.assert_not_called()


class MicrosoftOAuthConnectTestCase(unittest.TestCase):
    def setUp(self):
        fd, db_module.DB_PATH = tempfile.mkstemp()
        os.close(fd)
        os.remove(db_module.DB_PATH)
        isolate_uploads(self)
        app_module.init_db()
        settle_seed_admin()
        app_module.graph.DB_PATH = db_module.DB_PATH
        self.client = app_module.app.test_client()
        self.client.post("/login", data={"username": "admin", "password": "changeme"})

    def tearDown(self):
        os.unlink(db_module.DB_PATH)

    def test_azure_app_credentials_save_and_show_masked(self):
        resp = self.client.post(
            "/settings/azure-app",
            data={"client_id": "cid-123", "tenant_id": "tid-456", "client_secret": "super-secret-value"},
        )
        self.assertEqual(resp.status_code, 302)
        resp = self.client.get("/api/settings")
        self.assertEqual(resp.get_json()["m365"]["azure_app"]["client_id"], "cid-123")
        self.assertNotIn(b"super-secret-value", resp.data)
        self.assertTrue(app_module.graph.oauth_client_configured())

    def test_azure_app_requires_secret_on_first_save(self):
        resp = self.client.post(
            "/settings/azure-app", data={"client_id": "cid-123", "tenant_id": "tid-456", "client_secret": ""}
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(app_module.graph.oauth_client_configured())

    def test_azure_app_blank_secret_keeps_existing_on_update(self):
        self.client.post(
            "/settings/azure-app",
            data={"client_id": "cid-123", "tenant_id": "tid-456", "client_secret": "original-secret"},
        )
        # update just the client_id, leave secret blank
        self.client.post(
            "/settings/azure-app",
            data={"client_id": "cid-999", "tenant_id": "tid-456", "client_secret": ""},
        )
        self.assertEqual(app_module.graph._client_id(), "cid-999")
        self.assertEqual(app_module.graph._client_secret(), "original-secret")

    def test_azure_app_clear_removes_credentials_and_disconnects(self):
        self.client.post(
            "/settings/azure-app",
            data={"client_id": "cid-123", "tenant_id": "tid-456", "client_secret": "super-secret-value"},
        )
        self.client.post("/settings/azure-app/clear")
        self.assertFalse(app_module.graph.oauth_client_configured())

    @patch("app.graph.oauth_client_configured", return_value=False)
    def test_connect_blocked_without_azure_app_registration(self, _mock):
        resp = self.client.get("/integrations/connect")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/settings", resp.headers["Location"])

    @patch("app.graph.build_authorize_url", return_value="https://login.microsoftonline.com/fake-authorize")
    @patch("app.graph.oauth_client_configured", return_value=True)
    def test_connect_redirects_to_microsoft(self, _mock_configured, mock_url):
        resp = self.client.get("/integrations/connect")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "https://login.microsoftonline.com/fake-authorize")
        mock_url.assert_called_once()

    def test_callback_rejects_mismatched_state(self):
        resp = self.client.get("/integrations/callback?state=bogus&code=abc")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("mismatched", flashed(self.client).lower())

    def test_callback_surfaces_microsoft_error(self):
        resp = self.client.get("/integrations/callback?error=access_denied&error_description=User+declined")
        self.assertEqual(resp.status_code, 302)
        msg = flashed(self.client)
        self.assertIn("Microsoft sign-in failed", msg)
        self.assertNotIn("User declined", msg)

    @patch("app.graph.complete_connection", return_value=(True, "admin@company.com"))
    @patch("app.graph.build_authorize_url", return_value="https://login.microsoftonline.com/fake-authorize")
    @patch("app.graph.oauth_client_configured", return_value=True)
    def test_full_connect_flow_succeeds(self, _mock_configured, _mock_url, mock_complete):
        connect_resp = self.client.get("/integrations/connect")
        with self.client.session_transaction() as sess:
            state = sess["ms_oauth_state"]
        callback_resp = self.client.get(f"/integrations/callback?state={state}&code=fake-code")
        self.assertEqual(callback_resp.status_code, 302)
        mock_complete.assert_called_once()
        self.assertIn("admin@company.com", flashed(self.client))

    @patch("app.graph.disconnect")
    def test_disconnect_calls_graph_disconnect(self, mock_disconnect):
        self.client.post("/integrations/disconnect")
        mock_disconnect.assert_called_once()

    @patch("app.graph.set_channel")
    @patch("app.graph.list_channels", return_value=([{"id": "chan1", "name": "General"}], None))
    @patch("app.graph.list_joined_teams", return_value=([{"id": "team1", "name": "MSSP Delivery"}], None))
    def test_set_channel_saves_selection(self, _mock_teams, _mock_channels, mock_set):
        self.client.post("/integrations/channel", data={"team_id": "team1", "channel_id": "chan1"})
        mock_set.assert_called_once_with("team1", "MSSP Delivery", "chan1", "General")

    def test_viewer_and_member_cannot_reach_integration_routes(self):
        self.client.post(
            "/users", data={"name": "Mo", "username": "mo2", "password": STRONG_PASSWORD, "role": "Member"}
        )
        member_client = app_module.app.test_client()
        member_client.post("/login", data={"username": "mo2", "password": STRONG_PASSWORD})
        for path in ["/integrations/connect", "/integrations/callback", "/settings"]:
            resp = member_client.get(path)
            self.assertEqual(resp.status_code, 403)
        resp = member_client.post("/integrations/disconnect")
        self.assertEqual(resp.status_code, 403)


class ContactsAndProjectMetaTestCase(unittest.TestCase):
    def setUp(self):
        fd, db_module.DB_PATH = tempfile.mkstemp()
        os.close(fd)
        os.remove(db_module.DB_PATH)
        isolate_uploads(self)
        app_module.init_db()
        settle_seed_admin()
        self.client = app_module.app.test_client()
        self.client.post("/login", data={"username": "admin", "password": "changeme"})

    def tearDown(self):
        os.unlink(db_module.DB_PATH)

    def new_project(self, **fields):
        data = {"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Proj", "client": "C"}
        data.update({k: v for k, v in fields.items() if v is not None})   # None would post the text "None"
        return self.client.post("/projects/new", data=data)

    def raw_db(self):
        conn = sqlite3.connect(db_module.DB_PATH)
        conn.row_factory = sqlite3.Row
        return conn

    def names(self, query="", client=None):
        """Project names on the project list (the JSON the React page reads)."""
        return [r["name"] for r in (client or self.client).get("/api/projects" + query).get_json()["rows"]]

    def test_project_edit_updates_fields_and_reassigns_owner(self):
        self.new_project(name="Orig", client="OldClient", delivery_mode="Distribution/MSSP")
        with self.raw_db() as db:
            db.execute("INSERT INTO users (username, password_hash, name, role, active) VALUES ('bob','x','Bob','Member',1)")
            db.commit()
            bob_id = db.execute("SELECT id FROM users WHERE username='bob'").fetchone()["id"]
        resp = self.client.post("/projects/1/edit", data={
            "name": "Renamed", "client": "NewClient", "owner_id": str(bob_id),
            "via": "Direct", "delivery_mode": "Distribution/MSSP", "target_end_date": "2027-01-01",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.raw_db() as db:
            row = db.execute("SELECT name, client, owner_id, target_end_date FROM projects WHERE id=1").fetchone()
            audit = db.execute("SELECT 1 FROM audit_logs WHERE action='update_project' AND resource_id=1").fetchone()
        self.assertEqual(row["name"], "Renamed")
        self.assertEqual(row["client"], "NewClient")
        self.assertEqual(row["owner_id"], bob_id)
        self.assertEqual(row["target_end_date"], "2027-01-01")
        self.assertIsNotNone(audit)

    def test_project_edit_rejects_blank_name(self):
        self.new_project(name="Keep", client="C")
        self.client.post("/projects/1/edit", data={"name": "", "client": "C", "via": "Direct", "delivery_mode": "Distribution/MSSP"}, follow_redirects=True)
        with self.raw_db() as db:
            row = db.execute("SELECT name FROM projects WHERE id=1").fetchone()
        self.assertEqual(row["name"], "Keep")

    def test_project_edit_falls_back_to_current_owner_on_bad_id(self):
        self.new_project(name="Owned", client="C")
        with self.raw_db() as db:
            orig_owner = db.execute("SELECT owner_id FROM projects WHERE id=1").fetchone()["owner_id"]
        self.client.post("/projects/1/edit", data={
            "name": "Owned", "client": "C", "owner_id": "9999",
            "via": "Direct", "delivery_mode": "Distribution/MSSP",
        }, follow_redirects=True)
        with self.raw_db() as db:
            row = db.execute("SELECT owner_id FROM projects WHERE id=1").fetchone()
        self.assertEqual(row["owner_id"], orig_owner)

    def test_project_edit_get_prefills_form(self):
        self.new_project(name="Prefill Me", client="C")
        self.assertEqual(self.client.get("/projects/1/edit").status_code, 200)
        form = self.client.get("/api/project-form?edit=1").get_json()
        self.assertEqual((form["mode"], form["project"]["name"]), ("edit", "Prefill Me"))

    def test_search_matches_name_client_and_po(self):
        self.new_project(name="Alpha Rollout", client="Acme")
        self.new_project(name="Beta Audit", client="Zeta Corp", po_number="PO-XYZ")
        self.assertEqual(self.names("?q=Alpha"), ["Alpha Rollout"])
        self.assertEqual(self.names("?q=Zeta"), ["Beta Audit"])
        self.assertEqual(self.names("?q=PO-XYZ"), ["Beta Audit"])

    @patch("routes.api.PROJECTS_PER_PAGE", 1)
    def test_pagination_splits_pages(self):
        self.new_project(name="First Proj", client="C")
        self.new_project(name="Second Proj", client="C")
        self.assertEqual(self.client.get("/api/projects").get_json()["total_pages"], 2)
        p1, p2 = self.names("?page=1"), self.names("?page=2")
        # each project appears on exactly one page
        self.assertEqual(sorted(p1 + p2), ["First Proj", "Second Proj"])

    def test_task_add_toggle_delete(self):
        self.new_project(name="TaskProj", client="C")
        self.client.post("/projects/1/tasks", data={"title": "Write SOW", "due_date": "2027-01-01"})
        with self.raw_db() as db:
            t = db.execute("SELECT * FROM tasks WHERE project_id=1").fetchone()
        self.assertEqual(t["title"], "Write SOW")
        self.assertEqual(t["done"], 0)
        self.assertIn("Write SOW", [t["title"] for t in self.client.get("/api/projects/1/flow").get_json()["tasks"]])

        self.client.post(f"/projects/1/tasks/{t['id']}/toggle")
        with self.raw_db() as db:
            t2 = db.execute("SELECT done, done_at FROM tasks WHERE id=?", (t["id"],)).fetchone()
        self.assertEqual(t2["done"], 1)
        self.assertIsNotNone(t2["done_at"])

        self.client.post(f"/projects/1/tasks/{t['id']}/toggle")
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT done FROM tasks WHERE id=?", (t["id"],)).fetchone()["done"], 0)

        self.client.post(f"/projects/1/tasks/{t['id']}/delete")
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM tasks WHERE id=?", (t["id"],)).fetchone())

    def test_task_blank_title_rejected(self):
        self.new_project(name="P", client="C")
        self.client.post("/projects/1/tasks", data={"title": "   "})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"], 0)

    def test_schedule_overdue_alert_filter_and_badge(self):
        self.new_project(name="LateProj", client="C", target_end_date="2020-01-01")
        self.assertEqual(self.client.get("/api/projects/1/flow").get_json()["state"], "overdue")
        self.assertEqual(self.names("?view=overdue"), ["LateProj"])

    def test_schedule_due_soon_alert_and_filter(self):
        soon = (date.today() + timedelta(days=2)).isoformat()
        self.new_project(name="SoonProj", client="C", target_end_date=soon)
        self.assertEqual(self.client.get("/api/projects/1/flow").get_json()["state"], "due_soon")
        self.assertEqual(self.names("?view=at_risk"), ["SoonProj"])

    def test_overdue_filter_excludes_terminal_stage(self):
        self.new_project(name="ClosedLate", client="C", target_end_date="2020-01-01")
        with self.raw_db() as db:
            terminal = db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position DESC LIMIT 1").fetchone()["name"]
            db.execute("UPDATE projects SET stage=? WHERE id=1", (terminal,))
            db.commit()
        self.assertEqual(self.names("?view=overdue"), [])

    def test_my_work_shows_owned_projects_and_assigned_open_tasks(self):
        self.new_project(name="MineProj", client="C", target_end_date="2020-01-01")
        self.client.post("/projects/1/tasks", data={"title": "My Task", "assignee_id": "1"})
        self.client.post("/projects/1/tasks", data={"title": "Unassigned Task"})
        r = self.client.get("/api/my-work").get_json()
        self.assertEqual([(p["name"], p["state"]) for p in r["projects"]], [("MineProj", "overdue")])
        self.assertEqual([t["title"] for t in r["tasks"]], ["My Task"])

    def test_my_work_excludes_others_projects_and_done_tasks(self):
        self.new_project(name="AdminProj", client="C")
        with self.raw_db() as db:
            db.execute("INSERT INTO users (username,password_hash,name,role,active) VALUES ('carol','x','Carol','Member',1)")
            db.commit()
            cid = db.execute("SELECT id FROM users WHERE username='carol'").fetchone()["id"]
            db.execute("UPDATE projects SET owner_id=? WHERE id=1", (cid,))   # handed over: Carol is the PM, Admin is off the team
            db.execute("UPDATE project_participants SET user_id=? WHERE project_id=1 AND role='Project manager'", (cid,))
            db.execute("INSERT INTO tasks (project_id,title,done,assignee_id,created_at) VALUES (1,'Done Task',1,1,'2026-01-01')")
            db.commit()
        r = self.client.get("/api/my-work").get_json()
        self.assertNotIn("AdminProj", [p["name"] for p in r["projects"]])
        self.assertNotIn("Done Task", [t["title"] for t in r["tasks"]])

    def test_localdt_marks_timestamps_for_browser_localisation(self):
        from core import localdt
        out = str(localdt("2026-08-04T21:30:00.123456"))
        self.assertIn('class="localdt"', out)
        # the stored value has no zone marker; the tag must assert UTC
        self.assertIn('datetime="2026-08-04T21:30:00.123456Z"', out)
        self.assertIn(">2026-08-04 21:30<", out)   # JS-off fallback still readable
        self.assertIn('data-mode="date"', str(localdt("2026-08-04T21:30:00", "date")))
        self.assertEqual(localdt(""), "—")

    def test_nav_shows_my_open_task_count(self):
        count = lambda: self.client.get("/api/session").get_json()["user"]["nav"]["my_open_task_count"]   # noqa: E731
        self.new_project(name="P", client="C")
        self.assertEqual(count(), 0)
        self.client.post("/projects/1/tasks", data={"title": "t1", "assignee_id": "1"})
        self.assertEqual(count(), 1)
        with self.raw_db() as db:
            tid = db.execute("SELECT id FROM tasks WHERE project_id=1").fetchone()["id"]
        self.client.post(f"/projects/1/tasks/{tid}/toggle")
        # completed work shouldn't keep nagging from the nav
        self.assertEqual(count(), 0)

    def test_empty_list_offers_create_but_filtered_empty_offers_clear(self):
        empty = self.client.get("/api/projects").get_json()
        self.assertEqual((empty["total"], empty["can_create"]), (0, True))   # the page offers "create the first one"
        self.new_project(name="Alpha", client="C")
        self.assertEqual(self.client.get("/api/projects?q=zzzznope").get_json()["total"], 0)

    def test_task_inline_edit_updates_without_losing_done_state(self):
        self.new_project(name="P", client="C")
        self.client.post("/projects/1/tasks", data={"title": "Typo taks", "due_date": "2027-01-01"})
        with self.raw_db() as db:
            tid = db.execute("SELECT id FROM tasks WHERE project_id=1").fetchone()["id"]
        self.client.post(f"/projects/1/tasks/{tid}/toggle")   # mark done first
        self.client.post(f"/projects/1/tasks/{tid}/edit",
                         data={"title": "Typo task", "assignee_id": "1", "due_date": "2027-02-02"})
        with self.raw_db() as db:
            t = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        self.assertEqual(t["title"], "Typo task")
        self.assertEqual(t["due_date"], "2027-02-02")
        self.assertEqual(t["assignee_id"], 1)
        self.assertEqual(t["done"], 1)   # editing must not resurrect a finished task

    def test_task_inline_edit_rejects_blank_title(self):
        self.new_project(name="P", client="C")
        self.client.post("/projects/1/tasks", data={"title": "Keep me"})
        with self.raw_db() as db:
            tid = db.execute("SELECT id FROM tasks WHERE project_id=1").fetchone()["id"]
        self.client.post(f"/projects/1/tasks/{tid}/edit", data={"title": "  "})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT title FROM tasks WHERE id=?", (tid,)).fetchone()["title"], "Keep me")

    def test_column_sort_orders_and_rejects_unknown_columns(self):
        self.new_project(name="Bravo", client="Zulu")
        self.new_project(name="Alpha", client="Yankee")
        self.assertEqual(self.names("?sort=name&dir=asc"), ["Alpha", "Bravo"])
        self.assertEqual(self.names("?sort=name&dir=desc"), ["Bravo", "Alpha"])

        # an unknown column must fall back, never reach the SQL
        fallback = self.client.get("/api/projects?sort=p.name);DROP+TABLE+projects;--&dir=asc")
        self.assertEqual(fallback.status_code, 200)
        with self.raw_db() as db:
            self.assertIsNotNone(
                db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'").fetchone()
            )

    def test_sort_survives_filters_and_pagination_links(self):
        self.new_project(name="Alpha", client="C")
        body = self.client.get("/api/projects?sort=client&dir=asc&q=Alpha").get_json()
        self.assertEqual((body["sort"], body["dir"], [r["name"] for r in body["rows"]]), ("client", "asc", ["Alpha"]))

    def test_nav_link_restores_last_project_filter(self):
        self.new_project(name="Alpha", client="C")
        nav = lambda: self.client.get("/api/session").get_json()["user"]["nav"]["projects_nav_url"]   # noqa: E731
        # a plain visit leaves the nav link unfiltered
        self.assertEqual(nav(), "/projects")
        # after filtering, the nav link carries the filter back
        self.client.get("/api/projects?view=stale&sort=name&dir=asc")
        self.assertIn("view=stale", nav())
        self.assertIn("sort=name", nav())
        # and Clear resets it
        self.client.get("/api/projects")
        self.assertEqual(nav(), "/projects")

    def test_remembered_filter_ignores_unknown_params_and_page(self):
        self.new_project(name="Alpha", client="C")
        self.client.get("/api/projects?q=Alpha&page=2&evil=1")
        nav = self.client.get("/api/session").get_json()["user"]["nav"]["projects_nav_url"]
        self.assertIn("q=Alpha", nav)
        self.assertNotIn("evil=1", nav)   # only known filter keys are stored
        self.assertNotIn("page=2", nav)   # returning starts at the first page

    @patch("routes.projects.notify_users")
    def test_assigning_a_task_notifies_that_person_but_not_yourself(self, mock_notify):
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            db.execute("INSERT INTO users (username,password_hash,name,role,active) VALUES ('dana','x','Dana','Member',1)")
            db.commit()
            dana = db.execute("SELECT id FROM users WHERE username='dana'").fetchone()["id"]
        mock_notify.reset_mock()   # project creation notifies the owner; ignore that here

        # assigning to yourself is silent — you already know
        self.client.post("/projects/1/tasks", data={"title": "mine", "assignee_id": "1"})
        mock_notify.assert_not_called()

        self.client.post("/projects/1/tasks", data={"title": "theirs", "assignee_id": str(dana)})
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args[0][:2], ([dana], "assigned"))

        # editing the title alone must not re-notify
        with self.raw_db() as db:
            tid = db.execute("SELECT id FROM tasks WHERE title='theirs'").fetchone()["id"]
        mock_notify.reset_mock()
        self.client.post(f"/projects/1/tasks/{tid}/edit",
                         data={"title": "theirs, renamed", "assignee_id": str(dana)})
        mock_notify.assert_not_called()

        # but a genuine reassignment does
        self.client.post(f"/projects/1/tasks/{tid}/edit",
                         data={"title": "theirs, renamed", "assignee_id": "1"})
        mock_notify.assert_not_called()   # reassigned to self — still silent

    def test_every_rbac_permission_is_actually_enforced_somewhere(self):
        """The RBAC matrix must not grow decorative toggles.

        A permission that no route checks renders as a switch that silently
        does nothing — an admin thinks they restricted something they didn't.
        This has regressed twice (once when RBAC was first wired up, once when
        the commercial routes were deleted and left their permissions behind),
        so it gets a guard rather than a code review.
        """
        import ast
        import pathlib
        # parsed, not grepped: a permission named in a comment or a string is not enforced
        enforced = set()
        for path in (pathlib.Path(app_module.__file__).parent / "routes").glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "permission_required"
                        and node.args and isinstance(node.args[0], ast.Constant)):
                    enforced.add(node.args[0].value)
        unenforced = [perm for perm in app_module.PERMISSIONS if perm not in enforced]
        self.assertEqual(unenforced, [], f"permissions in the matrix that no route checks: {unenforced}")

    def test_task_cannot_be_assigned_to_a_deactivated_user(self):
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            db.execute("INSERT INTO users (username,password_hash,name,role,active) VALUES ('gone','x','Gone','Member',0)")
            db.commit()
            gone = db.execute("SELECT id FROM users WHERE username='gone'").fetchone()["id"]
        # the dropdown never offers them, but a hand-crafted POST tries anyway: refused, not quietly unassigned
        r = self.client.post("/projects/1/tasks", data={"title": "orphan", "assignee_id": str(gone)}, headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 400)
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM tasks WHERE title='orphan'").fetchone())

    def test_weak_password_terms_are_rejected_even_with_padding(self):
        from security import password_problem
        # exact-match blocklisting let the app's own default through with digits
        # stapled on, which is exactly what a user rotating off the seed types
        for bad in ["changeme1234", "MyPassword99", "Odin-Admin-01", "letmein12345"]:
            self.assertIsNotNone(password_problem(bad), f"{bad!r} should be rejected")
        self.assertIsNone(password_problem("Correct-Horse-9"))

    # ---- scale: unbounded page growth ------------------------------------

    def _bulk_projects(self, n, **cols):
        """Insert projects directly — the create route needs a file upload per
        project, which is far too slow for a volume test."""
        import datetime, secrets
        now = datetime.datetime.utcnow().isoformat()
        with self.raw_db() as db:
            uid = db.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
            for i in range(n):
                db.execute(
                    "INSERT INTO projects (name, client, stage, owner_id, delivery_mode, "
                    "target_end_date, access_token, created_at, updated_at, stage_entered_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"Bulk {i:03d}", "C", "Kickoff", uid, "Distribution/MSSP",
                     cols.get("target_end_date"), secrets.token_urlsafe(8), now, now, now),
                )
            db.commit()

    @patch("routes.board.ALERTS_PER_PAGE", 10)
    def test_alerts_log_paginates_and_filters_by_type(self):
        self._bulk_projects(25, target_end_date="2020-01-01")
        __import__("scheduler").sync_alerts()   # the scheduler records alerts; a page load no longer does
        body = self.client.get("/api/alerts").get_json()
        self.assertGreater(body["total_pages"], 1)
        self.assertLessEqual(len(body["rows"]), 10, "page should be capped")

        filtered = self.client.get("/api/alerts?type=project_overdue").get_json()
        self.assertEqual({r["alert_type"] for r in filtered["rows"]}, {"project_overdue"})

        # an unknown type must be ignored, not injected
        self.assertEqual(self.client.get("/api/alerts?type=bogus%27--").get_json()["alert_type"], "")
        for bad in ["?page=99999", "?page=-3", "?page=abc"]:
            self.assertEqual(self.client.get("/api/alerts" + bad).status_code, 200, bad)

    # ---- settings as JSON (React port) --------------------------------------

    def test_api_settings_feeds_the_page_and_the_bridge_saves_alerts_and_templates(self):
        self.new_project(name="P", client="C")
        c, csrf = self._api_client()
        d = c.get("/api/settings").get_json()
        self.assertEqual(d["templates"][0]["projects"], 1); self.assertEqual(len(d["templates"][0]["stages"]), 8)
        self.assertIn("Client PO", [x["name"] for x in d["doc_categories"]])
        self.assertEqual([a["key"] for a in d["alerts"]], ["project_overdue", "project_due_soon", "stage_sla_breach", "stale",
                                                         "approval_waiting", "blocker_open", "task_unowned", "customer_quiet", "milestone_missed", "task_stalled"])
        self.assertEqual(d["alerts"][1]["threshold_days"], 7); self.assertTrue(d["alerts"][1]["notify_inapp"])
        self.assertFalse(d["m365"]["connected"]); self.assertEqual(d["m365"]["teams"], [])
        self.assertEqual(next(p for p in d["policies"] if p["key"] == "notify_email_enabled")["value"], False)
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        r = c.post("/settings/alerts", data={"threshold::project_due_soon": "10", "severity::project_due_soon": "critical", "notify_email::project_due_soon": "on",
                                              "severity::stale": "info", "notify_inapp::stale": "on"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Alert settings updated"])
        d = c.get("/api/settings").get_json()
        soon = next(a for a in d["alerts"] if a["key"] == "project_due_soon")
        self.assertEqual((soon["threshold_days"], soon["severity"], soon["notify_email"], soon["notify_inapp"]), (10, "critical", True, False))
        self.assertEqual(c.post("/settings/templates/add", data={"name": "SIEM"}, headers=h).get_json()["ok"], True)
        self.assertEqual([t["name"] for t in c.get("/api/settings").get_json()["templates"]][-1], "SIEM")
        r = c.post("/settings/policies/notifications", data={"notify_email_enabled": "on"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Saved"])
        on = {p["key"]: p["value"] for p in c.get("/api/settings").get_json()["policies"] if p["key"] in SWITCHES}
        self.assertEqual(on, {"notify_email_enabled": True, "notify_teams_enabled": False, "notify_teams_chat_enabled": False, "onedrive_mirror_uploads_enabled": False, "guest_links_enabled": True})
        m, _ = self._api_client(self._make_user("pm1", "Member") and "pm1", STRONG_PASSWORD)
        self.assertEqual(m.get("/api/settings").status_code, 403)

    def test_api_rbac_and_contacts_feed_their_pages(self):
        c, csrf = self._api_client()
        d = c.get("/api/settings/rbac").get_json()
        self.assertEqual(d["roles"][0], "Admin"); self.assertIn("edit_project_stage", d["permissions"])
        self.assertTrue(d["matrix"]["edit_project_stage"]["Member"]); self.assertFalse(d["matrix"]["edit_project_stage"]["Viewer"])
        self.assertEqual(d["locked"]["manage_users"], ["Admin"]); self.assertEqual(d["locked"]["edit_project"], [])
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        fields = {f"{p}::{r}": "on" for p, roles in d["matrix"].items() for r, ok in roles.items() if ok}
        fields.pop("edit_project_stage::Member")
        self.assertEqual(c.post("/settings/rbac", data={**fields, "matrix": "full"}, headers=h).get_json()["messages"], ["Permissions updated"])
        self.assertFalse(c.get("/api/settings/rbac").get_json()["matrix"]["edit_project_stage"]["Member"])
        self.assertTrue(c.get("/api/settings/rbac").get_json()["matrix"]["manage_users"]["Admin"])
        c.post("/settings/contacts/vendors/add", data={"name": "CrowdStrike"}, headers=h)
        c.post("/settings/contacts/partners/add", data={"name": "Redington"}, headers=h)
        pid = c.get("/api/settings/contacts").get_json()["partners"][0]["id"]
        c.post(f"/settings/contacts/partners/{pid}/managers/add", data={"name": "Meera", "email": "meera@redington.example"}, headers=h)
        x = c.get("/api/settings/contacts").get_json()
        self.assertEqual([l["key"] for l in x["lists"]], ["account-managers", "vendors", "products", "outsourcers"])
        self.assertEqual(next(l for l in x["lists"] if l["key"] == "vendors")["items"][0]["name"], "CrowdStrike")
        self.assertEqual(x["partners"][0]["managers"][0]["email"], "meera@redington.example")
        r = c.post(f"/settings/contacts/partners/{pid}/delete", data={}, headers=h).get_json()
        self.assertEqual(r["undo"], f"/undo/partner/{pid}")
        self.assertEqual(c.get("/api/settings/contacts").get_json()["partners"], [])
        c.post(r["undo"], data={}, headers=h)
        self.assertEqual(c.get("/api/settings/contacts").get_json()["partners"][0]["managers"][0]["name"], "Meera")

    def test_contacts_show_usage_rename_into_projects_and_link_products_to_vendors(self):
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        c.post("/settings/contacts/vendors/add", data={"name": "Fortinet"}, headers=h)
        c.post("/settings/contacts/vendors/add", data={"name": "Sophos"}, headers=h)
        lists = {l["key"]: l["items"] for l in c.get("/api/settings/contacts").get_json()["lists"]}
        fortinet = next(v["id"] for v in lists["vendors"] if v["name"] == "Fortinet")
        c.post("/settings/contacts/products/add", data={"name": "FortiGate", "vendor_id": str(fortinet)}, headers=h)
        c.post("/settings/contacts/products/add", data={"name": "Cabling"}, headers=h)
        # a vendor that is not on the list is refused, by the field
        self.assertEqual(c.post("/settings/contacts/products/add", data={"name": "X", "vendor_id": "999"}, headers=h).status_code, 400)
        c.post("/settings/contacts/account-managers/add", data={"name": "Asha", "email": "asha@example.com"}, headers=h)
        self.new_project(name="Firewall", client="C", delivery_mode="Distribution/MSSP", vendor_name="Fortinet", product_name="FortiGate",
                         account_manager_name="Asha", account_manager_email="asha@example.com")
        x = c.get("/api/settings/contacts").get_json()
        lists = {l["key"]: l["items"] for l in x["lists"]}
        vendor = next(v for v in lists["vendors"] if v["name"] == "Fortinet")
        self.assertEqual([p["name"] for p in vendor["used"]], ["Firewall"])
        self.assertEqual(next(v for v in lists["vendors"] if v["name"] == "Sophos")["used"], [])
        products = {p["name"]: p for p in lists["products"]}
        self.assertEqual((products["FortiGate"]["vendor_id"], products["Cabling"]["vendor_id"]), (fortinet, None))
        # the project form offers each product with its vendor
        form = c.get("/api/project-form").get_json()
        self.assertIn({"name": "FortiGate", "vendor": "Fortinet"}, form["products"])
        self.assertIn({"name": "Cabling", "vendor": ""}, form["products"])
        # a rename (and a new email) follows into the projects that name it
        r = c.post(f"/settings/contacts/vendors/{vendor['id']}/edit", data={"name": "Fortinet Inc"}, headers=h)
        self.assertEqual(r.status_code, 200)
        am = lists["account-managers"][0]
        c.post(f"/settings/contacts/account-managers/{am['id']}/edit", data={"name": "Asha M", "email": "asha.m@example.com"}, headers=h)
        p = self.raw_db().execute("SELECT vendor_name, account_manager_name, account_manager_email FROM projects WHERE name = 'Firewall'").fetchone()
        self.assertEqual(tuple(p), ("Fortinet Inc", "Asha M", "asha.m@example.com"))
        # a duplicate name is refused and changes nothing
        self.assertEqual(c.post(f"/settings/contacts/vendors/{vendor['id']}/edit", data={"name": "Sophos"}, headers=h).status_code, 400)
        self.assertEqual(self.raw_db().execute("SELECT vendor_name FROM projects WHERE name = 'Firewall'").fetchone()[0], "Fortinet Inc")
        # partners and their account managers rename the same way
        c.post("/settings/contacts/partners/add", data={"name": "Redington"}, headers=h)
        pid = c.get("/api/settings/contacts").get_json()["partners"][0]["id"]
        c.post(f"/settings/contacts/partners/{pid}/managers/add", data={"name": "Meera", "email": "meera@example.com"}, headers=h)
        mid = c.get("/api/settings/contacts").get_json()["partners"][0]["managers"][0]["id"]
        with self.raw_db() as db:
            db.execute("UPDATE projects SET partner_name = 'Redington', partner_account_manager_name = 'Meera' WHERE name = 'Firewall'")
        c.post(f"/settings/contacts/partners/{pid}/edit", data={"name": "Redington India"}, headers=h)
        c.post(f"/settings/contacts/partner-managers/{mid}/edit", data={"name": "Meera K", "email": "meera@example.com"}, headers=h)
        partner = c.get("/api/settings/contacts").get_json()["partners"][0]
        self.assertEqual((partner["name"], len(partner["used"]), len(partner["managers"][0]["used"])), ("Redington India", 1, 1))
        actions = [r[0] for r in self.raw_db().execute("SELECT action FROM audit_logs WHERE action LIKE 'edit_%'")]
        self.assertEqual(sorted(set(actions)), ["edit_contact", "edit_partner", "edit_partner_manager"])

    # ---- users and audit as JSON (React port) --------------------------------

    def test_api_users_and_audit_feed_the_admin_pages(self):
        self._make_user("pm1", "Member")
        self.new_project(name="P", client="C")
        c, csrf = self._api_client()
        d = c.get("/api/users").get_json()
        self.assertEqual([u["username"] for u in d["users"]], ["admin", "pm1"]); self.assertEqual(d["me"], 1)
        self.assertEqual(d["roles"], ["Admin", "Member", "Contributor", "Viewer", "External"])
        self.assertTrue(d["users"][0]["active"]); self.assertEqual(d["users"][0]["kind"], "internal")
        # create through the bridge; the same route the Jinja form posts
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        r = c.post("/users", data={"name": "Sam", "username": "sam", "password": STRONG_PASSWORD, "role": "Viewer"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["User Sam created"])
        r = c.post("/users", data={"name": "Sam", "username": "sam", "password": STRONG_PASSWORD, "role": "Viewer"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["That username is taken, or is another account's email"])
        r = c.post("/users/1/role", data={"role": "Viewer"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["You cannot remove your own Admin role"])
        a = c.get("/api/audit?action=create_user").get_json()
        self.assertEqual([x["resource_name"] for x in a["rows"]], ["sam", "pm1"]); self.assertEqual(a["total"], 2)
        self.assertIn("create_user", a["actions"]); self.assertEqual(a["projects"][0]["name"], "P"); self.assertEqual(a["filters"]["action"], "create_user")
        self.assertEqual(c.get("/api/audit?project_id=1").get_json()["rows"][0]["action"], "create_project")
        self.assertEqual(c.get("/api/audit?from=2099-01-01").get_json()["total"], 0)
        self.assertEqual(c.get("/api/audit?page=99").get_json()["page"], 1)
        m, _ = self._api_client("pm1", STRONG_PASSWORD)
        self.assertEqual(m.get("/api/users").status_code, 403); self.assertEqual(m.get("/api/audit").status_code, 403)

    # ---- project page as JSON + the form-route bridge (React port) ----------

    def test_api_project_gives_the_page_its_record_team_notes_documents_and_rights(self):
        self.new_project(name="P", client="Acme", po_number="PO-1", delivery_mode="Outsourced", outsourcer_name="VendorCo")
        self.client.post("/projects/1/note", data={"note": "first"})
        c, _ = self._api_client()
        d = c.get("/api/projects/1").get_json()
        self.assertEqual((d["name"], d["details"]["client"], d["details"]["po_number"], d["details"]["outsourcer_name"]), ("P", "Acme", "PO-1", "VendorCo"))
        self.assertTrue(d["guest_links"]["customer"].startswith("http://localhost/guest/")); self.assertIsNotNone(d["guest_links"]["vendor"])
        self.assertEqual(len(d["stage_rows"]), 8); self.assertIn("sla_days", d["stage_rows"][0])
        self.assertEqual([p["role"] for p in d["participants"]], ["Project manager"])
        self.assertEqual([n["note"] for n in d["notes"]], ["first"])
        self.assertEqual([x["filename"] for x in d["documents"]], ["po.pdf"]); self.assertIn("Client PO", d["doc_categories"])
        self.assertEqual(d["can"], {"manage": True, "tasks": True, "docs": True, "move": True, "note": True, "download": True, "create": True,
                                    "delete_doc": True, "delete_project": True})
        self.assertNotIn("Project manager", d["roles"]); self.assertEqual(d["external_roles"], ["Contractor", "Reseller", "Customer"])
        self.assertEqual(c.get("/api/projects/9").status_code, 404)
        # an external customer: their project only, no guest links, no users list, read + note
        self._invite(1, "ann@acme.example", "Customer", "Ann")
        ann = self._external_client("ann@acme.example")
        e = ann.get("/api/projects/1").get_json()
        self.assertEqual(e["guest_links"], {"customer": None, "vendor": None}); self.assertEqual(e["users"], [])
        self.assertEqual(e["can"], {"manage": False, "tasks": False, "docs": False, "move": False, "note": True, "download": True, "create": False, "delete_doc": False, "delete_project": False})
        self.new_project(name="Other", client="Globex")
        self.assertEqual(ann.get("/api/projects/2").status_code, 404)

    def test_form_routes_answer_json_when_asked_and_keep_their_rules(self):
        self.new_project(name="P", client="Acme")
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        # not signed in: never a JSON success (CSRF, then the login gate, answer first)
        anon = app_module.app.test_client()
        r = anon.post("/projects/1/note", data={"note": "x"}, headers={"Accept": "application/json"})
        self.assertNotEqual(r.status_code, 200); self.assertNotIn(b'"ok"', r.data)
        r = c.post("/projects/1/note", data={"note": "via fetch"}, headers=h)
        self.assertEqual((r.status_code, r.get_json()["ok"], r.get_json()["messages"]), (200, True, []))
        # a plain form post is untouched
        self.assertEqual(self.client.post("/projects/1/note", data={"note": "form"}).status_code, 302)
        r = c.post("/projects/1/participants/add", data={"user_id": "999", "role": "Sales"}, headers=h)
        self.assertEqual(r.get_json()["messages"], ["Pick an active user"])
        r = c.post("/projects/1/documents", data={"category": "Deliverable", "file": (io.BytesIO(b"%PDF-1.4 report"), "final.pdf")}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Uploaded final.pdf"])
        r = c.post("/projects/1/documents", data={"category": "Deliverable", "file": (io.BytesIO(b"MZ binary"), "tool.exe")}, headers=h).get_json()
        self.assertIn("isn't allowed", r["messages"][0])
        with self.raw_db() as db:
            doc = db.execute("SELECT id FROM documents WHERE project_id=1 AND filename='po.pdf'").fetchone()[0]
        r = c.post(f"/projects/1/documents/{doc}/delete", data={}, headers=h).get_json()
        self.assertIn("Deleted po.pdf", r["messages"][0]); self.assertEqual(r["undo"], f"/undo/document/{doc}")
        self.assertNotIn("<", r["messages"][0])
        r = c.post("/projects/1/delete", data={}, headers=h).get_json()
        self.assertEqual((r["location"], r["undo"]), ("/board", "/undo/project/1"))
        with self.raw_db() as db:
            self.assertEqual([a[0] for a in db.execute("SELECT action FROM audit_logs WHERE action IN ('add_project_note','delete_document','delete_project') ORDER BY id")],
                             ["add_project_note", "add_project_note", "delete_document", "delete_project"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action='upload_document'").fetchone()[0], 1)   # final.pdf; the PO rides on create_project

    def test_every_page_answers_with_the_react_shell(self):
        """Every signed-in page is React: its route answers a GET with the
        bundle shell (after its own permission check), and its JSON twin
        answers beside it."""
        self.new_project(name="P", client="C")
        paths = {
            "login": "/login", "board": "/board", "dashboard": "/dashboard", "people": "/people", "person": "/people/1", "projects_list": "/projects", "project_detail": "/projects/1",
            "project_new": "/projects/new", "project_edit": "/projects/1/edit", "users": "/users", "audit_logs_view": "/audit-logs",
            "settings": "/settings", "settings_section": "/settings/general", "settings_rbac": "/settings/rbac", "settings_contacts": "/settings/contacts",
            "account": "/account", "my_work": "/my-work", "analytics": "/analytics", "alerts_log_view": "/alerts",
            "report_all": "/reports/all", "report_single": "/projects/1/report", "project_signoff": "/projects/1/signoff", "join_page": "/join/any-token", "auth_link_request": "/auth/link",
            "auth_reset_request": "/auth/reset", "auth_reset_form": "/auth/reset/any-token", "auth_link_consume": "/auth/link/any-token", "login_password": "/login/password",
        }
        c, _ = self._api_client()
        anon = app_module.app.test_client()
        for endpoint, path in paths.items():
            r = (anon if endpoint.startswith("auth_") else c).get(path)   # the sign-in helpers are for the signed out
            if endpoint == "auth_reset_form":   # a dead link goes back to the request form before anyone types (UX-27)
                self.assertIn("/auth/reset", r.headers.get("Location", "")); continue
            self.assertEqual(r.status_code, 200, path); self.assertIn(b"data-spa", r.data, path)
        # and a Viewer hitting an admin page is refused before any bundle is served
        v, _ = self._api_client(self._make_user("vw", "Viewer") and "vw", STRONG_PASSWORD)
        self.assertEqual(v.get("/settings").status_code, 403); self.assertEqual(v.get("/users").status_code, 403)
        # without a build a page says how to make one
        with patch.dict(app_module.app.config, {"SPA_DIST": tempfile.mkdtemp()}):
            self.assertEqual(c.get("/board").status_code, 503)

    def test_guest_links_can_be_switched_off_for_good(self):
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            tok = db.execute("SELECT customer_token FROM projects WHERE id=1").fetchone()[0]
        anon = app_module.app.test_client()
        self.assertEqual(anon.get(f"/guest/{tok}").status_code, 200)
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        guest_on = lambda: next(p for p in c.get("/api/settings").get_json()["policies"] if p["key"] == "guest_links_enabled")["value"]
        self.assertTrue(guest_on())
        self.assertIsNotNone(c.get("/api/projects/1").get_json()["guest_links"]["customer"])
        c.post("/settings/policies/security", data={"guest_links_enabled": "0"}, headers=h)
        self.assertFalse(guest_on())
        self.assertEqual(anon.get(f"/guest/{tok}").status_code, 404)
        self.assertEqual(anon.post(f"/guest/{tok}/note", data={"author": "x", "note": "y"}).status_code, 404)
        x = c.get("/api/projects/1").get_json()
        self.assertEqual((x["guest_links_enabled"], x["guest_links"]), (False, {"customer": None, "vendor": None}))
        c.post("/settings/policies/security", data={"guest_links_enabled": "on"}, headers=h)
        self.assertEqual(anon.get(f"/guest/{tok}").status_code, 200)

    def test_reset_data_wipes_every_project_table_and_keeps_ids_moving(self):
        import reset_data
        self.new_project(name="Demo", client="C", customer_approval="1")
        self._invite(1, "ann@acme.example", "Customer", "Ann")
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.client.post("/api/projects/1/stage", json={"stage": stages[1]})
        self.client.post("/projects/1/report/save", data={"body": "# r"})
        with patch("sys.argv", ["reset_data.py", "--yes"]):
            self.assertEqual(reset_data.main(), 0)
        with self.raw_db() as db:
            for t in ["projects", "project_stages", "project_participants", "stage_approvals", "project_reports", "login_links", "tasks", "status_notes", "documents"]:
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0], 0, t)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM users").fetchone()[0], 2)      # admin + Ann kept
            self.assertGreater(db.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], 0)
            self.assertIsNotNone(db.execute("SELECT 1 FROM audit_logs WHERE action = 'reset_data'").fetchone())   # OPS-14
        # the next project gets a new id (the kept audit log names the old one) and a clean team (OPS-6)
        self.new_project(name="Real", client="C")
        with self.raw_db() as db:
            pid = db.execute("SELECT id FROM projects WHERE name = 'Real'").fetchone()["id"]
            self.assertNotEqual(pid, 1)
            self.assertEqual([r[0] for r in db.execute("SELECT role FROM project_participants WHERE project_id=?", (pid,))], ["Project manager"])

    @patch("graph.send_mail", return_value=(True, None))
    @patch("graph.send_teams_message", return_value=(True, None))
    def test_pm_hears_about_notes_tasks_and_documents_and_everyone_hears_a_decision(self, _teams, mail):
        with app_module.app.test_request_context():
            app_module.set_setting("policy.notify_email_enabled", "1")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email='admin@odin.example' WHERE id=1"); db.commit()
        pm1 = self._make_user("pm1", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email='pm1@odin.example' WHERE id=?", (pm1,)); db.commit()
        self.new_project(name="Loud", client="Acme", customer_approval="1")
        self.client.post("/projects/1/participants/add", data={"user_id": pm1, "role": "Coordinator"})
        self._invite(1, "ann@acme.example", "Customer", "Ann")
        self.client.post("/projects/1/tasks", data={"title": "Rack it", "assignee_id": pm1})
        drain_outbox()
        mail.reset_mock()
        # the PM's own note is silent
        self.client.post("/projects/1/note", data={"note": "mine"})
        drain_outbox()
        mail.assert_not_called()
        # the coordinator's note, finished task and upload each reach the PM once, and nobody else
        coord, csrf = self._api_client("pm1", STRONG_PASSWORD)
        h = {"X-CSRF-Token": csrf}
        coord.post("/projects/1/note", data={"note": "cabling done"}, headers=h)
        coord.post("/projects/1/tasks/1/toggle", json={}, headers=h)
        coord.post("/projects/1/tasks/1/toggle", json={}, headers=h)       # reopening is silent
        coord.post("/projects/1/documents", data={"category": "Deliverable", "file": (io.BytesIO(b"%PDF-1.4 x"), "asbuilt.pdf")}, headers=h)
        drain_outbox()
        subjects = [(c.args[0], c.args[1]) for c in mail.call_args_list]
        self.assertEqual(subjects, [("admin@odin.example", "New note on Loud"), ("admin@odin.example", "Task done on Loud"), ("admin@odin.example", "Document added to Loud")])
        self.assertIn("cabling done", mail.call_args_list[0].args[2]); self.assertIn("http://localhost/projects/1", mail.call_args_list[0].args[2])
        # an approval decision reaches every participant with an address except the one deciding
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.client.post("/api/projects/1/stage", json={"stage": stages[1]})
        drain_outbox()
        mail.reset_mock()
        ann = self._external_client("ann@acme.example")
        ann.post("/api/projects/1/approvals/1", json={"decision": "approved", "comment": "Go"})
        drain_outbox()
        to = sorted(c.args[0] for c in mail.call_args_list)
        self.assertEqual(to, ["admin@odin.example", "pm1@odin.example"])   # once each — the owner is a participant, not told twice
        self.assertTrue(all("approved" in c.args[1] for c in mail.call_args_list))

    def test_project_activity_feed_is_the_trail_for_staff_and_nothing_for_externals(self):
        self.new_project(name="P", client="C")
        self.client.post("/projects/1/tasks", data={"title": "Order"})
        self._invite(1, "ann@acme.example", "Customer", "Ann")
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.client.post("/api/projects/1/stage", json={"stage": stages[1]})
        c, _ = self._api_client()
        rows = c.get("/api/projects/1/activity").get_json()["rows"]
        self.assertEqual([r["label"] for r in rows][:4], ["moved the stage", "invited a partner", "added a task", "created the project"])
        self.assertEqual(rows[0]["details"], f"to {stages[1]}"); self.assertEqual(rows[0]["who"], "Admin")
        ann = self._external_client("ann@acme.example")
        self.assertEqual(ann.get("/api/projects/1/activity").get_json()["rows"], [])
        self.assertEqual(c.get("/api/projects/9/activity").status_code, 404)
        # the CSV twin, for an evidence pack: oldest first, audited, staff only
        csv_resp = c.get("/projects/1/activity.csv")
        self.assertEqual(csv_resp.status_code, 200); self.assertIn("odin-activity-P.csv", csv_resp.headers["Content-Disposition"])
        lines = csv_resp.data.decode().splitlines()
        self.assertEqual(lines[0], "timestamp_utc,who,action,what,details"); self.assertIn("created the project", lines[1])
        self.assertEqual(ann.get("/projects/1/activity.csv").status_code, 403)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT details FROM audit_logs WHERE action='export_project_activity'").fetchone()[0], "4 rows")

    def test_flashes_queued_before_a_redirect_to_a_react_page_reach_it_once(self):
        c, _ = self._api_client()
        with self.raw_db() as db:   # an admin deactivation or reset ends every live session
            db.execute("UPDATE users SET session_epoch = session_epoch + 1 WHERE id = 1"); db.commit()
        self.assertIn("/login", c.get("/projects").headers["Location"])          # the gate flashes, then redirects
        s = c.get("/api/session").get_json()
        self.assertEqual((s["user"], s["messages"]), (None, ["Your session has ended — please sign in again"]))
        self.assertEqual(c.get("/api/session").get_json()["messages"], [])       # drained, never repeated
        # and nothing stale leaks into the next bridge reply after signing back in
        c2, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        self.assertEqual(c2.post("/account/appearance", data={"theme": "light", "accent": "blue"}, headers=h).get_json()["messages"], ["Appearance saved"])

    # ---- forgot password; daily due reminders ------------------------------------

    @patch("graph.send_mail", return_value=(True, None))
    def test_forgot_password_by_link_is_neutral_single_use_and_ends_sessions(self, mail):
        self._mail_on()
        pm1 = self._make_user("pm1", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email='pm1@odin.example' WHERE id=?", (pm1,)); db.commit()
        old_device, _ = self._api_client("pm1", STRONG_PASSWORD)
        anon = app_module.app.test_client()
        csrf = anon.get("/api/session").get_json()["csrf"]
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        known = anon.post("/auth/reset", data={"email": "PM1@odin.example"}, headers=h).get_json()["messages"]
        unknown = anon.post("/auth/reset", data={"email": "nobody@odin.example"}, headers=h).get_json()["messages"]
        self.assertEqual(known, unknown)                                        # never says which
        self.assertEqual([c.args[0] for c in mail.call_args_list], ["pm1@odin.example"])
        import re
        token = re.search(r"/auth/reset/([A-Za-z0-9_-]+)", mail.call_args.args[2]).group(1)
        # a reset token is not a sign-in link, and a weak password keeps the token alive
        self.assertIn("/auth/link", anon.post(f"/auth/link/{token}").headers["Location"])
        self.assertIn("invalid or has expired", anon.get("/api/session").get_json()["messages"][0])   # what the page it lands on shows
        self.assertEqual(anon.post(f"/auth/reset/{token}", data={"new_password": "short"}, headers=h).get_json()["messages"], ["Password must be at least 12 characters"])
        r = anon.post(f"/auth/reset/{token}", data={"new_password": "Granite-Harbour-Lantern-7"}, headers=h).get_json()
        self.assertEqual((r["location"], r["messages"]), ("/login", ["Password changed — sign in with the new one"]))
        self.assertIsNone(old_device.get("/api/session").get_json()["user"])     # every old session ended
        again = anon.post(f"/auth/reset/{token}", data={"new_password": "Another-Harbour-Lantern-8"}, headers=h).get_json()
        self.assertIn("invalid or has expired", again["messages"][0])
        c, _ = self._api_client("pm1", "Granite-Harbour-Lantern-7")
        self.assertEqual(c.get("/api/session").get_json()["user"]["name"], "pm1")
        # an external's address gets no reset mail; a partner sign-in link cannot reset a password
        self.new_project(name="P", client="C"); self._invite(1, "ann@acme.example", "Customer", "Ann")
        mail.reset_mock()
        anon.post("/auth/reset", data={"email": "ann@acme.example"}, headers=h)
        mail.assert_not_called()
        link = self._link_for("ann@acme.example")
        self.assertIn("invalid or has expired", anon.post(f"/auth/reset/{link}", data={"new_password": "Granite-Harbour-Lantern-9"}, headers=h).get_json()["messages"][0])
        for _ in range(3):
            anon.post("/auth/reset", data={"email": "pm1@odin.example"}, headers=h)
        self.assertIn("Too many requests", anon.post("/auth/reset", data={"email": "pm1@odin.example"}, headers=h).get_json()["messages"][0])
        with self.raw_db() as db:
            acts = [r[0] for r in db.execute("SELECT action FROM audit_logs WHERE action LIKE 'password_reset%' ORDER BY id")]
        self.assertEqual(acts[:4], ["password_reset_requested", "password_reset_requested", "password_reset_by_link", "password_reset_rejected"])

    @patch("graph.send_mail", return_value=(True, None))
    def test_daily_due_reminders_reach_the_bell_and_respect_the_email_switch(self, mail):
        import send_daily_alerts
        from datetime import date, timedelta
        with app_module.app.test_request_context():
            app_module.set_setting("policy.notify_email_enabled", "1")
        pm1 = self._make_user("pm1", "Member"); vw = self._make_user("vw", "Viewer")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email = username || '@odin.example'"); db.commit()
        self.new_project(name="R", client="C")
        from policies import WEEKDAYS, local_today
        with self.raw_db() as db:   # every day a working day, so the run is independent of today's weekday
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.working_days', ?)", (",".join(WEEKDAYS),)); db.commit()
        with app_module.app.app_context():
            base = local_today()
        today, yesterday, later = base, base - timedelta(days=2), base + timedelta(days=5)
        for title, who, due in [("Due today", pm1, today), ("Late", pm1, yesterday), ("Later", pm1, later), ("Viewer's", vw, today)]:
            self.client.post("/projects/1/tasks", data={"title": title, "assignee_id": who, "due_date": due.isoformat()})
        self.client.post("/projects/1/tasks", data={"title": "Done late", "assignee_id": pm1, "due_date": yesterday.isoformat()})
        with self.raw_db() as db:
            db.execute("UPDATE tasks SET done = 1 WHERE title='Done late'"); db.execute("UPDATE users SET email_off='due' WHERE username='vw'"); db.commit()
        drain_outbox()
        mail.reset_mock()
        send_daily_alerts.main()
        drain_outbox()
        self.assertEqual([c.args[0] for c in mail.call_args_list], ["pm1@odin.example"])   # vw switched reminders off
        body = mail.call_args.args[2]
        self.assertIn("Due today", body); self.assertIn("Late", body); self.assertNotIn("Later", body); self.assertNotIn("Done late", body)
        drain_outbox()
        self.assertEqual(mail.call_args.args[1], "2 tasks need you today")
        with self.raw_db() as db:
            rows = db.execute("SELECT u.username, n.kind, n.link FROM notifications n JOIN users u ON u.id = n.user_id WHERE n.kind='due' ORDER BY u.username").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("pm1", "due", "/my-work"), ("vw", "due", "/my-work")])   # the bell always
        # a day off the working week sends nothing at all
        with self.raw_db() as db:
            db.execute("UPDATE settings SET value = ? WHERE key = 'policy.working_days'", ([d for d in WEEKDAYS if d != WEEKDAYS[base.weekday()]][0],)); db.commit()
        drain_outbox()
        mail.reset_mock()
        send_daily_alerts.main()
        self.assertEqual(mail.call_count, 0)

    # ---- notes: correct or remove your own words, never the timeline ----------

    def test_own_notes_can_be_edited_and_plain_ones_deleted(self):
        self.new_project(name="N", client="C")
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        c.post("/projects/1/note", data={"note": "Kickoff booked for Tuseday"}, headers=h)
        c.post("/api/projects/1/stage", json={"stage": stages[1], "note": "Scoping started"}, headers=h)
        notes = {n["note"]: n for n in c.get("/api/projects/1").get_json()["notes"]}
        plain, entry = notes["Kickoff booked for Tuseday"], notes["Scoping started"]
        self.assertEqual((plain["mine"], plain["stage_entry"], entry["stage_entry"]), (True, False, True))
        r = c.post(f"/projects/1/notes/{plain['id']}/edit", data={"note": "Kickoff booked for Tuesday"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Note updated"])
        fixed = next(n for n in c.get("/api/projects/1").get_json()["notes"] if n["id"] == plain["id"])
        self.assertEqual((fixed["note"], fixed["edited"]), ("Kickoff booked for Tuesday", True))
        # a stage-entry note can be corrected but not deleted: the timeline is built from it
        self.assertIn("stays in the history", c.post(f"/projects/1/notes/{entry['id']}/delete", data={}, headers=h).get_json()["messages"][0])
        self.assertEqual(c.post(f"/projects/1/notes/{entry['id']}/edit", data={"note": "Scoping started (SOW v2)"}, headers=h).get_json()["messages"], ["Note updated"])
        self.assertEqual(c.post(f"/projects/1/notes/{plain['id']}/delete", data={}, headers=h).get_json()["messages"], ["Note deleted"])
        # someone else's note: refused; a note with no author id (older data): refused
        pm1, pcsrf = self._api_client(self._make_user("pm1", "Member") and "pm1", STRONG_PASSWORD)
        self.assertEqual(pm1.post(f"/projects/1/notes/{entry['id']}/edit", data={"note": "mine now"}, headers={"X-CSRF-Token": pcsrf}).status_code, 403)
        with self.raw_db() as db:
            db.execute("INSERT INTO status_notes (project_id, author, note, stage, created_at) VALUES (1, 'Admin', 'old', ?, '2020-01-01')", (stages[1],)); db.commit()
            old = db.execute("SELECT id FROM status_notes WHERE note='old'").fetchone()[0]
        self.assertEqual(c.post(f"/projects/1/notes/{old}/edit", data={"note": "x"}, headers=h).status_code, 403)
        self.assertEqual(c.post(f"/projects/9/notes/{old}/edit", data={"note": "x"}, headers=h).status_code, 404)
        with self.raw_db() as db:
            self.assertEqual([a[0] for a in db.execute("SELECT action FROM audit_logs WHERE action IN ('edit_project_note','delete_project_note') ORDER BY id")],
                             ["edit_project_note", "edit_project_note", "delete_project_note"])

    # ---- notifications: the bell, email preferences, mentions ------------------

    @patch("graph.send_mail", return_value=(True, None))
    @patch("graph.send_teams_message", return_value=(True, None))
    def test_bell_prefs_and_mentions(self, _teams, mail):
        with app_module.app.test_request_context():
            app_module.set_setting("policy.notify_email_enabled", "1")
        pm1 = self._make_user("pm1", "Member"); sam = self._make_user("sam", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email = username || '@odin.example'"); db.execute("UPDATE users SET name='Priya Menon' WHERE username='pm1'"); db.commit()
        self.new_project(name="Bell", client="C")
        self.client.post("/projects/1/participants/add", data={"user_id": pm1, "role": "Coordinator"})
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        p, pcsrf = self._api_client("pm1", STRONG_PASSWORD)
        ph = {"X-CSRF-Token": pcsrf, "Accept": "application/json"}
        # pm1 switches stage emails off; the bell still gets it
        p.post("/account/notifications", data={"approval": "on", "activity": "on", "assigned": "on", "mention": "on", "due": "on"}, headers=ph)
        kinds = {k["key"]: k["on"] for k in p.get("/api/account").get_json()["email_kinds"]}
        self.assertEqual(kinds, {"stage": False, "approval": True, "activity": True, "assigned": True, "mention": True, "due": True, "nudge": False, "alert": False, "milestone": False, "brief": False, "report": False, "automation": False})
        drain_outbox()
        mail.reset_mock()
        self.client.post("/api/projects/1/stage", json={"stage": stages[1]})
        drain_outbox()
        self.assertEqual([c.args[0] for c in mail.call_args_list], [])                     # pm1 opted out; admin is the actor
        bell = p.get("/api/notifications").get_json()
        # 2 unread: being added to the project, then the stage move
        self.assertEqual((bell["unread"], bell["rows"][0]["kind"], bell["rows"][0]["link"], bell["rows"][0]["actor"]), (2, "stage", "/board?rollout=1", "Admin"))
        self.assertEqual(p.get("/api/session").get_json()["user"]["nav"]["unread_notifications"], 2)
        # mentions: by full name, by unique first name, by username; an outsider is never reached
        drain_outbox()
        mail.reset_mock()
        self.client.post("/projects/1/note", data={"note": "@Priya Menon can you check the rack? cc @sam"})
        drain_outbox()
        self.assertEqual([c.args[0] for c in mail.call_args_list], ["pm1@odin.example"])   # sam is not on the project
        top = p.get("/api/notifications").get_json()["rows"][0]
        self.assertEqual((top["kind"], top["title"]), ("mention", "Admin mentioned you on Bell"))
        # the owner is told about a coordinator's note once, not also as a mention
        drain_outbox()
        mail.reset_mock()
        p.post("/projects/1/note", data={"note": "done, @Admin"}, headers=ph)
        drain_outbox()
        self.assertEqual([(c.args[0], c.args[1]) for c in mail.call_args_list], [("admin@odin.example", "Priya Menon mentioned you on Bell")])
        admin_rows = self.client.get("/api/notifications").get_json()["rows"]
        self.assertEqual([r["kind"] for r in admin_rows], ["mention"])
        # marking read: one, then all; never someone else's
        rid = p.get("/api/notifications").get_json()["rows"][0]["id"]
        a, acsrf = self._api_client()
        self.assertEqual(a.post("/api/notifications/read", json={"id": rid}, headers={"X-CSRF-Token": acsrf}).status_code, 200)
        self.assertEqual(p.get("/api/notifications").get_json()["unread"], 3)                 # admin could not mark pm1's
        self.assertEqual(p.post("/api/notifications/read", json={"id": rid}, headers=ph).get_json()["unread"], 2)
        self.assertEqual(p.post("/api/notifications/read", json={"all": True}, headers=ph).get_json()["unread"], 0)
        self.assertEqual(p.post("/api/notifications/read", json={}, headers=ph).status_code, 400)

    # ---- basics: name, sessions, search, favicon ---------------------------------

    def test_own_name_and_sign_out_of_other_devices(self):
        c, csrf = self._api_client()
        other, _ = self._api_client()                           # the same account on a second device
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        self.assertEqual(c.post("/account/name", data={"name": "  "}, headers=h).get_json()["messages"], ["Enter your name"])
        self.assertEqual(c.post("/account/name", data={"name": "Aldrin J"}, headers=h).get_json()["messages"], ["Name updated"])
        self.assertEqual(c.get("/api/session").get_json()["user"]["name"], "Aldrin J")
        self.assertEqual(c.post("/account/sign-out-others", data={}, headers=h).get_json()["messages"], ["Signed out of every other device"])
        self.assertIsNotNone(c.get("/api/session").get_json()["user"])     # this device stays in
        self.assertIsNone(other.get("/api/session").get_json()["user"])    # the other is out
        with self.raw_db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT action FROM audit_logs WHERE action IN ('change_own_name','sign_out_other_sessions') ORDER BY id")],
                             ["change_own_name", "sign_out_other_sessions"])

    def test_search_finds_projects_and_tasks_within_scope(self):
        self.new_project(name="Firewall Globex", client="Globex", po_number="PO-77")
        self.new_project(name="SIEM Acme", client="Acme")
        self.client.post("/projects/2/tasks", data={"title": "Onboard firewall logs"})
        c, _ = self._api_client()
        r = c.get("/api/search?q=firewall").get_json()
        self.assertEqual([p["name"] for p in r["projects"]], ["Firewall Globex"])
        self.assertEqual([(t["title"], t["project_name"]) for t in r["tasks"]], [("Onboard firewall logs", "SIEM Acme")])
        self.assertEqual(c.get("/api/search?q=PO-77").get_json()["projects"][0]["client"], "Globex")
        self.assertEqual(c.get("/api/search?q=f").get_json(), {"projects": [], "tasks": [], "mentions": []})
        # the words inside notes, RAID, scope and documents (read nightly)
        self.client.post("/projects/1/note", data={"note": "Change window for the cut-over agreed with Globex"})
        self.client.post("/projects/1/note", data={"note": "Internal: cut-over margin is thin"})
        with self.raw_db() as db:
            db.execute("UPDATE status_notes SET guest_visible = 1 WHERE note LIKE 'Change window%'")
        c.post("/api/projects/2/raid", json={"kind": "risk", "title": "Cut-over may slip", "impact": "high"}, headers={"X-CSRF-Token": _})
        c.post("/api/projects/2/scope", json={"title": "Cut-over runbook"}, headers={"X-CSRF-Token": _})
        self.client.post("/projects/2/documents", data={"category": "Deliverable", "file": (io.BytesIO(b"Plan for the cut-over weekend"), "plan.txt")},
                         content_type="multipart/form-data")
        with app_module.app.app_context():
            from services.doctext import extract_pending
            self.assertEqual(extract_pending(), 3)                       # the two POs (no text) and the plan
        kinds = sorted(m["kind"] for m in c.get("/api/search?q=cut-over").get_json()["mentions"])
        self.assertEqual(kinds, ["document", "note", "note", "risk", "scope"])
        doc = next(m for m in c.get("/api/search?q=cut-over").get_json()["mentions"] if m["kind"] == "document")
        self.assertEqual((doc["href"], doc["snippet"]), ("/projects/2", "plan.txt: Plan for the cut-over weekend"))
        self._invite(1, "ann@globex.example", "Customer", "Ann")
        ann = self._external_client("ann@globex.example")
        r = ann.get("/api/search?q=firewall").get_json()
        self.assertEqual(([p["name"] for p in r["projects"]], r["tasks"]), (["Firewall Globex"], []))   # Acme's task is not hers
        theirs = ann.get("/api/search?q=cut-over").get_json()["mentions"]
        self.assertEqual([m["snippet"] for m in theirs], ["Change window for the cut-over agreed with Globex"])   # only what is shown to her
        self.assertEqual(app_module.app.test_client().get("/api/search?q=firewall").status_code, 401)

    def test_favicon_is_served(self):
        r = app_module.app.test_client().get("/favicon.svg")
        self.assertEqual((r.status_code, r.mimetype), (200, "image/svg+xml")); self.assertIn(b"<svg", r.data)
        for name in ("og.png", "apple-touch-icon.png"):    # link preview and home-screen icon, signed out
            r = app_module.app.test_client().get(f"/{name}")
            self.assertEqual((r.status_code, r.mimetype), (200, "image/png"), name)

    def test_every_email_wears_the_brand(self):
        import graph
        with patch("graph.is_connected", return_value=True), patch("graph._headers", return_value=({}, None)), \
             patch("graph.requests.post") as post:
            post.return_value.status_code = 202
            self.assertEqual(graph.send_mail("a@example.com", "Hi", "<p>Stage moved</p>"), (True, None))
        body = post.call_args.kwargs["json"]["message"]["body"]["content"]
        self.assertIn("<p>Stage moved</p>", body)
        self.assertIn("BY PROTECT", body); self.assertIn("EVERY PROJECT. ON WATCH.", body)

    def test_mail_goes_out_as_the_alias_and_falls_back_to_the_mailbox(self):
        import graph
        self._set_policy(mail_from="odin-pms@protect24x7.com")
        with self.raw_db() as db:   # email on, so a refusal is worth telling the admins
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.notify_email_enabled', '1') ON CONFLICT(key) DO UPDATE SET value = '1'"); db.commit()
        with app_module.app.app_context(), patch("graph.is_connected", return_value=True), patch("graph._headers", return_value=({}, None)), \
             patch("graph.requests.post") as post:
            post.return_value.status_code = 202
            self.assertEqual(graph.send_mail("a@example.com", "Hi", "<p>x</p>"), (True, None))
            self.assertEqual(post.call_args.kwargs["json"]["message"]["from"]["emailAddress"]["address"], "odin-pms@protect24x7.com")
            # the tenant refuses the alias: one retry from the mailbox, and the admins hear of it
            refused, sent = MagicMock(status_code=403, text="ErrorSendAsDenied"), MagicMock(status_code=202, text="")
            post.reset_mock(); post.side_effect = [refused, sent]
            self.assertEqual(graph.send_mail("a@example.com", "Hi", "<p>x</p>"), (True, None))
            self.assertEqual(post.call_count, 2)
            self.assertNotIn("from", post.call_args.kwargs["json"]["message"])
        with self.raw_db() as db:
            bell = [r[0] for r in db.execute("SELECT title FROM notifications")]
        self.assertIn("Odin's email went out from the mailbox, not its alias", bell)

    def test_every_notification_reaches_staff_through_the_odin_pms_app(self):
        from services.notifications import notify_users
        staff = self._make_user("tina", "Member")
        partner = self._make_user("pat", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email = 'tina@corp.example' WHERE id = ?", (staff,))
            db.execute("UPDATE users SET email = 'pat@partner.example', kind = 'external' WHERE id = ?", (partner,))
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.notify_teams_chat_enabled', '1') ON CONFLICT(key) DO UPDATE SET value = '1'")
            db.commit()
        sent = []
        fake = lambda e, t, x, link=None: (sent.append((e, t, x, link)), (True, None))[1]   # noqa: E731
        with app_module.app.test_request_context(), patch("services.teams_bot.send", side_effect=fake):
            notify_users([staff, partner], "stage", None, "Stage moved", "<p>Scoping to Deployment</p>", link="/board")
            drain_outbox()
        self.assertEqual([(e, t, x) for e, t, x, _ in sent], [("tina@corp.example", "Stage moved", "Scoping to Deployment")])   # partners: email only
        # the person's topic choices cover Teams too
        with self.raw_db() as db:
            db.execute("UPDATE users SET email_off = 'stage' WHERE id = ?", (staff,)); db.commit()
        sent.clear()
        with app_module.app.test_request_context(), patch("services.teams_bot.send", side_effect=fake):
            notify_users([staff], "stage", None, "Stage moved", "<p>x</p>")
            drain_outbox()
        self.assertEqual(sent, [])

    def test_odin_pms_opens_the_conversation_once_and_reopens_a_gone_one(self):
        from services import teams_bot
        def reply(code, body=None):
            return MagicMock(status_code=code, text="", json=MagicMock(return_value=body or {}))
        with patch("services.teams_bot._bot_token", return_value=("bot-token", None)), patch("services.teams_bot.configured", return_value=True), patch("graph.user_id", return_value=("aad-tina", None)), \
             patch("graph._client_id", return_value="app-1"), patch("graph._tenant", return_value="tenant-1"), \
             patch("services.teams_bot.requests.post", side_effect=[reply(201, {"id": "conv-1"}), reply(201), reply(201), reply(404), reply(201, {"id": "conv-2"}), reply(201)]) as post:
            self.assertEqual(teams_bot.send("Tina@corp.example", "Stage moved", "x", "https://odin.example/board"), (True, None))
            self.assertEqual(teams_bot.send("tina@corp.example", "Again", "y"), (True, None))   # the kept conversation: one call
            self.assertEqual(teams_bot.send("tina@corp.example", "Gone", "z"), (True, None))    # uninstalled and back: reopened once
        urls = [c.args[0].split("/teams", 1)[1] for c in post.call_args_list]
        self.assertEqual(urls, ["/v3/conversations", "/v3/conversations/conv-1/activities", "/v3/conversations/conv-1/activities",
                                "/v3/conversations/conv-1/activities", "/v3/conversations", "/v3/conversations/conv-2/activities"])
        opened = post.call_args_list[0].kwargs["json"]
        self.assertEqual((opened["bot"]["id"], opened["members"], opened["tenantId"]), ("28:app-1", [{"id": "aad-tina"}], "tenant-1"))
        card = post.call_args_list[1].kwargs["json"]["attachments"][0]["content"]
        self.assertEqual(card["body"][0]["text"], "Stage moved"); self.assertEqual(card["actions"][0]["url"], "https://odin.example/board")

    def test_teams_app_package_and_inbound_address(self):
        import zipfile, io as _io
        c, _ = self._api_client()
        self._set_policy(public_url="https://odin.example.com")
        with patch("services.teams_bot.configured", return_value=True), patch("graph._client_id", return_value="11111111-2222-3333-4444-555555555555"):
            r = c.get("/settings/teams-app.zip")
        z = zipfile.ZipFile(_io.BytesIO(r.data))
        self.assertEqual(sorted(z.namelist()), ["color.png", "manifest.json", "outline.png"])
        m = json.loads(z.read("manifest.json"))
        self.assertEqual((m["name"]["short"], m["bots"][0]["botId"], m["bots"][0]["isNotificationOnly"], m["validDomains"]),
                         ("Odin PMS", "11111111-2222-3333-4444-555555555555", True, ["odin.example.com"]))
        # Teams posts installs here without a CSRF token or a session: answered, nothing read
        self.assertEqual(app_module.app.test_client().post("/api/teams/messages", json={"type": "conversationUpdate"}).status_code, 200)

    def test_send_email_as_takes_one_address(self):
        c, csrf = self._api_client()
        r = c.post("/settings/policies/notifications", data={"mail_from": "a@x.com, b@x.com", "digest_time": "08:00", "teams_webhook_url": ""},
                   headers={"X-CSRF-Token": csrf, "Accept": "application/json"})
        self.assertIn("one email address", r.get_data(as_text=True))

    # ---- appearance and profile pictures --------------------------------------

    def test_appearance_is_per_user_and_validated(self):
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        me = c.get("/api/session").get_json()["user"]
        self.assertEqual((me["theme"], me["accent"], me["avatar_url"]), ("system", "blue", None))
        self.assertEqual(c.post("/account/appearance", data={"theme": "dark", "accent": "violet"}, headers=h).get_json()["messages"], ["Appearance saved"])
        self.assertEqual(c.post("/account/appearance", data={"theme": "neon", "accent": "violet"}, headers=h).get_json()["messages"], ["Pick a theme and an accent from the list"])
        me = c.get("/api/session").get_json()["user"]
        self.assertEqual((me["theme"], me["accent"]), ("dark", "violet"))
        self.assertEqual(c.get("/api/account").get_json()["accent"], "violet")
        # another user is untouched
        pm1, _ = self._api_client(self._make_user("pm1", "Member") and "pm1", STRONG_PASSWORD)
        self.assertEqual(pm1.get("/api/session").get_json()["user"]["theme"], "system")

    def test_admin_policies_validate_save_audit_and_take_effect(self):
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        view = {p["key"]: p for p in c.get("/api/settings?section=general").get_json()["policies"]}
        self.assertEqual((view["undo_minutes"]["value"], view["undo_minutes"]["min"], view["upload_max_mb"]["max"]), (5, 1, 100))
        self.assertIn("Asia/Dubai", view["timezone"]["choices"])
        # out of range: nothing stored, the reason named
        r = c.post("/settings/policies/security", data={"session_idle_minutes": "2", "undo_minutes": "10"}, headers=h).get_json()
        self.assertIn("between 5 and 1440", r["messages"][0])
        self.assertEqual(c.get("/api/session").get_json()["user"]["prefs"]["undo_minutes"], 5)
        # a valid save is audited once and read back typed
        r = c.post("/settings/policies/security", data={"undo_minutes": "10", "upload_types": "pdf,docx", "upload_max_mb": "1"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Saved"])
        self.assertEqual(c.get("/api/session").get_json()["user"]["prefs"]["undo_minutes"], 10)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action='update_policies'").fetchone()[0], 1)
        # the upload policy is enforced: a type now refused, and anything over 1 MB
        self.new_project(name="Pol", client="C")
        import io
        r = c.post("/projects/1/documents", data={"category": "Other", "file": (io.BytesIO(b"a,b\n"), "x.csv")}, headers=h, content_type="multipart/form-data").get_json()
        self.assertIn("isn't allowed. Accepted: pdf, docx", r["messages"][0])
        r = c.post("/projects/1/documents", data={"category": "Other", "file": (io.BytesIO(b"%PDF-1.4" + b"0" * (1024 * 1024 + 1)), "big.pdf")}, headers=h, content_type="multipart/form-data").get_json()
        self.assertIn("larger than 1 MB", r["messages"][0])
        # every allowed type unticked is refused
        self.assertIn("keep at least one", c.post("/settings/policies/security", data={"upload_types": ""}, headers=h).get_json()["messages"][0])
        # general: a new person starts with the workspace theme and accent
        c.post("/settings/policies/general", data={"company_name": "Acme Sec", "timezone": "Asia/Dubai", "date_format": "yyyy-MM-dd",
                                                   "working_days": "Mon,Tue,Wed,Thu,Fri", "default_theme": "dark", "default_accent": "teal"}, headers=h)
        c.post("/users", data={"username": "newbie", "name": "New Bie", "role": "Viewer", "password": STRONG_PASSWORD}, headers=h)
        with self.raw_db() as db:
            self.assertEqual(tuple(db.execute("SELECT theme, accent FROM users WHERE username='newbie'").fetchone()), ("dark", "teal"))
        self.assertEqual(c.get("/api/session").get_json()["user"]["prefs"]["date_format"], "yyyy-MM-dd")
        # workflow defaults reach the new-project form
        c.post("/settings/policies/workflow", data={"default_template": "", "default_customer_approval": "on"}, headers=h)
        self.assertTrue(c.get("/api/project-form").get_json()["defaults"]["customer_approval"])
        # each card saves alone: a switch on another card of the area keeps its value, "0" turns one off
        c.post("/settings/policies/workflow", data={"rag_amber_days": "2", "rag_red_days": "9"}, headers=h)
        self.assertTrue(c.get("/api/project-form").get_json()["defaults"]["customer_approval"])
        c.post("/settings/policies/workflow", data={"default_customer_approval": "0"}, headers=h)
        self.assertFalse(c.get("/api/project-form").get_json()["defaults"]["customer_approval"])
        # every setting sits on a titled card
        everything = c.get("/api/settings").get_json()["policies"]
        self.assertEqual([p["key"] for p in everything if not p["group"]], [])
        self.assertEqual({p["group"] for p in everything if p["area"] == "workflow"}, {"Defaults", "Stage timing", "Plan health", "Sign-off", "Customer approval", "Custom field limit", "Stage gates", "Customer forms", "Automations"})
        # only admins, and only known areas
        self.assertEqual(c.post("/settings/policies/nope", data={}, headers=h).status_code, 404)

    # ---- Microsoft sign-in ------------------------------------------------------

    TENANT, CLIENT = "11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def _sso_setup(self):
        with self.raw_db() as db:
            for k, v in (("sso_client_id", self.CLIENT), ("sso_tenant_id", self.TENANT), ("sso_client_secret", "shh")):
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (k, v))
            db.commit()

    def _ms_sign_in(self, client, oid, email, name="Sam Staff", **override):
        """Run /auth/microsoft → Microsoft → /auth/microsoft/callback with a
        stubbed token endpoint returning an ID token with these claims."""
        import base64, json, time
        start = client.get("/auth/microsoft")
        self.assertIn(f"login.microsoftonline.com/{self.TENANT}/oauth2/v2.0/authorize", start.headers["Location"])
        self.assertIn("code_challenge_method=S256", start.headers["Location"])
        with client.session_transaction() as s:
            state, nonce = s["sso"]["state"], s["sso"]["nonce"]
        claims = {"tid": self.TENANT, "iss": f"https://login.microsoftonline.com/{self.TENANT}/v2.0", "aud": self.CLIENT,
                  "nonce": nonce, "exp": time.time() + 600, "oid": oid, "preferred_username": email, "name": name, **override}
        enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
        with patch("routes.sso.requests.post") as post:
            post.return_value.json.return_value = {"id_token": f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"}
            return client.get(f"/auth/microsoft/callback?code=abc&state={override.pop('_state', state)}")

    def test_microsoft_sign_in_binds_by_oid_and_new_staff_wait_for_approval(self):
        self._sso_setup()
        pm1 = self._make_user("pm1", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email='pm1@corp.example', email_verified_at='2026-10-15' WHERE id=?", (pm1,))   # only a proven address binds (v1.8.0)
            db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('sso_enforced', '1')"); db.commit()   # binding by email needs a password that cannot sign in (P2-3)
        # an existing colleague is linked by email once, then by oid
        c = app_module.app.test_client()
        self.assertEqual(self._ms_sign_in(c, "oid-pm1", "PM1@corp.example").headers["Location"], "/board")
        self.assertEqual(c.get("/api/session").get_json()["user"]["name"], "pm1")
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT ms_oid FROM users WHERE id=?", (pm1,)).fetchone()[0], "oid-pm1")
        # a stranger from the tenant: an inactive pending Viewer, admins told, not signed in
        n = app_module.app.test_client()
        self._ms_sign_in(n, "oid-new", "new@corp.example", "Nia New")
        self.assertIsNone(n.get("/api/session").get_json()["user"])
        with self.raw_db() as db:
            row = db.execute("SELECT id, active, pending, role FROM users WHERE ms_oid='oid-new'").fetchone()
            self.assertEqual(tuple(row)[1:], (0, 1, "Viewer"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notifications WHERE kind='access'").fetchone()[0], 1)
        self._ms_sign_in(n, "oid-new", "new@corp.example")        # again: still waiting, no second request
        self.assertIn("waiting for an admin", n.get("/api/session").get_json()["messages"][0])
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM users WHERE ms_oid='oid-new'").fetchone()[0], 1)
        # a Microsoft-made account has no password: trying one is a plain refusal, not a crash
        r = app_module.app.test_client().post("/login", data={"username": "new", "password": "anything-at-all-1"})
        self.assertEqual(r.status_code, 200)
        # an admin approves with a role; now it works
        self.client.post(f"/users/{row['id']}/approve", data={"role": "Member"})
        self.assertEqual(self._ms_sign_in(n, "oid-new", "new@corp.example").headers["Location"], "/board")
        self.assertEqual(n.get("/api/session").get_json()["user"]["role"], "Member")
        # refusals: another tenant, a replayed state, a partner's address
        x = app_module.app.test_client()
        self._ms_sign_in(x, "oid-x", "x@other.example", tid="99999999-2222-3333-4444-555555555555")
        self.assertIsNone(x.get("/api/session").get_json()["user"])
        self._ms_sign_in(x, "oid-y", "y@corp.example", _state="forged")
        self.assertIsNone(x.get("/api/session").get_json()["user"])
        self.new_project(name="P", client="C")
        self._invite(1, "ann@partner.example", "Customer", "Ann")
        self._ms_sign_in(x, "oid-ann", "ann@partner.example")
        self.assertIn("email link", x.get("/api/session").get_json()["messages"][0])

    def test_microsoft_only_keeps_a_flagged_password_way_in_and_reports_its_use(self):
        self._sso_setup()
        a, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        m = self._make_user("mem", "Member")
        # the fresh-install admin keeps a password; removing the last one is refused while enforced
        self.assertEqual(a.post("/settings/sso", data={"enforced": "on"}, headers=h).get_json()["messages"], ["Saved"])
        self.assertTrue(app_module.app.test_client().get("/api/session").get_json()["signin"]["microsoft_only"])
        self.assertIn("at least one admin", a.post("/users/1/password-login", data={}, headers=h).get_json()["messages"][0])
        # a member's password no longer works; the flagged admin's does, audited and announced
        mc = app_module.app.test_client()
        self.assertEqual(mc.post("/api/login", json={"username": "mem", "password": STRONG_PASSWORD},
                                 headers={"X-CSRF-Token": mc.get("/api/session").get_json()["csrf"]}).status_code, 401)
        self._api_client()
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action='break_glass_login'").fetchone()[0], 1)
            self.assertGreaterEqual(db.execute("SELECT COUNT(*) FROM notifications WHERE kind='access'").fetchone()[0], 1)
        # with nobody flagged, Microsoft-only can't be switched on
        a.post("/settings/sso", data={}, headers=h)
        a.post("/users/1/password-login", data={}, headers=h)
        self.assertIn("at least one active admin", a.post("/settings/sso", data={"enforced": "on"}, headers=h).get_json()["messages"][0])
        self.assertEqual(m and a.post("/settings/sso", data={"client_id": "common", "tenant_id": "x"}, headers=h).get_json()["messages"][0][:22], "Client and tenant IDs ")
        self.assertIn("removed", a.post("/settings/sso", data={"clear": "1"}, headers=h).get_json()["messages"][0])
        self.assertFalse(app_module.app.test_client().get("/api/session").get_json()["signin"]["microsoft"])

    def test_partner_links_respect_domains_lifetime_and_open_on_a_button(self):
        self.new_project(name="P", client="C")
        a, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        r = a.post("/settings/policies/security", data={"external_domains": "partner.com, @Vendor.ae", "link_minutes": "10",
                                                        "upload_types": "pdf", "session_idle_minutes": "60", "session_max_hours": "12",
                                                        "password_min_length": "12", "login_max_attempts": "5", "login_window_minutes": "15",
                                                        "upload_max_mb": "25", "undo_minutes": "5"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Saved"])
        self.assertIn("only be invited from: partner.com, vendor.ae", a.post("/projects/1/participants/invite", data={"email": "x@gmail.com", "name": "X", "role": "Customer"}, headers=h).get_json()["messages"][0])
        with patch("routes.auth.send_login_link", return_value=(True, None)):
            a.post("/projects/1/participants/invite", data={"email": "ok@partner.com", "name": "Ok", "role": "Customer"}, headers=h)
        with self.raw_db() as db:
            created, expires = db.execute("SELECT created_at, expires_at FROM login_links ORDER BY id DESC LIMIT 1").fetchone()
        from datetime import datetime as _d
        self.assertAlmostEqual((_d.fromisoformat(expires) - _d.fromisoformat(created)).total_seconds(), 600, delta=2)
        self.assertIn("between 5 and 1440", a.post("/settings/policies/security", data={"link_minutes": "1"}, headers=h).get_json()["messages"][0])
        self.assertIn("domains like", a.post("/settings/policies/security", data={"external_domains": "not a domain"}, headers=h).get_json()["messages"][0])

    def test_alarm_coloured_accents_are_retired(self):
        # red and amber read as overdue/warning: refused now, and old choices move on the next boot
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        self.assertEqual(c.post("/account/appearance", data={"theme": "light", "accent": "rose"}, headers=h).get_json()["messages"], ["Pick a theme and an accent from the list"])
        con = sqlite3.connect(db_module.DB_PATH)
        con.execute("UPDATE users SET accent = 'rose' WHERE username = 'admin'"); con.commit(); con.close()
        app_module.init_db()
        con = sqlite3.connect(db_module.DB_PATH)
        self.assertEqual(con.execute("SELECT accent FROM users WHERE username = 'admin'").fetchone()[0], "plum"); con.close()

    def test_profile_picture_upload_serve_replace_remove_and_refusals(self):
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        r = c.post("/account/avatar", data={"avatar": (io.BytesIO(png), "me.png")}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Picture updated"])
        url = c.get("/api/session").get_json()["user"]["avatar_url"]
        self.assertRegex(url, r"^/users/1/avatar/1-[A-Za-z0-9_-]+\.png$")
        got = c.get(url)
        self.assertEqual((got.status_code, got.mimetype, got.data[:4]), (200, "image/png", b"\x89PNG"))
        self.assertIn("immutable", got.headers["Cache-Control"])
        # everywhere a person appears, the picture rides along
        self.new_project(name="P", client="C")
        self.client.post("/projects/1/tasks", data={"title": "T", "assignee_id": "1"})
        flow = c.get("/api/flow").get_json()["rows"][0]["team"][0]
        self.assertEqual((flow["name"], flow["avatar_url"]), ("Admin", url))
        d = c.get("/api/projects/1/flow").get_json()
        self.assertEqual(d["participants"][0]["avatar_url"], url); self.assertEqual(d["tasks"][0]["assignee_avatar_url"], url)
        self.assertEqual(c.get("/api/users").get_json()["users"][0]["avatar_url"], url)
        # replacing changes the URL and kills the old one; another signed-in user can see it; anonymous cannot
        c.post("/account/avatar", data={"avatar": (io.BytesIO(b"\xff\xd8\xff" + b"\x00" * 32), "me.jpg")}, headers=h)
        url2 = c.get("/api/session").get_json()["user"]["avatar_url"]
        self.assertNotEqual(url, url2); self.assertEqual(c.get(url).status_code, 404); self.assertEqual(c.get(url2).status_code, 200)
        pm1, _ = self._api_client(self._make_user("pm1", "Member") and "pm1", STRONG_PASSWORD)
        self.assertEqual(pm1.get(url2).status_code, 200)
        self.assertEqual(app_module.app.test_client().get(url2).status_code, 302)
        # refusals: wrong type, lying bytes, too big
        self.assertEqual(c.post("/account/avatar", data={"avatar": (io.BytesIO(b"<svg/>"), "x.svg")}, headers=h).get_json()["messages"], ["Use a PNG, JPG, GIF or WebP image"])
        self.assertEqual(c.post("/account/avatar", data={"avatar": (io.BytesIO(b"<html>"), "x.png")}, headers=h).get_json()["messages"], ["That file's contents don't match its extension"])
        self.assertEqual(c.post("/account/avatar", data={"avatar": (io.BytesIO(b"\x89PNG" + b"\x00" * (2 * 1024 * 1024 + 1)), "big.png")}, headers=h).get_json()["messages"], ["Keep the picture under 2 MB"])
        self.assertEqual(c.get("/api/session").get_json()["user"]["avatar_url"], url2)
        c.post("/account/avatar/remove", data={}, headers=h)
        self.assertIsNone(c.get("/api/session").get_json()["user"]["avatar_url"]); self.assertEqual(c.get(url2).status_code, 404)
        with self.raw_db() as db:
            self.assertEqual([a[0] for a in db.execute("SELECT action FROM audit_logs WHERE action LIKE '%avatar%' ORDER BY id")],
                             ["change_own_avatar", "change_own_avatar", "remove_own_avatar"])

    # ---- reports as JSON (React port) ------------------------------------------

    def test_api_reports_all_is_scoped(self):
        self.new_project(name="Rep", client="Acme", target_end_date="2027-01-31")
        self.new_project(name="Other", client="Globex")
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        a = c.get("/api/reports/all").get_json()
        self.assertEqual([r["name"] for r in a["rows"]], ["Rep", "Other"]); self.assertIn("generated_at", a)
        self._invite(1, "ann@acme.example", "Customer", "Ann")
        ann = self._external_client("ann@acme.example")
        self.assertEqual([x["name"] for x in ann.get("/api/reports/all").get_json()["rows"]], ["Rep"])

    # ---- account, my work, alerts, analytics as JSON (React port) -------------

    def test_api_account_my_work_alerts_and_analytics(self):
        self.new_project(name="Mine", client="Acme", target_end_date="2020-01-01")
        self.client.post("/projects/1/tasks", data={"title": "Late one", "assignee_id": "1", "due_date": "2020-01-02"})
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        a = c.get("/api/account").get_json()
        self.assertEqual((a["username"], a["kind"], a["must_change_password"]), ("admin", "internal", False))
        self.assertEqual(c.post("/account/email", data={"email": "admin@odin.example", "password": "changeme"}, headers=h).get_json()["messages"], ["Email updated"])
        self.client.post("/login", data={"username": "admin", "password": "changeme"})   # an email change ends the account's other sessions (P2-2)
        self.assertEqual(c.post("/account", data={"current_password": "wrong", "new_password": STRONG_PASSWORD}, headers=h).get_json()["messages"], ["Current password is wrong"])
        w = c.get("/api/my-work").get_json()
        self.assertEqual([t["title"] for t in w["tasks"]], ["Late one"]); self.assertLess(w["tasks"][0]["due_date"], w["today"])
        self.assertEqual((w["projects"][0]["name"], w["projects"][0]["state"]), ("Mine", "overdue"))
        __import__("scheduler").sync_alerts()   # the scheduler records alerts; a page load no longer does
        al = c.get("/api/alerts").get_json()
        self.assertEqual(al["rows"][0]["alert_type"], "project_overdue"); self.assertFalse(al["show_resolved"]); self.assertIn("stale", al["types"])
        self.assertEqual(c.get("/api/alerts?type=stale").get_json()["total"], 0)
        an = c.get("/api/analytics").get_json()
        self.assertEqual(an["templates"][0]["id"], an["template_id"]); self.assertEqual(an["stats"]["measured_projects"], 1)
        self.assertEqual(an["stats"]["aging"][0]["project_name"], "Mine"); self.assertEqual(len(an["stats"]["stages"]), 8)
        v, _ = self._api_client(self._make_user("vw", "Viewer") and "vw", STRONG_PASSWORD)
        self.assertEqual(v.get("/api/analytics").status_code, 200)     # Viewers hold view_reports
        self.assertEqual(v.get("/api/my-work").get_json()["projects"], [])

    # ---- the project form as JSON (React port) --------------------------------

    def test_api_project_form_serves_new_duplicate_and_edit_and_the_bridge_creates(self):
        self.client.post("/settings/contacts/partners/add", data={"name": "Redington"})
        self.client.post("/settings/contacts/partners/1/managers/add", data={"name": "Meera", "email": "m@r.example"})
        self.client.post("/settings/contacts/vendors/add", data={"name": "CrowdStrike"})
        self.new_project(name="Orig", client="Acme", via="Partner", partner_name="Redington", target_end_date="2027-03-01")
        c, csrf = self._api_client()
        d = c.get("/api/project-form").get_json()
        self.assertEqual((d["mode"], d["project"]), ("new", {})); self.assertEqual(d["partners"][0]["managers"][0]["email"], "m@r.example")
        self.assertEqual(d["vendors"], ["CrowdStrike"]); self.assertEqual(d["via_options"], ["Direct", "Partner"]); self.assertTrue(d["templates"])
        dup = c.get("/api/project-form?from=1").get_json()
        self.assertEqual((dup["mode"], dup["project"]["name"], dup["project"]["partner_name"]), ("duplicate", "Orig (copy)", "Redington"))
        self.assertEqual(c.get("/api/project-form?from=999").get_json()["mode"], "new")
        ed = c.get("/api/project-form?edit=1").get_json()
        self.assertEqual((ed["mode"], ed["id"], ed["project"]["name"], ed["project"]["owner_id"]), ("edit", 1, "Orig", 1))
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        r = c.post("/projects/new", data={"name": "Made in React", "client": "Globex", "delivery_mode": "Distribution/MSSP", "customer_approval": "1",
                                          "po_document": (io.BytesIO(b"%PDF-1.4 po"), "po.pdf")}, headers=h).get_json()
        self.assertEqual((r["location"], r["messages"]), ("/projects/2", ["Project created"]))   # straight to the new rollout (P14)
        r = c.post("/projects/new", data={"name": "No PO", "client": "Globex"}, headers=h).get_json()
        self.assertFalse(r["ok"]); self.assertIn("Upload a 'Client PO' document", r["error"])   # a refused form is an error to fetch callers (F-M10)
        r = c.post("/projects/2/edit", data={"name": "Made in React 2", "client": "Globex", "owner_id": "1"}, headers=h).get_json()
        self.assertEqual((r["location"], r["messages"]), ("/projects/2", ["Project updated"]))
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT name, customer_approval FROM projects WHERE id=2").fetchone()[:], ("Made in React 2", 0))
        # a Member off the project may open the create form but not the edit form
        m, _ = self._api_client(self._make_user("pm1", "Member") and "pm1", STRONG_PASSWORD)
        self.assertEqual(m.get("/api/project-form").status_code, 200)
        self.assertEqual(m.get("/api/project-form?edit=1").status_code, 403)

    # ---- projects list as JSON (React port) --------------------------------

    def test_api_projects_filters_sorts_pages_and_remembers_the_query(self):
        self._no_signoff()   # these close projects directly; the gate has its own tests
        for i in range(27):
            self.new_project(name=f"Proj {i:02d}", client="Acme" if i % 2 else "Globex", target_end_date="2020-01-01" if i == 3 else None)
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.client.post("/api/projects/1/stage", json={"stage": stages[-1]})          # closed
        c, _ = self._api_client()
        d = c.get("/api/projects").get_json()
        first = d["rows"][0]   # the cards view's tallies and team ride on every row
        self.assertGreaterEqual(first["total_tasks"], first["open_tasks"]); self.assertEqual(first["team"][0]["name"], "Admin")
        self.assertEqual((d["total"], d["page"], d["total_pages"], len(d["rows"])), (26, 1, 2, 25))
        self.assertEqual(d["sort"], "updated"); self.assertTrue(d["can_create"])
        self.assertEqual(d["rows"][0]["stages"], stages)
        self.assertEqual(len(c.get("/api/projects?page=2").get_json()["rows"]), 1)
        self.assertEqual(c.get("/api/projects?closed=1").get_json()["total"], 27)
        self.assertTrue(any(r["closed"] for r in c.get("/api/projects?closed=1&sort=name&dir=asc").get_json()["rows"]))
        self.assertEqual([r["name"] for r in c.get("/api/projects?view=overdue").get_json()["rows"]], ["Proj 03"])
        self.assertEqual(c.get("/api/projects?q=acme").get_json()["total"], 13)
        names = [r["name"] for r in c.get("/api/projects?sort=name&dir=asc").get_json()["rows"]]
        self.assertEqual(names[:2], ["Proj 01", "Proj 02"])
        self.assertEqual(c.get("/api/projects?sort=drop+table").get_json()["sort"], "updated")
        self.assertEqual(c.get(f"/api/projects?stage={stages[0]}").get_json()["total"], 26)
        self.assertEqual(sorted(c.get("/api/projects?closed=1").get_json()["stages"]), sorted([stages[0], stages[-1]]))
        self.assertEqual(c.get("/api/session").get_json()["user"]["nav"]["projects_nav_url"], "/projects?closed=1")
        self.assertEqual(app_module.app.test_client().get("/api/projects").status_code, 401)

    def test_api_projects_is_scoped_for_externals(self):
        self.new_project(name="Theirs", client="Acme")
        self.new_project(name="NotTheirs", client="Globex")
        self._invite(1, "ann@acme.example", "Customer", "Ann")
        c = self._external_client("ann@acme.example")
        d = c.get("/api/projects?closed=1&q=Not").get_json()
        self.assertEqual(d["rows"], []); self.assertFalse(d["can_create"])
        self.assertEqual([r["name"] for r in c.get("/api/projects").get_json()["rows"]], ["Theirs"])

    # ---- project roles bind internal staff too -------------------------------

    def _member_client(self, username):
        self._make_user(username, "Member")
        c, csrf = self._api_client(username, STRONG_PASSWORD)
        return c, {"X-CSRF-Token": csrf}

    def test_coordinator_runs_tasks_notes_and_documents_but_never_moves_the_stage(self):
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
            sid = db.execute("SELECT id FROM project_stages WHERE project_id=1 ORDER BY position LIMIT 1").fetchone()[0]
        c, h = self._member_client("coord")
        with self.raw_db() as db:
            uid = db.execute("SELECT id FROM users WHERE username='coord'").fetchone()[0]
        self.client.post("/projects/1/participants/add", data={"user_id": uid, "role": "Coordinator"})
        self.assertEqual(c.post("/projects/1/tasks", json={"title": "Order cables"}, headers=h).status_code, 200)
        self.assertEqual(c.post("/projects/1/note", data={"note": "cables ordered"}, headers=h).status_code, 302)
        self.assertEqual(c.post("/projects/1/documents", data={"category": "Deliverable", "document": (io.BytesIO(b"%PDF-1.4 x"), "x.pdf")}, headers=h).status_code, 302)
        d = c.get("/api/projects/1/flow").get_json()
        self.assertEqual((d["can_edit"], d["can_move"]), (True, False))
        self.assertEqual(c.post("/api/projects/1/stage", json={"stage": stages[1]}, headers=h).status_code, 403)
        self.assertEqual(c.post("/api/projects/1/stage", json={"stage": stages[1]}, headers=h).status_code, 403)
        for path, data in [("/projects/1/edit", {"name": "X", "client": "C"}), ("/projects/1/delete", {}),
                           ("/projects/1/participants/add", {"user_id": "1", "role": "Sales"}),
                           ("/projects/1/stages/add", {"name": "Extra"}), (f"/projects/1/stages/{sid}/rename", {"name": "Z"}),
                           ("/projects/1/rotate-token", {})]:
            self.assertEqual(c.post(path, data=data, headers=h).status_code, 403, path)
        can = c.get("/api/projects/1").get_json()["can"]
        self.assertEqual({k: can[k] for k in ("tasks", "note", "docs", "move", "manage", "delete_project")},
                         {"tasks": True, "note": True, "docs": True, "move": False, "manage": False, "delete_project": False})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT stage FROM projects WHERE id=1").fetchone()[0], stages[0])

    def test_staff_off_the_project_read_and_comment_only_and_admins_bypass(self):
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        c, h = self._member_client("bystander")
        self.assertEqual(c.get("/projects/1").status_code, 200)
        self.assertEqual(c.post("/projects/1/note", data={"note": "seen"}, headers=h).status_code, 302)
        self.assertEqual(c.post("/projects/1/tasks", json={"title": "x"}, headers=h).status_code, 403)
        self.assertEqual(c.post("/api/projects/1/stage", json={"stage": stages[1]}, headers=h).status_code, 403)
        self.assertEqual(c.post("/projects/1/documents", data={"category": "Deliverable", "document": (io.BytesIO(b"%PDF-1.4 x"), "x.pdf")}, headers=h).status_code, 403)
        d = c.get("/api/projects/1/flow").get_json()
        self.assertEqual((d["can_edit"], d["can_move"]), (False, False))
        self.assertFalse(c.get("/api/projects/1").get_json()["can"]["tasks"])
        # tagged on a task: may tick it, still cannot move anything
        self.client.post("/projects/1/tasks", data={"title": "Theirs", "assignee_id": str(c.get("/api/session").get_json()["user"]["id"])})
        self.assertEqual(c.post("/projects/1/tasks/1/toggle", json={}, headers=h).get_json()["done"], True)
        # the PM (owner) and an admin who is on no project both keep full control
        self.assertEqual(self.client.post("/api/projects/1/stage", json={"stage": stages[1]}).status_code, 200)
        admin2 = self._make_user("admin2", "Admin")
        a, ah = self._api_client("admin2", STRONG_PASSWORD)
        self.assertEqual(a.post("/api/projects/1/stage", json={"stage": stages[2]}, headers={"X-CSRF-Token": ah}).status_code, 200)

    def test_a_stage_move_can_be_undone_by_its_author_for_five_minutes(self):
        self.new_project(name="Oops", client="Acme")
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
            db.execute("UPDATE projects SET customer_approval=1, stage_entered_at='2026-01-01T00:00:00' WHERE id=1")
            db.execute("INSERT INTO stage_approvals (project_id, stage, requested_by, requested_at) VALUES (1, ?, 'admin', '2026-01-01T00:00:00')", (stages[0],))
            db.commit()
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        undo = c.post("/api/projects/1/stage", json={"stage": stages[1]}, headers={"X-CSRF-Token": csrf}).get_json()["undo"]
        self.assertTrue(undo.startswith("/undo/stage/1/"))
        # someone else cannot undo it
        self._make_user("pm2", "Admin")
        other, oc = self._api_client("pm2", STRONG_PASSWORD)
        self.assertIn("can no longer be undone", other.post(undo, headers={"X-CSRF-Token": oc, "Accept": "application/json"}).get_json()["messages"][0])
        r = c.post(undo, headers=h).get_json()
        self.assertEqual(r["messages"], [f"Moved back to {stages[0]}"])
        with self.raw_db() as db:
            self.assertEqual(tuple(db.execute("SELECT stage, stage_entered_at FROM projects WHERE id=1").fetchone()), (stages[0], "2026-01-01T00:00:00"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM status_notes WHERE project_id=1 AND stage=?", (stages[1],)).fetchone()[0], 0)
            self.assertEqual([tuple(r) for r in db.execute("SELECT stage, status FROM stage_approvals WHERE project_id=1")], [(stages[0], "pending")])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action='undo_project_stage'").fetchone()[0], 1)
        self.assertIn("can no longer be undone", c.post(undo, headers=h).get_json()["messages"][0])   # once only
        # a later move, or an old one, closes the window
        first = c.post("/api/projects/1/stage", json={"stage": stages[1]}, headers={"X-CSRF-Token": csrf}).get_json()["undo"]
        c.post("/api/projects/1/stage", json={"stage": stages[2]}, headers={"X-CSRF-Token": csrf})
        self.assertIn("can no longer be undone", c.post(first, headers=h).get_json()["messages"][0])
        last = c.post("/api/projects/1/stage", json={"stage": stages[3]}, headers={"X-CSRF-Token": csrf}).get_json()["undo"]
        with self.raw_db() as db:
            db.execute("UPDATE status_notes SET created_at='2020-01-01T00:00:00' WHERE id=?", (int(last.rsplit("/", 1)[1]),)); db.commit()
        self.assertIn("can no longer be undone", c.post(last, headers=h).get_json()["messages"][0])

    # ---- Phase 6: notify everyone on the project; optional customer approval

    @patch("graph.send_mail", return_value=(True, None))
    @patch("graph.send_teams_message", return_value=(True, None))
    def test_stage_change_emails_every_participant_but_the_actor(self, _teams, mail):
        with app_module.app.test_request_context():
            app_module.set_setting("policy.notify_email_enabled", "1")
        self.new_project(name="Loud", client="Acme")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email='admin@odin.example' WHERE id=1"); db.commit()
        pm1 = self._make_user("pm1", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email='pm1@odin.example' WHERE id=?", (pm1,)); db.commit()
        self.client.post("/projects/1/participants/add", data={"user_id": pm1, "role": "Coordinator"})
        self._invite(1, "ann@acme.example", "Customer", "Ann")
        drain_outbox()
        mail.reset_mock()
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.client.post("/api/projects/1/stage", json={"stage": stages[1], "note": "kicked off"})
        drain_outbox()
        to = sorted(c.args[0] for c in mail.call_args_list)
        # everyone on the project except the actor (admin, who is also the owner): no one hears about their own move
        self.assertEqual(to, ["ann@acme.example", "pm1@odin.example"])
        drain_outbox()
        by = {c.args[0]: c.args[2] for c in mail.call_args_list}
        self.assertIn("kicked off", by["ann@acme.example"]); self.assertNotIn("approve", by["ann@acme.example"])   # approval switch is off
        # every mail carries a way in: staff get the project page, an external a one-time link that lands on it
        self.assertIn("http://localhost/projects/1", by["pm1@odin.example"])
        import re
        link = re.search(r'href="([^"]+/auth/link/[^"]+)"', by["ann@acme.example"]).group(1)
        self.assertIn("next=/projects/1", link)
        anon = app_module.app.test_client()
        self.assertIsNone(anon.get(link.replace("http://localhost", "")) and anon.get("/api/session").get_json()["user"])   # opening the link only shows Continue
        r = anon.post(link.replace("http://localhost", ""))
        self.assertEqual(r.headers["Location"], "/projects/1")
        self.assertEqual(anon.get("/api/session").get_json()["user"]["name"], "Ann")
        with self.raw_db() as db:   # a week-old expired link is swept when the next one is minted
            db.execute("INSERT INTO login_links (user_id, token_hash, created_at, expires_at) VALUES (1, 'stale', '2020-01-01', '2020-01-01')"); db.commit()
        self.client.post("/api/projects/1/stage", json={"stage": stages[2]})
        drain_outbox()   # the link is minted as the mail is sent (FX1)
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM login_links WHERE token_hash='stale'").fetchone())

    def test_customer_approval_is_optional_per_project_and_only_the_approver_decides(self):
        self.new_project(name="Plain", client="Acme")
        self.new_project(name="Careful", client="Globex", customer_approval="1")
        with self.raw_db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT customer_approval FROM projects ORDER BY id")], [0, 1])
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=2 ORDER BY position")]
        self._invite(2, "ann@globex.example", "Customer", "Ann")
        self._invite(2, "raj@vendor.example", "Contractor", "Raj")
        self.client.post("/api/projects/1/stage", json={"stage": stages[1]})
        self.client.post("/api/projects/2/stage", json={"stage": stages[1]})
        with self.raw_db() as db:
            rows = db.execute("SELECT project_id, stage, status FROM stage_approvals").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(2, stages[1], "pending")])
        c, _ = self._api_client()
        flow = {r["name"]: r["approval"] for r in c.get("/api/flow").get_json()["rows"]}
        self.assertEqual(flow, {"Plain": None, "Careful": "pending"})
        staff = self.client.get("/api/projects/2/flow").get_json()
        self.assertEqual((staff["approval"]["status"], staff["can_approve"]), ("pending", False))     # staff cannot decide
        self.assertEqual(self.client.post("/api/projects/2/approvals/1", json={"decision": "approved"}).status_code, 403)
        raj = self._external_client("raj@vendor.example")
        self.assertEqual(raj.post("/api/projects/2/approvals/1", json={"decision": "approved"}).status_code, 403)
        ann = self._external_client("ann@globex.example")
        d = ann.get("/api/projects/2/flow").get_json()
        self.assertTrue(d["can_approve"]); self.assertEqual(d["approval"]["status"], "pending")
        csrf = ann.get("/api/session").get_json()["csrf"]
        r = ann.post("/api/projects/2/approvals/1", json={"decision": "approved", "comment": "Looks good"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.get_json(), {"ok": True})
        self.assertEqual(ann.post("/api/projects/2/approvals/1", json={"decision": "declined"}, headers={"X-CSRF-Token": csrf}).status_code, 400)
        with self.raw_db() as db:
            a = db.execute("SELECT * FROM stage_approvals WHERE id=1").fetchone()
            self.assertEqual((a["status"], a["decided_by"], a["comment"]), ("approved", "Ann", "Looks good"))
            note = db.execute("SELECT note, guest_visible FROM status_notes ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual((note["note"], note["guest_visible"]), (f"Approved {stages[1]}: Looks good", 1))
            self.assertEqual(db.execute("SELECT details FROM audit_logs WHERE action='approval_decision'").fetchone()[0], f"{stages[1]} approved")
        self.assertEqual(c.get("/api/flow").get_json()["rows"][0]["approval"], "approved")
        self.assertEqual(self.client.get("/api/projects/2/flow").get_json()["approval"]["status"], "approved")
        # the next change supersedes nothing (decided) and opens a new request; Ann declines by form
        self.client.post("/api/projects/2/stage", json={"stage": stages[2]})
        d = ann.get("/api/projects/2/flow").get_json()
        self.assertEqual((d["approval"]["status"], d["can_approve"]), ("pending", True))
        ann.post("/api/projects/2/approvals/2", json={"decision": "declined", "comment": "Not yet"})
        with self.raw_db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM stage_approvals ORDER BY id")], ["approved", "declined"])
        # a decline pauses the stage (29 Oct 2026): the next move waits for the customer, or a typed override
        r = self.client.post("/api/projects/2/stage", json={"stage": stages[3]})
        self.assertEqual(r.status_code, 409)
        self.assertIn(f"The customer declined {stages[2]}: Not yet", r.get_json()["error"])
        self.assertEqual(self.client.post("/api/projects/2/stage", json={"stage": stages[3], "override": "Agreed on the call"}).status_code, 200)
        # a change while a request is still open withdraws it, and the approver is told
        self.client.post("/api/projects/2/stage", json={"stage": stages[4]})
        with self.raw_db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM stage_approvals ORDER BY id")], ["approved", "declined", "superseded", "pending"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notifications n JOIN users u ON u.id = n.user_id "
                                        "WHERE u.name = 'Ann' AND n.body LIKE 'No longer needed%'").fetchone()[0], 1)
        # switch it off on edit: the open request is withdrawn, and no new ones
        self.client.post("/projects/2/edit", data={"name": "Careful", "client": "Globex"})
        self.client.post("/api/projects/2/stage", json={"stage": stages[5]})
        with self.raw_db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM stage_approvals ORDER BY id")], ["approved", "declined", "superseded", "superseded"])

    # ---- Phase 5: project reports, drafted then owned by the PM -------------

    # ---- Phase 4: tasks per stage, worked from the flow screen --------------

    def test_task_belongs_to_a_stage_and_follows_renames_and_deletes(self):
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            rows = db.execute("SELECT id, name FROM project_stages WHERE project_id=1 ORDER BY position").fetchall()
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf}
        r = c.post("/projects/1/tasks", json={"title": "Order sensors", "stage": rows[2]["name"]}, headers=h)
        self.assertEqual((r.status_code, r.get_json()["ok"]), (200, True))
        c.post("/projects/1/tasks", json={"title": "Bogus stage", "stage": "Nope"}, headers=h)
        c.post("/projects/1/tasks", json={"title": "No stage"}, headers=h)
        self.assertEqual(c.post("/projects/1/tasks", json={"title": "  "}, headers=h).status_code, 400)
        d = c.get("/api/projects/1/flow").get_json()
        self.assertEqual([t["stage"] for t in d["tasks"]], [rows[2]["name"], rows[0]["name"], rows[0]["name"]])
        self.assertEqual([a["name"] for a in d["assignable"]], ["Admin"])
        self.assertTrue(d["can_edit"]); self.assertEqual(d["me"], 1)
        self.client.post(f"/projects/1/stages/{rows[2]['id']}/rename", data={"name": "Pilot"})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT stage FROM tasks WHERE title='Order sensors'").fetchone()[0], "Pilot")
        self.client.post(f"/projects/1/stages/{rows[2]['id']}/delete")
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT stage FROM tasks WHERE title='Order sensors'").fetchone()[0])
        # edit keeps the stage unless one is sent
        c.post("/projects/1/tasks/1/edit", json={"title": "Order sensors now", "stage": rows[1]["name"]}, headers=h)
        c.post("/projects/1/tasks/3/edit", json={"title": "Still no stage"}, headers=h)
        with self.raw_db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT stage FROM tasks ORDER BY id")], [rows[1]["name"], None, None])

    def test_flow_rows_carry_the_team_and_json_toggle_answers_json(self):
        self.new_project(name="P", client="C")
        self._make_user("pm1", "Member")
        self.client.post("/projects/1/participants/add", data={"user_id": "2", "role": "Coordinator"})
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf}
        self.assertEqual([p["name"] for p in c.get("/api/flow").get_json()["rows"][0]["team"]], ["Admin", "pm1"])
        tid = c.post("/projects/1/tasks", json={"title": "T"}, headers=h).get_json()["id"]
        self.assertEqual(c.post(f"/projects/1/tasks/{tid}/toggle", json={}, headers=h).get_json(), {"ok": True, "done": True})
        self.assertEqual(c.post(f"/projects/1/tasks/{tid}/delete", json={}, headers=h).get_json(), {"ok": True})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        # the Jinja form path is unchanged: redirect back to the project page
        self.assertEqual(self.client.post("/projects/1/tasks", data={"title": "Form task"}).status_code, 302)

    def test_assignee_can_tick_their_own_task_and_nothing_else(self):
        self.new_project(name="Theirs", client="Acme")
        self._invite(1, "raj@vendor.example", "Contractor", "Raj")
        with self.raw_db() as db:
            raj = db.execute("SELECT id FROM users WHERE email='raj@vendor.example'").fetchone()[0]
        self.client.post("/projects/1/tasks", data={"title": "Rack the appliance", "assignee_id": raj})
        self.client.post("/projects/1/tasks", data={"title": "Someone else's"})
        c = self._external_client("raj@vendor.example")
        csrf = c.get("/api/session").get_json()["csrf"]
        h = {"X-CSRF-Token": csrf}
        d = c.get("/api/projects/1/flow").get_json()
        self.assertFalse(d["can_edit"]); self.assertEqual(d["me"], raj)
        self.assertEqual(c.post("/projects/1/tasks/1/toggle", json={}, headers=h).get_json()["done"], True)
        self.assertEqual(c.post("/projects/1/tasks/2/toggle", json={}, headers=h).status_code, 403)
        self.assertEqual(c.post("/projects/1/tasks", json={"title": "x"}, headers=h).status_code, 403)
        self.assertEqual(c.post("/projects/1/tasks/1/delete", json={}, headers=h).status_code, 403)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action='toggle_task'").fetchone()[0], 1)

    # ---- Phase 3: external accounts by email sign-in link -----------------

    def _invite(self, project_id, email, role="Contractor", name="Ext"):
        with patch("graph.send_mail", return_value=(False, "not configured")) as send:
            resp = self.client.post(f"/projects/{project_id}/participants/invite",
                                    data={"email": email, "name": name, "role": role}, follow_redirects=True)
        return resp, send

    def _link_for(self, email):
        from security import issue_login_link
        with self.raw_db() as db:
            uid = db.execute("SELECT id FROM users WHERE lower(email)=?", (email.lower(),)).fetchone()["id"]
        with app_module.app.test_request_context():
            return issue_login_link(uid)

    def _external_client(self, email):
        c = app_module.app.test_client()
        c.post(f"/auth/link/{self._link_for(email)}")
        return c

    def test_invite_creates_external_account_participant_and_hashed_link(self):
        self.new_project(name="P", client="C")
        resp, send = self._invite(1, "Jane@Vendor.example", "Contractor", "Jane")
        self.assertTrue(send.called)
        body = flashed(self.client)
        self.assertIn("send them this link yourself", body)          # mail not configured → fallback
        with self.raw_db() as db:
            u = db.execute("SELECT * FROM users WHERE email='jane@vendor.example'").fetchone()
            self.assertEqual((u["kind"], u["role"], u["active"]), ("external", "External", 1))
            self.assertEqual(db.execute("SELECT role FROM project_participants WHERE user_id=?", (u["id"],)).fetchone()[0], "Contractor")
            link = db.execute("SELECT * FROM login_links WHERE user_id=?", (u["id"],)).fetchone()
            self.assertEqual(len(link["token_hash"]), 64)             # sha256, never the raw token
            self.assertNotIn(link["token_hash"], body)
            actions = [r[0] for r in db.execute("SELECT action FROM audit_logs WHERE action IN ('create_user','invite_participant')")]
        self.assertEqual(actions, ["create_user", "invite_participant"])
        # inviting a staff address just adds them — no external account, no link
        self._make_user("staff", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email='staff@odin.example' WHERE username='staff'"); db.commit()
        self._invite(1, "staff@odin.example", "Reseller")
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT kind FROM users WHERE username='staff'").fetchone()[0], "internal")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM login_links").fetchone()[0], 1)

    def test_sign_in_link_is_single_use_short_lived_and_account_bound(self):
        self.new_project(name="P", client="C")
        self._invite(1, "jane@vendor.example")
        raw = self._link_for("jane@vendor.example")
        c = app_module.app.test_client()
        self.assertEqual(c.post(f"/auth/link/{raw}").headers["Location"].endswith("/board"), True)
        self.assertEqual(c.get("/api/session").get_json()["user"]["kind"], "external")
        again = app_module.app.test_client()
        self.assertIn("/auth/link", again.post(f"/auth/link/{raw}").headers["Location"])      # used once
        self.assertIsNone(again.get("/api/session").get_json()["user"])
        self.assertIn("/auth/link", again.post("/auth/link/not-a-token").headers["Location"])
        self.assertEqual(c.get("/auth/link").headers["Location"].rstrip("/").endswith("/board"), True)   # signed in: the request page just goes home
        expired = self._link_for("jane@vendor.example")
        with self.raw_db() as db:
            db.execute("UPDATE login_links SET expires_at='2020-01-01T00:00:00' WHERE used_at IS NULL"); db.commit()
        self.assertIsNone(again.post(f"/auth/link/{expired}") and again.get("/api/session").get_json()["user"])
        fresh = self._link_for("jane@vendor.example")
        with self.raw_db() as db:
            db.execute("UPDATE users SET active=0 WHERE email='jane@vendor.example'"); db.commit()
        self.assertIsNone(again.post(f"/auth/link/{fresh}") and again.get("/api/session").get_json()["user"])
        with self.raw_db() as db:
            self.assertGreaterEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action='login_link_rejected'").fetchone()[0], 3)

    def test_external_sees_only_projects_they_are_on(self):
        self.new_project(name="Theirs", client="Acme")
        self.new_project(name="NotTheirs", client="Globex", target_end_date="2020-01-01")
        self._invite(1, "ann@acme.example", "Customer", "Ann")
        c = self._external_client("ann@acme.example")
        self.assertEqual(self.names(client=c), ["Theirs"])
        self.assertEqual(self.names("?q=Not", client=c), [])
        self.assertEqual(self.names("?view=overdue", client=c), [])
        self.assertEqual(c.get("/projects/2").status_code, 404)
        self.assertEqual(c.get("/projects/1").status_code, 200)
        self.assertEqual([r["name"] for r in c.get("/api/flow").get_json()["rows"]], ["Theirs"])
        self.assertEqual(c.get("/api/projects/2/flow").status_code, 404)
        self.assertNotIn("NotTheirs", c.get("/projects/export.csv").data.decode())
        self.assertEqual([r["name"] for r in c.get("/api/reports/all").get_json()["rows"]], ["Theirs"])
        self.assertEqual(c.get("/api/session").get_json()["user"]["nav"]["active_alert_count"], 0)   # NotTheirs is overdue; not theirs
        with self.raw_db() as db:
            doc = db.execute("SELECT id FROM documents WHERE project_id=2").fetchone()["id"]
        self.assertEqual(c.get(f"/projects/2/documents/{doc}/download").status_code, 404)

    def test_external_can_read_and_comment_but_nothing_else(self):
        self.new_project(name="Theirs", client="Acme")
        self._invite(1, "raj@vendor.example", "Contractor", "Raj")
        c = self._external_client("raj@vendor.example")
        self.assertEqual(c.post("/projects/1/note", data={"note": "sensors shipped"}).status_code, 302)
        with self.raw_db() as db:
            note = db.execute("SELECT author, guest_visible FROM status_notes ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((note["author"], note["guest_visible"]), ("Raj", 1))
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.assertEqual(c.post("/api/projects/1/stage", json={"stage": stages[1]}).status_code, 403)
        for path, data in [("/projects/1/tasks", {"title": "x"}),
                           ("/projects/1/edit", {"name": "X"}), ("/projects/1/stages/add", {"name": "x"}),
                           ("/projects/1/participants/add", {"user_id": "1", "role": "Sales"})]:
            self.assertEqual(c.post(path, data=data).status_code, 403, path)
        for path in ["/projects/new", "/settings", "/users", "/audit-logs"]:
            self.assertEqual(c.get(path).status_code, 403, path)
        self.assertFalse(c.get("/api/projects").get_json()["can_create"])
        can = c.get("/api/projects/1").get_json()["can"]
        self.assertEqual({k for k, v in can.items() if v}, {"note", "download"})
        # no password: the form refuses without confirming the address exists
        resp = app_module.app.test_client().post("/login", data={"username": "raj@vendor.example", "password": "anything"})
        self.assertIn(b"Bad username or password", resp.data)   # the form fallback re-renders with the reason
        with self.raw_db() as db:
            self.assertIn("sign-in links only", db.execute("SELECT details FROM audit_logs WHERE action='login_failure' ORDER BY id DESC LIMIT 1").fetchone()[0])
        # and an admin cannot give them one
        with self.raw_db() as db:
            uid = db.execute("SELECT id FROM users WHERE email='raj@vendor.example'").fetchone()[0]
        self.client.post(f"/users/{uid}/reset-password", data={"new_password": STRONG_PASSWORD})
        self.assertIn("nothing to reset", flashed(self.client))

    def test_link_request_never_confirms_an_address_and_is_rate_limited(self):
        anon = app_module.app.test_client()
        # mail off: an honest answer, the same for every address, and nothing is minted
        anon.post("/auth/link", data={"email": "who@ever.example"})
        self.assertIn("does not send email yet", flashed(anon))
        self._mail_on()
        self.new_project(name="P", client="C")
        self._invite(1, "jane@vendor.example")
        anon = app_module.app.test_client()
        with patch("graph.send_mail", return_value=(True, None)) as send:
            anon.post("/auth/link", data={"email": "jane@vendor.example"}); known = flashed(anon)
            anon.post("/auth/link", data={"email": "nobody@nowhere.example"}); unknown = flashed(anon)
        self.assertIn("a sign-in link is on its way", known); self.assertEqual(known, unknown)
        self.assertEqual(send.call_count, 1)
        with patch("graph.send_mail", return_value=(True, None)):
            for _ in range(3):
                anon.post("/auth/link", data={"email": "jane@vendor.example"})
            anon.post("/auth/link", data={"email": "jane@vendor.example"})
        self.assertIn("Too many requests", flashed(anon))
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action='login_link_requested'").fetchone()[0], 4)   # 3 per address; the rest never reach the DB

    # ---- Phase 2: participants -------------------------------------------

    def test_creator_is_project_manager_and_team_joins_as_coordinators(self):
        uid = self._make_user("dev1", "Member")
        self.new_project(name="T", client="C", team_user_ids=[str(uid)])
        with self.raw_db() as db:
            rows = {r["name"]: r["role"] for r in db.execute(
                "SELECT u.name, pp.role FROM project_participants pp JOIN users u ON u.id = pp.user_id WHERE pp.project_id = 1")}
        self.assertEqual(rows, {"Admin": "Project manager", "dev1": "Coordinator"})
        team = {p["name"]: p["role"] for p in self.client.get("/api/projects/1").get_json()["participants"]}
        self.assertEqual(team, {"Admin": "Project manager", "dev1": "Coordinator"})

    def test_participants_add_remove_and_pm_guards(self):
        self.new_project(name="T", client="C")
        s = self._make_user("sales", "Contributor")
        self.client.post("/projects/1/participants/add", data={"user_id": s, "role": "Sales"})
        self.client.post("/projects/1/participants/add", data={"user_id": s, "role": "Reseller"})   # upsert changes the role
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT role FROM project_participants WHERE project_id=1 AND user_id=?", (s,)).fetchone()[0], "Reseller")
            pm = db.execute("SELECT id FROM project_participants WHERE project_id=1 AND role='Project manager'").fetchone()[0]
            actions = [r[0] for r in db.execute("SELECT action FROM audit_logs WHERE action LIKE '%participant%'")]
        self.assertEqual(actions, ["add_participant", "add_participant"])
        self.client.post(f"/projects/1/participants/{pm}/remove")
        self.assertIn("cannot be removed", flashed(self.client))
        self.client.post("/projects/1/participants/add", data={"user_id": s, "role": "Project manager"})
        self.assertIn("project manager is the owner", flashed(self.client))
        with self.raw_db() as db:
            pid = db.execute("SELECT id FROM project_participants WHERE project_id=1 AND user_id=?", (s,)).fetchone()[0]
        self.client.post(f"/projects/1/participants/{pid}/remove")
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM project_participants WHERE project_id=1 AND user_id=?", (s,)).fetchone())
        self.new_project(name="U", client="C")
        with self.raw_db() as db:
            other_pm = db.execute("SELECT id FROM project_participants WHERE project_id=2").fetchone()[0]
        self.assertEqual(self.client.post(f"/projects/1/participants/{other_pm}/remove").status_code, 404)

    def test_pm_follows_owner_reassignment(self):
        self.new_project(name="T", client="C")
        new_owner = self._make_user("pm2", "Member")
        self.client.post("/projects/1/edit", data={"name": "T", "client": "C", "via": "Direct", "delivery_mode": "Distribution/MSSP", "owner_id": new_owner})
        with self.raw_db() as db:
            rows = {r["name"]: r["role"] for r in db.execute(
                "SELECT u.name, pp.role FROM project_participants pp JOIN users u ON u.id = pp.user_id WHERE pp.project_id = 1")}
        self.assertEqual(rows, {"pm2": "Project manager", "Admin": "Coordinator"})

    def test_flow_marks_my_projects_and_lists_the_team(self):
        self.new_project(name="Mine", client="C")
        dev = self._make_user("dev1", "Member")
        c = app_module.app.test_client(); c.post("/login", data={"username": "dev1", "password": STRONG_PASSWORD})
        c.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 x"), "po.pdf"), "name": "Theirs", "client": "C"})
        self.client.post("/projects/1/participants/add", data={"user_id": dev, "role": "Contractor"})
        api, _ = self._api_client("dev1", STRONG_PASSWORD)
        rows = {r["name"]: r["mine"] for r in api.get("/api/flow").get_json()["rows"]}
        self.assertEqual(rows, {"Mine": True, "Theirs": True})
        admin, _ = self._api_client()
        rows = {r["name"]: r["mine"] for r in admin.get("/api/flow").get_json()["rows"]}
        self.assertEqual(rows, {"Mine": True, "Theirs": False})
        team = admin.get("/api/projects/1/flow").get_json()["participants"]
        self.assertEqual([(t["name"], t["role"]) for t in team], [("Admin", "Project manager"), ("dev1", "Contractor")])

    def test_every_project_route_loads_through_the_one_door(self):
        """load_project() is where visibility is decided. A project-scoped
        route that fetches the project any other way bypasses that decision —
        harmless today, a data leak the day external accounts exist."""
        import inspect
        missing = []
        for rule in app_module.app.url_map.iter_rules():
            if "<int:project_id>" not in rule.rule:
                continue
            src = inspect.getsource(app_module.app.view_functions[rule.endpoint])
            if not any(m in src for m in ("load_project(", "_live_project(", "change_stage(", "dismiss_alert(", "decide_approval(", "report_context(", "_own_note(", "_rollout_report(")):
                missing.append(rule.rule)
        self.assertEqual(missing, [], f"project routes bypassing load_project: {missing}")

    def test_migration_gives_existing_projects_their_project_manager(self):
        self.new_project(name="Old", client="C")
        with self.raw_db() as db:
            db.execute("DELETE FROM project_participants"); db.commit()
        app_module.init_db()
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT role FROM project_participants WHERE project_id=1").fetchone()[0], "Project manager")

    def test_undo_restores_a_deleted_project_through_the_one_door(self):
        self.new_project(name="Gone", client="C")
        self.client.post("/projects/1/delete")
        self.assertEqual(self.client.get("/projects/1").status_code, 404)
        self.assertEqual(self.client.post("/undo/project/1").status_code, 302)
        self.assertEqual(self.client.get("/projects/1").status_code, 200)

    # ---- Phase 1: every project owns its stage list ------------------------

    def test_new_project_copies_the_chosen_template_and_owns_the_copy(self):
        self.client.post("/settings/templates/add", data={"name": "EDR rollout"})
        with self.raw_db() as db:
            edr = db.execute("SELECT id FROM stage_templates WHERE name='EDR rollout'").fetchone()["id"]
            sid = db.execute("SELECT id FROM stage_template_stages WHERE template_id=? AND name='Kickoff'", (edr,)).fetchone()["id"]
        self.client.post(f"/settings/templates/{edr}/stages/{sid}/rename", data={"name": "Sensor pilot"})
        self.new_project(name="A", client="C", stage_template_id=edr)
        self.new_project(name="B", client="C")                       # default: first template (Generic)
        with self.raw_db() as db:
            a = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
            b = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=2 ORDER BY position")]
            self.assertEqual(db.execute("SELECT stage_template_id FROM projects WHERE id=1").fetchone()[0], edr)
        self.assertIn("Sensor pilot", a); self.assertNotIn("Sensor pilot", b); self.assertEqual(a[0], b[0])
        # editing the template afterwards never touches the project's copy
        self.client.post(f"/settings/templates/{edr}/stages/add", data={"name": "Tuning window"})
        with self.raw_db() as db:
            a_after = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.assertEqual(a, a_after)

    def test_closed_is_per_project(self):
        """Two projects, two lists, two different terminal stages. Closing one
        by its own last stage hides it; the other, whose list is longer, stays
        open even though its stage has the same name."""
        self._no_signoff()   # these close projects directly; the gate has its own tests
        self.new_project(name="Short", client="C")
        self.new_project(name="Long", client="C")
        with self.raw_db() as db:
            last = db.execute("SELECT id, name FROM project_stages WHERE project_id=2 ORDER BY position DESC LIMIT 1").fetchone()
        self.client.post("/projects/2/stages/add", data={"name": "Post-mortem"})   # before Sign-off and Closed
        with self.raw_db() as db:
            pm = db.execute("SELECT id FROM project_stages WHERE project_id=2 AND name='Post-mortem'").fetchone()["id"]
            names = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=2 ORDER BY position")]
        self.assertEqual(names[-3:], ["Post-mortem", "Sign-off", "Closed"])
        for _ in range(2):
            self.client.post(f"/projects/2/stages/{pm}/move", data={"direction": "down"})   # now Post-mortem is last
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT name FROM project_stages WHERE project_id=2 ORDER BY position DESC LIMIT 1").fetchone()[0], "Post-mortem")
        self.client.post("/api/projects/1/stage", json={"stage": last["name"]})
        self.client.post("/api/projects/2/stage", json={"stage": last["name"]})
        self.assertEqual(self.names(), ["Long"])   # Closed is Short's last stage, not Long's any more
        flow = self._api_client()[0].get("/api/flow").get_json()
        self.assertEqual([r["name"] for r in flow["rows"]], ["Long"])
        self.assertEqual(flow["rows"][0]["stages"][-1], "Post-mortem")

    def test_project_stage_edits_are_scoped_guarded_and_audited(self):
        self.new_project(name="P", client="C")
        self.new_project(name="Q", client="C")
        with self.raw_db() as db:
            first = db.execute("SELECT id, name FROM project_stages WHERE project_id=1 ORDER BY position LIMIT 1").fetchone()
        self.client.post("/projects/1/note", data={"note": "before rename"})
        self.client.post(f"/projects/1/stages/{first['id']}/rename", data={"name": "Order received"})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT stage FROM projects WHERE id=1").fetchone()[0], "Order received")
            self.assertEqual(db.execute("SELECT stage FROM projects WHERE id=2").fetchone()[0], first["name"])   # untouched
            self.assertEqual(db.execute("SELECT stage FROM status_notes WHERE project_id=1 ORDER BY id DESC LIMIT 1").fetchone()[0], "Order received")
        # cannot delete the stage the project is in
        self.client.post(f"/projects/1/stages/{first['id']}/delete")
        self.assertIn("the rollout is in it", flashed(self.client))
        # a stage cannot be moved through the other project's route
        self.assertEqual(self.client.post(f"/projects/2/stages/{first['id']}/rename", data={"name": "x"}, follow_redirects=True).status_code, 200)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT name FROM project_stages WHERE id=?", (first["id"],)).fetchone()[0], "Order received")
            actions = {r[0] for r in db.execute("SELECT action FROM audit_logs")}
        self.assertIn("rename_project_stage", actions)
        # viewers cannot touch stages
        self.client.post("/users", data={"username": "v", "name": "V", "password": STRONG_PASSWORD, "role": "Viewer"})
        v = app_module.app.test_client(); v.post("/login", data={"username": "v", "password": STRONG_PASSWORD})
        self.assertEqual(v.post("/projects/1/stages/add", data={"name": "nope"}).status_code, 403)

    def test_migration_turns_the_global_list_into_a_template_and_project_copies(self):
        """An install from before Phase 1 has a global `stages` table and no
        project lists. Boot must give every project its copy and keep its
        current stage even if that name is not in the template."""
        self.new_project(name="Old", client="C")
        with self.raw_db() as db:
            db.execute("DELETE FROM project_stages"); db.execute("DELETE FROM stage_template_stages"); db.execute("DELETE FROM stage_templates")
            db.execute("DELETE FROM stages")
            for i, name in enumerate(["Intake", "Build", "Done"]):
                db.execute("INSERT INTO stages (name, position, sla_days) VALUES (?, ?, ?)", (name, i, 7 if name == "Build" else None))
            db.execute("UPDATE projects SET stage='Legacy step', stage_template_id=NULL WHERE id=1")
            db.commit()
        app_module.init_db()
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT name FROM stage_templates").fetchone()[0], "Generic")
            tpl = [tuple(r) for r in db.execute("SELECT name, sla_days FROM stage_template_stages ORDER BY position")]
            own = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.assertEqual(tpl, [("Intake", None), ("Build", 7), ("Done", None)])
        self.assertEqual(own, ["Intake", "Build", "Legacy step", "Done"])   # kept, before the terminal stage

    def test_analytics_is_per_template(self):
        self.client.post("/settings/templates/add", data={"name": "SIEM"})
        self.new_project(name="On generic", client="C")
        self.new_project(name="On siem", client="C", stage_template_id=2)
        page = self.client.get("/api/analytics").get_json()
        self.assertEqual([t["name"] for t in page["templates"]][:2], ["Generic", "SIEM"])
        self.assertEqual([a["project_name"] for a in page["stats"]["aging"]], ["On generic"])
        siem = self.client.get("/api/analytics?template=2").get_json()
        self.assertEqual([a["project_name"] for a in siem["stats"]["aging"]], ["On siem"])

    def test_template_delete_leaves_projects_intact(self):
        self.client.post("/settings/templates/add", data={"name": "Temp"})
        self.new_project(name="Kept", client="C", stage_template_id=2)
        self.client.post("/settings/templates/2/delete")
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT id FROM stage_templates WHERE id=2").fetchone())
            self.assertGreater(db.execute("SELECT COUNT(*) FROM project_stages WHERE project_id=1").fetchone()[0], 3)
            self.assertIsNone(db.execute("SELECT stage_template_id FROM projects WHERE id=1").fetchone()[0])
        self.assertEqual(self.client.get("/projects/1").status_code, 200)
        self.client.post("/settings/templates/1/delete")
        self.assertIn("Cannot delete the last template", flashed(self.client))

    # ---- JSON API + SPA serving (strangler migration to React) ------------

    def test_api_session_anonymous_gives_csrf_and_no_user(self):
        c = app_module.app.test_client()
        data = c.get("/api/session").get_json()
        self.assertIsNone(data["user"]); self.assertTrue(len(data["csrf"]) > 20)

    def test_api_login_shares_lockout_audit_and_session_with_the_form(self):
        c = app_module.app.test_client()
        csrf = c.get("/api/session").get_json()["csrf"]
        bad = c.post("/api/login", json={"username": "admin", "password": "nope"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(bad.status_code, 401); self.assertEqual(bad.get_json()["error"], "Bad username or password")
        good = c.post("/api/login", json={"username": "admin", "password": "changeme"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(good.status_code, 200)
        user = good.get_json()["user"]
        self.assertEqual(user["role"], "Admin"); self.assertIn("manage_users", user["permissions"])
        self.assertEqual(c.get("/board").status_code, 200)            # same session works on Jinja pages
        with self.raw_db() as db:
            actions = [r[0] for r in db.execute("SELECT action FROM audit_logs WHERE action LIKE 'login_%' ORDER BY id")]
        self.assertEqual(actions[-2:], ["login_failure", "login_success"])   # setUp's own login precedes these
        for i in range(5):
            c.post("/api/login", json={"username": "admin", "password": f"x{i}"}, headers={"X-CSRF-Token": good.get_json()["csrf"]})
        locked = c.post("/api/login", json={"username": "admin", "password": "changeme"}, headers={"X-CSRF-Token": good.get_json()["csrf"]})
        self.assertEqual(locked.status_code, 429)

    def test_api_logout_ends_the_session_and_is_audited(self):
        c = app_module.app.test_client()
        csrf = c.get("/api/session").get_json()["csrf"]
        c.post("/api/login", json={"username": "admin", "password": "changeme"}, headers={"X-CSRF-Token": csrf})
        new_csrf = c.get("/api/session").get_json()["csrf"]
        self.assertEqual(c.post("/api/logout", headers={"X-CSRF-Token": new_csrf}).status_code, 200)
        self.assertIsNone(c.get("/api/session").get_json()["user"])
        self.assertEqual(c.get("/board").status_code, 302)

    def test_login_page_is_the_react_shell_and_the_form_is_the_fallback(self):
        dist = tempfile.mkdtemp(); os.makedirs(os.path.join(dist, "assets"))
        open(os.path.join(dist, "index.html"), "w").write("<title>Odin</title><div id=root></div><script src=/assets/x.js></script>")
        open(os.path.join(dist, "assets", "x.js"), "w").write("// bundle")
        c = app_module.app.test_client()
        with patch.dict(app_module.app.config, {"SPA_DIST": dist}):
            page = c.get("/login")
            self.assertIn(b'id=root', page.data); self.assertEqual(page.headers["Cache-Control"], "no-store")
            asset = c.get("/assets/x.js")
            self.assertEqual(asset.status_code, 200); self.assertIn("immutable", asset.headers["Cache-Control"])
            self.assertEqual(c.get("/board").status_code, 302)            # signed out
            # a failed form POST re-renders the plain form with the reason; a good one signs in
            bad = c.post("/login", data={"username": "admin", "password": "wrong"})
            self.assertIn(b'name="username"', bad.data); self.assertIn(b"Bad username or password", bad.data)
            self.assertEqual(c.post("/login", data={"username": "admin", "password": "changeme"}).status_code, 302)

    def _api_client(self, username="admin", password="changeme"):
        c = app_module.app.test_client()
        csrf = c.get("/api/session").get_json()["csrf"]
        c.post("/api/login", json={"username": username, "password": password}, headers={"X-CSRF-Token": csrf})
        return c, c.get("/api/session").get_json()["csrf"]

    def test_a_fetch_after_the_session_ended_gets_json_not_the_sign_in_page(self):
        """Following a redirect, fetch read the sign-in page as a 200 and a lost
        save as a success (simulation PM-1). A fetch gets a 401 it can act on."""
        anon = app_module.app.test_client()
        r = anon.post("/api/projects/1/raid", json={"kind": "risk", "title": "x"})
        self.assertEqual((r.status_code, r.get_json()["signed_out"], r.headers.get("X-Odin-Signed-Out")), (401, True, "1"))
        r = anon.post("/projects/1/note", data={"note": "x"}, headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(anon.get("/board").status_code, 302)   # a page load still goes to the sign-in page

    def test_nav_counts_recorded_alerts(self):
        self.new_project(name="Late", client="C", target_end_date="2020-01-01")
        c, _ = self._api_client()
        __import__("scheduler").sync_alerts()   # the badge counts recorded alerts; the scheduler records them (B9)
        nav = c.get("/api/session").get_json()["user"]["nav"]
        self.assertGreaterEqual(nav["active_alert_count"], 1)
        self.assertEqual(app_module.app.test_client().get("/api/flow").status_code, 401)   # anonymous

    def test_api_stage_change_shares_validation_audit_and_permissions(self):
        self.new_project(name="P", client="C")
        c, csrf = self._api_client()
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        bad = c.post("/api/projects/1/stage", json={"stage": "Nope"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(bad.status_code, 400); self.assertEqual(bad.get_json()["error"], "Invalid stage")
        ok = c.post("/api/projects/1/stage", json={"stage": stages[1], "note": "via api"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(ok.status_code, 200)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT stage FROM projects WHERE id=1").fetchone()[0], stages[1])
            self.assertEqual(db.execute("SELECT note FROM status_notes ORDER BY id DESC LIMIT 1").fetchone()[0], "via api")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action='update_project_stage'").fetchone()[0], 1)
        self.assertEqual(c.post("/api/projects/999/stage", json={"stage": stages[1]}, headers={"X-CSRF-Token": csrf}).status_code, 404)
        self.client.post("/users", data={"username": "v", "name": "V", "password": STRONG_PASSWORD, "role": "Viewer"})
        v, vcsrf = self._api_client("v", STRONG_PASSWORD)
        self.assertEqual(v.get("/api/flow").status_code, 200)
        self.assertFalse(v.get("/api/flow").get_json()["can_move"])
        self.assertEqual(v.post("/api/projects/1/stage", json={"stage": stages[2]}, headers={"X-CSRF-Token": vcsrf}).status_code, 403)


    def test_api_flow_lists_active_rollouts_stuck_first_with_next_task(self):
        self.new_project(name="Fine", client="C", target_end_date="2099-01-01")
        self.new_project(name="Late", client="C", target_end_date="2020-01-01")
        self.new_project(name="Stuck", client="C", target_end_date="2099-01-01")
        with self.raw_db() as db:
            db.execute("UPDATE project_stages SET sla_days = 2 WHERE project_id = 3 AND position = 0")
            db.execute("UPDATE projects SET stage_entered_at = datetime('now','-5 days') WHERE name='Stuck'")
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.count_working_days', '0')")   # calendar days: today's weekday must not matter
            uid = db.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
            db.commit()
        self.client.post("/projects/3/tasks", data={"title": "Call vendor", "assignee_id": uid, "due_date": "2026-10-01"})
        c, _ = self._api_client()
        data = c.get("/api/flow").get_json()
        self.assertEqual([r["name"] for r in data["rows"]], ["Late", "Stuck", "Fine"])
        self.assertEqual([r["state"] for r in data["rows"]], ["overdue", "over_sla", "on_track"])
        stuck = data["rows"][1]
        self.assertEqual(stuck["sla_days"], 2); self.assertGreater(stuck["over_by"], 2.5)
        self.assertEqual(stuck["next_task"]["title"], "Call vendor"); self.assertEqual(stuck["next_task"]["assignee"], "Admin")
        self.assertEqual(data["counts"]["overdue"], 1)
        self.assertEqual(app_module.app.test_client().get("/api/flow").status_code, 401)

    def test_api_flow_tells_the_kanban_where_each_card_may_go(self):
        self.new_project(name="Board", client="C", start_date="2026-09-01")
        with self.raw_db() as db:
            names = [r["name"] for r in db.execute("SELECT name FROM project_stages WHERE project_id = 1 ORDER BY position")]
        c, _ = self._api_client()
        row = c.get("/api/flow").get_json()["rows"][0]
        self.assertEqual((row["next_stage"], row["can_move"], row["signoff_needed"], row["start_date"]), (names[1], True, False, "2026-09-01"))
        # one stage before the last: the drop waits for the signed sign-off (signoff.gate)
        with self.raw_db() as db:
            db.execute("UPDATE projects SET stage = ? WHERE id = 1", (names[-2],)); db.commit()
        row = c.get("/api/flow").get_json()["rows"][0]
        self.assertEqual((row["next_stage"], row["signoff_needed"]), (names[-1], True))
        # a Viewer sees the board but moves nothing
        self._make_user("vic", "Viewer")
        with self.raw_db() as db:
            vid = db.execute("SELECT id FROM users WHERE username = 'vic'").fetchone()["id"]
            db.execute("INSERT INTO project_participants (project_id, user_id, role, added_at) VALUES (1, ?, 'Coordinator', datetime('now'))", (vid,)); db.commit()
        v, _ = self._api_client("vic", STRONG_PASSWORD)
        self.assertFalse(v.get("/api/flow").get_json()["rows"][0]["can_move"])

    def test_api_flow_plan_feeds_the_gantt(self):
        self.new_project(name="Plan me", client="C", start_date="2026-09-01", target_end_date="2026-12-01")
        c, csrf = self._api_client()
        d = c.get("/api/flow/plan").get_json()
        row = d["rows"][0]
        self.assertEqual((row["name"], row["can_edit"], row["baselined"]), ("Plan me", True, False))
        self.assertGreater(len(row["stages"]), 2); self.assertIn("suggested_start", row["stages"][0]); self.assertIn("forecast_end", row["stages"][0])
        self.assertIn("working", d["calendar"])
        # a drag saves through the plan's own route: the first save is the baseline
        s0 = row["stages"][1]
        r = c.put("/api/projects/1/plan", json={"stages": [{"id": s0["id"], "plan_start": s0["suggested_start"], "plan_end": s0["suggested_end"]}]}, headers={"X-CSRF-Token": csrf}).get_json()
        self.assertTrue(r["baselined"])
        self.assertTrue(c.get("/api/flow/plan").get_json()["rows"][0]["baselined"])
        self.assertEqual(app_module.app.test_client().get("/api/flow/plan").status_code, 401)

    def test_api_flow_orders_the_worst_first_inside_a_state_and_flags_idle(self):
        self.new_project(name="A little late", client="C", target_end_date="2025-06-01")
        self.new_project(name="Very late", client="C", target_end_date="2020-01-01")
        self.new_project(name="Quiet", client="C", target_end_date="2099-01-01")
        with self.raw_db() as db:
            db.execute("UPDATE projects SET updated_at = datetime('now','-40 days') WHERE name='Quiet'")
            stages = [r["name"] for r in db.execute("SELECT name FROM project_stages WHERE project_id = 3 ORDER BY position")]
            db.commit()
        # a later stage's task is due sooner, but "next" is the current stage's work
        self.client.post("/projects/3/tasks", data={"title": "Later work", "stage": stages[2], "due_date": "2026-01-01"})
        self.client.post("/projects/3/tasks", data={"title": "Work here", "stage": stages[0], "due_date": "2026-12-01"})
        with self.raw_db() as db:
            db.execute("UPDATE projects SET updated_at = datetime('now','-40 days') WHERE name='Quiet'")
            db.commit()
        rows = {r["name"]: r for r in self._api_client()[0].get("/api/flow").get_json()["rows"]}
        self.assertEqual(list(rows)[:2], ["Very late", "A little late"])
        self.assertTrue(rows["Quiet"]["stale"]); self.assertGreaterEqual(rows["Quiet"]["idle_days"], 39)
        self.assertFalse(rows["Very late"]["stale"])
        self.assertEqual(rows["Quiet"]["next_task"]["title"], "Work here")
        # a task with no stage belongs to the current one, as on the detail pane
        with self.raw_db() as db:
            db.execute("INSERT INTO tasks (project_id, title, due_date, created_at, created_by, stage) VALUES (3, 'Old task', '2026-02-01', datetime('now'), 'admin', '')")
            db.commit()
        rows = {r["name"]: r for r in self._api_client()[0].get("/api/flow").get_json()["rows"]}
        self.assertEqual(rows["Quiet"]["next_task"]["title"], "Old task")

    def test_api_dashboard_gathers_the_portfolio_and_keeps_a_daily_snapshot(self):
        from services.dashboard import DEFAULT_LAYOUT, normalize_layout, record_snapshot
        self.new_project(name="Late", client="C", target_end_date="2020-01-01")
        self.new_project(name="Fine", client="C", target_end_date="2099-01-01")
        self.new_project(name="Quiet", client="C", target_end_date="2099-01-01")
        with self.raw_db() as db:
            db.execute("UPDATE projects SET updated_at = datetime('now','-40 days') WHERE name='Quiet'")
            uid = db.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
            # a week-old snapshot to measure against
            db.execute("INSERT INTO portfolio_snapshots (day, active, overdue, over_sla, due_soon, awaiting, idle) VALUES (date('now','-8 days'), 1, 0, 0, 0, 0, 0)")
            db.commit()
        self.client.post("/projects/2/tasks", data={"title": "Soon", "assignee_id": uid, "due_date": (date.today() + timedelta(days=3)).isoformat()})
        self.client.post("/projects/2/tasks", data={"title": "Was due", "assignee_id": uid, "due_date": "2020-01-01"})
        self.client.post("/projects/2/tasks", data={"title": "Nobody's"})
        self.client.post("/projects/2/tasks/1/toggle")
        self.client.post("/projects/2/note", data={"note": "Kick-off held"})
        c, csrf = self._api_client()
        r = c.get("/api/dashboard").get_json()
        d = r["data"]
        self.assertEqual(d["kpis"]["counts"], {"active": 3, "overdue": 1, "over_sla": 0, "due_soon": 0, "awaiting": 0, "idle": 1})
        self.assertEqual(d["kpis"]["before"]["active"], 1); self.assertEqual(len(d["kpis"]["series"]["active"]), 2)
        self.assertEqual([x["name"] for x in d["timeline"]], ["Late", "Fine", "Quiet"])
        self.assertEqual(d["timeline"][0]["state"], "overdue"); self.assertTrue(d["timeline"][0]["start_date"])
        self.assertEqual(d["progress"]["current"], 3); self.assertEqual(d["progress"]["pct"], 0)
        self.assertEqual(sum(s["count"] for s in d["stages"]), 3)
        self.assertEqual(sum(x["count"] for x in d["completion"]), 1); self.assertEqual(len(d["completion"]), 56)
        self.assertEqual([t["title"] for t in d["schedule"]["due"]], ["Was due"])   # "Soon" (task 1) was ticked above
        self.assertEqual(d["team"]["people"][0]["name"], "Admin"); self.assertEqual(d["team"]["people"][0]["late"], 1); self.assertEqual(d["team"]["unassigned"], 1)
        self.assertEqual([a["kind"] for a in d["activity"]][:2], ["note", "task"])
        self.assertEqual(d["mywork"]["owned"], 3); self.assertEqual(d["mywork"]["tasks"][0]["title"], "Was due")
        self.assertIsNotNone(d["cycle"])
        # the tiles' pop-ups and the custom widgets' measures
        self.assertEqual([x["name"] for x in d["kpis"]["detail"]["overdue"]], ["Late"]); self.assertIn("d late", d["kpis"]["detail"]["overdue"][0]["text"])
        self.assertEqual([x["name"] for x in d["kpis"]["detail"]["idle"]], ["Quiet"])
        self.assertEqual(d["aggregates"]["rollouts_by_owner"], [{"key": "Admin", "count": 3}])
        self.assertEqual(d["aggregates"]["rollouts_by_state"][0], {"key": "On track", "count": 2})
        self.assertEqual(d["aggregates"]["open_tasks_by_person"], [{"key": "Admin", "count": 1}])
        self.assertEqual(len(d["aggregates"]["tasks_done_per_day"]), 14)
        # anything that changes moves the version the page polls
        v = c.get("/api/dashboard/version").get_json()["version"]
        self.assertIsInstance(v, int)
        self.client.post("/projects/2/note", data={"note": "later"})
        self.assertGreater(c.get("/api/dashboard/version").get_json()["version"], v)
        # the layout: the workspace default until this user saves their own
        self.assertEqual([w["id"] for w in r["layout"]], [w["id"] for w in DEFAULT_LAYOUT]); self.assertFalse(r["is_custom"])
        self.assertEqual({w["id"] for w in r["catalogue"]}, {w["id"] for w in DEFAULT_LAYOUT} | {"custom", "workload", "since"})   # custom, workload and since are offered, never on by default
        self.assertTrue(next(w for w in r["catalogue"] if w["id"] == "custom")["multiple"])
        h = {"X-CSRF-Token": csrf}
        mine = [{"id": "alerts", "w": 9, "settings": {"limit": 999}}, {"id": "bogus"}, {"id": "alerts"}, {"id": "completion", "settings": {"days": "99"}}]
        saved = c.put("/api/dashboard/layout", json={"layout": mine}, headers=h).get_json()["layout"]
        self.assertEqual(saved, [{"id": "alerts", "w": 3, "settings": {"limit": 30}}, {"id": "completion", "w": 1, "settings": {"days": "7", "chart": "bar"}}])
        # custom widgets: repeatable, each with a handle; a bad handle or a repeat is dropped, the title is trimmed
        custom = [{"id": "custom", "uid": "a1", "settings": {"title": "  Owners  ", "measure": "rollouts_by_owner", "chart": "pie"}},
                  {"id": "custom", "uid": "a1"}, {"id": "custom"}, {"id": "custom", "uid": "bad handle!"}, {"id": "custom", "uid": "b2", "settings": {"measure": "nope", "title": ""}}]
        saved = c.put("/api/dashboard/layout", json={"layout": custom}, headers=h).get_json()["layout"]
        self.assertEqual([(w["uid"], w["settings"]["title"], w["settings"]["measure"], w["settings"]["chart"]) for w in saved],
                         [("a1", "Owners", "rollouts_by_owner", "pie"), ("b2", "Custom metric", "rollouts_by_stage", "bar")])
        self.assertTrue(c.get("/api/dashboard").get_json()["is_custom"])
        self.assertEqual(c.put("/api/dashboard/layout", json={"layout": "no"}, headers=h).status_code, 400)
        self.assertFalse(c.delete("/api/dashboard/layout", headers=h).get_json()["is_custom"])
        self.assertEqual(c.put("/api/dashboard/layout/default", json={"layout": [{"id": "kpis"}]}, headers=h).status_code, 200)
        self.assertEqual([w["id"] for w in c.get("/api/dashboard").get_json()["layout"]], ["kpis"])
        self.assertIsNone(normalize_layout({"id": "kpis"}))
        # opening the page recorded today; the nightly job's write replaces it
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM portfolio_snapshots").fetchone()[0], 2)
        with app_module.app.app_context():
            self.assertEqual(record_snapshot()["active"], 3)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM portfolio_snapshots").fetchone()[0], 2)
        self.assertEqual(app_module.app.test_client().get("/api/dashboard").status_code, 401)
        # a non-admin may arrange their own but not the workspace default
        m, mcsrf = self._api_client(self._make_user("mm", "Member") and "mm", STRONG_PASSWORD)
        self.assertEqual(m.put("/api/dashboard/layout", json={"layout": []}, headers={"X-CSRF-Token": mcsrf}).status_code, 200)
        self.assertEqual(m.put("/api/dashboard/layout/default", json={"layout": []}, headers={"X-CSRF-Token": mcsrf}).status_code, 403)

    def test_calendar_view(self):
        from datetime import date as _date
        self.new_project(name="Late", client="C", target_end_date="2020-01-01")
        self.new_project(name="Soon", client="C", target_end_date=(_date.today() + timedelta(days=3)).isoformat())
        with self.raw_db() as db:
            uid = db.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
            stages = [r["name"] for r in db.execute("SELECT name FROM project_stages WHERE project_id = 2 ORDER BY position")]
            db.commit()
        self.client.post("/projects/2/tasks", data={"title": "Call", "assignee_id": uid, "due_date": _date.today().isoformat()})
        self.client.post("/api/projects/2/stage", json={"stage": stages[1], "note": "go"})
        c, csrf = self._api_client()
        month = _date.today().strftime("%Y-%m")
        d = c.get(f"/api/calendar?month={month}").get_json()
        self.assertEqual(d["month"], month); self.assertLess(d["from"], _date.today().isoformat()); self.assertGreater(d["to"], _date.today().isoformat())
        self.assertEqual([t["title"] for t in d["tasks"]], ["Call"])
        self.assertTrue(d["tasks"][0]["can_edit"]); self.assertNotIn("assignee_id", d["tasks"][0])   # the drag's flag, not who it is on
        self.assertEqual([t["name"] for t in d["targets"]], ["Soon"])          # the 2020 target is outside the range
        self.assertEqual({s["name"] for s in d["spans"]}, {"Soon"})           # Late's span ended in 2020
        self.assertEqual((d["moves"][0]["project"], d["moves"][0]["stage"]), ("Soon", stages[1]))
        self.assertEqual(c.get("/api/calendar?month=junk").get_json()["month"], month)
        self.assertEqual(c.get("/api/kibana").status_code, 404)   # removed 13 Oct 2026

    def test_my_work_people_and_a_note_to_a_colleague(self):
        from policies import local_today
        with app_module.app.app_context():
            today = local_today()
        self.new_project(name="Mine", client="C", target_end_date="2020-01-01")
        self.new_project(name="Theirs", client="C", target_end_date="2099-01-01")
        pm = self._make_user("pm", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET name = 'Pat Mayer' WHERE id = ?", (pm,))
            db.execute("UPDATE projects SET owner_id = ? WHERE name = 'Theirs'", (pm,))
            db.execute("INSERT INTO project_participants (project_id, user_id, role, added_by, added_at) VALUES (1, ?, 'Sales', 1, datetime('now'))", (pm,))
            db.commit()
        self.client.post("/projects/1/tasks", data={"title": "Late one", "assignee_id": pm, "due_date": "2020-01-01"})
        self.client.post("/projects/1/tasks", data={"title": "Soon one", "assignee_id": pm, "due_date": (today + timedelta(days=2)).isoformat()})
        self.client.post("/projects/2/tasks", data={"title": "Done one", "assignee_id": pm, "due_date": today.isoformat()})
        self.client.post("/projects/2/tasks/3/toggle")
        c, csrf = self._api_client("pm", STRONG_PASSWORD)
        w = c.get("/api/my-work").get_json()
        self.assertEqual(w["counts"], {"open": 2, "overdue": 1, "due_week": 1, "done_week": 1, "rollouts": 2, "stuck": 1})
        self.assertEqual({(p["name"], p["role"], p["state"]) for p in w["projects"]}, {("Mine", "Sales", "overdue"), ("Theirs", "Project manager", "on_track")})
        self.assertEqual(len(w["done_by_day"]), 14); self.assertEqual(sum(x["count"] for x in w["done_by_day"]), 1)
        # the directory shows people on active work; a person's page counts their contribution
        a, acsrf = self._api_client()
        self.assertIn("Pat Mayer", [p["name"] for p in a.get("/api/people").get_json()["people"]])
        d = a.get(f"/api/people/{pm}").get_json()
        self.assertEqual((d["kpis"]["rollouts"], d["kpis"]["open"], d["kpis"]["late"], d["kpis"]["done_30d"], d["kpis"]["on_time_pct"]), (2, 2, 1, 1, 100))
        self.assertEqual([t["title"] for t in d["pending"]], ["Late one", "Soon one"]); self.assertEqual([t["title"] for t in d["upcoming"]], ["Soon one"])
        self.assertEqual(len(d["contribution"]["weeks"]), 8); self.assertEqual(d["contribution"]["weeks"][-1]["done"], 1)
        self.assertEqual(d["recent"][0]["text"], "Done one"); self.assertTrue(d["can_notify"])
        self.assertEqual(a.get("/api/people/999").status_code, 404)
        # a note reaches them in-app and is audited; nobody notes themselves; a viewer may not
        h = {"X-CSRF-Token": acsrf}
        self.assertEqual(a.post(f"/api/people/{pm}/notify", json={"message": "Please look at Mine today", "project_id": 1}, headers=h).status_code, 200)
        self.assertEqual(a.post(f"/api/people/{pm}/notify", json={"message": ""}, headers=h).status_code, 400)
        self.assertEqual(a.post("/api/people/1/notify", json={"message": "me"}, headers=h).status_code, 403)
        n = c.get("/api/notifications").get_json()
        self.assertIn("Admin sent you a note", str(n)); self.assertIn("/board?rollout=1", str(n))
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT resource_name FROM audit_logs WHERE action = 'notify_person'").fetchone()[0], "Pat Mayer")
        v, vcsrf = self._api_client(self._make_user("vw", "Viewer") and "vw", STRONG_PASSWORD)
        self.assertEqual(v.post(f"/api/people/{pm}/notify", json={"message": "hi"}, headers={"X-CSRF-Token": vcsrf}).status_code, 403)
        self.assertEqual(v.get("/api/people").status_code, 200)

    def test_plan_baseline_forecast_and_health(self):
        from datetime import date as _date
        from policies import local_today
        with self.raw_db() as _db:
            today = local_today(_db)
        iso = lambda n: (today + timedelta(days=n)).isoformat()   # noqa: E731
        self.new_project(name="Planned", client="C", start_date=iso(-20), target_end_date=iso(30))
        with self.raw_db() as db:
            rows = db.execute("SELECT id, name, position FROM project_stages WHERE project_id = 1 ORDER BY position").fetchall()
            db.execute("UPDATE projects SET stage_entered_at = ?, created_at = ? WHERE id = 1", (iso(-20) + "T09:00:00", iso(-20) + "T09:00:00"))
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.count_working_days', '0')")   # calendar days: the forecast chains from today, so a weekend would move it
            db.commit()
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf}
        d = c.get("/api/projects/1/plan").get_json()
        self.assertFalse(d["has_plan"]); self.assertIsNone(d["baseline_at"]); self.assertEqual(len(d["stages"]), len(rows))
        self.assertEqual(d["stages"][0]["status"], "current"); self.assertEqual(d["stages"][0]["suggested_start"], iso(-20))
        self.assertEqual(d["health"]["confidence"], "low")                       # no plan yet
        # a plan: the first stage was meant to take 10 days (it has taken 20), the rest 5 each, the finish line none
        plan = []
        at = -20
        for i, r in enumerate(rows):
            length = 10 if i == 0 else 0 if i == len(rows) - 1 else 5
            plan.append({"id": r["id"], "plan_start": iso(at), "plan_end": iso(at + length)}); at += length
        r = c.put("/api/projects/1/plan", json={"stages": plan}, headers=h).get_json()
        self.assertTrue(r["baselined"]); self.assertEqual(r["changed"], 2 * len(rows))
        d = c.get("/api/projects/1/plan").get_json()
        self.assertTrue(d["has_plan"]); self.assertIsNotNone(d["baseline_at"])
        s0 = d["stages"][0]
        self.assertEqual((s0["forecast_end"], s0["slip_days"]), (today.isoformat(), 10))   # 10 days late already, ends today at the earliest
        self.assertEqual(d["stages"][1]["forecast_start"], today.isoformat())               # the rest chain on from today
        self.assertEqual(d["finish"]["vs_baseline_days"], 10)
        self.assertEqual(d["health"]["rag"], "amber"); self.assertIn("behind the baseline", " ".join(d["health"]["reasons"]))
        self.assertEqual(d["health"]["confidence"], "low")                       # the current stage is past its planned end
        # a later change is logged with its reason, and does not move the baseline
        plan[1]["plan_end"] = iso(plan[1]["plan_end"] and (_date.fromisoformat(plan[1]["plan_end"]) - today).days + 3)
        self.assertEqual(c.put("/api/projects/1/plan", json={"stages": plan, "reason": "vendor delay"}, headers=h).get_json()["changed"], 1)
        d = c.get("/api/projects/1/plan").get_json()
        self.assertEqual((d["changes"][0]["field"], d["changes"][0]["reason"]), ("end", "vendor delay"))
        self.assertNotEqual(d["stages"][1]["plan_end"], d["stages"][1]["base_end"])
        # bad dates are refused with the stage named
        bad = [{"id": rows[1]["id"], "plan_start": iso(5), "plan_end": iso(1)}]
        self.assertIn("end is before the start", c.put("/api/projects/1/plan", json={"stages": bad}, headers=h).get_json()["error"])
        self.assertEqual(c.put("/api/projects/1/plan", json={"stages": [{"id": rows[1]["id"], "plan_start": iso(5)}]}, headers=h).status_code, 400)
        # re-baselining needs a reason and is logged
        self.assertEqual(c.post("/api/projects/1/plan/baseline", json={}, headers=h).status_code, 400)
        self.assertEqual(c.post("/api/projects/1/plan/baseline", json={"reason": "scope change agreed"}, headers=h).status_code, 200)
        d = c.get("/api/projects/1/plan").get_json()
        self.assertEqual(d["stages"][1]["plan_end"], d["stages"][1]["base_end"]); self.assertEqual(d["changes"][0]["field"], "baseline")
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action IN ('save_plan', 'rebaseline_plan')").fetchone()[0], 3)
        # a blocker turns it red; a viewer can read the plan but not change it
        with self.raw_db() as db:
            db.execute("INSERT INTO raid_items (project_id, kind, title, created_by, created_at, updated_at) VALUES (1, 'blocker', 'No firewall access', 'admin', datetime('now'), datetime('now'))")
            db.commit()
        self.assertEqual(c.get("/api/projects/1/plan").get_json()["health"]["rag"], "red")
        v, vcsrf = self._api_client(self._make_user("vw", "Viewer") and "vw", STRONG_PASSWORD)
        self.assertEqual(v.get("/api/projects/1/plan").status_code, 200)
        self.assertEqual(v.put("/api/projects/1/plan", json={"stages": plan}, headers={"X-CSRF-Token": vcsrf}).status_code, 403)

    def test_raid_register(self):
        self.new_project(name="R", client="C")
        pm = self._make_user("pm", "Member")
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf}
        self.assertEqual(c.post("/api/projects/1/raid", json={"kind": "worry", "title": "x"}, headers=h).status_code, 400)
        self.assertIn("title", c.post("/api/projects/1/raid", json={"kind": "risk", "title": " "}, headers=h).get_json()["error"])
        r1 = c.post("/api/projects/1/raid", json={"kind": "risk", "title": "Change window may slip", "impact": "high", "likelihood": "medium", "owner_id": pm, "due_date": "2026-11-01"}, headers=h).get_json()["id"]
        c.post("/api/projects/1/raid", json={"kind": "blocker", "title": "No firewall access", "customer_visible": True}, headers=h)
        c.post("/api/projects/1/raid", json={"kind": "decision", "title": "Pilot group of 50", "status": "decided"}, headers=h)
        d = c.get("/api/projects/1/raid").get_json()
        self.assertEqual([i["kind"] for i in d["items"]], ["blocker", "risk", "decision"])        # open blockers first, done last
        self.assertEqual(d["items"][1]["owner_name"], "pm"); self.assertTrue(d["can_edit"])
        self.assertIn("You own a RAID item", str(self._api_client("pm", STRONG_PASSWORD)[0].get("/api/notifications").get_json()))
        # status words follow the kind; closing stamps closed_at; likelihood only on risks
        self.assertEqual(c.put(f"/api/projects/1/raid/{r1}", json={"status": "decided"}, headers=h).status_code, 400)
        self.assertEqual(c.put(f"/api/projects/1/raid/{r1}", json={"status": "closed", "resolution": "window agreed"}, headers=h).status_code, 200)
        with self.raw_db() as db:
            row = db.execute("SELECT status, closed_at, resolution, likelihood FROM raid_items WHERE id = ?", (r1,)).fetchone()
            self.assertEqual((row["status"], row["resolution"], row["likelihood"]), ("closed", "window agreed", "medium")); self.assertIsNotNone(row["closed_at"])
        # health: the open blocker makes the rollout red
        self.assertEqual(c.get("/api/projects/1/plan").get_json()["health"]["rag"], "red")
        # a contributor who is not on the project may not edit; delete needs the project manager
        s, scsrf = self._api_client(self._make_user("sales", "Contributor") and "sales", STRONG_PASSWORD)
        self.assertEqual(s.post("/api/projects/1/raid", json={"kind": "issue", "title": "x"}, headers={"X-CSRF-Token": scsrf}).status_code, 403)
        self.assertEqual(c.delete(f"/api/projects/1/raid/{r1}", headers=h).status_code, 200)
        self.assertEqual(c.delete("/api/projects/1/raid/999", headers=h).status_code, 404)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action LIKE '%raid_item'").fetchone()[0], 5)   # 3 added, 1 updated, 1 deleted

    def test_rollout_report_internal_customer_and_versions(self):
        from datetime import date as _date
        iso = lambda n: (_date.today() + timedelta(days=n)).isoformat()   # noqa: E731
        self.new_project(name="Rep", client="Globex", start_date=iso(-10), target_end_date=iso(40), customer_approval="1")
        pm = self._make_user("pm", "Member")
        with self.raw_db() as db:
            db.execute("INSERT INTO project_participants (project_id, user_id, role, added_by, added_at) VALUES (1, ?, 'Coordinator', 1, datetime('now'))", (pm,))
            db.execute("INSERT INTO status_notes (project_id, author, note, stage, created_at, guest_visible) VALUES (1, 'Admin', 'internal only', 'PO Received', datetime('now'), 0)")
            db.execute("INSERT INTO status_notes (project_id, author, note, stage, created_at, guest_visible) VALUES (1, 'Admin', 'for the customer', 'PO Received', datetime('now'), 1)")
            db.commit()
        self.client.post("/projects/1/tasks", data={"title": "Late task", "assignee_id": pm, "due_date": iso(-2)})
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf}
        c.post("/api/projects/1/raid", json={"kind": "risk", "title": "Internal worry", "impact": "high"}, headers=h)
        c.post("/api/projects/1/raid", json={"kind": "decision", "title": "Weekend cutover", "status": "decided", "customer_visible": True}, headers=h)
        r = c.get("/api/projects/1/rollout-report").get_json()
        self.assertTrue(r["is_live"]); self.assertEqual(r["audience"], "internal"); self.assertTrue(r["can_edit"])
        d = r["data"]
        self.assertEqual(d["project"]["name"], "Rep"); self.assertEqual(d["work"]["late"], 1); self.assertEqual(d["people"][0]["name"], "pm")
        self.assertEqual({x["title"] for x in d["raid"]}, {"Internal worry", "Weekend cutover"})
        self.assertIn("internal only", str(d["history"]["notes"])); self.assertIn("Rep is in PO Received", r["words"]["summary"])
        self.assertTrue(d["milestones"]); self.assertTrue(d["work"]["burn"])
        cu = c.get("/api/projects/1/rollout-report?audience=customer").get_json()["data"]
        self.assertEqual([x["title"] for x in cu["raid"]], ["Weekend cutover"]); self.assertNotIn("internal only", str(cu["history"]["notes"]))
        self.assertNotIn("people", cu); self.assertEqual(cu["health"]["reasons"], []); self.assertNotIn("slip_days", cu["stages"][0])
        self.assertNotIn("baseline", c.get("/api/projects/1/rollout-report?audience=customer").get_json()["words"]["summary"])
        # saving freezes a snapshot with the words; a summary is required
        self.assertEqual(c.post("/api/projects/1/rollout-report", json={"summary": " "}, headers=h).status_code, 400)
        v = c.post("/api/projects/1/rollout-report", json={"summary": "Pilot on track.", "next_steps": "Fleet next.", "asks": "Confirm the window."}, headers=h).get_json()["version"]
        self.client.post("/projects/1/tasks/1/toggle")                      # the live data moves on…
        snap = c.get(f"/api/projects/1/rollout-report?v={v}").get_json()
        self.assertFalse(snap["is_live"]); self.assertEqual(snap["words"]["asks"], "Confirm the window."); self.assertEqual(snap["data"]["work"]["late"], 1)   # …the snapshot does not
        self.assertEqual(c.get("/api/projects/1/rollout-report").get_json()["words"]["summary"], "Pilot on track.")   # the words carry into the next draft
        # a customer sees only saved versions, cut to the customer's view
        self._invite(1, "ann@globex.example", "Customer", "Ann")
        a = self._external_client("ann@globex.example")
        ar = a.get("/api/projects/1/rollout-report?audience=internal").get_json()
        self.assertEqual(ar["audience"], "customer"); self.assertFalse(ar["can_edit"]); self.assertEqual([x["title"] for x in ar["data"]["raid"]], ["Weekend cutover"])
        self.assertIn("for the customer", str(ar["data"]["history"]["notes"])); self.assertNotIn("internal only", str(ar["data"]))
        # an old plain-text version stays readable; a missing one is a 404
        with self.raw_db() as db:   # a plain-text version from before the rollout report
            db.execute("INSERT INTO project_reports (project_id, version, body, created_by, created_at, kind) VALUES (1, 2, ?, 'Admin', datetime('now'), 'text')", ("# Old\n- item",))
            db.commit()
        old = c.get("/api/projects/1/rollout-report?v=2").get_json()
        self.assertEqual(old["version"]["kind"], "text"); self.assertEqual(old["words"]["blocks"][0], ["h", "Old"])
        self.assertEqual(a.get("/api/projects/1/rollout-report?v=2").status_code, 404)             # customers never see text versions
        self.assertEqual(c.get("/api/projects/1/rollout-report?v=9").status_code, 404)
        # the PDF: live or saved, internal or the customer copy; text versions have none
        pdf = c.get("/projects/1/report.pdf")
        self.assertEqual(pdf.mimetype, "application/pdf"); self.assertTrue(pdf.data.startswith(b"%PDF-1.4")); self.assertIn(b"Internal worry", pdf.data)
        cpdf = c.get(f"/projects/1/report.pdf?audience=customer&v={v}")
        self.assertIn(b"customer copy", cpdf.data); self.assertNotIn(b"Internal worry", cpdf.data); self.assertIn(b"Confirm the window.", cpdf.data)
        self.assertIn('-v1-customer.pdf', cpdf.headers["Content-Disposition"])
        self.assertEqual(c.get("/projects/1/report.pdf?v=2").status_code, 404)
        self.assertNotIn(b"Internal worry", a.get("/projects/1/report.pdf?audience=internal").data)

    def test_portfolio_report_health_slip_risks_pdf_and_the_customer_cut(self):
        from datetime import date as _date
        iso = lambda n: (_date.today() + timedelta(days=n)).isoformat()   # noqa: E731
        self.new_project(name="Late", client="Acme", start_date=iso(-30), target_end_date=iso(-1))
        self.new_project(name="Fine", client="Globex", start_date=iso(-5), target_end_date=iso(200))
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf}
        c.post("/api/projects/1/raid", json={"kind": "blocker", "title": "Firewall"}, headers=h)
        c.post("/api/projects/2/raid", json={"kind": "risk", "title": "Shown", "impact": "high", "customer_visible": True}, headers=h)
        d = c.get("/api/reports/all").get_json()
        self.assertEqual([r["name"] for r in d["rows"]], ["Late", "Fine"])      # worst health first
        self.assertEqual(d["rows"][0]["rag"], "red"); self.assertEqual(d["rows"][0]["open"]["blocker"], 1)
        self.assertEqual((d["summary"]["count"], d["summary"]["blockers"], d["summary"]["health"].get("red")), (2, 1, 1))
        self.assertEqual([r["title"] for r in d["risks"]], ["Firewall", "Shown"]); self.assertIn("reasons", d["rows"][0])
        pdf = c.get("/reports/all.pdf")
        self.assertEqual(pdf.mimetype, "application/pdf"); self.assertTrue(pdf.data.startswith(b"%PDF-1.4"))
        self._invite(2, "ann@globex.example", "Customer", "Ann")
        ann = self._external_client("ann@globex.example")
        e = ann.get("/api/reports/all").get_json()
        self.assertEqual([r["name"] for r in e["rows"]], ["Fine"]); self.assertNotIn("reasons", e["rows"][0])
        self.assertEqual([r["title"] for r in e["risks"]], ["Shown"]); self.assertIsNone(e["summary"]["avg_slip"])
        self.assertEqual(ann.get("/reports/all.pdf").status_code, 404)

    def _mail_on(self):
        with self.raw_db() as db:
            db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('policy.notify_email_enabled', '1')"); db.commit()

    def _no_signoff(self):
        with self.raw_db() as db:
            db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('policy.signoff_required', '0')"); db.commit()

    def _signoff_setup(self, customer=True):
        self.new_project(name="Close me", client="Globex")
        c, csrf = self._api_client()
        if customer:
            self._invite(1, "ann@globex.example", "Customer", "Ann")
        with self.raw_db() as db:
            ann = db.execute("SELECT id FROM users WHERE email = 'ann@globex.example'").fetchone()
            stages = [r["name"] for r in db.execute("SELECT name FROM project_stages WHERE project_id = 1 ORDER BY position")]
            # a sign-off is sent from the stage before the finish (D5)
            db.execute("UPDATE projects SET stage = ? WHERE id = 1", (stages[-2],)); db.commit()
        return c, {"X-CSRF-Token": csrf}, (ann["id"] if ann else None), stages

    def _ext(self, email):
        e = self._external_client(email)
        return e, {"X-CSRF-Token": e.get("/api/session").get_json()["csrf"]}

    DRAWN = {"kind": "drawn", "strokes": [[[100, 150], [200, 100], [300, 200], [400, 120], [500, 180]]]}

    def test_signoff_scope_sign_countersign_and_the_gate(self):
        c, h, ann, stages = self._signoff_setup()
        self.assertEqual(stages[-2:], ["Sign-off", "Closed"])
        # the terminal stage waits for the sign-off
        r = c.post("/api/projects/1/stage", json={"stage": "Closed"}, headers=h)
        self.assertEqual(r.status_code, 400); self.assertIn("sign-off", r.get_json()["error"])
        # the scope: agreed, then marked; partial and descoped need a reason
        for t in ("Deploy sensors to 500 endpoints", "Tune policies", "SIEM integration"):
            self.assertEqual(c.post("/api/projects/1/scope", json={"title": t}, headers=h).status_code, 200)
        items = c.get("/api/projects/1/scope").get_json()["items"]
        self.assertEqual([x["status"] for x in items], ["agreed"] * 3)
        body = {"summary": "Done.", "signer_id": ann, "counter_id": 1, "outstanding": ["Hand over the runbook"], "terms": ["Support as per contract"]}
        self.assertIn("Mark every scope item", c.post("/api/projects/1/signoff", json=body, headers=h).get_json()["error"])
        c.put(f"/api/projects/1/scope/{items[0]['id']}", json={"status": "delivered"}, headers=h)
        self.assertEqual(c.put(f"/api/projects/1/scope/{items[1]['id']}", json={"status": "partial"}, headers=h).status_code, 400)
        c.put(f"/api/projects/1/scope/{items[1]['id']}", json={"status": "partial", "note": "Two policies left for phase 2"}, headers=h)
        c.put(f"/api/projects/1/scope/{items[2]['id']}", json={"status": "descoped", "note": "Customer moved SIEM out"}, headers=h)
        c.put(f"/api/projects/1/scope/{items[2]['id']}", json={"move": -1}, headers=h)
        self.assertEqual([x["title"] for x in c.get("/api/projects/1/scope").get_json()["items"]][1], "SIEM integration")
        # the page's draft and candidates, then send
        d = c.get("/api/projects/1/signoff").get_json()
        self.assertEqual([s["id"] for s in d["candidates"]["signers"]], [ann]); self.assertEqual(d["candidates"]["default_counter_id"], 1)
        self.assertIn("1 of 3 agreed scope items were delivered in full, 1 in part, 1 descoped", d["draft"]["summary"])
        self.assertIn("Pick the customer", c.post("/api/projects/1/signoff", json={**body, "signer_id": 1}, headers=h).get_json()["error"])
        self.assertEqual(c.post("/api/projects/1/signoff", json=body, headers=h).get_json()["version"], 1)
        # the customer signs; nobody else can
        e, eh = self._ext("ann@globex.example")
        v = e.get("/api/projects/1/signoff").get_json()
        self.assertTrue(v["can"]["sign"]); self.assertNotIn("draft", v); self.assertNotIn("signed_ip", v["current"])
        self.assertEqual(len(v["current"]["content_hash"]), 64); self.assertTrue(v["current"]["intact"])
        self.assertEqual(c.post("/api/projects/1/signoff/1/sign", json={"name": "Admin", "accept": True, "signature": self.DRAWN}, headers=h).status_code, 403)
        self.assertIn("Tick the box", e.post("/api/projects/1/signoff/1/sign", json={"name": "Ann Reyes", "signature": self.DRAWN}, headers=eh).get_json()["error"])
        self.assertIn("Draw your signature", e.post("/api/projects/1/signoff/1/sign", json={"name": "Ann Reyes", "accept": True, "signature": {"kind": "drawn", "strokes": [[[1, 1]]]}}, headers=eh).get_json()["error"])
        self.assertEqual(e.post("/api/projects/1/signoff/1/sign", json={"name": "Ann Reyes", "title": "CISO", "accept": True, "signature": self.DRAWN}, headers=eh).status_code, 200)
        self.assertEqual(e.post("/api/projects/1/signoff/1/countersign", json={"name": "Ann", "accept": True, "signature": self.DRAWN}, headers=eh).status_code, 403)
        self.assertEqual(c.post("/api/projects/1/stage", json={"stage": "Closed"}, headers=h).status_code, 400)   # not yet: our half is missing
        # we countersign; the project can close; the PDF carries both
        r = c.post("/api/projects/1/signoff/1/countersign", json={"name": "Admin", "title": "Delivery lead", "accept": True, "signature": {"kind": "typed", "text": "Admin"}}, headers=h)
        self.assertEqual(r.status_code, 200)
        cur = c.get("/api/projects/1/signoff").get_json()
        self.assertEqual(cur["current"]["status"], "countersigned"); self.assertTrue(cur["state"]["complete"]); self.assertIn("signed_ip", cur["current"])
        self.assertNotIn("draft", cur); self.assertFalse(cur["can"]["manage"])
        self.assertEqual(c.post("/api/projects/1/scope", json={"title": "Late addition"}, headers=h).status_code, 409)
        pdf = e.get("/projects/1/signoff.pdf")
        self.assertEqual(pdf.mimetype, "application/pdf"); self.assertTrue(pdf.data.startswith(b"%PDF-1.4"))
        self.assertEqual(c.post("/api/projects/1/stage", json={"stage": "Closed"}, headers=h).status_code, 200)
        with self.raw_db() as db:
            acts = [r[0] for r in db.execute("SELECT action FROM audit_logs WHERE action LIKE 'signoff_%' ORDER BY id")]
        self.assertEqual(acts, ["signoff_send", "signoff_sign", "signoff_countersign"])

    def test_signoff_is_cut_for_partners_who_are_not_the_signatory(self):
        """Review P1-1: the PO, the partner channel, the signatory's email and the
        signatures are the customer's and ours; a Contractor reads the rest."""
        c, h, ann, _ = self._signoff_setup()
        with self.raw_db() as db:
            db.execute("UPDATE projects SET po_number = 'PO-SECRET-7', po_date = '2026-09-01' WHERE id = 1"); db.commit()
        self._invite(1, "jane@vendor.example", "Contractor", "Jane")
        c.post("/api/projects/1/scope", json={"title": "Sensors"}, headers=h)
        item = c.get("/api/projects/1/scope").get_json()["items"][0]
        c.put(f"/api/projects/1/scope/{item['id']}", json={"status": "delivered"}, headers=h)
        self.assertEqual(c.post("/api/projects/1/signoff", json={"summary": "Done.", "signer_id": ann, "counter_id": 1}, headers=h).status_code, 200)
        e, eh = self._ext("ann@globex.example")
        e.post("/api/projects/1/signoff/1/sign", json={"name": "Ann Reyes", "accept": True, "signature": self.DRAWN}, headers=eh)
        j, _ = self._ext("jane@vendor.example")
        cur = j.get("/api/projects/1/signoff").get_json()["current"]
        self.assertNotIn("po_number", cur["content"]["project"]); self.assertNotIn("po_date", cur["content"]["project"])
        self.assertIsNone(cur["signer_email"]); self.assertIsNone(cur["signature"]); self.assertNotIn("email", cur["content"]["signer"])
        self.assertTrue(cur["intact"])   # the cut is the reader's copy; the stored document and its fingerprint are untouched
        self.assertNotIn(b"PO-SECRET-7", j.get("/projects/1/signoff.pdf").data)
        # the customer, and staff, read it all
        full = e.get("/api/projects/1/signoff").get_json()["current"]
        self.assertEqual(full["content"]["project"]["po_number"], "PO-SECRET-7"); self.assertIsNotNone(full["signature"])
        self.assertEqual(c.get("/api/projects/1/signoff").get_json()["current"]["signer_email"], "ann@globex.example")
        self.assertIn(b"PO-SECRET-7", e.get("/projects/1/signoff.pdf").data)   # so the PDF check above means something

    def test_signoff_link_is_emailed_never_returned_and_lands_on_the_document(self):
        # the user's call (18 Oct 2026): a hand-carried link let the project manager sign as the customer
        c, h, ann, _ = self._signoff_setup()
        c.post("/api/projects/1/signoff", json={"summary": "Done.", "signer_id": ann, "counter_id": 1, "delivered": ["Everything"]}, headers=h)
        with patch("routes.auth.send_login_link", return_value=(True, None)) as sent:
            r = c.post("/api/projects/1/signoff/1/link", headers=h).get_json()
        self.assertIsNone(r["link"]); self.assertTrue(r["emailed"]); self.assertEqual(r["email"], "ann@globex.example")
        self.assertEqual(sent.call_args.args[0]["id"], ann)   # to the signatory, not to the person asking
        token = sent.call_args.args[1]
        e = app_module.app.test_client()
        landed = e.post(f"/auth/link/{token}?next=/projects/1/signoff")
        self.assertEqual(landed.status_code, 302); self.assertTrue(landed.headers["Location"].endswith("/projects/1/signoff"))
        self.assertTrue(e.get("/api/projects/1/signoff").get_json()["can"]["sign"])
        with self.raw_db() as db:   # nothing was carried by hand
            self.assertIsNone(db.execute("SELECT link_issued_by FROM signoffs WHERE project_id = 1").fetchone()[0])
        with patch("routes.auth.send_login_link", return_value=(False, "mail is off")):
            r = c.post("/api/projects/1/signoff/1/link", headers=h).get_json()
        self.assertIsNone(r["link"]); self.assertFalse(r["emailed"]); self.assertIn("upload the signed copy", r["message"])
        e.get("/api/session")
        csrf = e.get("/api/session").get_json()["csrf"]
        e.post("/api/projects/1/signoff/1/reject", json={"comment": "Not yet"}, headers={"X-CSRF-Token": csrf})
        self.assertIn("Only a version waiting", c.post("/api/projects/1/signoff/1/link", headers=h).get_json()["error"])

    def test_set_password_from_the_server_shell(self):
        import runpy
        self._make_user("pm9", "Member")
        with patch("getpass.getpass", side_effect=["Harbour-Lantern-2026!", "Harbour-Lantern-2026!"]), patch("sys.argv", ["set_password.py", "pm9"]):
            runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(app_module.__file__)), "scripts", "set_password.py"), run_name="__main__")
        c, _ = self._api_client("pm9", "Harbour-Lantern-2026!")
        self.assertEqual(c.get("/api/session").get_json()["user"]["name"], "pm9")   # signed in with the new password
        with patch("getpass.getpass", side_effect=["short"]), patch("sys.argv", ["set_password.py", "pm9"]):
            with self.assertRaises(SystemExit):
                runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(app_module.__file__)), "scripts", "set_password.py"), run_name="__main__")

    def test_signoff_tampering_is_caught(self):
        c, h, ann, _ = self._signoff_setup()
        c.post("/api/projects/1/signoff", json={"summary": "Done.", "signer_id": ann, "counter_id": 1, "delivered": ["Everything"]}, headers=h)
        with self.raw_db() as db:
            db.execute("UPDATE signoffs SET content = replace(content, 'Everything', 'Nothing') WHERE project_id = 1"); db.commit()
        e, eh = self._ext("ann@globex.example")
        self.assertFalse(e.get("/api/projects/1/signoff").get_json()["current"]["intact"])
        self.assertIn("changed since it was sent", e.post("/api/projects/1/signoff/1/sign", json={"name": "Ann", "accept": True, "signature": self.DRAWN}, headers=eh).get_json()["error"])

    def test_signoff_reject_then_paper_copy_and_the_admin_waiver(self):
        c, h, ann, _ = self._signoff_setup()
        d = c.get("/api/projects/1/signoff").get_json()["draft"]
        self.assertTrue(d["delivered"] is not None and d["scope"] == [])     # no scope: drafted from what happened
        self.assertIn("List what was delivered", c.post("/api/projects/1/signoff", json={"summary": "x", "signer_id": ann, "counter_id": 1}, headers=h).get_json()["error"])
        c.post("/api/projects/1/signoff", json={"summary": "Done.", "signer_id": ann, "counter_id": 1, "delivered": ["Sensors on 500 endpoints"]}, headers=h)
        e, eh = self._ext("ann@globex.example")
        self.assertIn("Say what needs to change", e.post("/api/projects/1/signoff/1/reject", json={}, headers=eh).get_json()["error"])
        self.assertEqual(e.post("/api/projects/1/signoff/1/reject", json={"comment": "Runbook missing"}, headers=eh).status_code, 200)
        raid = e.get("/api/projects/1/raid").get_json()["items"]
        self.assertEqual([(x["title"], x["kind"]) for x in raid], [("Sign-off v1 not accepted", "issue")])
        # version 2 comes back on paper
        c.post("/api/projects/1/signoff", json={"summary": "Done, runbook attached.", "signer_id": ann, "counter_id": 1, "delivered": ["Sensors", "Runbook"]}, headers=h)
        self.assertEqual(c.post("/api/projects/1/signoff/2/upload", data={"signer_name": "Ann Reyes"}, headers=h).status_code, 400)
        r = c.post("/api/projects/1/signoff/2/upload", data={"signer_name": "Ann Reyes", "signed_on": __import__("policies").local_today(sqlite3.connect(db_module.DB_PATH)).isoformat(), "file": (io.BytesIO(b"%PDF-1.4 signed"), "signed.pdf")},
                   headers=h, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200)
        cur = c.get("/api/projects/1/signoff").get_json()
        self.assertEqual((cur["current"]["status"], cur["state"]["complete"]), ("uploaded", True))
        self.assertIn("Sign-off", [x["category"] for x in c.get("/api/projects/1").get_json()["documents"]])
        self.assertEqual([x["status"] for x in cur["versions"]], ["uploaded", "rejected"])
        # another project: only an admin waives, and only with a reason
        self.new_project(name="Legacy", client="Initech")
        self._make_user("pm2", "Member")
        m, mcsrf = self._api_client("pm2", STRONG_PASSWORD)
        self.assertEqual(m.post("/api/projects/2/signoff/waive", json={"reason": "Customer went quiet for months"}, headers={"X-CSRF-Token": mcsrf}).status_code, 403)
        self.assertIn("reason", c.post("/api/projects/2/signoff/waive", json={"reason": "no"}, headers=h).get_json()["error"])
        with self.raw_db() as db:   # waived from the stage the sign-off is sent from, never straight from the first (sim L-12)
            names = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id = 2 ORDER BY position")]
            db.execute("UPDATE projects SET stage = ? WHERE id = 2", (names[-2],)); db.commit()
        self.assertEqual(c.post("/api/projects/2/signoff/waive", json={"reason": "Signed by email in 2025; migrated project"}, headers=h).status_code, 200)
        self.assertTrue(c.get("/api/projects/2/signoff").get_json()["state"]["complete"])

    def test_signoff_policy_off_lets_projects_close(self):
        c, h, _, stages = self._signoff_setup(customer=False)
        with self.raw_db() as db:
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.signoff_required', '0')"); db.commit()
        self.assertEqual(c.post("/api/projects/1/stage", json={"stage": stages[-1]}, headers=h).status_code, 200)
        with self.raw_db() as db:   # a 200 alone would pass a gate that answered without moving it
            self.assertEqual(db.execute("SELECT stage FROM projects WHERE id = 1").fetchone()["stage"], stages[-1])

    def test_a_stage_list_edit_cannot_close_an_unsigned_project(self):
        # test report FN-1: reordering or deleting stages made the current stage terminal, closing it unsigned
        c, h, _, stages = self._signoff_setup()
        self.assertEqual(c.get("/api/projects/1/flow").get_json()["stage"], "Sign-off")   # where the setup leaves it (D5)
        with self.raw_db() as db:
            closed_id = db.execute("SELECT id FROM project_stages WHERE project_id = 1 AND name = 'Closed'").fetchone()["id"]
        hj = {**h, "Accept": "application/json"}
        r = c.post(f"/projects/1/stages/{closed_id}/move", data={"direction": "up"}, headers=hj).get_json()
        self.assertIn("sign-off", " ".join(r["messages"]))
        r = c.post(f"/projects/1/stages/{closed_id}/delete", headers=hj).get_json()
        self.assertIn("sign-off", " ".join(r["messages"]))
        with self.raw_db() as db:
            self.assertEqual([x["name"] for x in db.execute("SELECT name FROM project_stages WHERE project_id = 1 ORDER BY position")], stages)
        # once the sign-off is not required, the same edit goes through
        with self.raw_db() as db:
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.signoff_required', '0')"); db.commit()
        c.post(f"/projects/1/stages/{closed_id}/delete", headers=hj)
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM project_stages WHERE id = ?", (closed_id,)).fetchone())

    def test_names_in_any_script_download_and_upload(self):
        # test report FN-2 (a Chinese or Arabic project name hung the PDF and CSV) and FN-15 (upload names reduced to "pdf")
        self.new_project(name="日本語プロジェクト", client="Globex")
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        for url in ("/projects/1/report.pdf", "/projects/1/activity.csv"):
            r = c.get(url)
            self.assertEqual(r.status_code, 200, url)
            r.headers["Content-Disposition"].encode("latin-1")   # a header must be Latin-1
        c.post("/projects/1/documents", data={"category": "Deliverable", "file": (io.BytesIO(b"%PDF-1.4 x"), "报告 final.pdf")}, headers=h)
        doc = c.get("/api/projects/1").get_json()["documents"][0]
        self.assertEqual(doc["filename"], "报告 final.pdf")
        r = c.get(f"/projects/1/documents/{doc['id']}/download")
        self.assertEqual(r.status_code, 200); self.assertIn("filename*=UTF-8''", r.headers["Content-Disposition"])

    def test_the_server_refuses_data_the_pages_cannot_use(self):
        # test report FN-3, FN-4, FN-5, FN-6, FN-9, FN-10, FN-11
        self.new_project(name="Mine", client="Globex")
        self.new_project(name="Other", client="Initech")
        self._invite(2, "ann@initech.example", "Customer", "Ann")
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        with self.raw_db() as db:
            ann = db.execute("SELECT id FROM users WHERE email = 'ann@initech.example'").fetchone()["id"]
        r = c.post("/projects/1/tasks", data={"title": "Bad", "due_date": "not-a-date"}, headers=h).get_json()
        self.assertIn("Due date must be a date", " ".join(r["messages"]))
        self.assertEqual(c.post("/projects/1/tasks", data={"title": "Outsider", "assignee_id": str(ann)}, headers=h).status_code, 400)
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM tasks WHERE title = 'Outsider'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM notifications WHERE user_id = ? AND project_id = 1", (ann,)).fetchone())
        po = lambda: (io.BytesIO(b"%PDF-1.4 po"), "po.pdf")   # noqa: E731
        for form, says in (({"name": " ", "client": "C"}, "name and client are required"),
                           ({"name": "N", "client": "C", "delivery_mode": "Telepathy"}, "Pick a delivery mode"),
                           ({"name": "N", "client": "C", "start_date": "2026-12-31", "target_end_date": "2026-10-01"}, "before the start date")):
            r = c.post("/projects/new", data={**form, "po_document": po()}, headers=h).get_json()
            self.assertIn(says, " ".join(r["messages"]), form)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 2)
        # users: one account per address and per username (any case); unknown ids are 404s
        col = self._make_user("col", "Member")
        r = c.post(f"/users/{col}/email", data={"email": "ANN@initech.example"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["That address belongs to another account"])
        r = c.post("/users", data={"username": "COL", "name": "Twin", "password": STRONG_PASSWORD}, headers=h).get_json()
        self.assertEqual(r["messages"], ["That username is taken, or is another account's email"])
        r = c.post("/users", data={"username": " ", "name": "Blank", "password": STRONG_PASSWORD}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Username and name are required"])
        for url in ("/users/9999/active", "/users/9999/reset-password", "/users/9999/email", "/users/9999/role"):
            self.assertEqual(c.post(url, data={"active": "0", "new_password": STRONG_PASSWORD, "role": "Member"}, headers=h).status_code, 404, url)

    def test_the_report_low_findings_stay_fixed(self):
        # FN-7, FN-8, FN-12, FN-13, FN-14, FN-16, SEC-6, SEC-7, SEC-8 of the 2 Oct test report
        self.new_project(name="Mine", client="Globex", delivery_mode="Distribution/MSSP")
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        with self.raw_db() as db:
            stage = db.execute("SELECT stage FROM projects WHERE id = 1").fetchone()["stage"]
        self.assertIn("already in", c.post("/api/projects/1/stage", json={"stage": stage}, headers=h).get_json()["error"])        # FN-8
        col = self._make_user("col", "Member")
        self.assertEqual(c.post(f"/api/people/{col}/notify", json={"message": "hi", "project_id": 999}, headers=h).status_code, 400)   # FN-12
        both = lambda mode: len(c.get("/api/projects", query_string={"stage": stage, "delivery_mode": mode}).get_json()["rows"])   # noqa: E731  FN-13
        self.assertEqual((both("Distribution/MSSP"), both("Direct")), (1, 0))
        r = c.post("/api/signup-links", json={"label": "x", "role": "Member", "days": "soon"}, headers=h).get_json()              # FN-16
        self.assertIn(r.get("error"), ("Days and uses are whole numbers", "Sign-up links are switched off (Settings › Sign-up & activity)"))
        # FN-7: a Contributor names the PM, who hears it in the bell
        eng = self._make_user("eng", "Contributor")
        e, ecsrf = self._api_client("eng", STRONG_PASSWORD)
        e.post("/projects/new", data={"name": "Theirs", "client": "C", "owner_id": str(col), "po_document": (io.BytesIO(b"%PDF-1.4 po"), "po.pdf")},
               headers={"X-CSRF-Token": ecsrf, "Accept": "application/json"})
        with self.raw_db() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM notifications WHERE user_id = ? AND title LIKE 'You manage%'", (col,)).fetchone())
        # FN-14: mark-all-read counts only what the bell shows
        self.assertEqual(c.post("/api/notifications/read", json={"all": True}, headers=h).get_json()["unread"], 0)
        # SEC-7: a deactivated account says so only to its own password
        c.post(f"/users/{eng}/active", data={"active": "0"}, headers=h)
        anon = app_module.app.test_client(); acsrf = anon.get("/api/session").get_json()["csrf"]
        r = anon.post("/api/login", json={"username": "eng", "password": "wrong-password-here"}, headers={"X-CSRF-Token": acsrf}).get_json()
        self.assertEqual(r["error"], "Bad username or password")
        # SEC-6: requiring two-step ends the sessions of those who have not set it up
        p1, _ = self._api_client("col", STRONG_PASSWORD)
        self.assertIsNotNone(p1.get("/api/session").get_json()["user"])
        c.post("/settings/policies/security", data={**{k: v for k, v in self._security_form().items()}, "mfa_required": "everyone"}, headers=h)
        self.assertIsNone(p1.get("/api/session").get_json()["user"])
        # SEC-8: the legacy dismiss link is a 404 for a project the caller cannot see
        self._invite(1, "ann@globex.example", "Customer", "Ann")
        ann = self._external_client("ann@globex.example")
        self.assertEqual(ann.post("/alerts/2/dismiss/stale").status_code, 404)

    def _security_form(self):
        from policies import POLICIES, policy
        with app_module.app.app_context():
            return {k: ("1" if policy(k) is True else "" if policy(k) is False else ",".join(policy(k)) if isinstance(policy(k), (list, tuple)) else str(policy(k)))
                    for k, e in POLICIES.items() if e["area"] == "security"}

    def test_pdfs_print_arabic_greek_and_cyrillic(self):
        # test report OPS-7: they printed as "?" (Windows-1252 Helvetica only)
        from services.pdf import _shape, report_pdf
        self.assertEqual(_shape("\u0633\u0644\u0627\u0645"), "\ufee1\ufefc\ufeb3")   # سلام: initial seen, lam-alef, isolated meem, drawn right to left
        plain = report_pdf("Plain", ["Only Windows-1252: café"])
        self.assertNotIn(b"/Type0", plain)                                    # Latin text keeps the standard fonts, nothing embedded
        self.new_project(name="\u0634\u0631\u0643\u0629 \u0394\u03ad\u03bb\u03c4\u03b1 \u0414\u0435\u043b\u044c\u0442\u0430", client="C")
        c, _ = self._api_client()
        pdf = c.get("/projects/1/report.pdf").data
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertIn(b"/Subtype /Type0", pdf); self.assertIn(b"/FontFile2", pdf); self.assertIn(b"/ToUnicode", pdf)
        self.assertIn(b"NotoSansArabic", pdf); self.assertIn(b"NotoSans-", pdf)

    def test_scripts_run_only_from_odin_or_with_the_response_nonce(self):
        # system map #19: script-src 'unsafe-inline' is gone wherever no inline handler needs it
        import re
        dist = tempfile.mkdtemp(); os.makedirs(os.path.join(dist, "assets"))
        open(os.path.join(dist, "index.html"), "w").write("<title>Odin</title><script>document.documentElement.dataset.theme='light'</script><div id=root></div>")
        script_src = lambda r: re.search(r"script-src ([^;]*);", r.headers["Content-Security-Policy"]).group(1)   # noqa: E731
        with patch.dict(app_module.app.config, {"SPA_DIST": dist}):
            r = app_module.app.test_client().get("/login")
            nonce = re.search(rb'<script nonce="([^"]+)">', r.data).group(1).decode()
            self.assertEqual(script_src(r), f"'self' 'nonce-{nonce}'")
            self.assertNotEqual(nonce, re.search(rb'nonce="([^"]+)"', app_module.app.test_client().get("/login").data).group(1).decode())   # one per response
        r = self.client.get("/no-such-page")                                     # the Jinja error page: its script carries the nonce
        self.assertIn("'nonce-", script_src(r)); self.assertNotIn("unsafe-inline", script_src(r))
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            token = db.execute("SELECT access_token FROM projects WHERE id=1").fetchone()[0]
        r = app_module.app.test_client().get(f"/guest/{token}")                 # the guest page: no 'unsafe-inline' left anywhere
        self.assertNotIn("unsafe-inline", script_src(r))

    def test_staff_cannot_be_invited_as_the_customer(self):
        # test report SEC-1: the email invite skipped the rule participant_add enforces (system map #14)
        self.new_project(name="P", client="Globex")
        col = self._make_user("col", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email = 'col@corp.example' WHERE id = ?", (col,)); db.commit()
        self.client.post("/projects/1/participants/invite", data={"email": "col@corp.example", "name": "Col", "role": "Customer"})
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM project_participants WHERE user_id = ?", (col,)).fetchone())

    def test_a_partner_opening_the_board_does_not_resolve_the_teams_alerts(self):
        # test report OPS-1: the board synced alerts from the viewer's narrow project list
        self.new_project(name="Theirs", client="Initech", target_end_date="2020-01-01")
        self.new_project(name="Mine", client="Globex")
        c, _ = self._api_client()
        __import__("scheduler").sync_alerts()   # the scheduler records alerts (B9); no board load does
        open_alerts = "SELECT COUNT(*) FROM alerts WHERE resolved = 0"
        with self.raw_db() as db:
            before = db.execute(open_alerts).fetchone()[0]
        self.assertGreater(before, 0)
        self._invite(2, "ann@globex.example", "Customer", "Ann")
        self._external_client("ann@globex.example").get("/api/board")
        with self.raw_db() as db:
            self.assertEqual(db.execute(open_alerts).fetchone()[0], before)

    def test_the_daily_digest_escapes_project_names(self):
        # test report SEC-2
        from send_daily_alerts import _format_alerts_html
        html = _format_alerts_html({"project_overdue": [{"name": '<a href="https://evil.example">Re-auth</a>'}]})
        self.assertNotIn("<a href", html); self.assertIn("&lt;a href", html)

    @patch("graph.send_mail", return_value=(True, None))
    def test_a_password_change_kills_outstanding_reset_links(self, mail):
        # test report SEC-3: an older reset link outlived the password it was meant to replace
        import re
        self._mail_on()
        pm = self._make_user("pm", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email = 'pm@odin.example' WHERE id = ?", (pm,)); db.commit()
        anon = app_module.app.test_client()
        h = {"X-CSRF-Token": anon.get("/api/session").get_json()["csrf"], "Accept": "application/json"}
        tokens = []
        for _ in range(2):
            anon.post("/auth/reset", data={"email": "pm@odin.example"}, headers=h)
            tokens.append(re.search(r"/auth/reset/([A-Za-z0-9_-]+)", mail.call_args.args[2]).group(1))
        self.assertEqual(anon.post(f"/auth/reset/{tokens[1]}", data={"new_password": "Granite-Harbour-Lantern-7"}, headers=h).get_json()["location"], "/login")
        r = anon.post(f"/auth/reset/{tokens[0]}", data={"new_password": "Attacker-Harbour-Lantern-1"}, headers=h).get_json()
        self.assertIn("invalid or has expired", " ".join(r["messages"]))
        c, _ = self._api_client("pm", "Granite-Harbour-Lantern-7")
        self.assertEqual(c.get("/api/session").get_json()["user"]["name"], "pm")

    def test_changing_the_email_takes_the_password(self):
        # test report SEC-5: reset links go to this address
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        self.assertTrue(c.get("/api/account").get_json()["has_password"])
        r = c.post("/account/email", data={"email": "thief@evil.example"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Enter your current password to change your email"])
        r = c.post("/account/email", data={"email": "admin@odin.example", "password": "changeme"}, headers=h).get_json()
        self.assertEqual(r["messages"], ["Email updated"])

    # ---- production review, 30 Sep 2026 ---------------------------------------

    def test_partners_see_only_their_projects_and_only_what_is_meant_for_them(self):
        self.new_project(name="Mine", client="Globex")
        self.new_project(name="Theirs", client="Initech", target_end_date="2020-01-01")
        self.client.post("/projects/1/note", data={"note": "internal: margin is thin"})
        self.client.post("/projects/2/note", data={"note": "other customer's secret"})
        self._invite(1, "ann@globex.example", "Customer", "Ann")
        ann = self._external_client("ann@globex.example")
        board = ann.get("/api/board").get_json()
        self.assertNotIn("secret", str(board)); self.assertNotIn("margin", str(board))
        self.assertEqual(ann.get("/api/alerts").status_code, 403)          # alerts are internal (R6)
        self.assertNotIn("margin", str(ann.get("/api/projects/1").get_json()["notes"]))
        self.assertNotIn("margin", str(ann.get("/api/projects/1/flow").get_json()["recent_notes"]))
        plan = ann.get("/api/projects/1/plan").get_json()
        self.assertEqual((plan["health"]["reasons"], plan["changes"], plan["baseline_at"]), ([], [], None)); self.assertNotIn("slip_days", plan["stages"][0])
        self.assertEqual(ann.get("/api/dashboard").status_code, 403)
        c, _ = self._api_client()
        self.assertIn("margin", str(c.get("/api/projects/1").get_json()["notes"]))   # staff still see everything

    def test_sign_in_redirects_stay_on_this_site(self):
        from routes.auth import is_local_path
        for bad in ("//evil.com", "/\\evil.com", "/\t/evil.com", "https://evil.com", "/ok\\x", ""):
            self.assertFalse(is_local_path(bad), bad)
        self.assertTrue(is_local_path("/projects/1/signoff?v=2"))

    def test_undo_honours_the_window_and_the_permission(self):
        self.new_project(name="P", client="C")
        self.client.post("/projects/1/documents", data={"category": "Deliverable", "file": (io.BytesIO(b"%PDF-1.4 d"), "d.pdf")}, content_type="multipart/form-data")
        with self.raw_db() as db:
            doc = db.execute("SELECT id FROM documents WHERE filename='d.pdf'").fetchone()[0]
        self.client.post(f"/projects/1/documents/{doc}/delete")
        self._make_user("mem", "Member")
        m, mcsrf = self._api_client("mem", STRONG_PASSWORD)
        self.assertEqual(m.post(f"/undo/document/{doc}", headers={"X-CSRF-Token": mcsrf}).status_code, 403)   # not theirs to manage
        with self.raw_db() as db:
            db.execute("UPDATE documents SET deleted_at = '2000-01-01T00:00:00' WHERE id = ?", (doc,)); db.commit()
        self.client.post(f"/undo/document/{doc}")
        with self.raw_db() as db:
            self.assertIsNotNone(db.execute("SELECT deleted_at FROM documents WHERE id = ?", (doc,)).fetchone()[0])   # too late

    def test_role_change_takes_effect_at_once(self):
        uid = self._make_user("dem", "Member")
        c, csrf = self._api_client("dem", STRONG_PASSWORD)
        self.assertEqual(c.get("/api/session").get_json()["user"]["role"], "Member")
        self.client.post(f"/users/{uid}/role", data={"role": "Viewer"})
        self.assertIsNone(c.get("/api/session").get_json()["user"])   # signed out; next sign-in carries the new role

    def test_only_external_accounts_sign_and_addresses_cannot_be_claimed(self):
        self.new_project(name="P", client="C")
        colleague = self._make_user("col", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email = 'col@corp.example' WHERE id = ?", (colleague,)); db.commit()
        self.client.post("/projects/1/participants/invite", data={"email": "col@corp.example", "name": "Col", "role": "Customer"})
        c, _ = self._api_client()
        self.assertEqual(c.get("/api/projects/1/signoff").get_json()["candidates"]["signers"], [])   # a staff "Customer" cannot sign
        self._invite(1, "ann@globex.example", "Customer", "Ann")
        c2, csrf = self._api_client("col", STRONG_PASSWORD)
        r = c2.post("/account/email", data={"email": "ANN@globex.example", "password": STRONG_PASSWORD}, headers={"X-CSRF-Token": csrf, "Accept": "application/json"}).get_json()
        self.assertIn("another account", " ".join(r["messages"]))
        ann = self._external_client("ann@globex.example")
        acsrf = ann.get("/api/session").get_json()["csrf"]
        r = ann.post("/account/email", data={"email": "new@globex.example"}, headers={"X-CSRF-Token": acsrf, "Accept": "application/json"}).get_json()
        self.assertIn("how you sign in", " ".join(r["messages"]))

    def test_csv_exports_defuse_formulas(self):
        from security import safe_csv_writer
        out = io.StringIO()
        safe_csv_writer(out).writerow(["=HYPERLINK(1)", "+1", "-2", "@x", "fine", 3])
        self.assertEqual(out.getvalue().strip(), "'=HYPERLINK(1),'+1,'-2,'@x,fine,3")

    def test_an_empty_database_never_takes_the_uploads_with_it(self):
        folder = os.path.join(db_module.UPLOAD_DIR, "7")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "contract.pdf"), "wb") as fh:
            fh.write(b"%PDF-1.4 keep me")
        app_module.init_db()
        self.assertTrue(os.path.exists(os.path.join(folder, "contract.pdf")))

    def test_the_signed_paper_copy_cannot_be_deleted(self):
        c, h, ann, _ = self._signoff_setup()
        c.post("/api/projects/1/signoff", json={"summary": "Done.", "signer_id": ann, "counter_id": 1, "delivered": ["All"]}, headers=h)
        c.post("/api/projects/1/signoff/1/upload", data={"signer_name": "Ann", "signed_on": __import__("policies").local_today(sqlite3.connect(db_module.DB_PATH)).isoformat(),
                                                         "file": (io.BytesIO(b"%PDF-1.4 s"), "signed.pdf")},
               headers=h, content_type="multipart/form-data")
        with self.raw_db() as db:
            doc = db.execute("SELECT document_id FROM signoffs").fetchone()[0]
        self.client.post(f"/projects/1/documents/{doc}/delete")
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT deleted_at FROM documents WHERE id = ?", (doc,)).fetchone()[0])
        self.assertEqual(c.post("/api/projects/1/signoff/1/upload", data={"signer_name": "Ann", "signed_on": "2026-02-30", "file": (io.BytesIO(b"%PDF-1.4 s"), "s.pdf")},
                                headers=h, content_type="multipart/form-data").status_code, 400)

    def test_new_staff_set_their_own_password_and_the_forced_screen_loads(self):
        uid = self._make_user("newbie", "Member")
        with self.raw_db() as db:
            db.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (uid,)); db.commit()   # as the Users page leaves it
        c, _ = self._api_client("newbie", STRONG_PASSWORD)
        self.assertEqual(c.get("/api/account").status_code, 200)          # the Account page's data
        self.assertEqual(c.get("/api/notifications").status_code, 200)    # the header bell
        self.assertEqual(c.get("/api/projects").status_code, 403)         # everything else waits for the new password

    def test_admin_created_users_must_change_their_password(self):
        with patch.object(CSRFTestClient, "post", lambda self, *a, **k: FlaskClient.post(self, *a, **k)):   # no convenience clearing here
            csrf = self.client.get("/api/session").get_json()["csrf"]
            self.client.post("/users", data={"username": "fresh", "name": "Fresh", "password": STRONG_PASSWORD, "role": "Member", "_csrf": csrf})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT must_change_password FROM users WHERE username = 'fresh'").fetchone()[0], 1)

    def test_bad_dates_are_refused(self):
        r = self.new_project(name="Bad", client="C", target_end_date="30/09/2026")
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM projects WHERE name='Bad'").fetchone())

    def test_guessing_one_account_from_many_addresses_is_paused(self):
        self._make_user("target", "Member")
        with self.raw_db() as db:
            for i in range(20):
                db.execute("INSERT INTO login_attempts (username, ip_address, attempted_at, success) VALUES ('target', ?, ?, 0)",
                           (f"10.0.0.{i}", datetime.utcnow().isoformat()))
            db.commit()
        c = app_module.app.test_client()
        csrf = c.get("/api/session").get_json()["csrf"]
        r = c.post("/api/login", json={"username": "target", "password": "Wrong-Horse-99"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 429)      # a wrong password hears the account is paused
        r = c.post("/api/login", json={"username": "target", "password": STRONG_PASSWORD}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 200)      # the right one still works: failing on purpose cannot lock anyone out (S4)

    def test_alerts_are_recorded_by_the_scheduler(self):
        self.new_project(name="Late", client="C", target_end_date="2020-01-01")
        import scheduler
        scheduler.sync_alerts()
        with self.raw_db() as db:
            self.assertTrue(db.execute("SELECT 1 FROM alerts WHERE project_id = 1 AND resolved = 0").fetchone())

    def test_active_minutes_last_seen_and_who_may_see_them(self):
        pm = self._make_user("pmx", "Member"); con_id = self._make_user("conx", "Contributor")
        c, csrf = self._api_client("pmx", STRONG_PASSWORD)
        h = {"X-CSRF-Token": csrf}
        self.assertTrue(c.post("/api/activity", headers=h).get_json()["counted"])
        self.assertFalse(c.post("/api/activity", headers=h).get_json()["counted"])   # under 50 s: not another minute
        with self.raw_db() as db:
            db.execute("UPDATE users SET last_ping_at = '2000-01-01T00:00:00' WHERE id = ?", (pm,)); db.commit()
        self.assertTrue(c.post("/api/activity", headers=h).get_json()["counted"])
        mine = c.get("/api/account").get_json()["activity"]
        self.assertEqual((mine["today"], mine["week"], len(mine["days"])), (2, 2, 30)); self.assertIsNotNone(mine["last_seen_at"])
        admin, _ = self._api_client()
        self.assertEqual(admin.get(f"/api/people/{pm}").get_json()["activity"]["today"], 2)   # an admin sees it
        cc, _ = self._api_client("conx", STRONG_PASSWORD)
        self.assertNotIn("activity", cc.get(f"/api/people/{pm}").get_json())               # a contributor does not
        self.assertIn("activity", cc.get(f"/api/people/{con_id}").get_json())              # but sees their own
        self.assertNotEqual(app_module.app.test_client().post("/api/activity").status_code, 200)   # no session: refused

    def test_signup_link_pending_approval_and_the_project(self):
        self.new_project(name="Rollout", client="C")
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf}
        self.assertEqual(c.post("/api/signup-links", json={"label": "x", "role": "Admin"}, headers=h).status_code, 400)
        r = c.post("/api/signup-links", json={"label": "Omar - engineer", "role": "Contributor", "project_id": 1, "project_role": "Coordinator", "days": 7, "max_uses": 1}, headers=h).get_json()
        token = r["link"].rsplit("/join/", 1)[1]
        self.assertEqual(c.get("/api/signup-links").get_json()["links"][0]["state"], "open")
        anon = app_module.app.test_client()
        acsrf = anon.get("/api/session").get_json()["csrf"]
        ah = {"X-CSRF-Token": acsrf}
        info = anon.get(f"/api/join/{token}").get_json()
        self.assertEqual((info["role"], info["project"], info["project_role"]), ("Contributor", "Rollout", "Coordinator"))
        body = {"name": "Omar Haddad", "username": "omar", "email": "omar@corp.example", "password": "short", "notify_via": "teams"}
        self.assertIn("12 characters", anon.post(f"/api/join/{token}", json=body, headers=ah).get_json()["error"])
        body["password"] = STRONG_PASSWORD
        with patch("services.signup.policy", side_effect=lambda k, *a: ["protect24x7.com"] if k == "signup_domains" else __import__("policies").policy(k, *a)):
            self.assertIn("domain", anon.post(f"/api/join/{token}", json=body, headers=ah).get_json()["error"])
        self.assertEqual(anon.post(f"/api/join/{token}", json=body, headers=ah).status_code, 200)
        self.assertEqual(anon.get(f"/api/join/{token}").status_code, 404)                    # one use: spent
        with self.raw_db() as db:
            u = db.execute("SELECT * FROM users WHERE username = 'omar'").fetchone()
            self.assertEqual((u["pending"], u["active"], u["role"], u["notify_via"]), (1, 0, "Contributor", "email"))   # the Email/Teams choice is gone
            self.assertTrue(db.execute("SELECT 1 FROM notifications WHERE user_id = 1 AND kind = 'access'").fetchone())   # the admin hears
        # before approval: told to wait (only with the right password)
        o = app_module.app.test_client(); ocsrf = o.get("/api/session").get_json()["csrf"]
        self.assertIn("waiting for an admin", o.post("/api/login", json={"username": "omar", "password": STRONG_PASSWORD}, headers={"X-CSRF-Token": ocsrf}).get_json()["error"])
        pending = [x for x in c.get("/api/users").get_json()["users"] if x["username"] == "omar"][0]
        self.assertEqual((pending["signup_label"], pending["signup_project"]), ("Omar - engineer", "Rollout"))
        self.client.post(f"/users/{u['id']}/approve", data={"role": "Contributor"})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT role FROM project_participants WHERE project_id = 1 AND user_id = ?", (u["id"],)).fetchone()[0], "Coordinator")
        o2, _ = self._api_client("omar", STRONG_PASSWORD)
        self.assertEqual(o2.get("/api/session").get_json()["user"]["name"], "Omar Haddad")
        # a revoked link is dead; the channel can be changed on the account page
        r = c.post("/api/signup-links", json={"label": "spare", "role": "Viewer"}, headers=h).get_json()
        lid = c.get("/api/signup-links").get_json()["links"][0]["id"]
        c.post(f"/api/signup-links/{lid}/revoke", headers=h)
        self.assertEqual(anon.get(f"/api/join/{r['link'].rsplit('/join/', 1)[1]}").status_code, 404)
        self.assertEqual(app_module.app.test_client().get("/api/signup-links").status_code, 401)   # admins only

    def _set_policy(self, **values):
        with self.raw_db() as db:
            for k, v in values.items():
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (f"policy.{k}", v))
            db.commit()

    def test_admin_controls_time_tracking_and_sign_up(self):
        pm = self._make_user("pmy", "Member"); con = self._make_user("cony", "Contributor")
        c, csrf = self._api_client("pmy", STRONG_PASSWORD)
        h = {"X-CSRF-Token": csrf}
        self.assertEqual(c.get("/api/session").get_json()["user"]["prefs"]["activity_idle_minutes"], 5)
        # who sees other people's time follows the policy; everyone keeps their own
        self._set_policy(activity_roles="Admin,Contributor")
        cc, _ = self._api_client("cony", STRONG_PASSWORD)
        self.assertIn("activity", cc.get(f"/api/people/{pm}").get_json())
        self.assertNotIn("activity", c.get(f"/api/people/{con}").get_json())
        self.assertEqual(c.get("/api/account").get_json()["activity_viewers"], ["Admin", "Contributor"])
        # switched off: nothing counted, no panels, the ping hook is told to stop, last seen is the sign-in
        self._set_policy(activity_tracking="0")
        self.assertFalse(c.post("/api/activity", headers=h).get_json()["counted"])
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM user_activity WHERE user_id = ?", (pm,)).fetchone())
        self.assertIsNone(c.get("/api/account").get_json()["activity"])
        admin, ah = self._api_client()
        self.assertNotIn("activity", admin.get(f"/api/people/{pm}").get_json())
        self.assertEqual(c.get("/api/session").get_json()["user"]["prefs"]["activity_idle_minutes"], 0)
        # sign-up off: no new links, open ones stop working, and come back when it is on again
        hh = {"X-CSRF-Token": ah}
        link = admin.post("/api/signup-links", json={"label": "a", "role": "Viewer"}, headers=hh).get_json()["link"]
        admin.post("/api/signup-links", json={"label": "b", "role": "Viewer"}, headers=hh)
        token = link.rsplit("/join/", 1)[1]
        self._set_policy(signup_enabled="0")
        anon = app_module.app.test_client()
        r = anon.get(f"/api/join/{token}")
        self.assertEqual(r.status_code, 404); self.assertIn("closed", r.get_json()["error"])
        self.assertEqual(admin.post("/api/signup-links", json={"label": "c", "role": "Viewer"}, headers=hh).status_code, 400)
        self.assertFalse(admin.get("/api/signup-links").get_json()["enabled"])
        self._set_policy(signup_enabled="1")
        self.assertEqual(anon.get(f"/api/join/{token}").status_code, 200)
        # revoke every open link at once (audited)
        self.assertEqual(admin.post("/api/signup-links/revoke-all", headers=hh).get_json()["revoked"], 2)
        self.assertEqual(anon.get(f"/api/join/{token}").status_code, 404)
        with self.raw_db() as db:
            self.assertTrue(db.execute("SELECT 1 FROM audit_logs WHERE action = 'signup_link_revoke' AND details LIKE '2 revoked%'").fetchone())

    def _png(self, w=4, h=2):
        import struct
        import zlib
        chunk = lambda k, d: struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d) & 0xffffffff)   # noqa: E731
        rows = b"".join(b"\x00" + bytes([200, 30, 40, 255] * w) for _ in range(h))
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")

    def test_document_templates_brand_sections_texts_and_freezing(self):
        c, h, ann, _ = self._signoff_setup()
        hj = {"X-CSRF-Token": h["X-CSRF-Token"]}
        # a logo: PNG accepted, anything else refused
        bad = c.post("/api/doc-templates/logo", data={"file": (io.BytesIO(b"GIF89a..."), "x.gif")}, headers=hj, content_type="multipart/form-data")
        self.assertEqual(bad.status_code, 400)
        logo = c.post("/api/doc-templates/logo", data={"file": (io.BytesIO(self._png()), "logo.png")}, headers=hj, content_type="multipart/form-data").get_json()["name"]
        self.assertEqual(c.get(f"/api/doc-templates/logo/{logo}").status_code, 200)
        cfg = {"title": "Acceptance certificate", "accent": "teal", "logo": logo, "co_logo": logo, "company_line": "Protect24x7 · Dubai",
               "footer": "Confidential", "sections": [{"key": "scope", "on": True}, {"key": "summary", "on": False}],
               "texts": {"intro": "Prepared for {client} on {date}.", "statement": "{client} accepts {project} as complete.", "terms": "Warranty: 12 months", "closing": "Thank you."}}
        self.assertIn("accent", c.post("/api/doc-templates", json={"kind": "signoff", "name": "X", "config": {**cfg, "accent": "#123"}}, headers=h).get_json()["error"])
        tid = c.post("/api/doc-templates", json={"kind": "signoff", "name": "Customer certificate", "config": cfg}, headers=h).get_json()["id"]
        t = c.get("/api/doc-templates").get_json()["templates"][0]
        self.assertTrue(t["is_default"])                                                    # the first of its kind is the default
        self.assertEqual([x["key"] for x in t["config"]["sections"]][:2], ["scope", "summary"])   # the order kept; the rest appended, on
        self.assertEqual(len(t["config"]["sections"]), 5)
        # the preview renders it
        pv = c.post("/api/doc-templates/preview.pdf", json={"kind": "signoff", "config": cfg}, headers=h)
        self.assertTrue(pv.data.startswith(b"%PDF-1.4")); self.assertIn(b"/Im1", pv.data); self.assertIn(b"(Acceptance certificate)", pv.data)
        self.assertNotIn(b"(Summary)", pv.data)                                              # switched off
        # a sign-off sent with it freezes the template and fills its texts
        d = c.get("/api/projects/1/signoff").get_json()
        self.assertEqual(d["draft"]["terms"], ["Warranty: 12 months"]); self.assertEqual(d["draft"]["statement"], "{client} accepts {project} as complete.")
        c.post("/api/projects/1/signoff", json={"summary": "Done.", "signer_id": ann, "counter_id": 1, "delivered": ["All"], "terms": d["draft"]["terms"], "template_id": tid}, headers=h)
        v = c.get("/api/projects/1/signoff").get_json()["current"]
        self.assertEqual(v["content"]["statement"], "Globex accepts Close me as complete.")
        self.assertTrue(v["content"]["intro"].startswith("Prepared for Globex on ")); self.assertEqual(v["content"]["template"]["accent"], "teal")
        # editing the template later does not touch the issued version
        c.put(f"/api/doc-templates/{tid}", json={"kind": "signoff", "name": "Customer certificate", "config": {**cfg, "title": "Changed"}}, headers=h)
        self.assertIn(b"(Acceptance certificate)", c.get("/projects/1/signoff.pdf").data)
        self.assertTrue(c.get("/api/projects/1/signoff").get_json()["current"]["intact"])
        # the other kinds preview too; a writer lists the choices, a member cannot edit
        self.assertTrue(c.post("/api/doc-templates/preview.pdf", json={"kind": "rollout", "config": {"sections": [{"key": "timeline", "on": False}]}}, headers=h).data.startswith(b"%PDF"))
        self.assertTrue(c.post("/api/doc-templates/preview.pdf", json={"kind": "portfolio", "config": {}}, headers=h).data.startswith(b"%PDF"))
        rid = c.post("/api/doc-templates", json={"kind": "rollout", "name": "Short report", "config": {"sections": [{"key": "raid", "on": False}], "texts": {"closing": "Ends here."}}}, headers=h).get_json()["id"]
        self.assertEqual([x["name"] for x in c.get("/api/doc-templates/choices?kind=rollout").get_json()["choices"]], ["Short report"])
        c.post("/api/projects/1/rollout-report", json={"summary": "Fine.", "template_id": rid}, headers=h)
        with self.raw_db() as db:
            snap = json.loads(db.execute("SELECT data FROM project_reports WHERE kind='snapshot'").fetchone()[0])
        self.assertEqual(snap["template"]["texts"]["closing"], "Ends here.")
        self.assertIn(b"(Ends here.)", c.get("/projects/1/report.pdf?v=1").data)
        self._make_user("mem", "Member")
        m, mcsrf = self._api_client("mem", STRONG_PASSWORD)
        self.assertEqual(m.post("/api/doc-templates", json={"kind": "rollout", "name": "x"}, headers={"X-CSRF-Token": mcsrf}).status_code, 403)
        self.assertEqual(m.get("/api/doc-templates/choices?kind=signoff").status_code, 200)

    def test_home_page_is_the_dashboard_unless_the_user_picks_the_flow(self):
        self.assertTrue(self.client.get("/").headers["Location"].endswith("/dashboard"))
        c, _ = self._api_client()
        self.assertEqual(c.get("/api/session").get_json()["user"]["home"], "dashboard")
        self.client.post("/account/home", data={"home": "elsewhere"})
        self.assertIn("Pick a home page", flashed(self.client))
        self.client.post("/account/home", data={"home": "board"})
        self.assertTrue(self.client.get("/").headers["Location"].endswith("/board"))
        self.assertEqual(c.get("/api/session").get_json()["user"]["home"], "board")
        self.assertEqual(c.get("/api/account").get_json()["home"], "board")
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'change_own_home'").fetchone()[0], 1)

    def test_api_project_flow_gives_stage_timeline_tasks_and_eta(self):
        self.new_project(name="F", client="C", target_end_date="2099-01-01")
        with self.raw_db() as db:
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.client.post("/api/projects/1/stage", json={"stage": stages[1], "note": "scoped"})
        self.client.post("/projects/1/tasks", data={"title": "Open one"})
        self.client.post("/projects/1/tasks", data={"title": "Done one"})
        self.client.post("/projects/1/tasks/2/toggle")
        c, _ = self._api_client()
        d = c.get("/api/projects/1/flow").get_json()
        self.assertEqual(d["stage"], stages[1]); self.assertEqual(d["next_stage"], stages[2])
        self.assertEqual([s["status"] for s in d["stages"]][:3], ["done", "current", "next"])
        self.assertIsNotNone(d["stages"][0]["days"]); self.assertIsNotNone(d["stages"][1]["entered_at"])
        # the current stage's days follow the SLA clock, not the note history
        with self.raw_db() as db:
            db.execute("UPDATE projects SET stage_entered_at = datetime('now', '-9 days') WHERE id = 1"); db.commit()
        d = c.get("/api/projects/1/flow").get_json()
        # in working days, as the Flow's row counts it (nine calendar days hold at least five working ones)
        self.assertGreaterEqual(d["stages"][1]["days"], 5)
        self.assertAlmostEqual(d["stages"][1]["days"], c.get("/api/flow").get_json()["rows"][0]["days_in_stage"], delta=0.1)
        self.assertEqual([t["done"] for t in d["tasks"]], [False, True])
        self.assertGreater(d["days_left"], 20000)
        self.assertEqual(c.get("/api/projects/999/flow").status_code, 404)

    # ---- audit fixes: roles, sessions, evidence, operations ----------------

    def _make_user(self, username, role, password=STRONG_PASSWORD):
        self.client.post("/users", data={"username": username, "name": username, "password": password, "role": role})
        with self.raw_db() as db:
            return db.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()["id"]

    def test_contributor_creates_and_comments_but_never_moves_a_stage(self):
        self._make_user("sales", "Contributor")
        c = app_module.app.test_client(); c.post("/login", data={"username": "sales", "password": STRONG_PASSWORD})
        c.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 x"), "po.pdf"), "name": "S", "client": "C", "owner_id": "1"})   # names a manager who can move stages
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.assertEqual(c.post("/projects/1/note", data={"note": "hi"}).status_code, 302)
        self.assertEqual(c.post("/api/projects/1/stage", json={"stage": stages[-1]}).status_code, 403)
        self.assertEqual(c.post("/projects/1/delete").status_code, 403)

    def test_admin_cannot_strip_its_own_view_rights(self):
        self.client.post("/settings/rbac", data={"manage_settings::Admin": "on", "matrix": "full", "confirm": "1"})   # everything else unticked
        self.assertEqual(self.client.get("/projects").status_code, 200)
        self.assertEqual(self.client.get("/board").status_code, 200)

    def test_deactivating_a_user_ends_their_live_session(self):
        uid = self._make_user("temp", "Member")
        c = app_module.app.test_client(); c.post("/login", data={"username": "temp", "password": STRONG_PASSWORD})
        self.assertEqual(c.get("/board").status_code, 200)
        self.client.post(f"/users/{uid}/active", data={"active": "0"})
        self.assertEqual(c.get("/board").status_code, 302)                # dead, not just next-login-dead

    def test_session_has_an_absolute_lifetime(self):
        with self.client.session_transaction() as sess:
            sess["login_at"] = "2020-01-01T00:00:00"
        resp = self.client.get("/board")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

    def test_users_page_and_export_carry_access_review_evidence(self):
        self._make_user("newbie", "Viewer")
        users = {u["username"]: u for u in self.client.get("/api/users").get_json()["users"]}
        self.assertIsNotNone(users["admin"]["last_login_at"]); self.assertIsNotNone(users["newbie"]["created_at"])
        resp = self.client.get("/users/export.csv")
        self.assertEqual(resp.status_code, 200)
        body = resp.data.decode()
        self.assertIn("last_login_at", body.splitlines()[0])
        self.assertIn("newbie", body)
        with self.raw_db() as db:
            self.assertIsNotNone(db.execute("SELECT last_login_at FROM users WHERE username='admin'").fetchone()[0])
            self.assertIsNotNone(db.execute("SELECT created_at FROM users WHERE username='newbie'").fetchone()[0])

    def test_backups_restore_test_copy_prune_and_record(self):
        import backup, zipfile
        self.new_project(name="B", client="C")     # its PO document must be inside and found by the restore test
        share = tempfile.mkdtemp()
        with self.raw_db() as db:
            for k, v in (("dest_share", "1"), ("share_path", share)):
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (f"policy.{k}", v))
            db.commit()
        with patch.object(db_module, "DATA_DIR", tempfile.mkdtemp()):
            ok, message = backup.run_backup(trigger="test")
            self.assertTrue(ok, message)
            local = [f for f in os.listdir(os.path.join(db_module.DATA_DIR, "backups")) if f.endswith(".zip")]
            self.assertEqual(len(local), 1)
            self.assertEqual(os.listdir(share), local)                       # copied to the share
            archive = os.path.join(db_module.DATA_DIR, "backups", local[0])
            self.assertIn("manifest.json", zipfile.ZipFile(archive).namelist())
            # a damaged archive fails its restore test
            broken = os.path.join(db_module.DATA_DIR, "broken.zip")
            with open(broken, "wb") as fh:
                fh.write(b"not a zip")
            self.assertFalse(backup.restore_test(broken)[0])
        with self.raw_db() as db:
            run = db.execute("SELECT ok, restore_ok, restore_detail, destinations, trigger FROM backup_runs").fetchone()
        self.assertEqual((run[0], run[1], run[4]), (1, 1, "test"))
        self.assertIn("all 1 documents present", run[2]); self.assertIn("network share", run[3])
        # an unmounted share fails the run, and says why
        with self.raw_db() as db:
            db.execute("UPDATE settings SET value = '/no/such/mount' WHERE key = 'policy.share_path'"); db.commit()
        with patch.object(db_module, "DATA_DIR", tempfile.mkdtemp()):
            ok, message = backup.run_backup()
        self.assertFalse(ok); self.assertIn("/no/such/mount is not mounted", message)
        # the history reaches the Backups page
        c, _ = self._api_client()
        runs = c.get("/api/settings?section=backups").get_json()["backups"]["runs"]
        self.assertEqual([r["ok"] for r in runs], [False, True])

    def test_a_failing_backup_destination_is_its_own_failure_and_runs_do_not_overlap(self):
        # test report OPS-5, OPS-9, OPS-2
        import backup, fcntl
        share = tempfile.mkdtemp()
        with self.raw_db() as db:
            for k, v in (("dest_share", "1"), ("share_path", share), ("dest_onedrive", "1")):
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (f"policy.{k}", v))
            db.commit()
        with patch.object(db_module, "DATA_DIR", tempfile.mkdtemp()), patch("backup._copy_graph", side_effect=RuntimeError("token expired")):
            ok, message = backup.run_backup()
            self.assertFalse(ok); self.assertIn("OneDrive failed: token expired", message)
            self.assertEqual(len([f for f in os.listdir(share) if f.endswith(".zip")]), 1)   # the share still got its copy
            with self.raw_db() as db:
                self.assertIsNotNone(db.execute("SELECT size_bytes FROM backup_runs ORDER BY id DESC").fetchone()[0])   # the local copy is recorded
            # the updater's backup stays on this server
            ok, message = backup.run_backup(local_only=True)
            self.assertTrue(ok, message); self.assertEqual(message, "local")
            # one run at a time
            with open(os.path.join(db_module.DATA_DIR, "backups", ".lock"), "w") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                self.assertEqual(backup.run_backup(), (False, "another backup is running; try again in a minute"))

    def test_weekly_report_goes_to_chosen_roles_with_pdfs_and_a_teams_summary(self):
        from services import weekly_report
        self.new_project(name="Late one", client="Acme", target_end_date="2020-01-01")
        pm1 = self._make_user("pm1", "Member"); self._make_user("vw", "Viewer")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email = username || '@corp.example'")
            db.execute("INSERT INTO project_reports (project_id, version, body, created_by, created_at) VALUES (1, 2, '# Summary\n- all good', 'admin', '2026-09-20T10:00:00')")
            for k, v in (("report_roles", "Admin,Member"), ("report_emails", "ceo@corp.example"), ("report_attach", "1"),
                         ("report_teams", "1"), ("teams_webhook_url", "https://hook.example/x")):
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (f"policy.{k}", v))
            db.commit()
        with app_module.app.test_request_context():
            self.assertEqual(weekly_report.recipients(), ["admin@corp.example", "ceo@corp.example", "pm1@corp.example"])
            with patch("graph.send_mail", return_value=(True, None)) as mail, patch("graph.post_teams_webhook", return_value=(True, None)) as hook:
                sent, failed, message = weekly_report.send()
                self.assertFalse(mail.called)   # queued: the outbox sends it, and tries again when Microsoft fails
                self.assertFalse(hook.called)
                from services import outbox
                self.assertEqual(outbox.drain(), 4)
        self.assertEqual((sent, failed), (3, []))
        subject, body = mail.call_args.args[1], mail.call_args.args[2]
        self.assertTrue(subject.startswith("Odin weekly report"))
        self.assertIn("Late one", body); self.assertIn("past its target date", body)
        folio, (name, pdf, ctype) = mail.call_args.kwargs["attachments"]
        self.assertTrue(folio[0].startswith("portfolio-report-") and folio[1].startswith(b"%PDF-1.4"))
        self.assertEqual((name, ctype), ("Late-one-report-v2.pdf", "application/pdf"))
        self.assertTrue(pdf.startswith(b"%PDF-1.4") and pdf.rstrip().endswith(b"%%EOF"))
        self.assertIn("Health: 0 on track · 0 at risk · 1 off track", body)
        self.assertIn("1 overdue", hook.call_args.args[2][0])
        self.assertIn("Teams webhook", message)
        # the admin's own test copy: only to them, no Teams
        c, csrf = self._api_client()
        with patch("graph.send_mail", return_value=(True, None)) as mail, patch("graph.post_teams_webhook") as hook:
            r = c.post("/settings/reports/send-test", headers={"X-CSRF-Token": csrf, "Accept": "application/json"}).get_json()
        self.assertEqual([x.args[0] for x in mail.call_args_list], ["admin@corp.example"]); self.assertFalse(hook.called)
        self.assertIn("Test report sent", r["messages"][0])

    def test_audit_retention_archives_then_removes_and_stays_append_only(self):
        from services import retention
        import csv as _csv, sqlite3 as _sq
        with self.raw_db() as db:
            db.execute("INSERT INTO audit_logs (username, action, timestamp) VALUES ('old', 'ancient_thing', '2019-01-01T00:00:00')")
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.audit_keep', '1')"); db.commit()
        with patch.object(db_module, "DATA_DIR", tempfile.mkdtemp()):
            removed, path = retention.run_audit_retention()
            self.assertEqual(removed, 1)
            with open(path) as fh:
                self.assertEqual([r["action"] for r in _csv.DictReader(fh)], ["ancient_thing"])
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action='ancient_thing'").fetchone()[0], 0)
            self.assertIn("1 rows older than", db.execute("SELECT details FROM audit_logs WHERE action='audit_retention'").fetchone()[0])
        with self.assertRaises(_sq.DatabaseError):          # still append-only afterwards
            with self.raw_db() as db:
                db.execute("DELETE FROM audit_logs"); db.commit()
        with self.raw_db() as db:
            db.execute("UPDATE settings SET value='forever' WHERE key='policy.audit_keep'"); db.commit()
        self.assertEqual(retention.run_audit_retention(), (0, None))

    def test_api_tokens_read_only_shown_once_revocable(self):
        self.new_project(name="Tok", client="C")
        c, csrf = self._api_client()
        h = {"X-CSRF-Token": csrf, "Accept": "application/json"}
        made = c.post("/settings/api-tokens", data={"name": "Power BI", "days": "30"}, headers=h).get_json()
        raw = made["token"]
        self.assertTrue(raw.startswith("odin_"))
        self.assertNotIn(raw, " ".join(made["messages"]))   # the secret is never a toast (review P1-2)
        anon = app_module.app.test_client()
        auth = {"Authorization": f"Bearer {raw}"}
        self.assertEqual([p["name"] for p in anon.get("/api/v1/projects", headers=auth).get_json()["projects"]], ["Tok"])
        self.assertEqual(anon.get("/api/v1/projects/1", headers=auth).get_json()["project"]["stages"][0], "PO Received")
        self.assertEqual(anon.get("/api/v1/projects/1/report", headers=auth).status_code, 404)
        self.assertEqual(anon.get("/api/v1/projects", headers={"Authorization": "Bearer nope"}).status_code, 401)
        self.assertEqual(anon.get("/api/v1/projects").status_code, 401)
        self.assertEqual(anon.post("/api/v1/projects", headers=auth).status_code, 405)          # read only
        listed = c.get("/api/settings?section=api").get_json()["api_tokens"]
        self.assertEqual((listed[0]["name"], listed[0]["last_used_at"] is not None), ("Power BI", True))
        self.assertNotIn("token_hash", listed[0])
        c.post(f"/settings/api-tokens/{listed[0]['id']}/revoke", headers=h)
        self.assertEqual(anon.get("/api/v1/projects", headers=auth).status_code, 401)
        m, mcsrf = self._api_client(self._make_user("mem", "Member") and "mem", STRONG_PASSWORD)
        self.assertEqual(m.post("/settings/api-tokens", data={"name": "x", "days": "30"}, headers={"X-CSRF-Token": mcsrf}).status_code, 403)

    def test_teams_webhook_carries_project_events(self):
        c, csrf = self._api_client()
        self.new_project(name="Hooked", client="C")
        with self.raw_db() as db:
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.teams_webhook_url', 'https://hook.example/x')")
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.notify_teams_enabled', '1')"); db.commit()
        with patch("graph.send_teams_message", return_value=(True, None)), patch("graph.post_teams_webhook", return_value=(True, None)) as hook:
            c.post("/api/projects/1/stage", json={"stage": "Scoping"}, headers={"X-CSRF-Token": csrf})
            drain_outbox()
        self.assertIn("Stage changed", hook.call_args.args[1]); self.assertTrue(hook.call_args.args[3].endswith("/projects/1"))

    def test_retention_keeps_daily_weekly_and_monthly_copies(self):
        import backup
        from datetime import datetime as _dt
        names = [f"odin-backup-{(_dt(2026, 9, 28) - timedelta(days=d)).strftime('%Y%m%d')}-020000.zip" for d in range(120)] + ["notes.txt"]
        keep = backup.retention_keep(names, 7, 4, 3)
        days = sorted(n[12:20] for n in keep if n.startswith("odin"))
        self.assertIn("notes.txt", keep)                                     # never touches other files
        self.assertEqual(days[-7:], [f"202609{d}" for d in range(22, 29)])   # the last 7 days
        self.assertIn("20260731", days); self.assertIn("20260831", days)     # month-ends kept
        self.assertEqual(len(keep) - 1, len(set(days)))
        self.assertLess(len(days), 14)
        self.assertEqual(backup.retention_keep(names[:1], 1, 0, 0), {names[0]})

    def test_scheduler_runs_each_job_once_a_day_on_its_days_after_its_time(self):
        import scheduler
        from datetime import datetime as _dt
        times = {"digest_time": "08:00", "backup_time": "02:00", "report_time": "09:00"}
        days = {"working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"], "backup_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "report_days": ["Mon"]}
        mon_0730, sat_0900 = _dt(2026, 9, 28, 7, 30), _dt(2026, 10, 3, 9, 0)
        self.assertEqual(scheduler.due_jobs(mon_0730, {}, times, days), ["backup", "housekeeping"])      # housekeeping: nightly 03:30
        self.assertEqual(scheduler.due_jobs(mon_0730.replace(hour=9), {}, times, days), ["digest", "backup", "report", "housekeeping"])
        done = {j: "2026-09-28" for j in ("digest", "backup", "housekeeping")}
        self.assertEqual(scheduler.due_jobs(mon_0730.replace(hour=9), done, times, days), ["report"])
        # a time zone moved west makes "today" yesterday: what ran on the later date is not run again (OPS-17)
        later = {j: (mon_0730.date() + timedelta(days=1)).isoformat() for j in ("digest", "backup", "report", "housekeeping")}
        self.assertEqual(scheduler.due_jobs(mon_0730.replace(hour=9), later, times, days), [])
        self.assertEqual(scheduler.due_jobs(sat_0900, {}, times, days), ["backup", "housekeeping"])       # no digest or report on a Saturday
        self.assertEqual(scheduler.next_run(mon_0730, "02:00", ["Wed"]).strftime("%a %H:%M"), "Wed 02:00")
        # one pass: heartbeat written, the job marked done for the day even if it fails
        with patch("backup.run_backup", return_value=(True, "ok")) as run, patch("send_daily_alerts.main"), \
             patch("services.retention.run_audit_retention", return_value=(0, None)):
            with self.raw_db() as db:
                db.execute("INSERT INTO settings (key, value) VALUES ('policy.backup_time', '00:00')"); db.commit()
            ran = scheduler.run_due()
            self.assertIn("backup", ran); self.assertEqual(run.call_count, 1)
            self.assertNotIn("backup", scheduler.run_due())
        c, _ = self._api_client()
        self.assertTrue(c.get("/api/settings?section=backups").get_json()["backups"]["scheduler_alive"])
        self.assertTrue(scheduler.healthy())                      # the container health check
        with self.raw_db() as db:
            db.execute("UPDATE settings SET value = '2020-01-01T00:00:00' WHERE key = 'scheduler.heartbeat'"); db.commit()
        self.assertFalse(scheduler.healthy())

    def test_healthz_and_robots(self):
        anon = app_module.app.test_client()
        health = anon.get("/healthz")   # ok plus a line each for the database, the scheduler's beat and the disk
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.headers["Cache-Control"], "no-store")
        text = health.get_data(as_text=True)
        self.assertTrue(text.startswith("ok\n"), text)
        for field in ("database: ", "scheduler: ", "disk: "):
            self.assertIn(field, text)
        self.assertIn(b"Disallow: /", anon.get("/robots.txt").data)

    def test_error_pages_are_branded(self):
        resp = self.client.get("/no-such-page")
        self.assertEqual(resp.status_code, 404)
        self.assertIn(b"Page not found", resp.data)
        # standalone: it must render when the app is what failed, and it follows the saved theme
        self.assertIn(b"<title>Page not found \xc2\xb7 Odin</title>", resp.data); self.assertIn(b"odin.theme", resp.data)
        self.assertNotIn(b"style.css", resp.data); self.assertIn(b"Back to Odin", resp.data)
        anon = app_module.app.test_client()
        self.assertIn(b"Sign in", anon.get("/nope").data)

    def test_long_inputs_are_refused_or_capped_server_side(self):
        self.new_project(name="N" * 5000, client="C")   # a name too long is refused, never cut without a word
        self.new_project(name="P", client="C")
        self.client.post("/projects/1/note", data={"note": "x" * 20000})
        with self.raw_db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT name FROM projects")], ["P"])
            self.assertEqual(db.execute("SELECT MAX(LENGTH(note)) FROM status_notes").fetchone()[0], 5000)

    def test_fresh_install_stages_are_a_delivery_lifecycle(self):
        with self.raw_db() as db:
            names = [r[0] for r in db.execute("SELECT name FROM stage_template_stages ORDER BY position")]
        for commercial in ("Invoiced", "Payment Pending"):
            self.assertNotIn(commercial, names)
        self.assertEqual(names[-1], "Closed")

    def test_database_runs_in_wal_mode(self):
        with self.raw_db() as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_migration_flags_an_existing_seed_admin_and_backfills_customer_tokens(self):
        """Fresh test databases never exercise the upgrade path: the admin row
        does not exist yet when migrate_db runs. A real install does, and the
        first version of this migration crashed on it."""
        self.new_project(name="Old", client="C")
        with self.raw_db() as db:
            db.execute("UPDATE users SET must_change_password = 0")
            db.execute("UPDATE projects SET customer_token = NULL")
            db.execute("ALTER TABLE users DROP COLUMN must_change_password")
            db.commit()
        app_module.init_db()          # upgrade path, admin row present
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT must_change_password FROM users WHERE username='admin'").fetchone()[0], 1)
            self.assertIsNotNone(db.execute("SELECT customer_token FROM projects WHERE id=1").fetchone()[0])

    # ---- audit fixes: perimeter, guest links, evidence trail -------------

    def _flag_admin(self):
        with self.raw_db() as db:
            db.execute("UPDATE users SET must_change_password = 1 WHERE username='admin'"); db.commit()

    def test_seed_admin_is_forced_to_change_password_before_anything_else(self):
        self._flag_admin()
        c = app_module.app.test_client()
        c.post("/login", data={"username": "admin", "password": "changeme"})
        resp = c.get("/board")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/account", resp.headers["Location"])
        self.assertEqual(c.get("/account").status_code, 200)            # the one page allowed
        c.post("/account", data={"current_password": "changeme", "new_password": STRONG_PASSWORD})
        self.assertEqual(c.get("/board").status_code, 200)              # gate lifted

    def test_admin_password_reset_forces_change_at_next_login(self):
        self.client.post("/users", data={"username": "u2", "name": "U", "password": STRONG_PASSWORD, "role": "Member"})
        with self.raw_db() as db:
            uid = db.execute("SELECT id FROM users WHERE username='u2'").fetchone()["id"]
        self.client.post(f"/users/{uid}/reset-password", data={"new_password": "Reset-By-Admin-2026"})
        c = app_module.app.test_client()
        c.post("/login", data={"username": "u2", "password": "Reset-By-Admin-2026"})
        self.assertIn("/account", c.get("/board").headers.get("Location", ""))

    def test_vendor_link_advances_exactly_one_stage_and_never_closes(self):
        from unittest.mock import patch as _patch
        self.new_project(name="V", client="C", delivery_mode="Outsourced", outsourcer_name="VendorCo")
        with self.raw_db() as db:
            tok = db.execute("SELECT access_token FROM projects WHERE id=1").fetchone()[0]
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        g = app_module.app.test_client()
        page = g.get(f"/guest/{tok}").data.decode()
        self.assertIn(f"Advance to {stages[1]}", page)
        self.assertNotIn("Closed", page.split("Update Progress")[1].split("</form>")[0])
        csrf = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
        with _patch("routes.projects.notify_event") as notify:
            g.post(f"/guest/{tok}/stage", data={"stage": stages[-1], "author": "Sam", "_csrf": csrf})
            with self.raw_db() as db:
                self.assertEqual(db.execute("SELECT stage FROM projects WHERE id=1").fetchone()[0], stages[0])
            g.post(f"/guest/{tok}/stage", data={"stage": stages[2], "author": "Sam", "_csrf": csrf})   # skipping
            with self.raw_db() as db:
                self.assertEqual(db.execute("SELECT stage FROM projects WHERE id=1").fetchone()[0], stages[0])
            g.post(f"/guest/{tok}/stage", data={"stage": stages[1], "author": "Sam", "_csrf": csrf})
            with self.raw_db() as db:
                self.assertEqual(db.execute("SELECT stage FROM projects WHERE id=1").fetchone()[0], stages[1])
                row = db.execute("SELECT username, details FROM audit_logs WHERE action='guest_stage_change'").fetchone()
            self.assertEqual(row["username"], "guest:vendor")
            self.assertIn("Sam (vendor)", row["details"])
            self.assertNotIn("VendorCo", row["details"])   # the author reaches outsiders, who never see the outsourcer
            self.assertTrue(notify.called)                               # owner hears about it

    def test_customer_link_is_view_and_comment_only(self):
        self.new_project(name="V", client="Acme", delivery_mode="Outsourced", outsourcer_name="VendorCo", po_number="PO-77")
        with self.raw_db() as db:
            vendor, customer = db.execute("SELECT access_token, customer_token FROM projects WHERE id=1").fetchone()
        g = app_module.app.test_client()
        page = g.get(f"/guest/{customer}").data.decode()
        self.assertNotIn("Advance to", page)
        self.assertIn("PO-77", page)                                     # the customer's own PO
        self.assertNotIn("PO-77", g.get(f"/guest/{vendor}").data.decode())   # not the vendor's business
        csrf = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
        with self.raw_db() as db:
            first = db.execute("SELECT stage FROM projects WHERE id=1").fetchone()[0]
        self.assertEqual(g.post(f"/guest/{customer}/stage", data={"stage": "x", "author": "Ann", "_csrf": csrf}).status_code, 403)
        g.post(f"/guest/{customer}/note", data={"note": "looks good", "author": "Ann", "_csrf": csrf})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT stage FROM projects WHERE id=1").fetchone()[0], first)
            self.assertEqual(db.execute("SELECT author FROM status_notes ORDER BY id DESC LIMIT 1").fetchone()[0], "Ann · Acme")
        # rotation kills both links
        self.client.post("/projects/1/rotate-token")
        self.assertEqual(g.get(f"/guest/{customer}").status_code, 404)
        self.assertEqual(g.get(f"/guest/{vendor}").status_code, 404)

    def test_guest_writes_require_a_name_and_are_throttled(self):
        self.new_project(name="V", client="C", delivery_mode="Outsourced", outsourcer_name="VendorCo")
        with self.raw_db() as db:
            tok = db.execute("SELECT customer_token FROM projects WHERE id=1").fetchone()[0]
        g = app_module.app.test_client()
        csrf = re.search(r'name="_csrf" value="([^"]+)"', g.get(f"/guest/{tok}").data.decode()).group(1)
        g.post(f"/guest/{tok}/note", data={"note": "anon", "_csrf": csrf})   # no author
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM status_notes WHERE note='anon'").fetchone()[0], 0)
        codes = [g.post(f"/guest/{tok}/note", data={"note": f"n{i}", "author": "A", "_csrf": csrf}).status_code for i in range(12)]
        self.assertIn(429, codes)
        self.assertEqual(codes[0], 302)

    def test_upload_contents_must_match_the_extension(self):
        self.new_project(name="U", client="C")
        for name, body, stored in [("real.pdf", b"%PDF-1.4 ok", True), ("fake.pdf", b"<html><script>", False),
                                   ("sheet.xlsx", b"PK\x03\x04", True), ("notes.txt", b"anything", True)]:
            self.client.post("/projects/1/documents", data={"category": "Deliverable", "file": (io.BytesIO(body), name)},
                             content_type="multipart/form-data")
            with self.raw_db() as db:
                n = db.execute("SELECT COUNT(*) FROM documents WHERE filename=?", (name,)).fetchone()[0]
            self.assertEqual(n == 1, stored, name)

    def test_auth_and_data_access_events_reach_the_audit_trail(self):
        c = app_module.app.test_client()
        c.post("/login", data={"username": "admin", "password": "nope"})
        c.post("/login", data={"username": "admin", "password": "changeme"})
        self.new_project(name="D", client="C")
        self.client.post("/projects/1/documents", data={"category": "Deliverable", "file": (io.BytesIO(b"%PDF-1.4 x"), "d.pdf")},
                         content_type="multipart/form-data")
        with self.raw_db() as db:
            doc = db.execute("SELECT id FROM documents WHERE project_id=1").fetchone()["id"]
        self.client.get(f"/projects/1/documents/{doc}/download")
        c.post("/logout")
        with self.raw_db() as db:
            actions = {r[0] for r in db.execute("SELECT action FROM audit_logs")}
        for a in ("login_failure", "login_success", "download_document", "upload_document", "logout", "create_project"):
            self.assertIn(a, actions)

    def test_audit_log_is_append_only(self):
        self.new_project(name="A", client="C")
        with self.raw_db() as db:
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("DELETE FROM audit_logs")
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("UPDATE audit_logs SET username='x'")

    def test_audit_log_exports_csv_with_filters(self):
        self.new_project(name="A", client="C")
        resp = self.client.get("/audit-logs/export.csv?action=create_project")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("attachment", resp.headers["Content-Disposition"])
        body = resp.data.decode()
        self.assertIn("create_project", body)
        self.assertNotIn("login_success", body)

    def test_every_state_changing_route_writes_to_the_audit_trail(self):
        """Meta-guard, like the RBAC one: a POST, PUT, PATCH or DELETE route
        with no audit call is a gap an auditor will find before we do. The view
        is parsed, so an audit_log( in a comment or a string does not count."""
        import ast
        import inspect
        import textwrap
        # The only exemptions, each with its reason. Keep this list short.
        not_audited = {
            "/api/notifications/read": "marks the caller's own inbox read: personal UI state, not an act on shared data",
            "/api/activity": "the active-minute ping is itself the record (user_activity); an audit row a minute would drown the trail",
            "/api/doc-templates/preview.pdf": "renders an unsaved template to look at; changes nothing",
            "/api/rules/dry-run": "tries an unsaved rule on the last 30 days; sends nothing, changes nothing (a POST only for its body)",
            # the Teams app's inbound address (answers, reads nothing) and browser crash reports (one log line)
            **dict.fromkeys(__import__("security").CSRF_EXEMPT, "CSRF-exempt: changes nothing (security.CSRF_EXEMPT)"),
        }
        # attempt_login audits every outcome itself; both login doors use it. The others write the row for their callers.
        auditors = {"audit_log", "attempt_login", "change_stage", "_stage_change", "_template_change", "decide_approval", "end_session"}

        def called(view):
            names = set()
            for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(view)))):
                if isinstance(node, ast.Call):
                    names.add(node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None))
            return names

        missing = []
        for rule in app_module.app.url_map.iter_rules():
            if not rule.methods & {"POST", "PUT", "PATCH", "DELETE"} or rule.endpoint == "static" or rule.rule in not_audited:
                continue
            if not called(app_module.app.view_functions[rule.endpoint]) & auditors:
                missing.append(rule.rule)
        self.assertEqual(missing, [], f"state-changing routes without an audit entry: {missing}")
        stale = [path for path in not_audited if path not in {r.rule for r in app_module.app.url_map.iter_rules()}]
        self.assertEqual(stale, [], f"exemptions for routes that no longer exist: {stale}")

    def test_nginx_passes_cloudflares_client_ip_and_hides_server(self):
        conf = open(os.path.join(os.path.dirname(app_module.__file__), "deploy", "nginx.conf")).read()
        # the published listener trusts only the TCP peer (S3); the tunnel overlay reads Cloudflare's header
        self.assertNotIn("$http_cf_connecting_ip", conf)
        self.assertIn("proxy_set_header X-Forwarded-For   $remote_addr", conf)
        overlay = open(os.path.join(os.path.dirname(app_module.__file__), "deploy", "nginx.cloudflare.conf")).read()
        self.assertIn("proxy_set_header X-Forwarded-For   $client_ip", overlay); self.assertIn("$http_cf_connecting_ip", overlay)
        self.assertIn("server_tokens off", conf)
        self.assertIn("proxy_hide_header Server", conf)

    def test_login_failure_records_the_calling_address(self):
        c = app_module.app.test_client()
        c.post("/login", data={"username": "admin", "password": "nope"}, environ_base={"REMOTE_ADDR": "203.0.113.77"})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT ip_address FROM audit_logs WHERE action='login_failure'").fetchone()[0], "203.0.113.77")

    # ---- review fixes: guards, races and data-integrity -------------------

    def _soft_delete(self, project_id):
        with self.raw_db() as db:
            db.execute("UPDATE projects SET deleted_at='2026-01-01T00:00:00' WHERE id=?", (project_id,))
            db.commit()

    def test_writes_to_a_deleted_project_404_instead_of_corrupting_it(self):
        """A stale tab must not be able to mutate a project someone else just
        deleted. project_stage previously updated the deleted row and wrote an
        orphan status note before crashing on its own follow-up lookup."""
        self.new_project(name="Doomed", client="C")
        with self.raw_db() as db:
            before = db.execute("SELECT stage, stage_entered_at FROM projects WHERE id=1").fetchone()
            notes_before = db.execute("SELECT COUNT(*) AS c FROM status_notes WHERE project_id=1").fetchone()["c"]
        self._soft_delete(1)

        self.assertEqual(self.client.post("/api/projects/1/stage", json={"stage": "Kickoff", "note": "x"}).status_code, 404)
        for path, data in [("/projects/1/note", {"note": "y"}),
                           ("/projects/1/tasks", {"title": "z"})]:
            self.assertEqual(self.client.post(path, data=data).status_code, 404, path)

        with self.raw_db() as db:
            after = db.execute("SELECT stage, stage_entered_at FROM projects WHERE id=1").fetchone()
            notes_after = db.execute("SELECT COUNT(*) AS c FROM status_notes WHERE project_id=1").fetchone()["c"]
        self.assertEqual(after["stage"], before["stage"])                    # untouched
        self.assertEqual(after["stage_entered_at"], before["stage_entered_at"])
        self.assertEqual(notes_after, notes_before)                          # no orphan note

    def test_upload_to_a_deleted_project_is_refused(self):
        self.new_project(name="Doomed", client="C")
        self._soft_delete(1)
        resp = self.client.post(
            "/projects/1/documents",
            data={"category": "Deliverable", "file": (io.BytesIO(b"%PDF-1.4 ghost"), "ghost.pdf")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 404)
        with self.raw_db() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) AS c FROM documents WHERE filename='ghost.pdf'").fetchone()["c"], 0)

    def test_deleting_twice_does_not_restart_the_undo_window(self):
        self.new_project(name="Doomed", client="C")
        self.client.post("/projects/1/delete")
        with self.raw_db() as db:
            first = db.execute("SELECT deleted_at FROM projects WHERE id=1").fetchone()[0]
        self.assertEqual(self.client.post("/projects/1/delete").status_code, 404)
        with self.raw_db() as db:
            second = db.execute("SELECT deleted_at FROM projects WHERE id=1").fetchone()[0]
            audits = db.execute(
                "SELECT COUNT(*) AS c FROM audit_logs WHERE action='delete_project' AND resource_id=1"
            ).fetchone()["c"]
        self.assertEqual(first, second)   # undo window not re-stamped
        self.assertEqual(audits, 1)       # one action, one audit entry

    def test_only_one_open_alert_per_project_and_type(self):
        """Concurrent board loads used to insert duplicate alerts, which also
        meant duplicate notification emails."""
        from services.alerts import create_alert
        self.new_project(name="P", client="C")
        with app_module.app.test_request_context():
            with self.client.session_transaction():
                pass
        with app_module.app.app_context():
            first = create_alert("stale", 1, "Project inactive", severity="warning")
            second = create_alert("stale", 1, "Project inactive", severity="warning")
        self.assertTrue(first)     # inserted
        self.assertFalse(second)   # race loser inserts nothing -> no second email
        with self.raw_db() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) AS c FROM alerts WHERE alert_type='stale' AND project_id=1 AND resolved=0"
            ).fetchone()["c"], 1)

    def test_adding_a_stage_does_not_reopen_closed_projects(self):
        """The last stage is terminal everywhere. Appending a new stage would
        hand that role over and put every closed project back on the board."""
        self._no_signoff()   # these close projects directly; the gate has its own tests
        self.new_project(name="Finished", client="C")
        with self.raw_db() as db:
            terminal_before = db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position DESC LIMIT 1").fetchone()["name"]
        self.client.post("/api/projects/1/stage", json={"stage": terminal_before, "note": "done"})
        self.assertEqual(self.names(), [])   # closed = hidden

        self.client.post("/projects/1/stages/add", data={"name": "Post-Mortem"})
        with self.raw_db() as db:
            terminal_after = db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position DESC LIMIT 1").fetchone()["name"]
        self.assertEqual(terminal_after, terminal_before)                  # still the closed stage
        self.assertEqual(self.names(), [])   # still closed

    def test_refresh_without_a_rotated_token_keeps_the_stored_one(self):
        """Microsoft may return an access token with no new refresh_token. The
        old UPSERT wrote NULL over the stored one, silently killing M365."""
        import graph
        graph.DB_PATH = db_module.DB_PATH
        graph._save_tokens({"access_token": "a1", "refresh_token": "r1", "expires_in": 3600})
        graph._save_tokens({"access_token": "a2", "expires_in": 3600})   # no refresh_token
        row = graph.get_connection()   # stored sealed, read back plain
        self.assertEqual(row["access_token"], "a2")   # access token still rotates
        self.assertEqual(row["refresh_token"], "r1")  # refresh token preserved
        self.assertTrue(graph.is_connected())

    def test_purging_a_project_removes_its_children_and_files(self):
        """Purging used to delete only the projects row, leaving notes and tasks
        pointing at a dead id (PRAGMA foreign_key_check flagged them) and every
        uploaded file on disk — where it still got swept into each backup."""
        import os
        self.new_project(name="Doomed", client="C")
        self.client.post("/projects/1/tasks", data={"title": "t"})
        self.client.post("/projects/1/note", data={"note": "n"})
        self.client.post(
            "/projects/1/documents",
            data={"category": "Deliverable", "file": (io.BytesIO(b"%PDF-1.4 bytes"), "d.pdf")},
            content_type="multipart/form-data",
        )
        with self.raw_db() as db:
            stored = db.execute("SELECT project_id, stored_name FROM documents").fetchone()
        # routes/projects.py did `from db import UPLOAD_DIR`, so it holds the
        # value bound at import time — reassigning db_module.UPLOAD_DIR in setUp
        # never reached it. Read the binding the route actually writes through.
        upload_dir = db_module.UPLOAD_DIR   # isolated in setUp; never the real folder
        path = os.path.join(upload_dir, str(stored["project_id"]), stored["stored_name"])
        self.assertTrue(os.path.exists(path), f"upload not found at {path}")

        # delete and push it past the undo window, then purge
        self.client.post("/projects/1/delete")
        with self.raw_db() as db:
            db.execute("UPDATE projects SET deleted_at='2020-01-01T00:00:00' WHERE id=1")
            db.execute("UPDATE documents SET deleted_at='2020-01-01T00:00:00' WHERE project_id=1")
            db.commit()
            db_module.cleanup_soft_deletes(db)

        with self.raw_db() as db:
            for table in ("projects", "status_notes", "tasks", "documents", "alerts"):
                where = "id=1" if table == "projects" else "project_id=1"
                self.assertEqual(
                    db.execute(f"SELECT COUNT(*) AS c FROM {table} WHERE {where}").fetchone()["c"], 0,
                    f"{table} rows survived the purge")
            self.assertEqual(db.execute("SELECT COUNT(*) AS c FROM pragma_foreign_key_check").fetchone()["c"], 0)
        self.assertFalse(os.path.exists(path), "uploaded file survived the purge")

    def test_purge_reaches_every_table_with_a_project_id(self):
        """Every table holding a project_id, read from the schema itself: a new table missing from the
        purge lists in db.cleanup_soft_deletes would leave rows that attach to the next project
        given the same id. The ones that outlive the project keep the row and lose the pointer."""
        nulled = {"intake_calls", "signup_links", "lessons"}
        self.new_project(name="Doomed", client="C")
        with self.raw_db() as db:
            tables = [t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
                      if any(c["name"] == "project_id" for c in db.execute(f"PRAGMA table_info({t})"))]
            self.assertGreater(len(tables), 20)
            for t in tables:   # a row per table on project 1, made from its own columns (foreign keys off here)
                info = db.execute(f"PRAGMA table_info({t})").fetchall()
                rowid = [c["name"] for c in info if c["pk"]] == ["id"]   # an id the table numbers itself
                cols = [c for c in info if (c["notnull"] or c["pk"]) and c["dflt_value"] is None and not (rowid and c["pk"])]
                vals = {c["name"]: 1 if c["type"].upper() in ("INTEGER", "REAL") else f"x-{t}" for c in cols}
                vals["project_id"] = 1
                db.execute(f"INSERT OR IGNORE INTO {t} ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})", list(vals.values()))
            missing = [t for t in tables if not db.execute(f"SELECT 1 FROM {t} WHERE project_id = 1").fetchone()]
            self.assertEqual(missing, [], "no row could be made on project 1 for these tables")
            db.execute("UPDATE projects SET deleted_at = '2020-01-01T00:00:00' WHERE id = 1")
            db.commit()
        with self.raw_db() as db:
            db.execute("PRAGMA foreign_keys = ON")   # as the nightly purge runs (db.py)
            db_module.cleanup_soft_deletes(db)
            self.assertIsNone(db.execute("SELECT 1 FROM projects WHERE id = 1").fetchone())
            for t in tables:
                left = db.execute(f"SELECT COUNT(*) FROM {t} WHERE project_id = 1").fetchone()[0]
                self.assertEqual(left, 0, f"{t} rows survived the purge of their project")
            for t in nulled & set(tables):
                self.assertTrue(db.execute(f"SELECT 1 FROM {t} WHERE project_id IS NULL").fetchone(), f"{t} row should outlive the project")

    # ---- duplicate / global search / bulk tasks --------------------------

    def test_duplicate_prefills_the_create_form_without_a_second_write_path(self):
        """Duplicate reuses project_new, so the PO-required rule still holds for
        the copy and there's no parallel create path that can drift."""
        self.new_project(name="Original", client="Acme", target_end_date="2027-03-01")
        form = self.client.get("/api/project-form?from=1").get_json()
        self.assertEqual(form["mode"], "duplicate")   # it creates, it doesn't update
        self.assertEqual((form["project"]["name"], form["project"]["client"]), ("Original (copy)", "Acme"))   # name nudged, not silently identical
        # the copy is created through project_new, so the PO is still required
        self.client.post("/projects/new", data={"name": "Original (copy)", "client": "Acme"})
        self.assertEqual(self.names(), ["Original"])

    def test_duplicate_of_missing_project_falls_back_to_a_blank_form(self):
        self.assertEqual(self.client.get("/projects/new?from=9999").status_code, 200)   # the old 404 hid behind a "New Project" link
        form = self.client.get("/api/project-form?from=9999").get_json()
        self.assertEqual((form["mode"], form["project"]), ("new", {}))

    def test_sla_from_measured_only_sets_stages_with_evidence(self):
        self.new_project(name="Measured", client="C")
        # give PO Received a real completed visit by moving the project on
        self.client.post("/api/projects/1/stage", json={"stage": "Kickoff", "note": "moved"})
        self.client.post("/settings/templates/1/sla/from-measured")
        with self.raw_db() as db:
            rows = {r["name"]: r["sla_days"] for r in db.execute("SELECT name, sla_days FROM stage_template_stages WHERE template_id=1")}
        self.assertIsNotNone(rows["PO Received"])     # has a completed visit
        self.assertGreaterEqual(rows["PO Received"], 1)   # never rounds down to zero
        self.assertIsNone(rows["Kickoff"])           # nothing has left Kickoff yet
        self.assertIsNone(rows["Closed"])            # terminal stage is never given an SLA

    # ---- stage SLAs ------------------------------------------------------

    def test_working_days_and_holidays_drive_plans_and_the_digest(self):
        from datetime import date
        from policies import is_working_day
        from services import plan, workdays
        r = self.client.post("/settings/policies/general", data={"working_days": "Mon,Tue,Wed,Thu,Fri", "holidays": "02/12/2026 National Day"}, headers={"Accept": "application/json"})
        self.assertIn("Public holidays", str(r.get_json()))   # refused, and nothing stored
        self.client.post("/settings/policies/general", data={"working_days": "Mon,Tue,Wed,Thu,Fri", "holidays": "2026-12-02 to 2026-12-03 National Day"})
        with app_module.app.app_context():
            cal = workdays.calendar()
            self.assertFalse(is_working_day(date(2026, 12, 3)))                         # no digest on a holiday
            rows = [{"id": 1, "sla_days": 3}, {"id": 2, "sla_days": None}]
            first = plan.suggested_plan(rows, date(2026, 11, 30), 7, cal)[0]            # Mon + 3 working days, Wed and Thu off
            self.assertEqual(first["plan_end"], "2026-12-07")
        self._set_policy(count_working_days="0")
        with app_module.app.app_context():
            self.assertEqual(plan.suggested_plan(rows, date(2026, 11, 30), 7)[0]["plan_end"], "2026-12-03")

    def test_retention_of_notifications_and_time_on_odin_follows_settings(self):
        from datetime import timedelta
        from services.activity import trim
        from services.notifications import notify_users
        old = (datetime.utcnow() - timedelta(days=20)).isoformat()
        with self.raw_db() as db:
            db.execute("INSERT INTO notifications (user_id, kind, title, created_at, read_at) VALUES (1, 'nudge', 'old read', ?, ?)", (old, old))
            db.execute("INSERT INTO notifications (user_id, kind, title, created_at) VALUES (1, 'nudge', 'old unread', ?)", (old,))
            db.execute("INSERT INTO user_activity (user_id, day, minutes) VALUES (1, ?, 5)", ((datetime.utcnow() - timedelta(days=40)).date().isoformat(),))
            db.commit()
        self._set_policy(notifications_keep_days="14", activity_keep_days="30")
        from services.notifications import trim as trim_notifications
        with app_module.app.test_request_context():
            notify_users([1], "nudge", None, "new", "new")
            trim_notifications()   # nightly, in the scheduler's housekeeping
            trim()
        with self.raw_db() as db:
            titles = {r[0] for r in db.execute("SELECT title FROM notifications WHERE user_id = 1")}
            self.assertEqual(titles, {"old unread", "new"})
            self.assertIsNone(db.execute("SELECT 1 FROM user_activity").fetchone())

    def test_two_step_sign_in_setup_code_recovery_and_reset(self):
        import time
        from services import mfa
        uid = self._make_user("twostep", "Member")
        c, csrf = self._api_client("twostep", STRONG_PASSWORD)
        h = {"X-CSRF-Token": csrf}
        self.assertFalse(c.get("/api/account/two-step").get_json()["enabled"])
        self.assertEqual(c.post("/api/account/two-step/setup", json={"password": "wrong"}, headers=h).status_code, 400)   # #25: the password first
        setup = c.post("/api/account/two-step/setup", json={"password": STRONG_PASSWORD}, headers=h).get_json()
        self.assertIn("<svg", setup["qr_svg"]); self.assertTrue(setup["uri"].startswith("otpauth://totp/"))
        secret, step = setup["secret"], int(time.time() // mfa.STEP)
        self.assertEqual(c.post("/api/account/two-step/confirm", json={"code": "000000" if mfa.code_at(secret, step) != "000000" else "111111"}, headers=h).status_code, 400)
        codes = c.post("/api/account/two-step/confirm", json={"code": mfa.code_at(secret, step)}, headers=h).get_json()["recovery_codes"]
        self.assertEqual(len(codes), 10)
        with self.raw_db() as db:
            row = db.execute("SELECT totp_secret, recovery_codes FROM users WHERE id = ?", (uid,)).fetchone()
            self.assertNotIn(secret, row["totp_secret"]); self.assertNotIn(codes[0], row["recovery_codes"])   # sealed and hashed
        # sign-in: the right password alone is not a session
        n = app_module.app.test_client(); ncsrf = n.get("/api/session").get_json()["csrf"]
        r = n.post("/api/login", json={"username": "twostep", "password": STRONG_PASSWORD}, headers={"X-CSRF-Token": ncsrf}).get_json()
        self.assertTrue(r["code_needed"]); self.assertIsNone(n.get("/api/session").get_json()["user"])
        nh = {"X-CSRF-Token": r["csrf"]}
        self.assertEqual(n.post("/api/login/code", json={"code": mfa.code_at(secret, step)}, headers=nh).status_code, 401)   # already used
        self.assertEqual(n.post("/api/login/code", json={"code": mfa.code_at(secret, step + 1)}, headers=nh).status_code, 200)
        self.assertEqual(n.get("/api/session").get_json()["user"]["id"], uid)
        # a recovery code works once
        for expect in (200, 401):
            m = app_module.app.test_client(); mcsrf = m.get("/api/session").get_json()["csrf"]
            r = m.post("/api/login", json={"username": "twostep", "password": STRONG_PASSWORD}, headers={"X-CSRF-Token": mcsrf}).get_json()
            self.assertEqual(m.post("/api/login/code", json={"code": codes[0]}, headers={"X-CSRF-Token": r["csrf"]}).status_code, expect)
        # turning it off needs the password and a code
        self.assertEqual(c.post("/api/account/two-step/off", json={"password": "wrong", "code": codes[1]}, headers=h).status_code, 400)
        # required for everyone: it cannot be turned off, and someone without it is sent to set it up
        self._set_policy(mfa_required="everyone")
        self.assertEqual(c.post("/api/account/two-step/off", json={"password": STRONG_PASSWORD, "code": codes[1]}, headers=h).status_code, 400)
        self._make_user("nosetup", "Member")
        o, _ = self._api_client("nosetup", STRONG_PASSWORD)
        self.assertTrue(o.get("/api/session").get_json()["user"]["must_enroll_mfa"])
        self.assertEqual(o.get("/api/people").status_code, 403)                 # everything else waits
        self.assertEqual(o.get("/api/account/two-step").status_code, 200)
        # an admin resets it (lost phone): off, and their sessions end
        self.client.post(f"/users/{uid}/two-step-reset")
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT totp_enabled_at FROM users WHERE id = ?", (uid,)).fetchone()[0])
            self.assertTrue(db.execute("SELECT 1 FROM audit_logs WHERE action = 'mfa_reset'").fetchone())
        self.assertIsNone(c.get("/api/session").get_json()["user"])

    def test_system_map_is_served_to_admins_and_framed_only_by_odin(self):
        r = self.client.get("/settings/map/page")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Odin System Map", r.data)
        self.assertIn(b'id="repo-data"', r.data)                               # the generated facts ship with it
        self.assertIn("frame-ancestors 'self'", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Frame-Options"], "SAMEORIGIN")
        r.close()
        self.assertIn("frame-ancestors 'none'", self.client.get("/api/session").headers["Content-Security-Policy"])   # nothing else
        self._make_user("mapmember", "Member")
        m, _ = self._api_client("mapmember", STRONG_PASSWORD)
        self.assertNotEqual(m.get("/settings/map/page").status_code, 200)          # admins only
        self.assertNotEqual(app_module.app.test_client().get("/settings/map/page").status_code, 200)

    # ---- loopholes, phase 1: access and data exposure (system map #1, #3, #4, #5, #10, #14, #15)

    def test_guest_links_go_only_to_whoever_manages_the_project(self):
        self.new_project(name="P", client="C")
        admin, _ = self._api_client()
        self.assertIsNotNone(admin.get("/api/projects/1").get_json()["guest_links"]["customer"])
        self._make_user("viewer9", "Viewer"); self._make_user("member9", "Member")
        for who in ("viewer9", "member9"):   # not on the project: no anonymous links, which could move a stage
            c, _ = self._api_client(who, STRONG_PASSWORD)
            self.assertEqual(c.get("/api/projects/1").get_json()["guest_links"], {"customer": None, "vendor": None})

    def test_partners_get_a_cut_of_the_project_page_and_never_the_client_po(self):
        self.new_project(name="P", client="C", account_manager_email="am@corp.example", partner_account_manager_email="pam@partner.example", po_number="PO-77")
        self._invite(1, "rick@reseller.example", "Reseller", "Rick")
        self._invite(1, "cara@client.example", "Customer", "Cara")
        r, _ = self._ext("rick@reseller.example")
        d = r.get("/api/projects/1").get_json()
        self.assertNotIn("account_manager_email", d["details"]); self.assertNotIn("partner_account_manager_email", d["details"])
        self.assertNotIn("po_number", d["details"])                                            # a reseller: no PO
        self.assertTrue(all(p["email"] is None for p in d["participants"] if p["name"] != "Rick"))
        self.assertEqual(d["documents"], [])                                                   # the PO document is internal
        with self.raw_db() as db:
            doc = db.execute("SELECT id FROM documents WHERE project_id = 1").fetchone()["id"]
        self.assertEqual(r.get(f"/projects/1/documents/{doc}/download").status_code, 404)
        cust, _ = self._ext("cara@client.example")
        self.assertEqual(cust.get("/api/projects/1").get_json()["details"]["po_number"], "PO-77")   # the customer's own PO number
        # an admin may share the kind with partners
        with self.raw_db() as db:
            cat = db.execute("SELECT id FROM doc_categories WHERE name = 'Client PO'").fetchone()["id"]
        self.client.post(f"/settings/doc-categories/{cat}/partners", data={"partners": "on"})
        self.assertEqual(len(r.get("/api/projects/1").get_json()["documents"]), 1)
        self.assertEqual(r.get(f"/projects/1/documents/{doc}/download").status_code, 200)

    def test_the_customers_signed_copy_leaves_out_the_signing_record(self):
        c, h, ann, _ = self._signoff_setup()
        c.post("/api/projects/1/scope", json={"title": "Deploy"}, headers=h)
        item = c.get("/api/projects/1/scope").get_json()["items"][0]["id"]
        c.put(f"/api/projects/1/scope/{item}", json={"status": "delivered"}, headers=h)
        c.post("/api/projects/1/signoff", json={"summary": "Done.", "signer_id": ann, "counter_id": 1}, headers=h)
        e, eh = self._ext("ann@globex.example")
        e.post("/api/projects/1/signoff/1/sign", json={"name": "Ann", "accept": True, "signature": self.DRAWN}, headers=eh)
        with self.raw_db() as db:
            db.execute("UPDATE users SET email = 'admin@corp.example' WHERE id = 1")
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.notify_email_enabled', '1') ON CONFLICT(key) DO UPDATE SET value = '1'")
            db.commit()
        sent = {}
        with patch("routes.signoff.graph.send_mail", side_effect=lambda to, subject, body, attachments=None: sent.update({to: attachments[0][1]}) or (True, None)), \
             patch("services.signoff_pdf.render", side_effect=lambda view: b"STAFF" if "signed_ip" in view else b"CUSTOMER"):
            c.post("/api/projects/1/signoff/1/countersign", json={"name": "Admin", "accept": True, "signature": {"kind": "typed", "text": "Admin"}}, headers=h)
        self.assertEqual(sent, {"ann@globex.example": b"CUSTOMER", "admin@corp.example": b"STAFF"})

    def test_weekly_report_pdfs_go_only_to_staff_accounts(self):
        from services import weekly_report
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            db.execute("UPDATE users SET email = 'admin@corp.example' WHERE id = 1"); db.commit()
        self._set_policy(report_attach="1", report_emails="ceo@corp.example,someone@outside.example", report_roles="Admin")
        got = {}
        from services import outbox
        with app_module.app.test_request_context(), patch("graph.send_mail", side_effect=lambda to, subject, body, attachments=None, report=True: got.update({to: len(attachments or [])}) or (True, None)):
            weekly_report.send(teams=False)
            outbox.drain()
        self.assertGreater(got["admin@corp.example"], 0)
        self.assertEqual((got["ceo@corp.example"], got["someone@outside.example"]), (0, 0))   # not Odin accounts: the summary only

    def test_a_contributor_names_a_project_manager_who_can_move_stages(self):
        self._make_user("contrib9", "Contributor"); lead = self._make_user("lead9", "Member")
        c = app_module.app.test_client(); c.post("/login", data={"username": "contrib9", "password": STRONG_PASSWORD})
        new = lambda **x: c.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 po"), "po.pdf"), "name": "By contributor", "client": "C", **x})   # noqa: E731
        new()
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM projects WHERE name = 'By contributor'").fetchone())   # refused without a manager
        new(owner_id=str(lead))
        with self.raw_db() as db:
            p = db.execute("SELECT id, owner_id FROM projects WHERE name = 'By contributor'").fetchone()
            roles = dict(db.execute("SELECT u.username, pp.role FROM project_participants pp JOIN users u ON u.id = pp.user_id WHERE pp.project_id = ?", (p["id"],)).fetchall())
        self.assertEqual(p["owner_id"], lead)
        self.assertEqual(roles, {"lead9": "Project manager", "contrib9": "Coordinator"})

    def test_partner_roles_are_for_partners_and_external_for_partner_accounts(self):
        self.new_project(name="P", client="C")
        staff = self._make_user("staff9", "Member")
        self.client.post("/projects/1/participants/add", data={"user_id": str(staff), "role": "Customer"})
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM project_participants WHERE user_id = ?", (staff,)).fetchone())   # staff cannot stand in for the customer
        self.client.post(f"/users/{staff}/role", data={"role": "External"})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT role FROM users WHERE id = ?", (staff,)).fetchone()[0], "Member")

    # ---- loopholes, phase 2: the stage path and notifications (system map #9, #11, #12, #20, #21, #26)

    def _bell(self, user_id):
        with self.raw_db() as db:
            return [(r["kind"], r["title"]) for r in db.execute("SELECT kind, title FROM notifications WHERE user_id = ? ORDER BY id", (user_id,))]

    def test_the_vendor_link_moves_a_stage_through_the_normal_path(self):
        self.new_project(name="V", client="C", delivery_mode="Outsourced", outsourcer_name="VendorCo", customer_approval="on")
        member = self._make_user("coord9", "Member")
        self.client.post("/projects/1/participants/add", data={"user_id": str(member), "role": "Coordinator"})
        self._invite(1, "cara@client.example", "Customer", "Cara")
        with self.raw_db() as db:
            tok = db.execute("SELECT access_token FROM projects WHERE id=1").fetchone()[0]
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
            cara = db.execute("SELECT id FROM users WHERE email = 'cara@client.example'").fetchone()[0]
        g = app_module.app.test_client()
        csrf = re.search(r'name="_csrf" value="([^"]+)"', g.get(f"/guest/{tok}").data.decode()).group(1)
        g.post(f"/guest/{tok}/stage", data={"stage": stages[1], "author": "Sam", "_csrf": csrf})
        with self.raw_db() as db:
            note = db.execute("SELECT author, prev_stage FROM status_notes WHERE stage = ? ORDER BY id DESC", (stages[1],)).fetchone()
            approval = db.execute("SELECT stage, status FROM stage_approvals WHERE project_id = 1").fetchone()
        self.assertEqual((note["prev_stage"], approval["stage"], approval["status"]), (stages[0], stages[1], "pending"))   # history and the customer's approval
        self.assertEqual(note["author"], "Sam (vendor)")   # never the outsourcer's name: the customer reads it
        self.assertIn("stage", [k for k, _ in self._bell(member)])                     # the team hears of it
        self.assertEqual([k for k, _ in self._bell(cara)][-1], "approval")             # #20: the customer is asked as an approval

    def test_new_alerts_reach_the_bell_of_the_owner_and_the_team_and_pms_get_a_digest(self):
        pm = self._make_user("pm9", "Member"); coord = self._make_user("co9", "Contributor")
        self.new_project(name="Late", client="C", target_end_date="2020-01-01")
        self.client.post("/projects/1/edit", data={"name": "Late", "client": "C", "via": "Direct", "delivery_mode": "Distribution/MSSP", "owner_id": pm, "target_end_date": "2020-01-01"})
        self.client.post("/projects/1/participants/add", data={"user_id": str(coord), "role": "Coordinator"})
        import scheduler
        scheduler.sync_alerts()
        self.assertIn("alert", [k for k, _ in self._bell(pm)])
        self.assertIn("alert", [k for k, _ in self._bell(coord)])
        import send_daily_alerts
        with patch("policies.is_working_day", return_value=True):
            send_daily_alerts.main()
        self.assertIn("1 of your rollouts needs attention today", [t for k, t in self._bell(pm) if k == "alert"])   # the PM's own digest, in good English
        self.assertTrue(any("digest" in t for k, t in self._bell(1) if k == "alert"))             # the admins' digest, in the bell

    def test_the_silent_events_now_tell_the_people_they_affect(self):
        self.new_project(name="P", client="C")
        new_pm = self._make_user("npm9", "Member"); added = self._make_user("add9", "Contributor")
        self.client.post("/projects/1/participants/add", data={"user_id": str(added), "role": "Sales"})
        self.assertIn(("assigned", "You are on P"), self._bell(added))
        self.client.post("/projects/1/edit", data={"name": "P", "client": "C", "via": "Direct", "delivery_mode": "Distribution/MSSP", "owner_id": new_pm})
        self.assertIn(("assigned", "You now manage P"), self._bell(new_pm))
        # a finished task tells the PM; a signed-up colleague hears they were let in
        self.client.post("/projects/1/tasks", data={"title": "a"})
        self.client.post("/projects/1/tasks/1/toggle")
        self.assertTrue(any("done" in t.lower() for _, t in self._bell(new_pm)), self._bell(new_pm))
        with self.raw_db() as db:
            db.execute("INSERT INTO users (username, password_hash, name, role, active, pending, kind) VALUES ('wait9', 'x', 'Wait', 'Viewer', 0, 1, 'internal')")
            waiter = db.execute("SELECT id FROM users WHERE username = 'wait9'").fetchone()[0]; db.commit()
        self.client.post(f"/users/{waiter}/approve", data={"role": "Viewer"})
        self.assertIn(("access", "Welcome to Odin"), self._bell(waiter))

    def test_a_partner_removed_from_a_project_stops_seeing_its_notifications(self):
        self.new_project(name="P", client="C")
        self._invite(1, "rick@reseller.example", "Reseller", "Rick")
        with self.raw_db() as db:
            rick = db.execute("SELECT id FROM users WHERE email = 'rick@reseller.example'").fetchone()[0]
            pp = db.execute("SELECT id FROM project_participants WHERE user_id = ?", (rick,)).fetchone()[0]
        with app_module.app.test_request_context():
            from services.notifications import notify_users
            notify_users([rick], "stage", 1, "P moved", "moved")
        r, _ = self._ext("rick@reseller.example")
        self.assertEqual(len(r.get("/api/notifications").get_json()["rows"]), 1)
        self.client.post(f"/projects/1/participants/{pp}/remove")
        self.assertEqual(r.get("/api/notifications").get_json()["rows"], [])

    # ---- loopholes, phase 3: operations and security hygiene (system map #2, #6, #7, #8, #17, #18, #22-#25)

    def test_email_failures_reach_the_admins_bell_once_a_day(self):
        with self.raw_db() as db:
            db.execute("INSERT INTO settings (key, value) VALUES ('policy.notify_email_enabled', '1') ON CONFLICT(key) DO UPDATE SET value = '1'"); db.commit()
        import graph
        with app_module.app.test_request_context():
            for _ in range(2):
                self.assertFalse(graph.send_mail("x@corp.example", "s", "b")[0])   # Microsoft 365 is not connected
        with self.raw_db() as db:
            rows = db.execute("SELECT title FROM notifications WHERE user_id = 1 AND title = 'Odin could not send email'").fetchall()
        self.assertEqual(len(rows), 1)

    def test_microsoft_secrets_are_sealed_at_rest(self):
        import graph
        with app_module.app.app_context():
            graph.set_azure_app_credentials("client-1", "very-secret", "tenant-1")
            graph._save_tokens({"access_token": "at-123", "refresh_token": "rt-456", "expires_in": 3600})
            self.assertEqual(graph._client_secret(), "very-secret")
            conn = graph.get_connection()
            self.assertEqual((conn["access_token"], conn["refresh_token"]), ("at-123", "rt-456"))
        with self.raw_db() as db:
            stored = db.execute("SELECT value FROM settings WHERE key = 'ms_client_secret'").fetchone()[0]
            tokens = db.execute("SELECT access_token, refresh_token FROM ms_connection").fetchone()
        self.assertTrue(stored.startswith("sealed:")); self.assertNotIn("very-secret", stored)
        self.assertNotIn("rt-456", tokens["refresh_token"]); self.assertNotIn("at-123", tokens["access_token"])

    def test_a_failed_restore_test_prunes_nothing_off_the_server(self):
        import backup
        share = tempfile.mkdtemp()
        old = ["odin-backup-20200101-020000.zip", "odin-backup-20200102-020000.zip"]
        for name in old:
            open(os.path.join(share, name), "w").close()
        new = os.path.join(tempfile.mkdtemp(), "odin-backup-20260930-020000.zip"); open(new, "w").close()
        backup._copy_share(new, share, (1, 0, 0), prune=False)
        self.assertEqual(sorted(os.listdir(share)), sorted(old + [os.path.basename(new)]))   # nothing pushed out
        backup._copy_share(new, share, (1, 0, 0))
        self.assertEqual(os.listdir(share), [os.path.basename(new)])

    def test_purging_a_project_named_by_a_sign_up_link_still_works(self):
        self.new_project(name="P", client="C")
        c, csrf = self._api_client()
        c.post("/api/signup-links", json={"label": "for P", "role": "Viewer", "project_id": 1, "project_role": "Coordinator"}, headers={"X-CSRF-Token": csrf})
        with self.raw_db() as db:
            db.execute("UPDATE projects SET deleted_at = '2000-01-01T00:00:00' WHERE id = 1"); db.commit()
        with app_module.app.app_context():
            db_module.cleanup_soft_deletes()
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM projects WHERE id = 1").fetchone())
            self.assertIsNone(db.execute("SELECT project_id FROM signup_links").fetchone()[0])   # the link survives, without the project

    def test_signing_out_ends_the_session_and_any_copy_of_its_cookie(self):
        a, csrf = self._api_client()
        cookie = a.get_cookie("session").value
        b = app_module.app.test_client(); b.set_cookie("session", cookie)
        self.assertIsNotNone(b.get("/api/session").get_json()["user"])       # a copied cookie works while the session lives
        self.assertEqual(a.get("/logout").status_code, 405)                    # a link cannot sign anyone out
        self.assertIsNotNone(b.get("/api/session").get_json()["user"])
        a.post("/api/logout", headers={"X-CSRF-Token": csrf})
        self.assertIsNone(b.get("/api/session").get_json()["user"])           # the copy is dead too
        other, _ = self._api_client()
        self.assertIsNotNone(other.get("/api/session").get_json()["user"])   # other sessions of the same person are untouched

    def test_access_log_redacts_secret_links(self):
        import gunicorn_logger
        self.assertEqual(gunicorn_logger.redact("GET /guest/abc123/stage HTTP/1.1"), "GET /guest/[redacted]/stage HTTP/1.1")
        self.assertEqual(gunicorn_logger.redact("/auth/reset/tok?x=1"), "/auth/reset/[redacted]?x=1")

    def test_settings_routes_follow_the_permission_matrix_and_token_reads_are_audited(self):
        self._make_user("setmem", "Member")
        m = app_module.app.test_client(); m.post("/login", data={"username": "setmem", "password": STRONG_PASSWORD})
        m.post("/settings/doc-categories/add", data={"name": "Runbook"})
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM doc_categories WHERE name = 'Runbook'").fetchone())
            db.execute("UPDATE role_permissions SET allowed = 1 WHERE permission = 'manage_settings' AND role = 'Member'"); db.commit()
        m.post("/settings/doc-categories/add", data={"name": "Runbook"})
        with self.raw_db() as db:
            self.assertTrue(db.execute("SELECT 1 FROM doc_categories WHERE name = 'Runbook'").fetchone())   # the matrix, not the role name
        c, csrf = self._api_client()
        raw = c.post("/settings/api-tokens", data={"name": "BI", "days": "30"}, headers={"X-CSRF-Token": csrf, "Accept": "application/json"}).get_json()["token"]
        anon = app_module.app.test_client()
        for _ in range(3):
            anon.get("/api/v1/projects", headers={"Authorization": f"Bearer {raw}"})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'api_token_read'").fetchone()[0], 1)   # once a day per token

    def test_stage_sla_state_flags_only_real_breaches(self):
        from services.analytics import stage_sla_state
        from datetime import datetime
        now = datetime(2026, 1, 20)
        base = {"stage": "Kickoff", "stage_entered_at": "2026-01-01T00:00:00"}
        ctx = app_module.app.app_context(); ctx.push(); self.addCleanup(ctx.pop)
        # working days (the default): Thu 1 Jan to Tue 20 Jan less six weekend days and a holiday
        self._set_policy(holidays="2026-01-06 A holiday")
        self.assertAlmostEqual(stage_sla_state(base, {"Kickoff": 7}, "Closed", now=now)["days"], 12.0, places=3)
        self._set_policy(count_working_days="0")
        from flask import g
        g.pop("policy_rows", None)

        breached = stage_sla_state(base, {"Kickoff": 7}, "Closed", now=now)
        self.assertTrue(breached["breached"])
        self.assertAlmostEqual(breached["days"], 19.0, places=3)
        self.assertAlmostEqual(breached["over_by"], 12.0, places=3)

        within = stage_sla_state(base, {"Kickoff": 30}, "Closed", now=now)
        self.assertFalse(within["breached"])

        # no SLA on the stage -> not measured at all
        self.assertIsNone(stage_sla_state(base, {}, "Closed", now=now))
        # finished work isn't "stuck", even if it sat there a long time
        done = {"stage": "Closed", "stage_entered_at": "2026-01-01T00:00:00"}
        self.assertIsNone(stage_sla_state(done, {"Closed": 1}, "Closed", now=now))
        # unknown entry time -> no guessing
        unknown = {"stage": "Kickoff", "stage_entered_at": None}
        self.assertIsNone(stage_sla_state(unknown, {"Kickoff": 7}, "Closed", now=now))

    def test_stage_change_stamps_stage_entered_at(self):
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            before = db.execute("SELECT stage_entered_at FROM projects WHERE id=1").fetchone()[0]
        self.assertIsNotNone(before)     # set at creation
        self.client.post("/api/projects/1/stage", json={"stage": "Kickoff", "note": "go"})
        with self.raw_db() as db:
            after = db.execute("SELECT stage, stage_entered_at FROM projects WHERE id=1").fetchone()
        self.assertEqual(after["stage"], "Kickoff")
        self.assertGreater(after["stage_entered_at"], before)

    def test_editing_a_project_does_not_restart_the_sla_clock(self):
        """updated_at is bumped by any edit — that's exactly why the SLA clock
        needs its own column rather than reusing it."""
        self.new_project(name="P", client="C")
        with self.raw_db() as db:
            entered = db.execute("SELECT stage_entered_at FROM projects WHERE id=1").fetchone()[0]
        self.client.post("/projects/1/edit", data={
            "name": "P renamed", "client": "C", "via": "Direct", "delivery_mode": "Distribution/MSSP"})
        with self.raw_db() as db:
            row = db.execute("SELECT stage_entered_at, updated_at FROM projects WHERE id=1").fetchone()
        self.assertEqual(row["stage_entered_at"], entered)     # SLA clock untouched
        self.assertGreaterEqual(row["updated_at"], entered)    # but the row was touched

    def test_backfill_derives_stage_entry_from_note_history(self):
        """Existing installs have no stage_entered_at. The migration reconstructs
        it, including the case where the only note repeats the current stage —
        that project never left its first stage, so entry is its creation."""
        self.new_project(name="Backfilled", client="C")
        with self.raw_db() as db:
            first_stage = db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position LIMIT 1").fetchone()["name"]
            db.execute("UPDATE projects SET created_at='2026-01-01T00:00:00', stage_entered_at=NULL WHERE id=1")
            db.execute(
                "INSERT INTO status_notes (project_id,author,note,stage,created_at) VALUES (1,'x','n',?,?)",
                (first_stage, "2026-01-20T00:00:00"),
            )
            db.commit()
        with self.raw_db() as db:
            app_module.migrate_db(db); db.commit()
            got = db.execute("SELECT stage_entered_at FROM projects WHERE id=1").fetchone()[0]
        # a plain note in the same stage is not a re-entry
        self.assertEqual(got, "2026-01-01T00:00:00")

    def test_sla_breach_raises_an_alert_and_clears_when_stage_moves(self):
        self.new_project(name="Stuck", client="C")
        with self.raw_db() as db:
            db.execute("UPDATE project_stages SET sla_days=1 WHERE project_id=1 AND name='Kickoff'")
            db.execute("UPDATE projects SET stage='Kickoff', stage_entered_at='2026-01-01T00:00:00' WHERE id=1")
            db.commit()
        self.assertEqual(self.client.get("/api/projects/1/flow").get_json()["state"], "over_sla")
        __import__("scheduler").sync_alerts()   # the scheduler records alerts (B9)
        with self.raw_db() as db:
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM alerts WHERE alert_type='stage_sla_breach' AND resolved=0").fetchone())
        # moving stage resets the clock, so the breach clears
        self.client.post("/api/projects/1/stage", json={"stage": "Deployment", "note": "moved"})
        self.assertNotEqual(self.client.get("/api/projects/1/flow").get_json()["state"], "over_sla")

    def test_settings_sla_saves_and_blank_clears(self):
        with self.raw_db() as db:
            sid = db.execute("SELECT id FROM stage_template_stages WHERE template_id=1 AND name='Kickoff'").fetchone()["id"]
        self.client.post("/settings/templates/1/sla", data={f"sla::{sid}": "5"})
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT sla_days FROM stage_template_stages WHERE id=?", (sid,)).fetchone()[0], 5)
        self.client.post("/settings/templates/1/sla", data={f"sla::{sid}": ""})
        with self.raw_db() as db:
            self.assertIsNone(db.execute("SELECT sla_days FROM stage_template_stages WHERE id=?", (sid,)).fetchone()[0])

    def test_settings_sla_rejects_junk_and_zero(self):
        with self.raw_db() as db:
            sid = db.execute("SELECT id FROM stage_template_stages WHERE template_id=1 AND name='Kickoff'").fetchone()["id"]
            db.execute("UPDATE stage_template_stages SET sla_days=9 WHERE id=?", (sid,)); db.commit()
        for bad in ["abc", "0", "-3"]:
            self.client.post("/settings/templates/1/sla", data={f"sla::{sid}": bad})
            with self.raw_db() as db:
                self.assertEqual(db.execute("SELECT sla_days FROM stage_template_stages WHERE id=?", (sid,)).fetchone()[0], 9,
                                 f"{bad!r} should have been rejected")

    # ---- cycle-time analytics -------------------------------------------

    def _cycle(self, project, notes, stages=None, terminal=None, now=None):
        from services.analytics import build_cycle_times
        from datetime import datetime
        stages = stages or ["A", "B", "C"]
        return build_cycle_times(
            [project], {project["id"]: notes}, stages, terminal or stages[-1],
            now=now or datetime(2026, 1, 31),
        )

    def test_cycle_time_uses_created_at_as_the_first_stage_entry(self):
        """Creating a project writes no note, so the opening stage has no row
        to derive its start from — it has to come from the project itself."""
        from datetime import datetime
        project = {"id": 1, "name": "P", "stage": "B", "created_at": "2026-01-01T00:00:00",
                   "updated_at": "2026-01-11T00:00:00"}
        notes = [{"stage": "B", "created_at": "2026-01-11T00:00:00"}]
        stats = self._cycle(project, notes, now=datetime(2026, 1, 21))
        by_stage = {s["stage"]: s for s in stats["stages"]}
        self.assertEqual(by_stage["A"]["visits"], 1)
        self.assertAlmostEqual(by_stage["A"]["avg_days"], 10.0, places=3)  # created -> first note
        self.assertEqual(by_stage["B"]["visits"], 0)      # still in B, not a finished visit
        self.assertEqual(by_stage["B"]["in_stage_now"], 1)
        self.assertAlmostEqual(stats["aging"][0]["days"], 10.0, places=3)

    def test_cycle_time_collapses_repeat_notes_in_the_same_stage(self):
        """Plain status notes carry the current stage. Three notes while sitting
        in one stage is one visit, not three."""
        project = {"id": 1, "name": "P", "stage": "A", "created_at": "2026-01-01T00:00:00",
                   "updated_at": "2026-01-05T00:00:00"}
        notes = [{"stage": "A", "created_at": f"2026-01-0{d}T00:00:00"} for d in (2, 3, 4)]
        stats = self._cycle(project, notes)
        by_stage = {s["stage"]: s for s in stats["stages"]}
        self.assertEqual(by_stage["A"]["visits"], 0)       # never left A
        self.assertEqual(by_stage["A"]["in_stage_now"], 1)

    def test_cycle_time_handles_project_with_no_notes_at_all(self):
        from datetime import datetime
        project = {"id": 1, "name": "P", "stage": "A", "created_at": "2026-01-01T00:00:00",
                   "updated_at": "2026-01-01T00:00:00"}
        stats = self._cycle(project, [], now=datetime(2026, 1, 6))
        self.assertAlmostEqual(stats["aging"][0]["days"], 5.0, places=3)
        self.assertIsNone(stats["lead_avg"])

    def test_cycle_time_counts_revisits_separately(self):
        """A project can move backwards. Both visits to a stage are real."""
        project = {"id": 1, "name": "P", "stage": "C", "created_at": "2026-01-01T00:00:00",
                   "updated_at": "2026-01-20T00:00:00"}
        notes = [
            {"stage": "B", "created_at": "2026-01-03T00:00:00"},   # A: 2 days
            {"stage": "A", "created_at": "2026-01-05T00:00:00"},   # B: 2 days
            {"stage": "B", "created_at": "2026-01-11T00:00:00"},   # A again: 6 days
            {"stage": "C", "created_at": "2026-01-15T00:00:00"},   # B again: 4 days
        ]
        stats = self._cycle(project, notes)
        by_stage = {s["stage"]: s for s in stats["stages"]}
        self.assertEqual(by_stage["A"]["visits"], 2)
        self.assertAlmostEqual(by_stage["A"]["avg_days"], 4.0, places=3)   # (2+6)/2
        self.assertAlmostEqual(by_stage["A"]["max_days"], 6.0, places=3)
        self.assertEqual(by_stage["B"]["visits"], 2)
        self.assertAlmostEqual(by_stage["B"]["median_days"], 3.0, places=3)  # median(2,4)

    def test_cycle_time_lead_time_only_counts_projects_that_reached_terminal(self):
        closed = {"id": 1, "name": "Done", "stage": "C", "created_at": "2026-01-01T00:00:00",
                  "updated_at": "2026-01-09T00:00:00"}
        stats = self._cycle(closed, [{"stage": "C", "created_at": "2026-01-09T00:00:00"}])
        self.assertEqual(stats["completed_count"], 1)
        self.assertAlmostEqual(stats["lead_avg"], 8.0, places=3)
        self.assertEqual(stats["throughput"], [("2026-01", 1)])
        # a project still in flight contributes no lead time
        open_p = {"id": 2, "name": "WIP", "stage": "B", "created_at": "2026-01-01T00:00:00",
                  "updated_at": "2026-01-02T00:00:00"}
        self.assertIsNone(self._cycle(open_p, [])["lead_avg"])

    def test_cycle_time_terminal_stage_is_not_reported_as_ageing(self):
        closed = {"id": 1, "name": "Done", "stage": "C", "created_at": "2026-01-01T00:00:00",
                  "updated_at": "2026-01-09T00:00:00"}
        stats = self._cycle(closed, [{"stage": "C", "created_at": "2026-01-09T00:00:00"}])
        self.assertEqual(stats["aging"], [])   # finished work isn't "stuck"

    def test_cycle_time_ignores_notes_predating_their_project(self):
        project = {"id": 1, "name": "P", "stage": "A", "created_at": "2026-01-10T00:00:00",
                   "updated_at": "2026-01-10T00:00:00"}
        stats = self._cycle(project, [{"stage": "B", "created_at": "2020-01-01T00:00:00"}])
        by_stage = {s["stage"]: s for s in stats["stages"]}
        self.assertEqual(by_stage["A"]["in_stage_now"], 1)   # corrupt row skipped, not negative
        self.assertTrue(all(s["avg_days"] is None or s["avg_days"] >= 0 for s in stats["stages"]))

    def test_analytics_page_renders_and_respects_view_reports(self):
        self.new_project(name="CycleProj", client="C")
        self.client.post("/api/projects/1/stage", json={"stage": "Kickoff", "note": "moved"})
        body = self.client.get("/api/analytics").get_json()
        self.assertEqual([a["project_name"] for a in body["stats"]["aging"]], ["CycleProj"])   # ageing list picks it up
        self.assertIn("Kickoff", [s["stage"] for s in body["stats"]["stages"]])
        with self.raw_db() as db:
            db.execute("UPDATE role_permissions SET allowed=0 WHERE permission='view_reports' AND role='Admin'")
            db.commit()
        self.assertEqual(self.client.get("/analytics").status_code, 403)

    def test_board_card_shows_task_progress_badge(self):
        self.new_project(name="BadgeProj", client="C")
        self.client.post("/projects/1/tasks", data={"title": "t1"})
        self.client.post("/projects/1/tasks", data={"title": "t2"})
        with self.raw_db() as db:
            tid = db.execute("SELECT id FROM tasks WHERE project_id=1 LIMIT 1").fetchone()["id"]
        self.client.post(f"/projects/1/tasks/{tid}/toggle")
        row = self.client.get("/api/projects").get_json()["rows"][0]
        self.assertEqual((row["total_tasks"] - row["open_tasks"], row["total_tasks"]), (1, 2))

    def test_viewer_sees_no_task_controls(self):
        self.new_project(name="P", client="C")
        self._make_user("vv", "Viewer")
        vc, _ = self._api_client("vv", STRONG_PASSWORD)
        self.assertFalse(vc.get("/api/projects/1").get_json()["can"]["tasks"])

    def test_contact_list_add_and_delete(self):
        for list_key in ["account-managers", "vendors", "products", "outsourcers"]:
            self.client.post(f"/settings/contacts/{list_key}/add", data={"name": "Alice", "email": "alice@x.com"})
            listed = lambda: [i["name"] for l in self.client.get("/api/settings/contacts").get_json()["lists"] if l["key"] == list_key for i in l["items"]]   # noqa: E731
            self.assertIn("Alice", listed())
            with self.raw_db() as db:
                row = db.execute(
                    f"SELECT id FROM {app_module.CONTACT_LISTS[list_key]['table']} WHERE name = 'Alice'"
                ).fetchone()
            self.client.post(f"/settings/contacts/{list_key}/{row['id']}/delete")
            self.assertNotIn("Alice", listed())

    def test_partner_delete_cascades_account_managers(self):
        self.client.post("/settings/contacts/partners/add", data={"name": "Acme Partner"})
        with self.raw_db() as db:
            partner_id = db.execute("SELECT id FROM partners WHERE name = 'Acme Partner'").fetchone()["id"]
        self.client.post(f"/settings/contacts/partners/{partner_id}/managers/add", data={"name": "Bob", "email": "bob@x.com"})
        partners = self.client.get("/api/settings/contacts").get_json()["partners"]
        self.assertEqual([m["name"] for m in partners[0]["managers"]], ["Bob"])

        self.client.post(f"/settings/contacts/partners/{partner_id}/delete")
        with self.raw_db() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM partners WHERE id = ? AND deleted_at IS NOT NULL", (partner_id,)).fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM partner_account_managers WHERE partner_id = ? AND deleted_at IS NOT NULL", (partner_id,)).fetchone())

    def test_via_direct_stores_account_manager_snapshot(self):
        self.new_project(via="Direct", account_manager_name="Jane", account_manager_email="jane@x.com")
        with self.raw_db() as db:
            project = db.execute("SELECT * FROM projects WHERE name = 'Proj'").fetchone()
        self.assertEqual(project["via"], "Direct")
        self.assertEqual(project["account_manager_name"], "Jane")
        self.assertEqual(project["account_manager_email"], "jane@x.com")
        self.assertIsNone(project["partner_name"])

    def test_via_partner_stores_partner_snapshot(self):
        self.new_project(
            via="Partner", partner_name="Acme Partner",
            partner_account_manager_name="Bob", partner_account_manager_email="bob@x.com",
        )
        with self.raw_db() as db:
            project = db.execute("SELECT * FROM projects WHERE name = 'Proj'").fetchone()
        self.assertEqual(project["via"], "Partner")
        self.assertEqual(project["partner_name"], "Acme Partner")
        self.assertEqual(project["partner_account_manager_name"], "Bob")
        self.assertEqual(project["partner_account_manager_email"], "bob@x.com")
        self.assertIsNone(project["account_manager_name"])

    def test_delivery_mode_distribution_stores_vendor_and_product(self):
        self.new_project(delivery_mode="Distribution/MSSP", vendor_name="Vendor A", product_name="Product X")
        with self.raw_db() as db:
            project = db.execute("SELECT * FROM projects WHERE name = 'Proj'").fetchone()
        self.assertEqual(project["delivery_mode"], "Distribution/MSSP")
        self.assertEqual(project["vendor_name"], "Vendor A")
        self.assertEqual(project["product_name"], "Product X")
        self.assertIsNone(project["outsourcer_name"])

    def test_delivery_mode_outsourced_stores_outsourcer(self):
        self.new_project(delivery_mode="Outsourced", outsourcer_name="Outsource Co", outsourcer_email="out@x.com")
        with self.raw_db() as db:
            project = db.execute("SELECT * FROM projects WHERE name = 'Proj'").fetchone()
        self.assertEqual(project["delivery_mode"], "Outsourced")
        self.assertEqual(project["outsourcer_name"], "Outsource Co")
        self.assertEqual(project["outsourcer_email"], "out@x.com")
        self.assertIsNone(project["vendor_name"])

    def test_inhouse_delivery_mode_migrates_to_distribution_mssp(self):
        self.new_project(delivery_mode="Distribution/MSSP")
        with self.raw_db() as db:
            db.execute("UPDATE projects SET delivery_mode = 'In-house' WHERE name = 'Proj'")
            db.commit()
        with self.raw_db() as db:
            app_module.migrate_db(db)
            db.commit()
        with self.raw_db() as db:
            project = db.execute("SELECT delivery_mode FROM projects WHERE name = 'Proj'").fetchone()
        self.assertEqual(project["delivery_mode"], "Distribution/MSSP")

    def test_alert_sync_resolves_cleared_alerts(self):
        self.new_project()
        old = (date.today() - timedelta(days=60)).isoformat() + "T00:00:00"
        with self.raw_db() as db:
            db.execute("UPDATE projects SET updated_at = ? WHERE name = 'Proj'", (old,))
            db.commit()
        # The scheduler's sync creates the stale alert (a board load no longer does, B9)
        __import__("scheduler").sync_alerts()
        # Project touched again — no longer stale
        with self.raw_db() as db:
            db.execute("UPDATE projects SET updated_at = ? WHERE name = 'Proj'", (date.today().isoformat() + "T12:00:00",))
            db.commit()
        # the next sync resolves it
        __import__("scheduler").sync_alerts()
        with self.raw_db() as db:
            alert = db.execute("SELECT * FROM alerts WHERE alert_type = 'stale'").fetchone()
        self.assertEqual(alert["resolved"], 1)
        self.assertIsNotNone(alert["resolved_at"])

    def test_settings_alerts_saves_threshold_severity_and_channels(self):
        resp = self.client.post("/settings/alerts", data={
            "threshold::stale": "14",
            "severity::stale": "critical",
            "notify_email::stale": "on",
            "notify_teams::stale": "on",
            "notify_inapp::stale": "on",
        })
        self.assertEqual(resp.status_code, 302)
        with self.raw_db() as db:
            row = db.execute("SELECT * FROM alert_type_settings WHERE alert_type = 'stale'").fetchone()
        self.assertEqual(row["threshold_days"], 14)
        self.assertEqual(row["severity"], "critical")
        self.assertEqual(row["notify_email"], 1)
        self.assertEqual(row["notify_teams"], 1)
        self.assertEqual(row["notify_inapp"], 1)

    def test_settings_alerts_disabling_inapp_turns_off_notify_event(self):
        # disable in-app for stale entirely (omit its notify_inapp checkbox)
        self.client.post("/settings/alerts", data={
            "threshold::stale": "7", "severity::stale": "warning",  # notify_inapp omitted = off
        })
        with self.raw_db() as db:
            row = db.execute("SELECT notify_inapp FROM alert_type_settings WHERE alert_type = 'stale'").fetchone()
        self.assertEqual(row["notify_inapp"], 0)

        self.new_project()
        old = (date.today() - timedelta(days=60)).isoformat() + "T00:00:00"
        with self.raw_db() as db:
            db.execute("UPDATE projects SET updated_at = ? WHERE name = 'Proj'", (old,))
            db.commit()
        self.client.get("/board")
        with self.raw_db() as db:
            alert = db.execute("SELECT * FROM alerts WHERE alert_type = 'stale'").fetchone()
        self.assertIsNone(alert)

    @patch("app.graph.send_mail", return_value=(True, None))
    def test_new_alert_fires_email_when_type_channel_enabled(self, mock_send_mail):
        self.client.post("/account/email", data={"email": "admin@example.com", "password": "changeme"})
        self.client.post("/settings/alerts", data={
            "threshold::stale": "7",
            "severity::stale": "warning",
            "notify_email::stale": "on",
            "notify_inapp::stale": "on",
        })
        self.client.post("/settings/policies/notifications", data={"notify_email_enabled": "on"})
        self.new_project()
        old = (date.today() - timedelta(days=60)).isoformat() + "T00:00:00"
        with self.raw_db() as db:
            db.execute("UPDATE projects SET updated_at = ? WHERE name = 'Proj'", (old,))
            db.commit()
        __import__("scheduler").sync_alerts()   # the scheduler records alerts and sends their mail (B9)
        drain_outbox()
        sent = [c for c in mock_send_mail.call_args_list if c.args[:2] == ("admin@example.com", "Rollout idle: Proj")]
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].args[2].startswith("Rollout: Proj (C)"))
        self.assertIn("http://localhost/projects/1", sent[0].args[2])     # the alert mail links to the project too

    def test_audit_logs_filter_by_user_action_and_project(self):
        # admin creates one project, priya creates another
        self.new_project(name="Admin Proj")
        with self.raw_db() as db:
            db.execute(
                "INSERT INTO users (username, password_hash, name, role, active) VALUES ('priya2', 'x', 'Priya', 'Member', 1)"
            )
            db.commit()
            priya_id = db.execute("SELECT id FROM users WHERE username = 'priya2'").fetchone()["id"]
        priya_client = app_module.app.test_client()
        with priya_client.session_transaction() as sess:
            sess["user_id"] = priya_id
            sess["login_at"] = datetime.utcnow().isoformat()
            sess["epoch"] = 0
            sess["user_name"] = "Priya"
            sess["role"] = "Admin"
        priya_client.post(
            "/projects/new",
            data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Priya Proj", "client": "C"},
        )

        with self.raw_db() as db:
            admin_proj_id = db.execute("SELECT id FROM projects WHERE name = 'Admin Proj'").fetchone()["id"]
            priya_proj_id = db.execute("SELECT id FROM projects WHERE name = 'Priya Proj'").fetchone()["id"]

        named = lambda q: {r["resource_name"] for r in self.client.get("/api/audit" + q).get_json()["rows"] if r["resource_type"] == "project"}   # noqa: E731
        # filter by user
        self.assertEqual(named("?user=Priya"), {"Priya Proj"})
        # filter by action
        self.assertEqual(named("?action=create_project"), {"Admin Proj", "Priya Proj"})
        # filter by project
        self.assertEqual(named(f"?project_id={admin_proj_id}"), {"Admin Proj"})


class SecurityTestCase(unittest.TestCase):
    """Each test here pins one security control. If a control is ever removed
    or weakened, the matching test fails rather than the app silently
    regressing into an exploitable state."""

    def setUp(self):
        fd, db_module.DB_PATH = tempfile.mkstemp()
        os.close(fd)
        os.remove(db_module.DB_PATH)
        isolate_uploads(self)
        app_module.init_db()
        settle_seed_admin()
        self.client = app_module.app.test_client()

    def tearDown(self):
        os.unlink(db_module.DB_PATH)

    def login(self):
        return self.client.post("/login", data={"username": "admin", "password": "changeme"})

    # --- request layer: CSRF -------------------------------------------------

    def test_csrf_rejects_post_without_token(self):
        # raw client: no auto-injected token, i.e. what a forged cross-site
        # form submission actually looks like
        raw = app_module.app.test_client()
        FlaskClient.post(raw, "/login", data={"username": "admin", "password": "changeme"})
        resp = FlaskClient.post(raw, "/login", data={"username": "admin", "password": "changeme"})
        self.assertEqual(resp.status_code, 400)

    def test_csrf_rejects_wrong_token(self):
        self.login()
        resp = self.client.post(
            "/projects/1/delete", data={"_csrf": "not-the-right-token"}
        )
        self.assertEqual(resp.status_code, 400)

    def test_csrf_token_is_rendered_into_forms(self):
        resp = self.client.post("/login", data={"username": "nobody", "password": "x"})   # the form fallback
        self.assertIn(b'name="_csrf"', resp.data)

    # --- transport layer: headers + cookie ----------------------------------

    def test_security_headers_present(self):
        resp = self.client.get("/login")
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", resp.headers["Content-Security-Policy"])
        self.assertIn("object-src 'none'", resp.headers["Content-Security-Policy"])

    def test_session_cookie_is_hardened(self):
        resp = self.client.get("/api/session")   # the first request hands out the CSRF token, in the session
        cookie = resp.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)

    # --- auth layer ---------------------------------------------------------

    def test_login_locks_out_after_repeated_failures(self):
        for _ in range(5):   # the policy default (login_max_attempts)
            self.client.post("/login", data={"username": "admin", "password": "wrong"})
        # even the *correct* password is now refused for this username+IP
        self.client.post("/login", data={"username": "admin", "password": "changeme"})
        resp = self.client.get("/board")
        self.assertEqual(resp.status_code, 302, "locked-out login should not have succeeded")

    def test_weak_passwords_rejected(self):
        for weak in ["short", "alllowercaseletters", "123456789012"]:
            self.assertIsNotNone(
                app_module_security.password_problem(weak), f"{weak!r} should be rejected"
            )
        self.assertIsNone(app_module_security.password_problem(STRONG_PASSWORD))

    def test_login_does_not_honour_absolute_redirect(self):
        # ?next=https://evil.example must not become an open redirect
        resp = self.client.post(
            "/login?next=https://evil.example/steal",
            data={"username": "admin", "password": "changeme"},
        )
        self.assertNotIn("evil.example", resp.headers.get("Location", ""))

    # --- data layer ---------------------------------------------------------

    def test_table_identifier_allowlist_blocks_injection(self):
        with self.assertRaises(ValueError):
            db_module.assert_safe_table("users; DROP TABLE projects")
        with self.assertRaises(ValueError):
            db_module.assert_safe_table("users")  # real table, but not soft-deletable
        self.assertEqual(db_module.assert_safe_table("projects"), "projects")

    # --- file layer ---------------------------------------------------------

    def test_upload_extension_allowlist(self):
        for bad in ["evil.html", "evil.svg", "shell.php", "x.js", "noextension"]:
            self.assertFalse(app_module_security.allowed_upload(bad), f"{bad} should be blocked")
        for ok in ["po.pdf", "sheet.XLSX", "photo.jpg"]:
            self.assertTrue(app_module_security.allowed_upload(ok), f"{ok} should be allowed")

    def test_a_text_upload_must_read_as_text(self):   # security audit, 9 Nov 2026
        from werkzeug.datastructures import FileStorage
        def ok(data, name):
            return app_module_security.content_matches_extension(FileStorage(stream=io.BytesIO(data), filename=name))
        for name in ("notes.txt", "rows.csv", "mail.eml"):
            self.assertTrue(ok(b"plain words, caf\xc3\xa9\n" * 900, name), name)   # longer than what is read
            self.assertFalse(ok(b"MZ\x90\x00\x03\x00\x00\x00 a program", name), name)
            self.assertFalse(ok(b"words then\x00a NUL", name), name)
        self.assertTrue(ok("a,b\n1,2\n".encode("utf-16"), "excel.csv"), "Excel's Unicode Text starts with its mark")
        self.assertTrue(ok(b"", "empty.txt"))
        self.assertFalse(ok(b"<html>", "x.pdf"))   # the signature check is unchanged
        f = FileStorage(stream=io.BytesIO(b"abc"), filename="a.txt")
        ok_first = app_module_security.content_matches_extension(f)
        self.assertEqual((ok_first, f.stream.read()), (True, b"abc"), "the stream is left at the start for the save")

    def test_active_content_upload_is_refused_by_the_route(self):
        self.login()
        self.client.post(
            "/projects/new",
            data={
                "po_document": (io.BytesIO(b"%PDF-1.4 fake PO"), "po.pdf"),
                "name": "Sec Proj", "client": "C",
            },
        )
        resp = self.client.post(
            "/projects/1/documents",
            data={"category": "Deliverable", "file": (io.BytesIO(b"<script>alert(1)</script>"), "xss.html")},
            content_type="multipart/form-data",
        )
        self.assertIn("isn't allowed", flashed(self.client))
        with sqlite3.connect(db_module.DB_PATH) as db:
            rows = db.execute("SELECT COUNT(*) FROM documents WHERE filename = 'xss.html'").fetchone()[0]
        self.assertEqual(rows, 0, "blocked upload must not reach the documents table")

    def test_downloads_are_forced_as_attachments(self):
        self.login()
        self.client.post(
            "/projects/new",
            data={
                "po_document": (io.BytesIO(b"%PDF-1.4 fake PO"), "po.pdf"),
                "name": "DL Proj", "client": "C",
            },
        )
        resp = self.client.get("/projects/1/documents/1/download")
        self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))


class FakeAIServer:
    """A stand-in OpenAI-compatible server: tests never touch a real model.
    `answers` is a list of replies to /chat/completions, used in turn (a str
    is sent as the message content, an exception is raised); `models` is what
    /models lists."""

    def __init__(self, models=None, answers=None):
        self.models = models if models is not None else [{"id": "P24-AI:latest", "created": 100}]
        self.answers = list(answers or [])
        self.by_prompt = {}   # a phrase in the system prompt -> the answer for that feature, used before `answers`
        self.calls = []
        self.down = False
        self.status = 200

    def __call__(self, method, url, headers=None, timeout=None, json=None, **_):
        import requests
        self.calls.append((method, url, headers, json))
        if self.down:
            raise requests.ConnectionError("refused")

        class R:
            pass
        r = R()
        r.status_code, r.text = self.status, "error"
        if url.endswith("/models"):
            body = {"object": "list", "data": [{"object": "model", **m} for m in self.models]}
        else:
            system = (json or {}).get("messages", [{}])[0].get("content", "")
            keyed = next((a for k, a in self.by_prompt.items() if k in system), None)
            answer = keyed if keyed is not None else self.answers.pop(0) if self.answers else '{"status": "ready", "echo": 7}'
            if isinstance(answer, Exception):
                raise answer
            body = {"model": "P24-AI", "choices": [{"message": {"role": "assistant", "content": answer}}], "usage": {"total_tokens": 10}}
        r.json = lambda: body
        return r


class AITestBase(unittest.TestCase):
    """Set-up shared by the AI tests: a fresh database, an admin signed in,
    FakeAIServer in place of any real server."""
    isolate_features = True

    def setUp(self):
        fd, db_module.DB_PATH = tempfile.mkstemp()
        os.close(fd)
        os.remove(db_module.DB_PATH)
        isolate_uploads(self)
        app_module.init_db()
        settle_seed_admin()
        self.client = app_module.app.test_client()
        self.client.post("/login", data={"username": "admin", "password": "changeme"})
        self.server = FakeAIServer()
        p = patch("services.ai.client.requests.request", self.server)
        p.start()
        self.addCleanup(p.stop)
        if self.isolate_features:   # the framework tests use their own feature, not the real ones
            f = patch.dict("services.ai.FEATURES", {}, clear=True)
            f.start()
            self.addCleanup(f.stop)
        self.addCleanup(self._unregister)

    def tearDown(self):
        os.unlink(db_module.DB_PATH)

    def _unregister(self):
        from services.ai import FEATURES
        FEATURES.pop("test_feature", None)

    def _db(self):
        con = sqlite3.connect(db_module.DB_PATH)
        con.row_factory = sqlite3.Row
        return con

    def _enable(self, url="http://192.168.1.238:11434/v1"):
        with self._db() as con:
            for k, v in (("ai_enabled", "1"), ("ai_base_url", url), ("ai_model", "P24-AI")):
                con.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (f"policy.{k}", v))

    def _feature(self, graders=None, budget_s=None):
        from services.ai import AIFeature, register
        from services.ai.graders import facts_kept
        return register(AIFeature(
            key="test_feature", label="Test feature", description="A feature for the tests.", prompt="_smoke.v1.txt",
            schema={"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]},
            gather=lambda **c: {"facts": c}, fixture=lambda: {"facts": "Site B blocked"},
            graders=tuple(graders or (facts_kept("Site B"),)), budget_s=budget_s))

    def _ctx(self):
        return app_module.app.test_request_context()

    def _csrf(self):
        with self.client.session_transaction() as sess:
            token = sess.get("_csrf_token") or secrets.token_urlsafe(32)
            sess["_csrf_token"] = token
        return {"X-CSRF-Token": token}


class AIFrameworkTestCase(AITestBase):
    """services/ai: the address guard, the client, the gate, validation, the
    heartbeat and Settings › AI, all against FakeAIServer."""

    def test_address_guard_keeps_customer_text_on_the_private_network(self):
        from services.ai.client import address_problem, is_local
        for url in ("http://192.168.1.238:11434/v1", "http://10.0.0.5/v1", "http://localhost:11434/v1", "http://ai.p24.lan:11434/v1", "http://ollama:11434/v1"):
            self.assertTrue(is_local(url), url)
        with patch("services.ai.client.socket.getaddrinfo", return_value=[(None, None, None, None, ("104.18.6.192", 443))]):
            self.assertFalse(is_local("https://api.example.com/v1"))
            self.assertIn("outside the private network", address_problem("https://api.example.com/v1", False))
            self.assertIsNone(address_problem("https://api.example.com/v1", True))
        with patch("services.ai.client.socket.getaddrinfo", return_value=[(None, None, None, None, ("192.168.1.9", 443))]):
            self.assertTrue(is_local("https://ai.protect24x7.com/v1"))   # a public-looking name that resolves inside

    def test_saving_an_outside_address_needs_the_external_switch(self):
        with patch("services.ai.client.socket.getaddrinfo", return_value=[(None, None, None, None, ("104.18.6.192", 443))]):
            self.client.post("/settings/policies/ai", data={"ai_enabled": "on", "ai_base_url": "https://api.example.com/v1", "ai_model": "gpt-x"})
            with self._db() as con:
                self.assertIsNone(con.execute("SELECT 1 FROM settings WHERE key = 'policy.ai_base_url'").fetchone())
            self.client.post("/settings/policies/ai", data={"ai_enabled": "on", "ai_base_url": "https://api.example.com/v1", "ai_model": "gpt-x", "ai_allow_external": "on"})
            with self._db() as con:
                self.assertEqual(con.execute("SELECT value FROM settings WHERE key = 'policy.ai_base_url'").fetchone()[0], "https://api.example.com/v1")

    def test_check_before_saving_names_the_problem(self):
        form = {"ai_base_url": "http://192.168.1.238:11434/v1", "ai_model": "P24-AI"}
        r = self.client.post("/settings/ai/check", data=form).get_json()["result"]
        self.assertEqual((r["ok"], r["model"]), (True, "P24-AI:latest"))
        self.server.models = [{"id": "phi4-mini:latest", "created": 1}]
        r = self.client.post("/settings/ai/check", data=form).get_json()["result"]
        self.assertFalse(r["ok"])
        self.assertIn("no model named P24-AI", r["reason"])
        self.server.down = True
        self.assertIn("Cannot reach 192.168.1.238:11434", self.client.post("/settings/ai/check", data=form).get_json()["result"]["reason"])
        self.server.down, self.server.status = False, 401
        self.assertIn("refused the API key", self.client.post("/settings/ai/check", data=form).get_json()["result"]["reason"])
        with self._db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'check_ai_server'").fetchone()[0], 4)

    def test_answers_must_match_their_form_with_one_retry(self):
        from services.ai import run
        from services.ai.client import AIError, schema_problems
        schema = {"type": "object", "properties": {"risks": {"type": "array", "maxItems": 2, "items": {"type": "object",
                  "properties": {"impact": {"type": "string", "enum": ["low", "high"]}}, "required": ["impact"]}}}, "required": ["risks"]}
        self.assertEqual(schema_problems(schema, {"risks": [{"impact": "low"}]}), [])
        self.assertEqual(schema_problems(schema, {"risks": [{"impact": "huge"}]}), ["answer.risks[0].impact should be one of low, high"])
        self.assertEqual(schema_problems(schema, {}), ["answer.risks is missing"])
        self._enable()
        feature = self._feature()
        with self._ctx():
            self.server.answers = ["not json", '```json\n{"summary": "Site B blocked"}\n```']   # one bad answer, then a fenced good one
            out, meta = run(feature, {"x": 1})
            self.assertEqual(out, {"summary": "Site B blocked"})
            self.assertTrue(meta["prompt_hash"])
            self.server.answers = ['{"wrong": 1}', '{"wrong": 2}']
            with self.assertRaises(AIError) as e:
                run(feature, {"x": 1})
            self.assertEqual(e.exception.kind, "invalid")

    def test_a_feature_runs_only_after_passing_on_the_current_model(self):
        from services.ai import complete, gate
        from services.ai.client import AIError
        from services.ai.health import heartbeat, validate_all
        self._feature()
        with self._ctx():
            from db import get_db
            db = get_db()
            self.assertEqual(gate("test_feature"), "AI is switched off (Settings › AI)")
            self._enable()
            self.assertEqual(gate("test_feature"), "The AI server is not answering")   # no heartbeat yet
            heartbeat(db)
            self.assertEqual(gate("test_feature"), "Not yet validated on the current model")
            with self.assertRaises(AIError):
                complete("test_feature", project_id=1)
            self.server.answers = ['{"status": "ready", "echo": 7}', '{"summary": "Site B is blocked"}']
            summary = validate_all(db)
            self.assertEqual(summary["features"], {"test_feature": "passed"})
            self.assertIsNone(gate("test_feature"))
            self.server.answers = ['{"summary": "Site B still blocked"}']
            self.assertEqual(complete("test_feature", project_id=1)[0]["summary"], "Site B still blocked")
            # the model behind the name is rebuilt: closed again until it passes, and a validation is queued
            self.server.models = [{"id": "P24-AI:latest", "created": 200}]
            heartbeat(db)
            self.assertEqual(gate("test_feature"), "Not yet validated on the current model")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_jobs WHERE kind = 'validate' AND status = 'queued'").fetchone()[0], 1)

    def test_a_feature_that_fails_its_graders_stays_off_and_admins_hear(self):
        from services.ai import gate
        from services.ai.health import heartbeat, validate_all
        self._feature()
        self._enable()
        with self._ctx():
            from db import get_db
            db = get_db()
            heartbeat(db)
            self.server.answers = ['{"status": "ready", "echo": 7}', '{"summary": "All on track"}']
            self.assertEqual(validate_all(db)["features"], {"test_feature": "failed"})
            self.assertEqual(gate("test_feature"), "Failed validation on the current model")
            row = db.execute("SELECT detail FROM ai_checks WHERE feature = 'test_feature'").fetchone()
            self.assertEqual(row[0], "left out Site B")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notifications WHERE kind = 'ai' AND title = 'AI features failed validation'").fetchone()[0], 1)
            # an admin may force it on (audited); then it runs regardless
            self.client.post("/settings/ai/features/test_feature", data={"on": "on", "force": "on"})
            self.assertIsNone(gate("test_feature"))
        with self._db() as con:
            self.assertIsNotNone(con.execute("SELECT 1 FROM audit_logs WHERE action = 'set_ai_feature'").fetchone())

    def test_slow_answers_pass_with_a_warning(self):
        from services.ai import gate
        from services.ai.health import heartbeat, validate_feature
        from services.ai.client import config
        feature = self._feature(budget_s=10)
        self._enable()
        with self._ctx():
            from db import get_db
            db = get_db()
            st = heartbeat(db)
            ticks = iter([0.0, 45.0])
            self.server.answers = ['{"summary": "Site B blocked"}']
            with patch("services.ai.client.time.monotonic", lambda: next(ticks)):
                self.assertEqual(validate_feature(db, feature, config(db), st["fingerprint"]), "slow")
            self.assertIsNone(gate("test_feature"))

    def test_heartbeat_tells_admins_once_when_down_and_once_when_back(self):
        from services.ai import status
        from services.ai.health import heartbeat
        self._enable()
        with self._ctx():
            from db import get_db
            db = get_db()
            heartbeat(db)
            self.server.down = True
            heartbeat(db)
            self.assertEqual(status(db)["state"], "up")            # one miss is not down (policy: 2)
            heartbeat(db)
            heartbeat(db)
            self.assertEqual(status(db)["state"], "down")
            self.server.down = False
            heartbeat(db)
            self.assertEqual(status(db)["state"], "up")
            titles = [r[0] for r in db.execute("SELECT title FROM notifications WHERE kind = 'ai' ORDER BY id")]
            self.assertEqual(titles, ["The AI server is not answering", "The AI server is answering again"])

    def test_saving_the_server_queues_validation_and_the_worker_runs_it(self):
        from services.ai.health import tick
        self._feature()
        self.client.post("/settings/policies/ai", data={"ai_enabled": "on", "ai_base_url": "http://192.168.1.238:11434/v1", "ai_model": "P24-AI"})
        with self._db() as con:
            job = con.execute("SELECT * FROM ai_jobs").fetchone()
            self.assertEqual((job["kind"], job["status"]), ("validate", "queued"))
            self.assertIsNotNone(con.execute("SELECT 1 FROM audit_logs WHERE action = 'update_policies' AND resource_name = 'ai'").fetchone())
        self.server.answers = ['{"status": "ready", "echo": 7}', '{"summary": "Site B blocked"}']
        with self._ctx():
            from db import get_db
            from datetime import datetime
            tick(get_db(), now_local=datetime(2026, 10, 8, 10, 0))
        view = self.client.get("/api/settings/ai").get_json()
        self.assertEqual(view["status"]["state"], "up")
        self.assertEqual(view["jobs"][0]["status"], "done")
        self.assertEqual([(f["key"], f["state"], f["current"]) for f in view["features"]], [("test_feature", "passed", True)])
        self.assertEqual([c["kind"] for c in view["run_checks"]], ["connect", "smoke"])

    def test_daily_validation_is_queued_once_a_day(self):
        from datetime import datetime
        from services.ai.health import tick
        self._enable()
        with self._ctx():
            from db import get_db
            db = get_db()
            tick(db, now_local=datetime(2026, 10, 8, 2, 59))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_jobs").fetchone()[0], 0)
            with patch("services.ai.health.work_once", return_value=None):
                tick(db, now_local=datetime(2026, 10, 8, 3, 0))
                tick(db, now_local=datetime(2026, 10, 8, 3, 1))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_jobs WHERE kind = 'validate'").fetchone()[0], 1)

    def test_api_key_is_sealed_and_sent_as_a_bearer_token(self):
        self.client.post("/settings/ai/key", data={"api_key": "sk-test-123"})
        with self._db() as con:
            stored = con.execute("SELECT value FROM settings WHERE key = 'ai.api_key'").fetchone()[0]
        self.assertTrue(stored.startswith("sealed:"))
        self.assertNotIn("sk-test-123", stored)
        self._enable()
        with self._ctx():
            from services.ai.client import config, list_models
            list_models(config())
        self.assertEqual(self.server.calls[-1][2]["Authorization"], "Bearer sk-test-123")

    def test_nothing_outside_the_framework_calls_the_ai_server(self):
        """The one-door rule, like load_project: a feature that calls the
        server itself skips the gate, the validation and the audit trail."""
        import glob
        here = os.path.dirname(os.path.abspath(app_module.__file__))
        offenders = []
        for path in glob.glob(os.path.join(here, "**", "*.py"), recursive=True):
            rel = os.path.relpath(path, here)
            if rel.startswith(("services" + os.sep + "ai" + os.sep, "venv", "test_app.py", "test_ai_gemini.py", "node_modules", "frontend")):
                continue
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            if "chat/completions" in src or "services.ai.client import chat" in src or "from services.ai import run" in src:
                offenders.append(rel)
        self.assertEqual(offenders, [])
        from services.ai import FEATURES, PROMPTS
        for f in FEATURES.values():
            self.assertTrue(f.graders and callable(f.fixture), f.key)
            self.assertTrue(os.path.exists(os.path.join(PROMPTS, f.prompt)), f.key)

    def test_ai_notices_reach_admins_only_on_the_account_page(self):
        kinds = [k["key"] for k in self.client.get("/api/account").get_json()["email_kinds"]]
        self.assertIn("ai", kinds)


RAID_GOOD = json.dumps({"proposals": [
    {"kind": "decision", "title": "Decide whether the phase 2 scope changes", "detail": "The customer wants two more clinics; it would move the go-live.",
     "impact": "high", "likelihood": "medium", "evidence": "Customer asked whether the phase 2 scope can change"},
    {"kind": "risk", "title": "Vendor deliveries keep slipping", "detail": "Two late deliveries this month put the design dates at risk.",
     "impact": "medium", "likelihood": "high", "evidence": "the second late delivery this month"}]})


HEALTH_GOOD = json.dumps({"why": "Design is 3 working days over its 6-day SLA and the finish is forecast 4 days after the 20 Oct 2026 target; "
                                  "the design approval has waited since 29 Sep 2026.", "first_move": "Chase the customer's design approval."})
PORTFOLIO_GOOD = json.dumps({"opening": "Of 5 open rollouts, 3 are green, SIEM onboarding is amber and Firewall refresh is red, 12 days past its target with a blocker. "
                                          "EDR rollout moved from Kickoff to Deployment this week.",
                              "needs_decision": ["SIEM onboarding: chase the design approval asked on 29 Sep 2026", "Firewall refresh: get the change window approved"]})
SIGNOFF_GOOD = json.dumps({"summary": "Protect24x7 has completed SIEM onboarding for Northwind Clinics. The work started on 4 Aug 2026 and finished on "
                                        "24 Oct 2026, 4 days after the target of 20 Oct 2026. 3 of 5 agreed items were delivered in full. The branch firewalls were "
                                        "delivered in part: two legacy firewalls were excluded at end of life. The phase 2 clinics were descoped and moved to a "
                                        "separate purchase order at the customer's request. Outstanding items will be closed as listed below."})
ANSWERS = {"You are a health check": '{"status": "ready", "echo": 7}', "You review an IT security": RAID_GOOD, "You explain why": HEALTH_GOOD,
           "You write the opening": PORTFOLIO_GOOD, "You write the summary paragraph": SIGNOFF_GOOD}
CUSTOMER_GOOD = json.dumps({"summary": "The design stage has slipped: the vendor's firewall configuration arrived two days late, and the design approval has been "
                                       "waiting since 29 Sep. Site B is blocked until building access is granted. The 20 Oct go-live is at risk, with a forecast of 24 Oct.",
                            "next_steps": ["Follow up on the design approval", "Have the vendor correct the firewall configuration", "Cable the Site B racks once access is granted"],
                            "asks": ["Approve the design document", "Grant building access for Site B"]})
ANSWERS["You edit the status words"] = CUSTOMER_GOOD
SOW_GOOD = json.dumps({
    "scope_items": [{"title": "EDR on 500 Windows endpoints", "detail": "Dubai and Abu Dhabi offices",
                     "quote": "deploy endpoint detection and response to 500 Windows endpoints"},
                    {"title": "Approved design document", "quote": "A design document approved by Globex"},
                    {"title": "Operations runbook and hand-over session", "quote": "An operations runbook and a hand-over session"}],
    "tasks": [{"title": "Write the design document", "stage": "Design", "quote": "A design document approved by Globex"},
              {"title": "Onboard the endpoints in two waves", "stage": "deployment", "quote": "Onboarding of all 500 endpoints in two waves"}],
    "customer_obligations": [{"title": "Provide local admin credentials", "quote": "Globex will provide local admin credentials"},
                             {"title": "Provide a maintenance window per wave", "quote": "a maintenance window for each wave"},
                             {"title": "Approve the design within 5 working days", "quote": "approve the design within 5 working days of receipt"}],
    "key_dates": [{"what": "Kick-off", "date": "12 Oct 2026"}], "exclusions": ["Mac and Linux endpoints", "Server workloads"]})
ANSWERS["You read part of a purchase order"] = SOW_GOOD
CHASE_GOOD = json.dumps({"subject": "SIEM onboarding: design approval and Site B access",
                         "body": "Hi Ann,\n\nThe approval of the Design stage has been waiting since 29 Sep 2026 (9 days), and building access at Site B "
                                 "was due on 4 Oct 2026. Both are needed to keep the go-live of 20 Oct 2026. Could you approve the design, or let me "
                                 "know when you expect to? I am happy to walk through it on a call.\n\nBest regards,\nSam Rivera"})
ANSWERS["You draft a short, polite follow-up"] = CHASE_GOOD
BRIEF_GOOD = json.dumps({"brief": "Firewall refresh is off track: past its target date by 8 d with 1 open blocker. SIEM onboarding is at risk: Design is 3 d over its "
                                  "6 d SLA. Send the change window request today; the design document review is overdue.",
                         "first_move": "Review the SIEM design document."})
ANSWERS["You write a project manager's morning brief"] = BRIEF_GOOD
CATCHUP_GOOD = json.dumps({"where_it_stands": "SIEM onboarding is in Design (stage 2 of 6), amber: Design is 3 d over its 6 d SLA; forecast 4 d after the target. Go-live is 20 Oct 2026.",
                           "who_is_who": "Sam Rivera is the project manager, Omar Haddad the coordinator and Ann Lee the customer.",
                           "what_changed": "The Design end moved from 2 Oct to 9 Oct 2026 because the vendor configuration was late.",
                           "watch_out": ["No building access at Site B, which could delay the build.", "Log volume above the licence."]})
ANSWERS["You brief someone who is taking over"] = CATCHUP_GOOD
ASK_GOOD = json.dumps({"answer": "The vendor delivered the firewall configuration two days late [3], so the Design end moved from 2 Oct 2026 to 9 Oct 2026 [2].",
                       "sources": [2, 3], "found": True})
ANSWERS["You answer a colleague's question"] = ASK_GOOD
NOTES_GOOD = json.dumps({"tasks": [
    {"title": "Cable the Site B racks", "owner": "Omar", "stage": "build", "due": "", "quote": "Omar to cable the Site B racks by 13 Oct once access is granted."},
    {"title": "Send the log samples", "owner": "Ann Lee", "stage": "Design", "due": "Friday 10 Oct", "quote": "Ann will send the log samples from the clinic firewalls by Friday 10 Oct."},
    {"title": "Update the design document", "owner": "Sam Rivera", "stage": "Design", "due": "", "quote": "Sam to update the design document with the new retention period."},
    {"title": "Book the data centre", "owner": "Bob", "stage": "", "due": "", "quote": "Bob books the data centre"}]})
ANSWERS["You read meeting minutes"] = NOTES_GOOD
LESSONS_GOOD = json.dumps({"lessons": [
    {"kind": "avoid", "text": "Ask for building access at kickoff: Build waited on Site B.", "evidence": "Waiting on building access at Site B"},
    {"kind": "avoid", "text": "Plan a buffer for vendor configuration in Design.", "evidence": "Vendor configuration late"},
    {"kind": "repeat", "text": "Hold daily stand-ups with the vendor during Build.", "evidence": "Daily stand-ups with the vendor during Build kept the onboarding on pace."},
    {"kind": "avoid", "text": "Invented lesson.", "evidence": "the moon was full"}]})
ANSWERS["You draft the lessons from"] = LESSONS_GOOD
ANSWERS["You explain proposed changes"] = json.dumps({"reasons": [
    "Design took a median of 8 working days over 6 rollouts and 11 or fewer in 80% of them; today's 6 is shorter than most rollouts achieve.",
    "Hand-over took a median of 2 working days over 5 rollouts and 3 or fewer in 80% of them; today's 10 is longer than most rollouts need."]})
ANSWERS["You extract purchase-order details"] = json.dumps({
    "po_number": "PO-2026-4418", "po_date": "2026-10-01", "client": "Northwind Clinics",
    "vendor_name": "Contoso", "product_name": "Defender for Endpoint", "target_end_date": "2026-12-15",
    "scope_summary": "Deploy endpoint detection and response across 500 Windows workstations.", "missing_notes": ""})
ANSWERS["You are pre-reviewing an untrusted file"] = json.dumps({
    "summary": "This file is a catering tax invoice from Example Catering LLC.", "matches_category": False,
    "category_note": "Expected a signed network diagram in Design.", "missing_items": ["Network diagram"],
    "flags": ["Wrong document type (invoice)", "Unrelated client"], "verdict": "mismatch"})
ANSWERS["You translate a plain-English automation request"] = json.dumps({
    "name": "Notify PM on Outsourced Deployment", "event": "stage_entered",
    "event_config_category": "", "event_config_field_id": 0, "event_config_value": "",
    "conditions": [{"kind": "stage", "value": "Deployment", "field_id": 0},
                   {"kind": "delivery_mode", "value": "Outsourced", "field_id": 0}],
    "actions": [{"kind": "notify", "roles": ["Project manager"], "user_ids": [], "email": True,
                 "message": "Outsourced rollout entered Deployment", "template_task_id": 0, "raid_kind": "", "title": "",
                 "impact": "", "field_id": 0, "value": ""}],
    "notes": ""})
ANSWERS["You answer a staff member's question about their visible rollout portfolio"] = json.dumps({
    "answer": "Firewall refresh [1] is off track due to an open blocker waiting for shipment.",
    "sources": [1],
    "found": True,
    "blocks": [{"kind": "rollout_table", "title": "At risk", "kpis": [], "rollout_ns": [1], "bars": [], "risks": [], "label": "", "rollout_n": 0, "path": ""}],
    "suggested_actions": [{"kind": "add_task", "rollout_n": 1, "title": "Confirm shipment ETA", "stage": "Deployment", "raid_kind": "", "impact": "", "detail": "Follow up with carrier"}]})
ANSWERS["You translate a plain-English dashboard widget request"] = json.dumps({
    "widget_id": "custom", "width": 1,
    "settings": [{"key": "title", "value": "Rollouts by owner"}, {"key": "measure", "value": "rollouts_by_owner"},
                 {"key": "chart", "value": "bar"}, {"key": "top", "value": "6"}],
    "explanation": "Created a custom bar chart widget grouped by owner."})
ANSWERS["You prepare a concise internal handover or stage-gate briefing"] = json.dumps({
    "headline": "Design stage waiting on customer approval before Deployment.",
    "current_state": "Two tasks remain open in Design; schedule is 3 days late.",
    "open_risks": ["Waiting for customer design approval"], "waiting_on": ["Customer design sign-off"],
    "immediate_actions": ["Follow up with Ann on approval", "Finish open Design tasks"],
    "gate_note": "Moving past Design overrides the pending customer approval gate."})


class WeeklyWordsTestCase(AITestBase):
    """The first AI feature: the report's words drafted from the week."""
    isolate_features = False
    GOOD = json.dumps({"summary": "SIEM onboarding is in Design, forecast 24 Oct 2026, 4 days after the 20 Oct 2026 target. "
                                  "The vendor's firewall configuration arrived two days late and Site B is blocked on building access.",
                       "next_steps": ["Close the design", "Cable Site B racks"], "asks": ["Approve the design document", "Grant building access at Site B"]})

    def _project(self):
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Rollout One", "client": "Northwind"})
        self.client.post("/projects/1/note", data={"note": "Site B cabling blocked: no building access yet.", "share": "1"})   # the words are the customer's: shared notes only

    def _ready(self):
        """AI on, server up, weekly words validated on the current model."""
        from services.ai.health import heartbeat, validate_all
        self._enable()
        with self._ctx():
            from db import get_db
            heartbeat(get_db())
            self.server.by_prompt = {**ANSWERS, "You write the weekly status words": self.GOOD}
            self.assertEqual(set(validate_all(get_db())["features"].values()), {"passed"})
            self.server.by_prompt = {}

    def test_gather_has_the_fixtures_shape(self):
        from services.ai.features.weekly_words import fixture, gather
        self._project()
        self.client.post("/projects/1/note", data={"note": "Internal: the vendor's engineer was useless."})
        with self._ctx():
            facts = gather(project_id=1)

        def same_keys(a, b, path="facts"):   # an empty value (no approval waiting) may stand for any shape
            self.assertEqual(set(a), set(b), path)
            for k in a:
                if isinstance(a[k], dict) and isinstance(b[k], dict):
                    same_keys(a[k], b[k], f"{path}.{k}")
        same_keys(facts, fixture())
        self.assertEqual(facts["rollout"]["name"], "Rollout One")
        self.assertIn("Site B", facts["this_week"]["notes"][0]["text"])
        self.assertNotIn("useless", json.dumps(facts))                          # a note the customer cannot see stays out (P2-24)
        self.assertIn(facts["rollout"]["health"], ("on track", "at risk", "off track", "complete", "no plan yet"))   # the plan word, never the colour

    def test_graders_catch_what_a_reader_would_mind(self):
        from services.ai.features.weekly_words import FEATURE, fixture
        good = json.loads(self.GOOD)
        problems = lambda out: [p for p in (g(fixture(), out) for g in FEATURE.graders) if p]   # noqa: E731
        self.assertEqual(problems(good), [])
        self.assertTrue(problems({**good, "summary": good["summary"] + " Ravi says the rollout is on track."}))
        self.assertTrue(problems({**good, "summary": "Design continues.", "asks": []}))   # dropped Site B, the target, the asks

    def test_draft_on_demand_then_use_it_and_the_save_records_it(self):
        from services.ai.health import work_once
        self._project()
        self._ready()
        r = self.client.post("/api/projects/1/ai/weekly_words", json={}, headers=self._csrf())
        self.assertEqual(r.status_code, 200)
        self.server.answers = [self.GOOD]
        with self._ctx():
            from db import get_db
            work_once(get_db())
        view = self.client.get("/api/projects/1/ai/weekly_words").get_json()
        self.assertTrue(view["available"])
        sug = view["suggestion"]
        self.assertEqual(sug["payload"]["asks"][1], "Grant building access at Site B")
        r = self.client.post("/api/projects/1/rollout-report", json={"summary": sug["payload"]["summary"] + " Edited.", "next_steps": "x", "asks": "y",
                                                                    "ai_suggestion": sug["id"]}, headers=self._csrf())
        self.assertEqual(r.status_code, 200)
        with self._db() as con:
            self.assertEqual(con.execute("SELECT status FROM ai_suggestions WHERE id = ?", (sug["id"],)).fetchone()[0], "used")
            detail = con.execute("SELECT details FROM audit_logs WHERE action = 'save_report'").fetchone()[0]
            self.assertIn(f"from AI draft {sug['id']} (P24-AI), edited by", detail)
            self.assertIsNotNone(con.execute("SELECT 1 FROM audit_logs WHERE action = 'request_ai_draft'").fetchone())
        self.assertIsNone(self.client.get("/api/projects/1/ai/weekly_words").get_json()["suggestion"])

    def test_no_draft_while_the_gate_is_closed_and_dismiss_is_recorded(self):
        self._project()
        r = self.client.post("/api/projects/1/ai/weekly_words", json={}, headers=self._csrf())
        self.assertEqual((r.status_code, r.get_json()["error"]), (409, "AI is switched off (Settings › AI)"))
        self.assertFalse(self.client.get("/api/projects/1/ai/weekly_words").get_json()["available"])
        with self._db() as con:
            con.execute("INSERT INTO ai_suggestions (project_id, feature, payload, status, created_at) VALUES (1, 'weekly_words', ?, 'new', '2026-10-08T03:40:00')", (self.GOOD,))
        self.assertEqual(self.client.post("/api/projects/1/ai/suggestions/1/dismiss", json={}, headers=self._csrf()).status_code, 200)
        with self._db() as con:
            self.assertEqual(con.execute("SELECT status FROM ai_suggestions WHERE id = 1").fetchone()[0], "dismissed")
            self.assertIsNotNone(con.execute("SELECT 1 FROM audit_logs WHERE action = 'dismiss_ai_draft'").fetchone())

    def test_night_shift_drafts_every_open_rollout_and_skips_unchanged_ones(self):
        from datetime import datetime
        from services.ai.health import tick, work_once
        self._project()
        self._ready()
        with self._ctx():
            from db import get_db
            db = get_db()
            db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('ai.validate.last_date', '2026-10-08')")
            from services.ai import FEATURES
            for key in FEATURES:                                         # this test is about one feature
                if key != "weekly_words":
                    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, '0')", (f"ai.feature.{key}",))
            db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('policy.report_days', 'Thu')")
            db.commit()
            with patch("services.ai.health.work_once", return_value=None):
                tick(db, now_local=datetime(2026, 10, 6, 3, 31))   # Tue: not a report day -> weekly_words skipped
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_jobs WHERE kind = 'feature' AND status = 'queued'").fetchone()[0], 0)
            db.execute("DELETE FROM settings WHERE key = 'ai.night.last_date'")
            db.commit()
            with patch("services.ai.health.work_once", return_value=None):
                tick(db, now_local=datetime(2026, 10, 8, 3, 31))   # Thu: report day -> queued
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_jobs WHERE kind = 'feature' AND status = 'queued'").fetchone()[0], 1)
            self.server.answers = [self.GOOD]
            work_once(db)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_suggestions WHERE status = 'new'").fetchone()[0], 1)
            # the next night, nothing changed: no model call, the draft stays
            from services.ai.health import queue
            queue(db, "feature", feature="weekly_words", project_id=1)
            calls = len(self.server.calls)
            work_once(db)
            self.assertEqual(len(self.server.calls), calls)
            self.assertEqual(json.loads(db.execute("SELECT result FROM ai_jobs ORDER BY id DESC LIMIT 1").fetchone()[0]), {"skipped": "nothing changed since the last draft"})

    def test_suggestions_are_purged_with_their_project(self):
        from datetime import datetime, timedelta
        self._project()
        with self._db() as con:
            con.execute("INSERT INTO ai_suggestions (project_id, feature, payload, created_at) VALUES (1, 'weekly_words', '{}', '2026-10-08')")
            con.execute("UPDATE projects SET deleted_at = ? WHERE id = 1", ((datetime.utcnow() - timedelta(days=1)).isoformat(),))
        with self._ctx():
            db_module.cleanup_soft_deletes()
        with self._db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM ai_suggestions").fetchone()[0], 0)


class RaidProposalsTestCase(AITestBase):
    """Feature 2: risks, issues, blockers and decisions the notes imply."""
    isolate_features = False

    def _project(self):
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Rollout Two", "client": "Northwind"})
        self.client.post("/projects/1/note", data={"note": "Customer asked whether the phase 2 scope can change to add the two clinics in the north."})
        self.client.post("/projects/1/note", data={"note": "Vendor delivered the firewall configuration two days late, the second late delivery this month."})

    def test_only_quoted_and_new_proposals_survive(self):
        from services.ai.features.raid_proposals import FEATURE, fixture, refine
        out = json.loads(RAID_GOOD)
        out["proposals"] += [
            {"kind": "blocker", "title": "Site B building access missing", "detail": "x", "impact": "high", "evidence": "building access not granted yet"},
            {"kind": "risk", "title": "Data centre fire", "detail": "x", "impact": "high", "likelihood": "low", "evidence": "the server room caught fire"}]
        kept = refine(fixture(), out)
        self.assertEqual([p["title"] for p in kept["proposals"]], ["Decide whether the phase 2 scope changes", "Vendor deliveries keep slipping"])
        self.assertIsNone(kept["proposals"][0]["likelihood"])            # a decision has no likelihood
        self.assertEqual([g(fixture(), kept) for g in FEATURE.graders], [None, None])
        self.assertTrue(FEATURE.graders[0](fixture(), {"proposals": []}))   # finding nothing fails the test project

    def test_look_add_one_dismiss_one(self):
        from services.ai.health import heartbeat, validate_all, work_once
        self._project()
        self._enable()
        with self._ctx():
            from db import get_db
            heartbeat(get_db())
            self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
            self.assertEqual(validate_all(get_db())["features"]["raid_proposals"], "passed")
            self.server.by_prompt = {}
        self.assertEqual(self.client.post("/api/projects/1/ai/raid_proposals", json={}, headers=self._csrf()).status_code, 200)
        self.server.answers = [RAID_GOOD]
        with self._ctx():
            from db import get_db
            work_once(get_db())
        sug = self.client.get("/api/projects/1/ai/raid_proposals").get_json()["suggestion"]
        self.assertEqual(len(sug["payload"]["proposals"]), 2)
        p = sug["payload"]["proposals"][0]
        rid = self.client.post("/api/projects/1/raid", json={"kind": p["kind"], "title": p["title"], "detail": p["detail"], "impact": p["impact"]},
                               headers=self._csrf()).get_json()["id"]
        r = self.client.post(f"/api/projects/1/ai/suggestions/{sug['id']}/items/0", json={"decision": "accepted", "raid_id": rid}, headers=self._csrf())
        self.assertEqual(r.get_json()["status"], "new")                    # one still waiting
        r = self.client.post(f"/api/projects/1/ai/suggestions/{sug['id']}/items/1", json={"decision": "dismissed"}, headers=self._csrf())
        self.assertEqual(r.get_json()["status"], "used")
        self.assertIsNone(self.client.get("/api/projects/1/ai/raid_proposals").get_json()["suggestion"])
        with self._db() as con:
            self.assertEqual(con.execute("SELECT title FROM raid_items").fetchone()[0], "Decide whether the phase 2 scope changes")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'decide_ai_proposal'").fetchone()[0], 2)
        self.assertEqual(self.client.post(f"/api/projects/1/ai/suggestions/{sug['id']}/items/0", json={"decision": "accepted"}, headers=self._csrf()).status_code, 404)


class HealthExplainedTestCase(AITestBase):
    """Feature 3: why an amber or red rollout is amber or red."""
    isolate_features = False

    def test_graders_and_green_rollouts_are_skipped(self):
        from services.ai.client import AIError
        from services.ai.features.health_explained import FEATURE, fixture, gather
        good = json.loads(HEALTH_GOOD)
        self.assertEqual([g(fixture(), good) for g in FEATURE.graders], [None, None, None, None])
        self.assertTrue(FEATURE.graders[1](fixture(), {**good, "why": "The rollout is broadly on track."}))
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Quiet", "client": "C"})
        with self._ctx():
            with self.assertRaises(AIError) as e:
                gather(project_id=1)
        self.assertEqual(e.exception.kind, "skip")

    def test_an_amber_rollout_gets_its_explanation(self):
        from services.ai.health import heartbeat, run_feature_job, validate_all
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Late", "client": "C"})
        self.client.post("/api/projects/1/raid", json={"kind": "blocker", "title": "No building access", "impact": "high"}, headers=self._csrf())
        self._enable()
        self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
        with self._ctx():
            from db import get_db
            db = get_db()
            heartbeat(db)
            self.assertEqual(validate_all(db)["features"]["health_explained"], "passed")
            job = {"id": 0, "feature": "health_explained", "project_id": 1, "requested_by": None}
            self.assertIn("suggestion", run_feature_job(db, job))
        view = self.client.get("/api/projects/1/ai/health_explained").get_json()
        self.assertEqual(view["suggestion"]["payload"]["first_move"], "Chase the customer's design approval.")
        sent = json.loads(next(c for c in self.server.calls if c[3] and "You explain why" in c[3]["messages"][0]["content"] and "Late" in c[3]["messages"][1]["content"])[3]["messages"][1]["content"])
        self.assertEqual((sent["health"], sent["open_blockers"]), ("red", ["No building access"]))


class PortfolioNarrativeTestCase(AITestBase):
    """Feature 4: the weekly report's opening, written from the portfolio."""
    isolate_features = False

    def test_the_weekly_email_opens_with_it_only_while_the_ai_may_run(self):
        from services import weekly_report
        from services.ai.features.portfolio_narrative import FEATURE, fixture, gather
        from services.ai.health import heartbeat, run_feature_job, validate_all
        self.assertEqual([g(fixture(), json.loads(PORTFOLIO_GOOD)) for g in FEATURE.graders], [None, None, None, None])
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Rollout P", "client": "C"})
        with self._ctx():
            self.assertEqual(set(gather()), set(fixture()))
            self.assertNotIn("Written by AI", weekly_report.build()[1])           # AI off: the email as it always was
        self._enable()
        self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
        with self._ctx():
            from db import get_db
            db = get_db()
            heartbeat(db)
            self.assertEqual(validate_all(db)["features"]["portfolio_narrative"], "passed")
            self.assertEqual(run_feature_job(db, {"id": 0, "feature": "portfolio_narrative", "project_id": None, "requested_by": None})["model"], "P24-AI")
            self.assertEqual(run_feature_job(db, {"id": 0, "feature": "portfolio_narrative", "project_id": None, "requested_by": None}),
                             {"skipped": "nothing changed since the last answer"})
            html = weekly_report.build()[1]
            self.assertIn("EDR rollout moved from Kickoff to Deployment", html)
            self.assertIn("<li>Firewall refresh: get the change window approved</li>", html)
            self.assertIn("Written by AI (P24-AI)", html)
            self.client.post("/settings/ai/features/portfolio_narrative", data={})   # switched off: gone from the next email
            self.assertNotIn("Written by AI", weekly_report.build()[1])
        self.assertEqual(self.client.get("/api/projects/1/ai/portfolio_narrative").status_code, 404)   # not a per-rollout feature


class SignoffSummaryTestCase(AITestBase):
    """Feature 5: the sign-off summary, from customer-safe facts only."""
    isolate_features = False

    def test_graders_and_only_customer_safe_facts_reach_the_model(self):
        from services.ai.features.signoff_summary import FEATURE, fixture, gather
        good = json.loads(SIGNOFF_GOOD)
        self.assertEqual([g(fixture(), good) for g in FEATURE.graders if g(fixture(), good)], [])
        self.assertTrue(any(g(fixture(), {"summary": good["summary"].replace("4 days after the target of", "within the target of")}) for g in FEATURE.graders))   # a timing it made up
        self.assertTrue(FEATURE.graders[0](fixture(), {"summary": "All agreed items were delivered."}))
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Close me", "client": "Globex"})
        self.client.post("/projects/1/note", data={"note": "Internal: the vendor engineer was useless again"})
        self.client.post("/api/projects/1/raid", json={"kind": "issue", "title": "Internal margin problem", "impact": "high"}, headers=self._csrf())
        self.client.post("/api/projects/1/scope", json={"title": "Deploy sensors"}, headers=self._csrf())
        with self._ctx():
            facts = json.dumps(gather(project_id=1))
        self.assertIn("Deploy sensors", facts)
        self.assertNotIn("useless", facts)
        self.assertNotIn("margin", facts)

    def test_the_send_records_the_ai_draft_it_came_from(self):
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Close me", "client": "Globex"})
        with patch("graph.send_mail", return_value=(False, "not configured")):
            self.client.post("/projects/1/participants/invite", data={"email": "ann@globex.example", "name": "Ann", "role": "Customer"})
        h = self._csrf()
        self.client.post("/api/projects/1/scope", json={"title": "Deploy sensors"}, headers=h)
        item = self.client.get("/api/projects/1/scope").get_json()["items"][0]["id"]
        self.client.put(f"/api/projects/1/scope/{item}", json={"status": "delivered"}, headers=h)
        with self._db() as con:
            ann = con.execute("SELECT id FROM users WHERE email = 'ann@globex.example'").fetchone()[0]
            con.execute("INSERT INTO ai_suggestions (project_id, feature, payload, model, status, created_at) VALUES (1, 'signoff_summary', ?, 'P24-AI', 'new', '2026-10-08')",
                        (SIGNOFF_GOOD,))
            # a sign-off is sent from the stage before the finish (D5)
            con.execute("UPDATE projects SET stage = (SELECT name FROM project_stages WHERE project_id = 1 ORDER BY position DESC LIMIT 1 OFFSET 1) WHERE id = 1")
        r = self.client.post("/api/projects/1/signoff", json={"summary": "Edited AI words.", "signer_id": ann, "counter_id": 1, "ai_suggestion": 1}, headers=h)
        self.assertEqual(r.get_json()["version"], 1)
        with self._db() as con:
            self.assertEqual(con.execute("SELECT status FROM ai_suggestions WHERE id = 1").fetchone()[0], "used")
            self.assertIn("from AI draft 1 (P24-AI), edited by", con.execute("SELECT details FROM audit_logs WHERE action = 'signoff_send'").fetchone()[0])


class CustomerWordsTestCase(AITestBase):
    """Feature 6: the report's words, as typed, made fit for the customer."""
    isolate_features = False

    def test_graders_catch_names_and_blame_and_dropped_facts(self):
        from services.ai.features.customer_words import FEATURE, fixture
        good = json.loads(CUSTOMER_GOOD)
        self.assertEqual([g(fixture(), good) for g in FEATURE.graders], [None] * len(FEATURE.graders))
        self.assertTrue(FEATURE.graders[1](fixture(), {**good, "summary": good["summary"] + " Ravi was useless."}))
        self.assertTrue(FEATURE.graders[0](fixture(), {**good, "summary": "Design slipped."}))

    def test_tidy_the_typed_words_then_save_them(self):
        from services.ai.health import heartbeat, validate_all, work_once
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Rollout C", "client": "Northwind"})
        self._enable()
        self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
        with self._ctx():
            from db import get_db
            heartbeat(get_db())
            self.assertEqual(validate_all(get_db())["features"]["customer_words"], "passed")
        h = self._csrf()
        self.assertEqual(self.client.post("/api/projects/1/ai/customer_words", json={}, headers=h).status_code, 400)   # nothing sent to tidy
        typed = {"summary": "Ravi was useless again, design 2 days late.", "next_steps": "Chase them", "asks": "Approve ASAP"}
        self.assertEqual(self.client.post("/api/projects/1/ai/customer_words", json={"input": typed}, headers=h).status_code, 200)
        with self._ctx():
            from db import get_db
            work_once(get_db())
        sent = json.loads([c for c in self.server.calls if c[3] and "You edit the status words" in c[3]["messages"][0]["content"]][-1][3]["messages"][1]["content"])
        self.assertEqual(sent["words"], {"summary": typed["summary"], "next_steps": ["Chase them"], "asks": ["Approve ASAP"]})
        sug = self.client.get("/api/projects/1/ai/customer_words").get_json()["suggestion"]
        self.assertEqual(sug["payload"]["asks"][1], "Grant building access for Site B")
        r = self.client.post("/api/projects/1/rollout-report", json={"summary": sug["payload"]["summary"], "next_steps": "", "asks": "", "ai_suggestion": sug["id"]}, headers=h)
        self.assertEqual(r.status_code, 200)
        with self._db() as con:
            self.assertIn(f"from AI draft {sug['id']}", con.execute("SELECT details FROM audit_logs WHERE action = 'save_report'").fetchone()[0])


class DocTextTestCase(unittest.TestCase):
    """services/doctext: text out of uploads, safely."""

    def _file(self, name, data):
        d = tempfile.mkdtemp()
        path = os.path.join(d, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def test_each_kind_of_file_and_a_broken_one(self):
        import zipfile as zf
        from services.doctext import extract_file
        from services.pdf import report_pdf
        pdf = self._file("sow.pdf", report_pdf("Scope of work", ["Deploy EDR to 500 endpoints", "Customer provides admin credentials"], "footer"))
        self.assertIn("Deploy EDR to 500 endpoints", extract_file(pdf, "pdf")[0])
        w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        docx = self._file("sow.docx", b"")
        with zf.ZipFile(docx, "w") as z:
            z.writestr("word/document.xml", f'<w:document xmlns:w="{w}"><w:body><w:p><w:r><w:t>Onboard all </w:t></w:r><w:r><w:t>500 endpoints</w:t></w:r></w:p>'
                                            f'<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Wave 1</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
        self.assertEqual(extract_file(docx, ".DOCX")[0], "Onboard all 500 endpoints\nWave 1")
        from openpyxl import Workbook
        wb = Workbook()
        wb.active.append(["Item", "Qty"]); wb.active.append(["Sensors", 500])
        xlsx = os.path.join(tempfile.mkdtemp(), "boq.xlsx"); wb.save(xlsx)
        self.assertIn("Sensors | 500", extract_file(xlsx, "xlsx")[0])
        eml = self._file("m.eml", b"From: a@x.example\r\nSubject: Scope\r\nContent-Type: text/plain\r\n\r\nPlease add the Abu Dhabi office.\r\n")
        self.assertIn("Scope", extract_file(eml, "eml")[0])
        self.assertEqual(extract_file(self._file("bad.pdf", b"%PDF-1.4 not really"), "pdf")[0], "")
        self.assertIn("could not be read", extract_file(self._file("bad.docx", b"not a zip"), "docx")[1])
        self.assertIn("not read", extract_file(self._file("x.png", b"\x89PNG"), "png")[1])


class SowPlanTestCase(AITestBase):
    """Feature 7: a plan suggested from the PO and the scope of work."""
    isolate_features = False

    def test_check_step_drops_prices_inventions_and_unknown_stages(self):
        from services.ai.features.sow_plan import FEATURE, chunks, fixture, merge, refine
        good = refine(fixture(), json.loads(SOW_GOOD))
        self.assertEqual([g(fixture(), good) for g in FEATURE.graders], [None, None, None, None])
        self.assertEqual([t["stage"] for t in good["tasks"]], ["Design", "Deployment"])
        bad = json.loads(SOW_GOOD)
        bad["scope_items"] += [{"title": "Fixed fee", "detail": "AED 184,000", "quote": "The total fixed fee is AED 184,000"},
                               {"title": "Firewalls in Riyadh", "quote": "install firewalls in the Riyadh office"}]
        bad["tasks"][0]["stage"] = "Wave 1"
        kept = refine(fixture(), bad)
        self.assertEqual(len(kept["scope_items"]), 3)
        self.assertIsNone(kept["tasks"][0]["stage"])
        long = {**fixture(), "text": ("A paragraph about endpoints. " * 40 + "\n") * 25 + "One very long line. " * 1200}
        with self._ctx():
            parts = chunks(long)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p["text"]) <= 12000 for p in parts))
        self.assertEqual("".join(p["text"] for p in parts).replace("\n", ""), long["text"].replace("\n", ""))   # nothing dropped
        self.assertEqual(merge([{"scope_items": [1], "tasks": []}, {"scope_items": [2]}])["scope_items"], [1, 2])

    def test_pick_documents_read_them_and_take_the_plan(self):
        from services.ai.health import heartbeat, validate_all, work_once
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "EDR rollout", "client": "Globex"})
        sow = json.loads(json.dumps(__import__("services.ai.features.sow_plan", fromlist=["fixture"]).fixture()["text"]))
        self.client.post("/projects/1/documents", data={"category": "Deliverable", "file": (io.BytesIO(sow.encode()), "Globex SOW v2.txt")},
                         content_type="multipart/form-data")
        self._enable()
        self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
        with self._ctx():
            from db import get_db
            heartbeat(get_db())
            self.assertEqual(validate_all(get_db())["features"]["sow_plan"], "passed")
        view = self.client.get("/api/projects/1/ai/sow_plan").get_json()
        docs = {d["filename"]: d for d in view["options"]["documents"]}
        self.assertTrue(docs["Globex SOW v2.txt"]["likely"])
        h = self._csrf()
        self.assertEqual(self.client.post("/api/projects/1/ai/sow_plan", json={"input": {"document_ids": [docs["Globex SOW v2.txt"]["id"]]}}, headers=h).status_code, 200)
        with self._ctx():
            from db import get_db
            work_once(get_db())
            self.assertEqual(get_db().execute("SELECT error FROM doc_text").fetchone()[0], None)   # read once, kept
        sug = self.client.get("/api/projects/1/ai/sow_plan").get_json()["suggestion"]
        self.assertEqual(len(sug["payload"]["scope_items"]), 3)
        self.assertNotIn("184", json.dumps(sug["payload"]))
        self.assertEqual(self.client.post(f"/api/projects/1/ai/suggestions/{sug['id']}/close", json={"taken": 4}, headers=h).status_code, 200)
        with self._db() as con:
            self.assertEqual(con.execute("SELECT status FROM ai_suggestions WHERE id = ?", (sug["id"],)).fetchone()[0], "used")
            self.assertIn("4 item(s) taken", con.execute("SELECT details FROM audit_logs WHERE action = 'close_ai_draft'").fetchone()[0])

    def test_document_text_goes_with_its_document(self):
        from datetime import datetime, timedelta
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "P", "client": "C"})
        with self._db() as con:
            con.execute("INSERT INTO doc_text (document_id, project_id, chars, text, extracted_at) VALUES (1, 1, 3, 'abc', '2026-10-08')")
            con.execute("UPDATE documents SET deleted_at = ? WHERE id = 1", ((datetime.utcnow() - timedelta(days=1)).isoformat(),))
        with self._ctx():
            db_module.cleanup_soft_deletes()
        with self._db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM doc_text").fetchone()[0], 0)


class AIAlertsTestCase(AITestBase):
    """Feature 8: bottleneck rules fire (Layer A); the AI explains and notices (Layer B)."""
    isolate_features = False

    def _project(self, name="Stuck"):
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": name, "client": "C"})

    def _alerts(self):
        from services.alerts import build_alerts
        with self._ctx():
            from db import get_db
            rows = get_db().execute("SELECT * FROM projects WHERE deleted_at IS NULL").fetchall()
            return {k: [p["name"] for p in v] for k, v in build_alerts(rows).items()}

    def test_each_bottleneck_fires_past_its_wait_and_not_before(self):
        from datetime import timedelta
        from policies import local_today
        self._project()
        with patch("graph.send_mail", return_value=(False, "not configured")):
            self.client.post("/projects/1/participants/invite", data={"email": "ann@c.example", "name": "Ann", "role": "Customer"})
        with self._ctx():
            today = local_today()
        ago = lambda n: (today - timedelta(days=n)).isoformat()   # noqa: E731
        with self._db() as con:
            stage = con.execute("SELECT stage FROM projects WHERE id = 1").fetchone()[0]
            ann = con.execute("SELECT id FROM users WHERE email = 'ann@c.example'").fetchone()[0]
            con.execute("INSERT INTO stage_approvals (project_id, stage, status, requested_by, requested_at) VALUES (1, ?, 'pending', 'admin', ?)", (stage, ago(2)))
            con.execute("INSERT INTO raid_items (project_id, kind, title, status, created_by, created_at, updated_at) VALUES (1, 'blocker', 'No access', 'open', 'admin', ?, ?)", (ago(1), ago(1)))
            con.execute("INSERT INTO tasks (project_id, title, due_date, created_at, created_by) VALUES (1, 'Nobody owns me', ?, ?, 'admin')", (ago(1), ago(5)))
            con.execute("INSERT INTO tasks (project_id, title, due_date, assignee_id, created_at, created_by) VALUES (1, 'Customer sends data', ?, ?, ?, 'admin')", (ago(2), ann, ago(5)))
        quiet = self._alerts()
        for rule in ("approval_waiting", "blocker_open", "task_unowned", "customer_quiet"):
            self.assertEqual(quiet[rule], [], rule)                     # each still inside its wait
        with self._db() as con:
            con.execute("UPDATE stage_approvals SET requested_at = ?", (ago(6),))
            con.execute("UPDATE raid_items SET created_at = ?", (ago(4),))
            con.execute("UPDATE tasks SET due_date = ? WHERE title = 'Nobody owns me'", (ago(2),))
            con.execute("UPDATE tasks SET due_date = ? WHERE title = 'Customer sends data'", (ago(4),))
        loud = self._alerts()
        for rule in ("approval_waiting", "blocker_open", "task_unowned", "customer_quiet"):
            self.assertEqual(loud[rule], ["Stuck"], rule)
        with self._db() as con:
            kinds = {r[0] for r in con.execute("SELECT alert_type FROM alert_type_settings")}
        self.assertTrue({"approval_waiting", "blocker_open", "task_unowned", "customer_quiet"} <= kinds)   # their settings rows survive start-up

    def test_a_new_alert_carries_the_ai_reason_when_there_is_one(self):
        from services.ai.health import heartbeat, validate_all
        from services.alerts import sync_alerts_to_db
        self._project()
        self._enable()
        self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
        with self._ctx():
            from db import get_db
            db = get_db()
            heartbeat(db)
            validate_all(db)
            db.execute("INSERT INTO ai_suggestions (project_id, feature, payload, status, created_at) VALUES (1, 'health_explained', ?, 'new', datetime('now'))", (HEALTH_GOOD,))
            db.commit()
            project = db.execute("SELECT * FROM projects WHERE id = 1").fetchone()
            sync_alerts_to_db({"blocker_open": [project]})
            body = db.execute("SELECT body FROM notifications WHERE kind = 'alert' ORDER BY id DESC").fetchone()[0]
        self.assertIn("First move: Chase the customer's design approval.", body)

    def test_the_night_shift_tells_the_pm_what_it_noticed(self):
        from services.ai.health import heartbeat, run_feature_job, validate_all
        self._project()
        self.client.post("/projects/1/note", data={"note": "Customer asked whether the phase 2 scope can change to add the two clinics."})
        self.client.post("/projects/1/note", data={"note": "Vendor delivered late, the second late delivery this month."})
        self._enable()
        self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
        with self._ctx():
            from db import get_db
            db = get_db()
            heartbeat(db)
            validate_all(db)
            run_feature_job(db, {"id": 0, "feature": "raid_proposals", "project_id": 1, "requested_by": None})
            n = db.execute("SELECT title, body, link FROM notifications WHERE title LIKE 'AI noticed%'").fetchone()
            run_feature_job(db, {"id": 0, "feature": "raid_proposals", "project_id": 1, "requested_by": "admin"})   # asked for on the page: no second notice
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notifications WHERE title LIKE 'AI noticed%'").fetchone()[0], 1)
        self.assertEqual(n[0], "AI noticed 2 things in the notes of Stuck that the register does not hold")
        self.assertIn("Vendor deliveries keep slipping", n[1])
        self.assertEqual(n[2], "/projects/1#raid")


class AIGuideRulesTestCase(AITestBase):
    """The AI server's integration guide (8 Oct 2026): identity line, input cap,
    reply cap, a log of every request, cancel."""
    isolate_features = False

    def _ready(self):
        from services.ai.health import heartbeat, validate_all
        self._enable()
        self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
        with self._ctx():
            from db import get_db
            heartbeat(get_db())
            return validate_all(get_db())

    def test_every_request_starts_with_the_identity_and_fits_the_caps(self):
        self._ready()
        bodies = [c[3] for c in self.server.calls if c[3]]
        self.assertTrue(bodies)
        for b in bodies:
            self.assertTrue(b["messages"][0]["content"].startswith("You are P24x7-AI, the assistant for Odin."), b["messages"][0]["content"][:60])
            self.assertLessEqual(len(b["messages"][1]["content"]), 12000)
            self.assertLessEqual(b["max_tokens"], 4096)

    def test_fit_trims_the_longest_text_then_the_longest_list(self):
        from services.ai import fit
        big = {"name": "keep me", "notes": [{"text": "x" * 3000}, {"text": "y" * 3000}], "list": list(range(400))}
        out = fit(big, 4000)
        self.assertLessEqual(len(json.dumps(out, ensure_ascii=False)), 4000)
        self.assertEqual(out["name"], "keep me")
        self.assertEqual(len(big["notes"][0]["text"]), 3000)                # the caller's inputs are not touched

    def test_every_request_is_logged(self):
        self._ready()
        self.server.answers, self.server.by_prompt = ["not json", "still not json"], {}
        from services.ai import run, FEATURES
        from services.ai.client import AIError
        with self._ctx():
            with self.assertRaises(AIError):
                run(FEATURES["health_explained"], FEATURES["health_explained"].fixture(), log={"project_id": 7, "user": "pm1"})
        with self._db() as con:
            rows = con.execute("SELECT feature, ok, error, username, project_id, input_chars FROM ai_calls ORDER BY id").fetchall()
        self.assertGreaterEqual(len(rows), 9)                                 # smoke + every feature, then two failed tries
        self.assertEqual([tuple(r)[:5] for r in rows[-2:]], [("health_explained", 0, "answer was not JSON", "pm1", 7)] * 2)
        self.assertTrue(all(r["input_chars"] > 0 for r in rows))
        view = self.client.get("/api/settings/ai").get_json()["usage"]
        self.assertEqual((view["calls"], view["failed"]), (len(rows), 2))

    def test_cancel_a_waiting_draft_and_a_running_one(self):
        from services.ai.health import cancel, run_feature_job, work_once
        self._ready()
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "R", "client": "C"})
        h = self._csrf()
        job = self.client.post("/api/projects/1/ai/weekly_words", json={}, headers=h).get_json()["job"]
        self.assertEqual(self.client.post(f"/api/projects/1/ai/jobs/{job}/cancel", json={}, headers=h).status_code, 200)
        calls = len(self.server.calls)
        with self._ctx():
            from db import get_db
            db = get_db()
            self.assertIsNone(work_once(db))                                   # a cancelled job never runs
            self.assertEqual(len(self.server.calls), calls)
            job = self.client.post("/api/projects/1/ai/weekly_words", json={}, headers=h).get_json()["job"]
            db.execute("UPDATE ai_jobs SET status = 'running' WHERE id = ?", (job,)); db.commit()
            cancel(db, job)                                                    # cancelled while the model answers
            row = db.execute("SELECT * FROM ai_jobs WHERE id = ?", (job,)).fetchone()
            self.assertEqual(run_feature_job(db, row), {"skipped": "cancelled"})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_suggestions").fetchone()[0], 0)
        with self._db() as con:
            self.assertIsNotNone(con.execute("SELECT 1 FROM audit_logs WHERE action = 'cancel_ai_draft'").fetchone())


class ChaseDraftTestCase(AITestBase):
    """Feature 9: a chase email about what waits on the customer."""
    isolate_features = False

    def test_what_is_waiting_and_the_graders(self):
        from datetime import timedelta
        from policies import local_today
        from services.ai.client import AIError
        from services.ai.features.chase_draft import FEATURE, fixture, gather, options
        good = json.loads(CHASE_GOOD)
        self.assertEqual([g(fixture(), good) for g in FEATURE.graders if g(fixture(), good)], [])
        self.assertTrue(FEATURE.graders[1](fixture(), {**good, "body": good["body"] + " This is urgent!"}))
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Waiting", "client": "C"})
        with self._ctx():
            today = local_today()
            self.assertEqual(options(1)["waiting"], [])
            with self.assertRaises(AIError) as e:
                gather(project_id=1)
            self.assertEqual(e.exception.kind, "skip")
        with patch("graph.send_mail", return_value=(False, "not configured")):
            self.client.post("/projects/1/participants/invite", data={"email": "ann@c.example", "name": "Ann Lee", "role": "Customer"})
        with self._db() as con:
            stage = con.execute("SELECT stage FROM projects WHERE id = 1").fetchone()[0]
            ann = con.execute("SELECT id FROM users WHERE email = 'ann@c.example'").fetchone()[0]
            con.execute("INSERT INTO stage_approvals (project_id, stage, status, requested_by, requested_at) VALUES (1, ?, 'pending', 'admin', ?)",
                        (stage, (today - timedelta(days=9)).isoformat()))
            con.execute("INSERT INTO tasks (project_id, title, due_date, assignee_id, created_at, created_by) VALUES (1, 'Send the log samples', ?, ?, ?, 'admin')",
                        ((today - timedelta(days=4)).isoformat(), ann, today.isoformat()))
        with self._ctx():
            facts = gather(project_id=1)
        self.assertEqual(facts["customer_contact"], "Ann Lee")
        self.assertEqual([w.get("days_waiting", w.get("days_overdue")) for w in facts["waiting_on_the_customer"]], [9, 4])
        view = self.client.get("/api/projects/1/ai/chase_draft").get_json()
        self.assertEqual(view["options"]["contact"], {"name": "Ann Lee", "email": "ann@c.example"})


class MorningBriefTestCase(AITestBase):
    """Feature 10: one brief a working morning for each person with open rollouts."""
    isolate_features = False

    def test_who_when_and_where_it_lands(self):
        from datetime import datetime
        from services.ai.features.morning_brief import FEATURE, fixture, gather, people
        from services.ai.health import heartbeat, tick, validate_all, work_once
        good = json.loads(BRIEF_GOOD)
        self.assertEqual([g(fixture(), good) for g in FEATURE.graders if g(fixture(), good)], [])
        self.assertTrue(FEATURE.graders[1](fixture(), {**good, "brief": good["brief"] + " SIEM is 4 days over its SLA."}))   # the mixed-up numbers
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Mine", "client": "C"})
        self._enable()
        self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
        with self._ctx():
            from db import get_db
            db = get_db()
            self.assertEqual(people(db), [1])
            self.assertEqual(gather(user_id=1)["rollouts"][0]["name"], "Mine")
            heartbeat(db)
            self.assertEqual(validate_all(db)["features"]["morning_brief"], "passed")
            for k in ("ai.validate.last_date", "ai.night.last_date"):
                db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, '2026-10-08')", (k,))
            db.commit()
            with patch("services.ai.health.work_once", return_value=None):
                tick(db, now_local=datetime(2026, 10, 8, 7, 0))        # before the time: nothing
                self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_jobs WHERE feature = 'morning_brief'").fetchone()[0], 0)
                tick(db, now_local=datetime(2026, 10, 8, 7, 31))       # a Thursday, a working day
                tick(db, now_local=datetime(2026, 10, 8, 7, 40))       # once a day
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_jobs WHERE feature = 'morning_brief'").fetchone()[0], 1)
            while work_once(db):
                pass
            n = db.execute("SELECT kind, title, body FROM notifications WHERE kind = 'brief'").fetchone()
        self.assertEqual(n[1], "Your morning brief")
        self.assertIn("First move:", n[2])
        self.assertIn("brief", [k["key"] for k in self.client.get("/api/account").get_json()["email_kinds"]])

    def test_no_brief_on_a_day_off(self):
        from datetime import datetime
        from services.ai.health import heartbeat, tick
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Mine", "client": "C"})
        self._enable()
        with self._ctx():
            from db import get_db
            db = get_db()
            heartbeat(db)
            with patch("services.ai.health.work_once", return_value=None):
                tick(db, now_local=datetime(2026, 10, 10, 8, 0))       # a Saturday
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_jobs WHERE feature = 'morning_brief'").fetchone()[0], 0)


class CatchUpTestCase(AITestBase):
    """Feature 11: a one-page brief on a rollout."""
    isolate_features = False

    def test_odin_writes_who_waits_and_trims_guesses(self):
        from services.ai.features.catch_up import FEATURE, fixture, gather, refine
        out = refine(fixture(), json.loads(CATCHUP_GOOD))
        self.assertEqual(out["watch_out"][0], "No building access at Site B.")          # the guess is gone, the fact stays
        self.assertEqual(out["waiting"][0], "Ann Lee (customer): approval of the Design stage, asked 29 Sep 2026, 9 d waiting")
        self.assertEqual([g(fixture(), out) for g in FEATURE.graders if g(fixture(), out)], [])
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Handover", "client": "C"})
        with self._ctx():
            facts = gather(project_id=1)
        self.assertEqual(set(facts), set(fixture()))
        self.assertEqual(facts["team"][0]["role"], "Project manager")

    def test_a_viewer_gets_a_quiet_no_not_an_error(self):
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Seen", "client": "C"})
        self.client.post("/users", data={"username": "vic", "name": "Vic", "password": STRONG_PASSWORD, "role": "Viewer", "email": "vic@x.example"})
        viewer = app_module.app.test_client()
        viewer.post("/login", data={"username": "vic", "password": STRONG_PASSWORD})
        r = viewer.get("/api/projects/1/ai/chase_draft")
        self.assertEqual((r.status_code, r.get_json()["available"], r.get_json()["suggestion"]), (200, False, None))
        self.assertEqual(viewer.get("/api/projects/1/ai/catch_up").status_code, 200)                      # everyone who sees the rollout
        self.assertEqual(viewer.post("/api/projects/1/ai/chase_draft", json={}, headers={"X-CSRF-Token": viewer.get("/api/session").get_json()["csrf"]}).status_code, 403)


class SlaCalibrationTestCase(AITestBase):
    """Feature 12: SLA proposals from history; the AI words them."""
    isolate_features = False

    def _history(self, days_in_first_stage):
        """Rollouts on the first template that each spent N calendar days (Mon start) in its first stage."""
        with self._db() as con:
            tid = con.execute("SELECT id FROM stage_templates ORDER BY id LIMIT 1").fetchone()[0]
            first, second = [r[0] for r in con.execute("SELECT name FROM stage_template_stages WHERE template_id = ? ORDER BY position LIMIT 2", (tid,))]
        for i, d in enumerate(days_in_first_stage):
            self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": f"R{i}", "client": "C"})
        with self._db() as con:
            ids = [r[0] for r in con.execute("SELECT id FROM projects ORDER BY id")]
            for pid, d in zip(ids, days_in_first_stage):
                start = "2026-06-01T09:00:00"                                         # a Monday
                left = (datetime(2026, 6, 1, 9) + timedelta(days=d)).isoformat()
                con.execute("UPDATE projects SET stage_template_id = ?, created_at = ?, stage = ?, updated_at = ? WHERE id = ?", (tid, start, second, left, pid))
                con.execute("DELETE FROM status_notes WHERE project_id = ?", (pid,))
                con.execute("INSERT INTO status_notes (project_id, stage, note, author, created_at, prev_stage) VALUES (?, ?, 'moved', 'admin', ?, ?)", (pid, second, left, first))
                con.execute("UPDATE stage_template_stages SET sla_days = 2 WHERE template_id = ? AND name = ?", (tid, first))
        return tid, first

    def test_proposals_count_working_days_and_need_enough_history(self):
        from services.sla_calibration import proposals
        tid, first = self._history([7, 7])                                       # two visits: not enough
        with self._ctx():
            self.assertEqual(proposals(), [])
        self.tearDown(); self.setUp()
        tid, first = self._history([7, 7, 14, 3, 7])                              # Mon + 7 = 5 working days; +14 = 10; +3 = 3
        with self._ctx():
            p = [x for x in proposals() if x["stage"] == first][0]
        self.assertEqual((p["current"], p["visits"], p["median"], p["p80"], p["proposed"], p["unit"]), (2, 5, 5, 5, 5, "working days"))

    def test_reasons_join_their_proposals_and_the_graders(self):
        from services.ai.features.sla_calibration import FEATURE, fixture, refine
        good = {"reasons": ["Design took a median of 8 working days over 6 rollouts and 11 or fewer in 80% of them; today's 6 is shorter than most rollouts achieve.",
                            "Hand-over took a median of 2 working days over 5 rollouts and 3 or fewer in 80% of them; today's 10 is longer than most rollouts need."]}
        out = refine(fixture(), good)
        self.assertEqual(list(out["reasons"]), ["1:2:11", "1:5:3"])
        self.assertEqual([g(fixture(), out) for g in FEATURE.graders if g(fixture(), out)], [])
        self.assertTrue(FEATURE.graders[0](fixture(), refine(fixture(), {"reasons": good["reasons"][:1]})))     # one reason missing
        self.assertTrue(FEATURE.graders[2](fixture(), refine(fixture(), {"reasons": [good["reasons"][0], "Hand-over SLA is exceeded."]})))
        self._history([7, 7, 14, 3, 7])
        rows = self.client.get("/api/settings/sla-proposals").get_json()["proposals"]
        self.assertTrue(rows and rows[0]["reason"] is None)                       # no AI answer yet: the numbers alone


class AskRolloutTestCase(AITestBase):
    """Phase 2: a question answered only from the rollout's own records."""
    isolate_features = False

    def test_finds_the_passages_cites_them_and_keeps_links_from_the_model(self):
        from services.ai import messages_for
        from services.ai.features.ask_rollout import FEATURE, fixture, gather, refine
        good = refine(fixture(), json.loads(ASK_GOOD))
        self.assertEqual([g(fixture(), good) for g in FEATURE.graders if g(fixture(), good)], [])
        self.assertEqual([x["href"] for x in good["sources"]], ["/projects/1#plan", "/projects/1"])
        nothing = refine(fixture(), {"answer": "The records do not say.", "sources": [], "found": True})
        self.assertFalse(nothing["found"])                                       # "found" needs a real source
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Asked", "client": "C"})
        self.client.post("/projects/1/note", data={"note": "Vendor delivered the firewall configuration two days late."})
        self.client.post("/projects/1/note", data={"note": "Lunch order for the workshop: pizza."})
        with self._ctx():
            facts = gather(project_id=1, given={"question": "Why was the firewall configuration late?"})
            sent = messages_for(FEATURE, facts)[1]["content"]
        self.assertEqual([p["text"] for p in facts["passages"]], ["Vendor delivered the firewall configuration two days late."])   # not the pizza
        self.assertNotIn("_links", sent)
        self.assertNotIn("href", sent)

    def test_asking_needs_a_question(self):
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Asked", "client": "C"})
        self._enable()
        from services.ai.health import heartbeat, run_feature_job
        with self._ctx():
            from db import get_db
            heartbeat(get_db())
            get_db().execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('ai.feature.ask_rollout.force', '1')"); get_db().commit()
            r = run_feature_job(get_db(), {"id": 0, "feature": "ask_rollout", "project_id": 1, "requested_by": "admin", "payload": json.dumps({"input": {"question": "?"}})})
        self.assertEqual(r, {"skipped": "Ask a question first"})


class NotesToTasksTestCase(AITestBase):
    """Phase 2: the actions in pasted minutes, as tasks the PM ticks."""
    isolate_features = False

    def test_owner_stage_and_date_are_odins_and_inventions_are_dropped(self):
        from services.ai.features.notes_to_tasks import FEATURE, fixture, refine
        with self._ctx():
            with patch("policies.local_today", return_value=date(2026, 10, 8)):
                out = refine(fixture(), json.loads(NOTES_GOOD))
        rows = [(t["title"], t["owner"], t["assignee_id"], t["stage"], t["due_date"]) for t in out["tasks"]]
        self.assertEqual(rows, [("Cable the Site B racks", "Omar Haddad", 2, "Build", "2026-10-13"),
                                ("Send the log samples", "Ann Lee", 3, "Design", "2026-10-10"),
                                ("Update the design document", "Sam Rivera", 1, "Design", None)])   # Bob's action is not in the minutes
        self.assertEqual([g(fixture(), out) for g in FEATURE.graders if g(fixture(), out)], [])

    def test_paste_find_and_add(self):
        from services.ai.health import heartbeat, validate_all, work_once
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": "Minutes", "client": "C"})
        self._enable()
        self.server.by_prompt = {**ANSWERS, "You write the weekly status words": WeeklyWordsTestCase.GOOD}
        with self._ctx():
            from db import get_db
            heartbeat(get_db())
            self.assertEqual(validate_all(get_db())["features"]["notes_to_tasks"], "passed")
        h = self._csrf()
        minutes = "Omar to cable the Site B racks by 13 Oct once access is granted. Sam to update the design document with the new retention period."
        self.assertEqual(self.client.post("/api/projects/1/ai/notes_to_tasks", json={"input": {"text": minutes}}, headers=h).status_code, 200)
        with self._ctx():
            from db import get_db
            work_once(get_db())
        tasks = self.client.get("/api/projects/1/ai/notes_to_tasks").get_json()["suggestion"]["payload"]["tasks"]
        self.assertEqual([t["title"] for t in tasks], ["Cable the Site B racks", "Update the design document"])   # only actions in these minutes
        self.assertEqual(self.client.post("/projects/1/tasks", json={"title": tasks[0]["title"], "stage": tasks[0]["stage"] or "", "due_date": tasks[0]["due_date"]},
                                          headers=h).status_code, 200)
        with self._db() as con:
            self.assertEqual(con.execute("SELECT title FROM tasks").fetchone()[0], "Cable the Site B racks")


class LessonsTestCase(AITestBase):
    """Phase 2: the lessons library and similar rollouts."""
    isolate_features = False

    def _new(self, name, product, vendor="Contoso", client="Globex"):
        self.client.post("/projects/new", data={"po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"), "name": name, "client": client})
        with self._db() as con:
            con.execute("UPDATE projects SET product_name = ?, vendor_name = ? WHERE name = ?", (product, vendor, name))

    def test_drafted_lessons_need_evidence(self):
        from services.ai.features.lessons import FEATURE, fixture, refine
        out = refine(fixture(), json.loads(LESSONS_GOOD))
        self.assertEqual([l["text"] for l in out["lessons"]][-1], "Hold daily stand-ups with the vendor during Build.")   # the invented one is gone
        self.assertEqual(len(out["lessons"]), 3)
        self.assertEqual([g(fixture(), out) for g in FEATURE.graders if g(fixture(), out)], [])

    def test_save_find_in_similar_rollouts_and_outlive_the_rollout(self):
        from datetime import datetime, timedelta
        self._new("EDR Globex", "Defender")
        self._new("EDR Initech", "Defender", client="Initech")
        self._new("Email Hooli", "Mimecast", vendor="Other", client="Hooli")
        h = self._csrf()
        r = self.client.post("/api/projects/1/lessons", json={"items": [{"kind": "avoid", "text": "Ask for local admin rights at kickoff.", "evidence": "Pilot waited 6 days"}]}, headers=h)
        self.assertEqual(r.get_json()["saved"], 1)
        self.client.post("/api/projects/1/raid", json={"kind": "blocker", "title": "Firewall change approval", "impact": "high"}, headers=h)
        sim = self.client.get("/api/projects/2/lessons").get_json()["similar"]
        self.assertEqual([(x["name"], x["why"]) for x in sim], [("EDR Globex", ["same product", "same template", "same vendor"])])   # not the email rollout
        self.assertEqual(sim[0]["lessons"][0]["text"], "Ask for local admin rights at kickoff.")
        self.assertEqual(sim[0]["risks"][0]["title"], "Firewall change approval")
        with self._db() as con:
            self.assertIsNotNone(con.execute("SELECT 1 FROM audit_logs WHERE action = 'save_lessons'").fetchone())
            con.execute("UPDATE projects SET deleted_at = ? WHERE id = 1", ((datetime.utcnow() - timedelta(days=1)).isoformat(),))
        with self._ctx():
            db_module.cleanup_soft_deletes()
        with self._db() as con:
            self.assertEqual(tuple(con.execute("SELECT project_id, project_name, text FROM lessons").fetchone()), (None, "EDR Globex", "Ask for local admin rights at kickoff."))

    def test_partners_never_see_lessons(self):
        self._new("EDR Globex", "Defender")
        with patch("graph.send_mail", return_value=(False, "not configured")):
            self.client.post("/projects/1/participants/invite", data={"email": "ann@globex.example", "name": "Ann", "role": "Customer"})
        from security import issue_login_link
        with self._db() as con:
            uid = con.execute("SELECT id FROM users WHERE email = 'ann@globex.example'").fetchone()[0]
        with app_module.app.test_request_context():
            link = issue_login_link(uid)
        ann = app_module.app.test_client()
        ann.post(f"/auth/link/{link}")
        self.assertEqual(ann.get("/api/projects/1/lessons").status_code, 404)


class TestReviewAccessScope(unittest.TestCase):
    """Review of 14 Oct 2026, P2-6 to P2-8: guest vendor link scope, the role
    matrix on routes that only checked login, and /api/flow stage names."""
    new_project = ContactsAndProjectMetaTestCase.new_project
    raw_db = ContactsAndProjectMetaTestCase.raw_db
    _make_user = ContactsAndProjectMetaTestCase._make_user
    _api_client = ContactsAndProjectMetaTestCase._api_client
    _invite = ContactsAndProjectMetaTestCase._invite
    _link_for = ContactsAndProjectMetaTestCase._link_for
    _external_client = ContactsAndProjectMetaTestCase._external_client
    _ext = ContactsAndProjectMetaTestCase._ext

    def setUp(self):
        fd, db_module.DB_PATH = tempfile.mkstemp()
        os.close(fd)
        os.remove(db_module.DB_PATH)
        isolate_uploads(self)
        app_module.init_db()
        settle_seed_admin()
        self.client = app_module.app.test_client()
        self.client.post("/login", data={"username": "admin", "password": "changeme"})

    def tearDown(self):
        os.unlink(db_module.DB_PATH)

    def test_vendor_link_dies_off_outsourced_and_guest_writes_stop_at_the_terminal_stage(self):
        self.new_project(name="V", client="C", delivery_mode="Outsourced", outsourcer_name="VendorCo")
        with self.raw_db() as db:
            vendor, customer = db.execute("SELECT access_token, customer_token FROM projects WHERE id=1").fetchone()
            stages = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        g = app_module.app.test_client()
        self.assertEqual(g.get(f"/guest/{vendor}").status_code, 200)
        with self.raw_db() as db:
            db.execute("UPDATE projects SET delivery_mode='Distribution/MSSP' WHERE id=1"); db.commit()
        form = {"stage": stages[1], "author": "Sam"}
        self.assertEqual(g.get(f"/guest/{vendor}").status_code, 404)
        self.assertEqual(g.post(f"/guest/{vendor}/stage", data=form).status_code, 404)
        self.assertEqual(g.post(f"/guest/{vendor}/note", data={"author": "Sam", "note": "hi"}).status_code, 404)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT stage FROM projects WHERE id=1").fetchone()[0], stages[0])
        self.assertEqual(g.get(f"/guest/{customer}").status_code, 200)   # the customer link does not depend on the mode
        # terminal stage: still readable, no longer writable, by either link
        with self.raw_db() as db:
            db.execute("UPDATE projects SET delivery_mode='Outsourced', stage=? WHERE id=1", (stages[-1],)); db.commit()
        for tok in (vendor, customer):
            self.assertEqual(g.get(f"/guest/{tok}").status_code, 200)
            self.assertEqual(g.post(f"/guest/{tok}/note", data={"author": "Sam", "note": "late"}).status_code, 403)
        self.assertEqual(g.post(f"/guest/{vendor}/stage", data=form).status_code, 403)
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM status_notes WHERE note='late'").fetchone()[0], 0)

    def test_alerts_my_work_lessons_and_ai_follow_the_role_matrix(self):
        self.new_project(name="P", client="C")
        self._make_user("viewer9", "Viewer")
        viewer, _ = self._api_client("viewer9", STRONG_PASSWORD)
        self.assertEqual(viewer.post("/api/projects/1/ai/catch_up", json={}).status_code, 403)   # a Viewer queues nothing
        with self.raw_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_jobs").fetchone()[0], 0)
        gets = ["/api/alerts", "/api/my-work", "/alerts", "/my-work", "/api/projects/1/lessons", "/api/projects/1/ai/catch_up"]
        with self.raw_db() as db:
            db.execute("UPDATE role_permissions SET allowed=0 WHERE role='Viewer' AND permission IN ('view_board', 'view_project_detail')"); db.commit()
        for url in gets:
            self.assertEqual(viewer.get(url).status_code, 403, url)
        admin, _ = self._api_client()
        for url in gets[:2] + gets[4:]:
            self.assertEqual(admin.get(url).status_code, 200, url)

    def test_a_viewer_reads_an_existing_ai_draft_but_cannot_ask_for_one(self):
        self.new_project(name="P", client="C")
        self._make_user("viewer9", "Viewer")
        viewer, _ = self._api_client("viewer9", STRONG_PASSWORD)
        with self.raw_db() as db:
            db.execute("INSERT INTO ai_suggestions (project_id, feature, payload, status, created_at) VALUES (1, 'catch_up', '{}', 'new', datetime('now'))"); db.commit()
        got = viewer.get("/api/projects/1/ai/catch_up").get_json()
        self.assertFalse(got["available"])
        self.assertTrue(got["reason"])
        self.assertEqual(got["suggestion"]["payload"], {})

    def test_flow_stage_names_stay_in_scope(self):
        self.new_project(name="Mine", client="Globex")
        self.new_project(name="Theirs", client="Other")
        self.new_project(name="Gone", client="Other")
        with self.raw_db() as db:
            db.execute("UPDATE project_stages SET name='Other-only stage' WHERE project_id=2 AND position=1")
            db.execute("UPDATE project_stages SET name='Deleted-only stage' WHERE project_id=3 AND position=1")
            db.execute("UPDATE projects SET deleted_at=? WHERE id=3", (datetime.utcnow().isoformat(),)); db.commit()
        self._invite(1, "cara@client.example", "Customer", "Cara")
        cara, _ = self._ext("cara@client.example")
        stages = cara.get("/api/flow").get_json()["stages"]
        self.assertNotIn("Other-only stage", stages); self.assertNotIn("Deleted-only stage", stages)
        with self.raw_db() as db:
            own = [r[0] for r in db.execute("SELECT name FROM project_stages WHERE project_id=1 ORDER BY position")]
        self.assertEqual(stages, own)
        admin = self.client.get("/api/flow").get_json()["stages"]
        self.assertIn("Other-only stage", admin); self.assertNotIn("Deleted-only stage", admin)


if __name__ == "__main__":
    unittest.main()
