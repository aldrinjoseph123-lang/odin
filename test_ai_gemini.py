"""Tests for Wave 1 Gemini backend optimizations and Wave 2/3 AI features."""
import io
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import app as app_module
import db as db_module
from test_app import isolate_uploads, settle_seed_admin


class GeminiClientOptTests(unittest.TestCase):
    def test_find_model_handles_models_prefix_and_ollama_latest(self):
        from services.ai.client import find_model
        models = [
            {"id": "models/gemini-flash-latest", "created": 1},
            {"id": "P24-AI:latest", "created": 2},
        ]
        self.assertEqual(find_model(models, "gemini-flash-latest")["id"], "models/gemini-flash-latest")
        self.assertEqual(find_model(models, "models/gemini-flash-latest")["id"], "models/gemini-flash-latest")
        self.assertEqual(find_model(models, "P24-AI")["id"], "P24-AI:latest")
        self.assertIsNone(find_model(models, "missing-model"))

    def test_request_retries_429_and_503_with_retry_after(self):
        from services.ai.client import AIError, _request
        cfg = {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "allow_external": True, "key": "k"}
        r429 = MagicMock(status_code=429, headers={"Retry-After": "1"}, text="rate limited")
        r503 = MagicMock(status_code=503, headers={}, text="busy")
        r200 = MagicMock(status_code=200, headers={}, json=lambda: {"ok": True})
        sleeps = []
        with patch("services.ai.client.requests.request", side_effect=[r429, r503, r200]) as req, \
                patch("services.ai.client.time.sleep", side_effect=sleeps.append):
            self.assertEqual(_request("POST", cfg, "/chat/completions", 10, json={}), {"ok": True})
        self.assertEqual(req.call_count, 3)
        self.assertEqual(sleeps, [1.0, 4.0])
        for c in req.call_args_list:
            self.assertFalse(c.kwargs["allow_redirects"])
        # Exhausted 429 raises clean rate_limit AIError
        with patch("services.ai.client.requests.request", return_value=r429), \
                patch("services.ai.client.time.sleep"):
            with self.assertRaises(AIError) as err:
                _request("POST", cfg, "/chat/completions", 10, retries=1, json={})
        self.assertEqual(err.exception.kind, "rate_limit")
        self.assertIn("429", err.exception.reason)

    def test_request_does_not_retry_400_or_401(self):
        from services.ai.client import AIError, _request
        cfg = {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "allow_external": True, "key": "k"}
        for code in (400, 401):
            resp = MagicMock(status_code=code, headers={}, text="bad")
            with patch("services.ai.client.requests.request", return_value=resp) as req, \
                    patch("services.ai.client.time.sleep") as slp:
                with self.assertRaises(AIError):
                    _request("POST", cfg, "/chat/completions", 10, json={})
            self.assertEqual(req.call_count, 1)
            slp.assert_not_called()

    def test_chat_passes_reasoning_effort_only_when_set_and_handles_length(self):
        from services.ai.client import AIError, chat
        schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
        ok_reply = {"model": "models/gemini-flash-latest", "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                              "prompt_tokens_details": {"cached_tokens": 40},
                              "completion_tokens_details": {"reasoning_tokens": 30}}}
        with patch("services.ai.client._request", return_value=ok_reply) as req:
            out, meta = chat({"base_url": "http://127.0.0.1:9999/v1", "model": "m", "reasoning_effort": ""}, [{"role": "user", "content": "hi"}], schema)
            self.assertTrue(out["ok"])
            self.assertNotIn("reasoning_effort", req.call_args.kwargs["json"])
            self.assertEqual(meta["usage"]["prompt_tokens_details"]["cached_tokens"], 40)
        with patch("services.ai.client._request", return_value=ok_reply) as req:
            chat({"base_url": "http://127.0.0.1:9999/v1", "model": "m", "reasoning_effort": "low"}, [{"role": "user", "content": "hi"}], schema)
            self.assertEqual(req.call_args.kwargs["json"]["reasoning_effort"], "low")
        trunc_reply = {"choices": [{"finish_reason": "length", "message": {"content": '{"ok":'}}]}
        with patch("services.ai.client._request", return_value=trunc_reply):
            with self.assertRaises(AIError) as err:
                chat({"base_url": "http://127.0.0.1:9999/v1", "model": "m"}, [{"role": "user", "content": "hi"}], schema, max_tokens=256)
        self.assertIn("max_tokens (256)", err.exception.reason)
        self.assertIn("thinking tokens", err.exception.reason)

    def test_chat_gemini_skips_temperature_and_avoids_38_response_schema(self):
        from services.ai.client import chat
        schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
        ok_reply = {"model": "models/gemini-flash-latest", "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}]}
        gemini = "https://generativelanguage.googleapis.com/v1beta/openai"
        orig_msgs = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}]
        # gemini-flash-latest / gemini-3.8-flash: omit temperature + use json_object with schema hint
        for model in ("models/gemini-flash-latest", "gemini-3.8-flash"):
            with patch("services.ai.client._request", return_value=ok_reply) as req:
                chat({"base_url": gemini, "model": model, "allow_external": True}, orig_msgs, schema, temperature=0.2)
            body = req.call_args.kwargs["json"]
            self.assertNotIn("temperature", body)
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertIn("JSON schema", body["messages"][0]["content"])
            self.assertEqual(orig_msgs[0]["content"], "Be brief.")   # caller's messages not mutated
        # gemini-3.6-flash: omit temperature, keep strict json_schema
        with patch("services.ai.client._request", return_value=ok_reply) as req:
            chat({"base_url": gemini, "model": "models/gemini-3.6-flash", "allow_external": True}, orig_msgs, schema, temperature=0.2)
        body = req.call_args.kwargs["json"]
        self.assertNotIn("temperature", body)
        self.assertEqual(body["response_format"]["type"], "json_schema")
        # gemini-3.5-flash-lite & local Ollama: keep both temperature and strict json_schema
        for base, model in ((gemini, "models/gemini-3.5-flash-lite"), ("http://127.0.0.1:9999/v1", "P24-AI")):
            with patch("services.ai.client._request", return_value=ok_reply) as req:
                chat({"base_url": base, "model": model}, orig_msgs, schema, temperature=0.2)
            body = req.call_args.kwargs["json"]
            self.assertEqual(body["temperature"], 0.2)
            self.assertEqual(body["response_format"]["type"], "json_schema")


