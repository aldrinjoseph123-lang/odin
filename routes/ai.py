"""Settings › AI: the server (with a Check before saving), its status, and
every AI feature's validation. The model is never called from here: checks
that need the model are queued for the scheduler's AI worker (services/ai)."""
import json

from flask import abort, flash, jsonify, redirect, request, session, url_for

from core import app, as_id, json_body, login_required, permission_required, project_allows, role_has_permission
from db import get_db, get_setting
from routes.projects import load_project
from services.audit import audit_log


@app.route("/api/settings/ai")
@permission_required("manage_settings")
def api_settings_ai():
    from services.ai import FEATURES, latest_check, prompt_of, status, switch
    from services.ai.client import KEY_SETTING
    from scheduler import healthy
    db = get_db()
    features = []
    for f in FEATURES.values():
        on, forced = switch(f.key, db)
        cur, last = latest_check(f.key, db), latest_check(f.key, db, current=False)
        shown = cur or last
        features.append({
            "key": f.key, "label": f.label, "description": f.description, "runs": f.runs, "on": on, "forced": forced,
            "state": cur["state"] if cur else "pending", "current": bool(cur),
            "checked_at": shown["created_at"] if shown else None, "model": shown["model"] if shown else None,
            "seconds": shown["seconds"] if shown else None, "detail": shown["detail"] if shown else None,
            "output": json.loads(shown["output"]) if shown and shown["output"] else None, "prompt": f.prompt, "prompt_hash": prompt_of(f)[1],
        })
    jobs = [dict(r) for r in db.execute("SELECT id, kind, status, requested_by, created_at, started_at, finished_at, result, error, payload "
                                        "FROM ai_jobs WHERE kind = 'validate' ORDER BY id DESC LIMIT 5")]
    for j in jobs:
        for k in ("result", "payload"):
            j[k] = json.loads(j[k]) if j[k] else None
    last_run = jobs[0]["id"] if jobs else None
    checks = [dict(r) for r in db.execute("SELECT kind, state, seconds, detail, model, created_at FROM ai_checks WHERE run_id = ? AND kind != 'feature' ORDER BY id",
                                          (last_run,))] if last_run else []
    from datetime import datetime, timedelta
    day = db.execute("SELECT COUNT(*) AS calls, SUM(ok = 0) AS failed, AVG(seconds) AS avg_s, MAX(seconds) AS max_s, SUM(prompt_tokens) AS tokens_in, "
                     "SUM(completion_tokens) AS tokens_out, SUM(cached_tokens) AS tokens_cached, SUM(reasoning_tokens) AS tokens_reasoning "
                     "FROM ai_calls WHERE at >= ?", ((datetime.utcnow() - timedelta(hours=24)).isoformat(),)).fetchone()
    return jsonify(status=status(db), has_key=bool(get_setting(KEY_SETTING)), features=features, jobs=jobs, run_checks=checks,
                   scheduler_alive=healthy(), usage={k: day[k] for k in day.keys()})


@app.route("/settings/ai/check", methods=["POST"])
@permission_required("manage_settings")
def settings_ai_check():
    """Before saving: does a server answer at this address, accept the key and
    have this model? One quick GET; no model work, so it may run here."""
    from policies import POLICIES, _parse
    from services.ai.client import address_problem, config
    from services.ai.health import connect
    cfg = config()
    saved_url = cfg["base_url"]
    try:
        cfg["base_url"] = _parse(POLICIES["ai_base_url"], request.form.get("ai_base_url", ""))
        cfg["model"] = _parse(POLICIES["ai_model"], request.form.get("ai_model", ""))
    except ValueError as exc:
        return jsonify(ok=False, messages=[f"Not checked: {exc}"], result={"ok": False, "reason": str(exc)})
    # The saved switch, not the form's tick: an outside address is checked only
    # once an admin has saved "allow external" (an audited policy change).
    # The saved key goes only to the saved address; any other gets the key
    # typed with this check, or none.
    if request.form.get("api_key"):
        cfg["key"] = request.form["api_key"]
    elif cfg["base_url"] != saved_url:
        cfg["key"] = ""
    problem = address_problem(cfg["base_url"], cfg["allow_external"])
    result = {"ok": False, "reason": problem} if problem else connect(cfg)
    audit_log("check_ai_server", "settings", None, "ai", f"{cfg['base_url']} {cfg['model']}: {'ok' if result['ok'] else result['reason']}")
    msg = (f"The server answers and runs {result['model']}. Save to start using it; every feature is then validated on it."
           if result["ok"] else f"Not ready: {result['reason']}")
    return jsonify(ok=True, messages=[msg], result=result)


@app.route("/settings/ai/key", methods=["POST"])
@permission_required("manage_settings")
def settings_ai_key():
    """The API key, sealed. Blank keeps the saved one; clear removes it."""
    from db import set_setting
    from services.ai.client import KEY_SETTING
    from services.sealed import seal
    if request.form.get("clear"):
        get_db().execute("DELETE FROM settings WHERE key = ?", (KEY_SETTING,))
        get_db().commit()
        audit_log("clear_ai_key", "settings", None, "ai")
        flash("API key removed")
    elif request.form.get("api_key", "").strip():
        set_setting(KEY_SETTING, seal(request.form["api_key"].strip()))
        audit_log("set_ai_key", "settings", None, "ai")
        flash("API key saved")
    else:
        flash("Nothing changed")
    return redirect(url_for("settings_section", section="ai"))


@app.route("/settings/ai/validate", methods=["POST"])
@permission_required("manage_settings")
def settings_ai_validate():
    from services.ai import status
    from services.ai.health import queue
    if status()["state"] == "off":
        flash("Switch AI on and set the server address first", "error")
        return redirect(url_for("settings_section", section="ai"))
    only_missing = request.form.get("only_missing") in ("1", "on", "true")
    payload = {"reason": "retry of unvalidated and failed features" if only_missing else "asked for in Settings"}
    if only_missing:
        payload["only_missing"] = True
    job = queue(get_db(), "validate", payload=payload, actor=session.get("user_name"))
    audit_log("validate_ai", "settings", job, "ai")
    flash("Validation queued for unvalidated and failed features only; this page updates as it goes." if only_missing
          else "Validation queued. It runs every feature on its test rollout; this page updates as it goes.")
    return redirect(url_for("settings_section", section="ai"))


@app.route("/settings/ai/features/<key>", methods=["POST"])
@permission_required("manage_settings")
def settings_ai_feature(key):
    """Switch one feature on or off, or force it on without a passed check."""
    from db import set_setting
    from services.ai import FEATURES
    if key not in FEATURES:
        abort(404)
    on, forced = request.form.get("on") == "on", request.form.get("force") == "on"
    set_setting(f"ai.feature.{key}", "1" if on else "0")
    set_setting(f"ai.feature.{key}.force", "1" if forced else "0")
    audit_log("set_ai_feature", "settings", None, key, f"on={on} forced={forced}")
    flash(f"{FEATURES[key].label}: {'forced on' if forced else 'on' if on else 'off'}")
    return redirect(url_for("settings_section", section="ai"))


# ---- a feature on one rollout: ask for it, read it, dismiss it ------------

def _feature_for(project, key):
    """The feature, if this person may use it on this rollout (already loaded
    through load_project); else 404/403."""
    from services.ai import FEATURES
    project_id = project["id"]
    feature = FEATURES.get(key)
    if feature is None or feature.scope != "project":
        abort(404)
    if session.get("kind") == "external" or (feature.project_role and not project_allows(project_id, feature.project_role)):
        abort(403)
    return feature


def _may_decide(project, key, job_id):
    """Dismissing, closing or cancelling a draft changes what everyone on the
    rollout sees: it takes write rights on the rollout (the feature's own
    project role, else manage_tasks), or being the person who asked for it."""
    feature = _feature_for(project, key)
    if project_allows(project["id"], feature.project_role or "manage_tasks"):
        return feature
    # by account id, never by display name: two people may share a name (P3-7)
    job = get_db().execute("SELECT payload FROM ai_jobs WHERE id = ?", (job_id,)).fetchone() if job_id else None
    if job is None or json.loads(job["payload"] or "{}").get("requested_by_id") != session.get("user_id"):
        abort(403)
    return feature