class NewAIFeaturesTestCase(unittest.TestCase):
    def setUp(self):
        fd, db_module.DB_PATH = tempfile.mkstemp()
        os.close(fd)
        os.remove(db_module.DB_PATH)
        isolate_uploads(self)
        app_module.init_db()
        settle_seed_admin()
        self.app = app_module.app
        self.client = self.app.test_client()
        self.client.post("/login", data={"username": "admin", "password": "changeme"})

    def tearDown(self):
        os.unlink(db_module.DB_PATH)

    def _create_project(self, name):
        resp = self.client.post("/projects/new", data={
            "po_document": (io.BytesIO(b"%PDF-1.4 fake PO bytes"), "po.pdf"),
            "name": name, "client": "Acme",
        })
        self.assertIn(resp.status_code, (200, 302))
        with self.app.app_context():
            return db_module.get_db().execute("SELECT id FROM projects WHERE name = ? ORDER BY id DESC LIMIT 1", (name,)).fetchone()[0]

    def test_token_details_logged_and_aggregated_in_api_settings_ai(self):
        from services.ai.client import _log_call
        data = {"model": "models/gemini-flash-latest", "usage": {
            "prompt_tokens": 200, "completion_tokens": 90,
            "prompt_tokens_details": {"cached_tokens": 80},
            "completion_tokens_details": {"reasoning_tokens": 60},
        }}
        with self.app.app_context():
            _log_call({"feature": "po_extract", "user": "admin"}, {"model": "m"}, [{"role": "user", "content": "hello"}], 1.2, data)
        resp = self.client.get("/api/settings/ai")
        self.assertEqual(resp.status_code, 200)
        usage = resp.get_json()["usage"]
        self.assertEqual(usage["tokens_in"], 200)
        self.assertEqual(usage["tokens_out"], 90)
        self.assertEqual(usage["tokens_cached"], 80)
        self.assertEqual(usage["tokens_reasoning"], 60)

    def test_po_extract_refine_and_endpoint_validation(self):
        from services.ai import FEATURES
        f = FEATURES["po_extract"]
        inp = f.fixture()
        raw = {"po_number": "PO-2026-4418", "po_date": "2026-10-01", "client": "Northwind Clinics",
               "vendor_name": "Contoso", "product_name": "Defender for Endpoint",
               "target_end_date": "not-a-date", "scope_summary": "Deploy 500 endpoints. Total AED 184,000.", "missing_notes": ""}
        refined = f.refine(inp, raw)
        self.assertEqual(refined["target_end_date"], "")
        self.assertNotIn("184", refined["scope_summary"])
        with patch("services.ai.complete", return_value=(refined, {"model": "m", "seconds": 0.5})) as mock_c, \
                patch("services.doctext.extract_isolated", return_value=(inp["text"], None)):
            resp = self.client.post(
                "/api/ai/po-extract",
                data={"po_document": (io.BytesIO(b"%PDF-1.4 fake"), "po.pdf")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["data"]["po_number"], "PO-2026-4418")
        mock_c.assert_called_once()

    def test_doc_review_check_preserves_pending_isolation_and_graders(self):
        from services.ai import FEATURES
        f = FEATURES["doc_review_check"]
        inp = f.fixture()
        out = f.refine(inp, {"summary": "This is a catering invoice.", "matches_category": False,
                             "category_note": "Expected network diagram.", "missing_items": ["Diagram"],
                             "flags": ["Wrong client"], "verdict": "looks_good"})
        self.assertEqual(out["verdict"], "mismatch")
        for g in f.graders:
            self.assertIsNone(g(inp, out))
        pid = self._create_project("Alpha")
        proj_dir = os.path.join(db_module.UPLOAD_DIR, str(pid))
        os.makedirs(proj_dir, exist_ok=True)
        stored = "pending_test.txt"
        with open(os.path.join(proj_dir, stored), "w", encoding="utf-8") as fh:
            fh.write("TAX INVOICE #INV-1")
        with self.app.app_context():
            db = db_module.get_db()
            cur = db.execute("INSERT INTO documents (project_id, category, filename, stored_name, uploaded_by, uploaded_at, review_status) "
                             "VALUES (?, 'Design', 'diagram.txt', ?, 'Partner', '2026-10-01', 'pending')", (pid, stored))
            doc_id = cur.lastrowid
            db.commit()
        with patch("services.ai.complete", return_value=(out, {"model": "m", "seconds": 0.4})):
            resp = self.client.post(f"/api/projects/{pid}/documents/{doc_id}/ai-prereview", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["review"]["verdict"], "mismatch")
        with self.app.app_context():
            cnt = db_module.get_db().execute("SELECT COUNT(*) FROM doc_text WHERE document_id = ?", (doc_id,)).fetchone()[0]
        self.assertEqual(cnt, 0)

    def test_rule_draft_refines_through_rules_clean(self):
        from services.ai import FEATURES
        f = FEATURES["rule_draft"]
        inp = f.fixture()
        raw = {"name": "Notify PM on Outsourced Deployment", "event": "stage_entered",
               "event_config_category": "", "event_config_field_id": 0, "event_config_value": "",
               "conditions": [{"kind": "stage", "value": "Deployment", "field_id": 0},
                              {"kind": "delivery_mode", "value": "Outsourced", "field_id": 0}],
               "actions": [{"kind": "notify", "roles": ["Project manager"], "user_ids": [], "email": True,
                            "message": "Heads up", "template_task_id": 0, "raid_kind": "", "title": "",
                            "impact": "", "field_id": 0, "value": ""}],
               "notes": "Uses Outsourced delivery mode."}
        with self.app.app_context():
            out = f.refine(inp, raw)
        self.assertTrue(out["valid"])
        for g in f.graders:
            self.assertIsNone(g(inp, out))
        with patch("services.ai.complete", return_value=(out, {"model": "m", "seconds": 0.4})):
            resp = self.client.post("/api/settings/rules/ai-draft", json={"description": inp["description"]})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["draft"]["valid"])

    def test_ask_portfolio_strips_unverified_citations_and_blocks_external(self):
        from services.ai import FEATURES
        f = FEATURES["ask_portfolio"]
        inp = f.fixture()
        refined = f.refine(inp, {
            "answer": "Firewall refresh [1] is off track with a blocker; ghost [99].",
            "sources": [1, 99],
            "found": True,
            "blocks": [
                {"kind": "kpi_strip", "title": "Health", "kpis": [{"label": "Off track", "value": "1", "tone": "bad"}], "rollout_ns": [], "bars": [], "risks": [], "label": "", "rollout_n": 0, "path": ""},
                {"kind": "rollout_table", "title": "Matching", "kpis": [], "rollout_ns": [1, 99], "bars": [], "risks": [], "label": "", "rollout_n": 0, "path": ""},
                {"kind": "cta_link", "title": "", "kpis": [], "rollout_ns": [], "bars": [], "risks": [], "label": "Evil", "rollout_n": 0, "path": "javascript:alert(1)"},
                {"kind": "cta_link", "title": "", "kpis": [], "rollout_ns": [], "bars": [], "risks": [], "label": "All rollouts", "rollout_n": 0, "path": "/projects"},
            ],
            "suggested_actions": [
                {"kind": "add_task", "rollout_n": 1, "title": "Chase carrier", "stage": "Deployment", "raid_kind": "", "impact": "", "detail": "Check ETA"},
                {"kind": "add_raid", "rollout_n": 99, "title": "Ghost rollout", "stage": "", "raid_kind": "risk", "impact": "high", "detail": "Must be dropped"},
            ],
        })
        self.assertNotIn("[99]", refined["answer"])
        self.assertEqual([s["n"] for s in refined["sources"]], [1])
        # Verify unverified rollout_ns, javascript: CTA, and ghost action target were all dropped
        self.assertEqual(len(refined["blocks"]), 3)
        self.assertEqual([r["id"] for r in refined["blocks"][1]["rows"]], [10])
        self.assertEqual(refined["blocks"][2]["href"], "/projects")
        self.assertEqual(len(refined["suggested_actions"]), 1)
        self.assertEqual(refined["suggested_actions"][0]["project_id"], 10)
        for g in f.graders:
            self.assertIsNone(g(inp, refined))

    def test_widget_draft_validates_through_normalize_layout(self):
        from services.ai import FEATURES
        f = FEATURES["widget_draft"]
        inp = f.fixture()
        out = f.refine(inp, {
            "widget_id": "custom", "width": 2,
            "settings": [{"key": "title", "value": "By owner"}, {"key": "measure", "value": "rollouts_by_owner"},
                         {"key": "chart", "value": "bar"}, {"key": "top", "value": "6"}],
            "explanation": "Custom bar chart by owner.",
        })
        self.assertTrue(out["valid"])
        self.assertEqual(out["widget"]["id"], "custom")
        self.assertTrue(out["widget"]["uid"].startswith("ai_"))
        for g in f.graders:
            self.assertIsNone(g(inp, out))
        bad = f.refine(inp, {"widget_id": "nonexistent", "width": 1, "settings": [], "explanation": ""})
        self.assertFalse(bad["valid"])
        with patch("services.ai.complete", return_value=(out, {"model": "m", "seconds": 0.3})):
            resp = self.client.post("/api/dashboard/ai-widget", json={"description": "bar chart of rollouts by owner"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["draft"]["valid"])

    def test_handover_brief_endpoint_and_graders(self):
        from services.ai import FEATURES
        f = FEATURES["handover_brief"]
        inp = f.fixture()
        out = f.refine(inp, {
            "headline": "Design stage awaiting customer approval before moving to Deployment.",
            "current_state": "Two tasks remain open in Design and schedule is 3 days late.",
            "open_risks": ["Waiting for customer design approval"],
            "waiting_on": ["Customer design sign-off"],
            "immediate_actions": ["Confirm approval status with Ann", "Close open Design tasks"],
            "gate_note": "Overriding moves past Design without customer approval.",
        })
        for g in f.graders:
            self.assertIsNone(g(inp, out))
        pid = self._create_project("Beta")
        with patch("services.ai.complete", return_value=(out, {"model": "m", "seconds": 0.3})):
            resp = self.client.post(f"/api/projects/{pid}/ai/handover-brief", json={"purpose": "handover"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("headline", resp.get_json()["brief"])

    def test_capabilities_endpoint_returns_booleans(self):
        resp = self.client.get("/api/ai/capabilities")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        for k in ("po_extract", "doc_review_check", "rule_draft", "ask_portfolio", "handover_brief", "widget_draft"):
            self.assertIsInstance(body[k], bool)

    def test_validate_all_paces_external_and_pauses_on_429(self):
        from services.ai import FEATURES
        from services.ai.client import AIError
        from services.ai.health import validate_all
        first_key = next(iter(FEATURES))
        cfg = {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "models/gemini-3.6-flash",
               "key": "k", "timeout": 120, "allow_external": True, "reasoning_effort": "low"}
        up = {"state": "up", "model": cfg["model"], "fingerprint": f"{cfg['model']}@None"}
        sleeps = []
        with self.app.app_context():
            db = db_module.get_db()
            with patch("services.ai.health.config", return_value=cfg), \
                    patch("services.ai.health.heartbeat", return_value=up), \
                    patch("services.ai.health.chat", return_value=({"status": "ready", "echo": 7}, {"model": cfg["model"], "seconds": 0.4, "usage": {}})), \
                    patch("services.ai.health.run", side_effect=AIError("The server rate-limited the request (HTTP 429); try again shortly", "rate_limit")) as mock_run, \
                    patch("services.ai.health._notify_admins") as notify, \
                    patch("time.sleep", side_effect=sleeps.append):
                res = validate_all(db)
            self.assertFalse(res["ok"])
            self.assertTrue(res["rate_limited"])
            self.assertEqual(mock_run.call_count, 1)   # stopped immediately after the first 429
            self.assertEqual(sleeps, [6.0])            # paced between _smoke and feature #1
            notify.assert_not_called()
            failed_rows = db.execute("SELECT COUNT(*) FROM ai_checks WHERE kind = 'feature' AND feature = ? AND state = 'failed'", (first_key,)).fetchone()[0]
            self.assertEqual(failed_rows, 0)           # rate limit never records a failed check

    def test_validate_all_smoke_429_returns_rate_limited(self):
        from services.ai.client import AIError
        from services.ai.health import validate_all
        cfg = {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "models/gemini-3.6-flash",
               "key": "k", "timeout": 120, "allow_external": True, "reasoning_effort": "low"}
        up = {"state": "up", "model": cfg["model"], "fingerprint": f"{cfg['model']}@None"}
        with self.app.app_context():
            db = db_module.get_db()
            with patch("services.ai.health.config", return_value=cfg), \
                    patch("services.ai.health.heartbeat", return_value=up), \
                    patch("services.ai.health.chat", side_effect=AIError("rate limited (HTTP 429)", "rate_limit")):
                res = validate_all(db)
            self.assertFalse(res["ok"])
            self.assertTrue(res["rate_limited"])
            smoke_failed = db.execute("SELECT COUNT(*) FROM ai_checks WHERE kind = 'smoke' AND state = 'failed'").fetchone()[0]
            self.assertEqual(smoke_failed, 0)

    def test_validate_all_only_missing_skips_passed_and_route(self):
        from services.ai import FEATURES, prompt_of
        from services.ai.health import _record, validate_all
        keys = list(FEATURES.keys())
        first, rest = FEATURES[keys[0]], keys[1:]
        cfg = {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "models/gemini-3.6-flash",
               "key": "k", "timeout": 120, "allow_external": True, "reasoning_effort": "low"}
        fp = f"{cfg['model']}@None"
        up = {"state": "up", "model": cfg["model"], "fingerprint": fp}
        with self.app.app_context():
            db = db_module.get_db()
            _record(db, None, "smoke", "passed", seconds=0.5, model=cfg["model"], fp=fp)
            _record(db, None, "feature", "passed", first.key, 0.5, model=cfg["model"], fp=fp, prompt_hash=prompt_of(first)[1])
            seen = []
            def fake_run(feature, inputs, cfg, log=None):
                seen.append(feature.key)
                return {}, {"model": cfg["model"], "seconds": 0.2, "prompt_hash": prompt_of(feature)[1]}
            with patch("services.ai.health.config", return_value=cfg), \
                    patch("services.ai.health.heartbeat", return_value=up), \
                    patch("services.ai.health.chat") as mock_chat, \
                    patch("services.ai.health.run", side_effect=fake_run), \
                    patch("services.ai.health.validate_feature", side_effect=lambda db, f, cfg, fp, run_id=None: (seen.append(f.key), "passed")[1]), \
                    patch("time.sleep"):
                res = validate_all(db, only_missing=True)
            mock_chat.assert_not_called()
            self.assertTrue(res["ok"])
            self.assertNotIn(first.key, seen)
            self.assertEqual(seen, rest)
            self.assertEqual(res["skipped_passed"], 1)
            # Route sets only_missing in queued payload
        with patch("services.ai.status", return_value={"state": "up"}):
            resp = self.client.post("/settings/ai/validate", data={"only_missing": "1"})
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            import json
            raw = db_module.get_db().execute("SELECT payload FROM ai_jobs WHERE kind = 'validate' ORDER BY id DESC LIMIT 1").fetchone()[0]
            self.assertTrue(json.loads(raw).get("only_missing"))

    def test_work_once_paces_and_requeues_background_jobs_on_429(self):
        import json
        from services.ai.client import AIError
        from services.ai.health import WORKER_LAST_KEY, _now, _put, queue, work_once
        pid = self._create_project("Gamma")
        cfg = {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "models/gemini-3.6-flash",
               "key": "k", "timeout": 120, "allow_external": True, "reasoning_effort": "low"}
        sleeps = []
        with self.app.app_context():
            db = db_module.get_db()
            _put(db, WORKER_LAST_KEY, _now())
            jid = queue(db, "feature", feature="weekly_words", project_id=pid)
            with patch("services.ai.health.config", return_value=cfg), \
                    patch("services.ai.health.run_feature_job", side_effect=AIError("rate limited (HTTP 429)", "rate_limit")), \
                    patch("time.sleep", side_effect=sleeps.append):
                self.assertEqual(work_once(db), jid)
            self.assertEqual(len(sleeps), 1)
            self.assertGreater(sleeps[0], 0)
            row = db.execute("SELECT status, payload FROM ai_jobs WHERE id = ?", (jid,)).fetchone()
            self.assertEqual(row[0], "queued")
            p = json.loads(row[1])
            self.assertEqual(p["rate_limit_retries"], 1)
            self.assertTrue(p["not_before"])
            # Cooling down: work_once leaves it alone until not_before passes
            self.assertIsNone(work_once(db))