def _suggestion_view(row):
    return {"id": row["id"], "payload": json.loads(row["payload"]), "model": row["model"], "seconds": row["seconds"],
            "created_at": row["created_at"], "status": row["status"]}


@app.route("/api/projects/<int:project_id>/ai/<key>")
@permission_required("view_project_detail")
def api_project_ai(project_id, key):
    """Whether the feature can run here now, its latest unused draft, and the
    job drafting a new one, if any."""
    from services.ai import FEATURES, gate
    from services.ai.health import job_progress
    project = load_project(project_id)
    feature = FEATURES.get(key)
    if feature is None or feature.scope != "project":
        abort(404)
    if session.get("kind") == "external" or (feature.project_role and not project_allows(project_id, feature.project_role)):
        # not this person's feature here: a quiet "no", so the page simply leaves it out
        return jsonify(available=False, reason="Not available to you on this rollout", label=feature.label, options=None, suggestion=None, job=None)
    db = get_db()
    row = db.execute("SELECT * FROM ai_suggestions WHERE project_id = ? AND feature = ? AND status = 'new' ORDER BY id DESC LIMIT 1", (project_id, key)).fetchone()
    job = db.execute("SELECT id, kind, feature, status, error, result, requested_by, created_at, started_at FROM ai_jobs WHERE kind = 'feature' AND feature = ? AND project_id = ? "
                     "ORDER BY id DESC LIMIT 1", (key, project_id)).fetchone()
    reason = gate(key, db)
    if reason is None and not role_has_permission(session.get("role", "Viewer"), "edit_project"):
        reason = "Drafting needs edit rights"   # a Viewer still reads the drafts that exist, but cannot queue one
    return jsonify(available=reason is None, reason=reason, label=feature.label, options=feature.options(project_id) if feature.options else None,
                   suggestion=_suggestion_view(row) if row else None,
                   job={"id": job["id"], "status": job["status"], "error": job["error"], "result": json.loads(job["result"]) if job["result"] else None,
                        "created_at": job["created_at"],
                        # queued or running: where it stands, for the progress bar
                        "progress": job_progress(db, job) if job["status"] in ("queued", "running") else None} if job else None)


@app.route("/api/projects/<int:project_id>/ai/<key>", methods=["POST"])
@permission_required("edit_project")   # queues a job: a write, the audit row and the single AI worker
def api_project_ai_request(project_id, key):
    """Queue a fresh draft. The AI worker writes it; the page polls."""
    from services.ai import gate
    from services.ai.health import queue
    project = load_project(project_id)
    feature = _feature_for(project, key)
    reason = gate(key)
    if reason:
        return jsonify(error=reason), 409
    payload = {"requested_by_id": session.get("user_id")}
    db = get_db()
    if feature.takes_input:
        given = json_body().get("input")
        if not isinstance(given, dict) or len(json.dumps(given)) > 20000:
            return jsonify(error="Nothing to work on"), 400
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        # one draft of someone's own words at a time: a second person's are refused, not dropped behind a fake ok (P3-7)
        busy = db.execute("SELECT requested_by FROM ai_jobs WHERE kind = 'feature' AND feature = ? AND project_id = ? AND status IN ('queued', 'running')",
                          (key, project_id)).fetchone()
        if busy:
            db.rollback()
            return jsonify(error=f"{busy['requested_by'] or 'Someone'} is already drafting this on this rollout; try again when it is done"), 409
        payload["input"] = given
    job = queue(db, "feature", feature=key, project_id=project_id, payload=payload, actor=session.get("user_name"))
    audit_log("request_ai_draft", "project", project_id, project["name"], f"{key}, job {job}")
    return jsonify(ok=True, job=job)


@app.route("/api/projects/<int:project_id>/ai/suggestions/<int:suggestion_id>/dismiss", methods=["POST"])
@login_required
def api_project_ai_dismiss(project_id, suggestion_id):
    from datetime import datetime
    project = load_project(project_id)
    db = get_db()
    row = db.execute("SELECT * FROM ai_suggestions WHERE id = ? AND project_id = ?", (suggestion_id, project_id)).fetchone()
    if row is None:
        abort(404)
    _may_decide(project, row["feature"], row["job_id"])
    db.execute("UPDATE ai_suggestions SET status = 'dismissed', decided_by = ?, decided_at = ? WHERE id = ? AND status = 'new'",
               (session.get("user_name"), datetime.utcnow().isoformat(), suggestion_id))
    db.commit()
    audit_log("dismiss_ai_draft", "project", project_id, project["name"], f"{row['feature']} suggestion {suggestion_id}")
    return jsonify(ok=True)


def use_suggestion(project_id, suggestion_id, features):
    """Mark a draft as used by the save that is about to happen. Returns the
    words for the audit row ("with the AI draft …"), or "" when there is none."""
    from datetime import datetime
    suggestion_id = as_id(suggestion_id)
    if not suggestion_id:
        return ""
    db = get_db()
    features = (features,) if isinstance(features, str) else tuple(features)
    row = db.execute(f"SELECT id, model FROM ai_suggestions WHERE id = ? AND project_id = ? AND feature IN ({','.join('?' * len(features))}) AND status = 'new'",
                     (suggestion_id, project_id, *features)).fetchone()
    if row is None:
        return ""
    db.execute("UPDATE ai_suggestions SET status = 'used', decided_by = ?, decided_at = ? WHERE id = ?",
               (session.get("user_name"), datetime.utcnow().isoformat(), row["id"]))
    return f", from AI draft {row['id']} ({row['model']}), edited by {session.get('user_name')}"


@app.route("/api/projects/<int:project_id>/ai/suggestions/<int:suggestion_id>/items/<int:index>", methods=["POST"])
@login_required
def api_project_ai_item(project_id, suggestion_id, index):
    """One proposal in a list-shaped draft (risks proposed): accepted (it was
    added through the normal route, which audits the new item) or dismissed.
    When every proposal is decided the draft is used or dismissed."""
    from datetime import datetime
    project = load_project(project_id)
    db = get_db()
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT * FROM ai_suggestions WHERE id = ? AND project_id = ? AND status = 'new'", (suggestion_id, project_id)).fetchone()
    if row is None:
        db.rollback()
        abort(404)
    _may_decide(project, row["feature"], row["job_id"])
    body = json_body()
    decision = body.get("decision")
    payload = json.loads(row["payload"])
    items = payload.get("proposals") or []
    if decision not in ("accepted", "dismissed") or not 0 <= index < len(items):
        db.rollback()
        return jsonify(error="Unknown proposal or decision"), 400
    raid_id = as_id(body.get("raid_id"))
    if raid_id and not db.execute("SELECT 1 FROM raid_items WHERE id = ? AND project_id = ?", (raid_id, project_id)).fetchone():
        db.rollback()
        return jsonify(error="Unknown RAID item"), 400
    decisions = payload.setdefault("decisions", {})
    decisions[str(index)] = {"decision": decision, "by": session.get("user_name"), "raid_id": raid_id}
    status = row["status"]
    if len(decisions) == len(items):
        status = "used" if any(d["decision"] == "accepted" for d in decisions.values()) else "dismissed"
    db.execute("UPDATE ai_suggestions SET payload = ?, status = ?, decided_by = ?, decided_at = ? WHERE id = ?",
               (json.dumps(payload, ensure_ascii=False), status, session.get("user_name"), datetime.utcnow().isoformat(), suggestion_id))
    db.commit()
    audit_log("decide_ai_proposal", "project", project_id, project["name"], f"{row['feature']} suggestion {suggestion_id} item {index}: {decision}"
              + (f", RAID item {raid_id}" if raid_id else ""))
    return jsonify(ok=True, status=status)


@app.route("/api/projects/<int:project_id>/ai/suggestions/<int:suggestion_id>/close", methods=["POST"])
@login_required
def api_project_ai_close(project_id, suggestion_id):
    """A draft whose parts were taken through their own routes (a suggested
    plan: scope items and tasks, each added and audited there): record how
    many were taken and close it."""
    from datetime import datetime
    project = load_project(project_id)
    db = get_db()
    row = db.execute("SELECT * FROM ai_suggestions WHERE id = ? AND project_id = ? AND status = 'new'", (suggestion_id, project_id)).fetchone()
    if row is None:
        abort(404)
    _may_decide(project, row["feature"], row["job_id"])
    taken = as_id(json_body().get("taken")) or 0
    db.execute("UPDATE ai_suggestions SET status = ?, decided_by = ?, decided_at = ? WHERE id = ?",
               ("used" if taken else "dismissed", session.get("user_name"), datetime.utcnow().isoformat(), suggestion_id))
    db.commit()
    audit_log("close_ai_draft", "project", project_id, project["name"], f"{row['feature']} suggestion {suggestion_id}: {taken} item(s) taken")
    return jsonify(ok=True)


@app.route("/api/projects/<int:project_id>/ai/jobs/<int:job_id>/cancel", methods=["POST"])
@login_required
def api_project_ai_cancel(project_id, job_id):
    """Stop a draft: a waiting one never runs; a running one's answer is
    dropped when it arrives."""
    from services.ai.health import cancel
    project = load_project(project_id)
    db = get_db()
    job = db.execute("SELECT id, feature FROM ai_jobs WHERE id = ? AND project_id = ? AND kind = 'feature'", (job_id, project_id)).fetchone()
    if job is None:
        abort(404)
    _may_decide(project, job["feature"], job_id)
    cancel(db, job_id)
    audit_log("cancel_ai_draft", "project", project_id, project["name"], f"{job['feature']} job {job_id}")
    return jsonify(ok=True)


@app.route("/api/settings/sla-proposals")
@permission_required("manage_settings")
def api_sla_proposals():
    """Where a template's SLAs disagree with history (services/sla_calibration),
    each with the AI's one-line reason when the nightly answer covers it."""
    from services.ai import latest_portfolio
    from services.sla_calibration import proposals
    ai = latest_portfolio("sla_calibration")
    reasons = ai[0]["reasons"] if ai else {}
    return jsonify(proposals=[{**p, "reason": reasons.get(p["key"])} for p in proposals()], model=ai[1]["model"] if ai else None)


# ---- the lessons library (services/lessons.py) ------------------------------

@app.route("/api/projects/<int:project_id>/lessons")
@permission_required("view_project_detail")
def api_lessons(project_id):
    """This rollout's saved lessons, and the most similar other rollouts with
    their lessons and the risks that hit them. Staff only."""
    from services import lessons
    project = load_project(project_id)
    if session.get("kind") == "external":
        abort(404)
    return jsonify(lessons=lessons.of_project(project_id), similar=lessons.similar(project),
                   can_edit=project_allows(project_id, "manage_project"), can_add_risk=project_allows(project_id, "manage_tasks"))


@app.route("/api/projects/<int:project_id>/lessons", methods=["POST"])
@login_required
def api_lessons_save(project_id):
    """Save the ticked lessons to the library (from the AI draft or typed)."""
    from routes.ai import use_suggestion
    from services import lessons
    project = load_project(project_id)
    if session.get("kind") == "external" or not project_allows(project_id, "manage_project"):
        abort(403)
    body = json_body()
    raw_items = body.get("items") or []
    items = [i for i in (raw_items if isinstance(raw_items, list) else []) if isinstance(i, dict)][:12]
    n = lessons.save(project, items, session["user_name"])   # not committed yet: one commit, then the audit row
    if not n:
        return jsonify(error="Nothing to save"), 400
    ai = use_suggestion(project_id, body.get("ai_suggestion"), "lessons")
    get_db().commit()
    audit_log("save_lessons", "project", project_id, project["name"], f"{n} lesson(s){ai}")
    return jsonify(ok=True, saved=n)


@app.route("/api/projects/<int:project_id>/lessons/<int:lesson_id>/delete", methods=["POST"])
@login_required
def api_lesson_delete(project_id, lesson_id):
    project = load_project(project_id)
    if session.get("kind") == "external" or not project_allows(project_id, "manage_project"):
        abort(403)
    db = get_db()
    row = db.execute("SELECT text FROM lessons WHERE id = ? AND project_id = ?", (lesson_id, project_id)).fetchone()
    if row is None:
        abort(404)
    db.execute("DELETE FROM lessons WHERE id = ?", (lesson_id,))
    db.commit()
    audit_log("delete_lesson", "project", project_id, project["name"], row["text"][:120])
    return jsonify(ok=True)


# ---- Wave 2 & 3 on-demand AI helpers (staff-only, gated, audited) ------------

def _ai_error_response(exc):
    code = 409 if exc.kind == "gate" else 400 if exc.kind == "skip" else 502
    return jsonify(error=exc.reason), code


@app.route("/api/ai/capabilities")
@login_required
def api_ai_capabilities():
    """Which on-demand AI helpers are currently open for this staff session."""
    from services.ai import gate
    if session.get("kind") == "external":
        return jsonify(po_extract=False, doc_review_check=False, rule_draft=False, ask_portfolio=False, handover_brief=False, widget_draft=False)
    keys = ("po_extract", "doc_review_check", "rule_draft", "ask_portfolio", "handover_brief", "widget_draft")
    return jsonify(**{k: gate(k) is None for k in keys})


@app.route("/api/ai/po-extract", methods=["POST"])
@permission_required("create_project")
def api_ai_po_extract():
    """Extract rollout fields from an uploaded PO document without saving it.
    Temp file is read in an isolated child process and deleted immediately."""
    import os
    import tempfile
    from services.ai import complete
    from services.ai.client import AIError
    from services.doctext import READABLE, extract_isolated
    if session.get("kind") == "external":
        abort(403)
    f = request.files.get("po_document")
    if not f or not f.filename:
        return jsonify(error="Attach a PO document first"), 400
    ext = os.path.splitext(f.filename)[1].lower().lstrip(".")
    if ext not in READABLE:
        return jsonify(error=f".{ext or 'file'} files cannot be read automatically (use PDF, DOCX, XLSX, TXT, CSV, or EML)"), 400
    fd, tmp_path = tempfile.mkstemp(prefix="odin-po-", suffix=f".{ext}")
    try:
        os.close(fd)
        f.save(tmp_path)
        if os.path.getsize(tmp_path) > 25 * 1024 * 1024:
            return jsonify(error="File is too large to read automatically (max 25 MB)"), 400
        text, err = extract_isolated(tmp_path, ext, timeout=30)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
    if not text:
        return jsonify(error=err or "Could not read text from the PO document"), 400
    try:
        out, meta = complete("po_extract", given={"text": text, "filename": f.filename})
    except AIError as exc:
        return _ai_error_response(exc)
    audit_log("ai_po_extract", "project", None, f.filename[:120], f"model={meta['model']} {meta['seconds']}s")
    return jsonify(ok=True, data=out, model=meta["model"], seconds=meta["seconds"])


@app.route("/api/projects/<int:project_id>/documents/<int:doc_id>/ai-prereview", methods=["POST"])
@login_required
def api_ai_doc_prereview(project_id, doc_id):
    """Pre-review a pending external upload in an isolated child process without
    writing its text to doc_text (preserving pending-document isolation)."""
    import os
    from db import UPLOAD_DIR
    from services import doc_review
    from services.ai import complete
    from services.ai.client import AIError
    from services.doctext import extract_isolated
    project = load_project(project_id)
    if session.get("kind") == "external" or not project_allows(project_id, "manage_documents"):
        abort(403)
    db = get_db()
    doc = db.execute(
        "SELECT id, filename, category, stored_name FROM documents WHERE id = ? AND project_id = ? AND deleted_at IS NULL AND review_status = ?",
        (doc_id, project_id, doc_review.PENDING),
    ).fetchone()
    if doc is None:
        abort(404)
    root = os.path.realpath(os.path.join(UPLOAD_DIR, str(project_id)))
    path = os.path.realpath(os.path.join(root, doc["stored_name"]))
    if os.path.commonpath([root, path]) != root or not os.path.exists(path):
        return jsonify(error="The uploaded file is missing"), 404
    ext = os.path.splitext(doc["filename"])[1].lower().lstrip(".")
    text, err = extract_isolated(path, ext, timeout=30)
    if not text:
        return jsonify(error=err or "Could not read text from this file"), 400
    ask = doc_review.ask_of(db, doc_id)
    try:
        out, meta = complete(
            "doc_review_check",
            project_id=project_id,
            given={"text": text, "filename": doc["filename"], "category": doc["category"],
                   "ask_title": ask["title"] if ask else "", "client": project["client"]},
        )
    except AIError as exc:
        return _ai_error_response(exc)
    audit_log("ai_doc_prereview", "project", project_id, project["name"], f"doc {doc_id} {doc['filename']}: {out['verdict']}")
    return jsonify(ok=True, review=out, model=meta["model"], seconds=meta["seconds"])


@app.route("/api/settings/rules/ai-draft", methods=["POST"])
@permission_required("manage_rules")
def api_ai_rule_draft():
    """Draft a validated automation rule from plain English without saving it."""
    from services.ai import complete
    from services.ai.client import AIError
    if session.get("kind") == "external":
        abort(403)
    desc = str(json_body().get("description") or "").strip()[:800]
    if len(desc) < 8:
        return jsonify(error="Describe the automation in a few words first"), 400
    try:
        out, meta = complete("rule_draft", given={"description": desc})
    except AIError as exc:
        return _ai_error_response(exc)
    audit_log("ai_rule_draft", "settings", None, "rules", f"valid={out['valid']} model={meta['model']}")
    return jsonify(ok=True, draft=out, model=meta["model"], seconds=meta["seconds"])


@app.route("/api/ai/ask-portfolio", methods=["POST"])
@permission_required("view_board")
def api_ai_ask_portfolio():
    """Answer a staff question across all open rollouts visible to the user."""
    from core import project_scope
    from db import PROJECT_OPEN_SQL
    from services.ai import complete
    from services.ai.client import AIError
    if session.get("kind") == "external":
        abort(403)
    question = str(json_body().get("question") or "").strip()[:300]
    if len(question) < 5:
        return jsonify(error="Type a question of at least 5 characters"), 400
    scope_sql, scope_params = project_scope()
    ids = [r[0] for r in get_db().execute(f"SELECT p.id FROM projects p WHERE p.deleted_at IS NULL AND {PROJECT_OPEN_SQL}{scope_sql}", scope_params)]
    try:
        out, meta = complete("ask_portfolio", given={"question": question, "project_ids": ids})
    except AIError as exc:
        return _ai_error_response(exc)
    audit_log("ai_ask_portfolio", "portfolio", None, "portfolio", f"model={meta['model']} found={out['found']}")
    return jsonify(ok=True, result=out, model=meta["model"], seconds=meta["seconds"])


@app.route("/api/projects/<int:project_id>/ai/handover-brief", methods=["POST"])
@permission_required("view_project_detail")
def api_ai_handover_brief(project_id):
    """Generate a concise staff handover or stage-gate briefing."""
    from services.ai import complete
    from services.ai.client import AIError
    project = load_project(project_id)
    if session.get("kind") == "external" or not project_allows(project_id, "manage_project"):
        abort(403)
    body = json_body()
    given = {
        "purpose": str(body.get("purpose") or "handover")[:40],
        "target_stage": str(body.get("target_stage") or "")[:100],
        "gate_reasons": body.get("gate_reasons") if isinstance(body.get("gate_reasons"), list) else [],
    }
    try:
        out, meta = complete("handover_brief", project_id=project_id, given=given)
    except AIError as exc:
        return _ai_error_response(exc)
    audit_log("ai_handover_brief", "project", project_id, project["name"], f"purpose={given['purpose']} model={meta['model']}")
    return jsonify(ok=True, brief=out, model=meta["model"], seconds=meta["seconds"])


@app.route("/api/dashboard/ai-widget", methods=["POST"])
@permission_required("view_board")
def api_ai_widget_draft():
    """Draft a validated dashboard widget config from plain English without saving it."""
    from services.ai import complete
    from services.ai.client import AIError
    if session.get("kind") == "external":
        abort(403)
    desc = str(json_body().get("description") or "").strip()[:300]
    if len(desc) < 5:
        return jsonify(error="Describe the widget you want first"), 400
    try:
        out, meta = complete("widget_draft", given={"description": desc})
    except AIError as exc:
        return _ai_error_response(exc)
    audit_log("ai_widget_draft", "dashboard", None, "widget", f"valid={out['valid']} model={meta['model']}")
    return jsonify(ok=True, draft=out, model=meta["model"], seconds=meta["seconds"])
