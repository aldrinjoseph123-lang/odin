"""Repeating tasks (Odin 2.0).

A repeating task carries `recurrence` (weekly / fortnightly / monthly) and
`recur_until` (a last day, or 'stage': until the task's stage is done). When
it is ticked, or its due day passes, the next occurrence is made: once, ever
(`recur_spawned` is claimed before the row is added, and `recur_from` is
unique), with the same kind of ask. A neglected one does not pile up: while
an earlier occurrence is open, a later one passing makes no further copy. The tick route calls `spawn_next` at once; the scheduler's nightly
housekeeping calls `run_recurring` for the ones nobody ticked.
"""
import calendar
from datetime import date, datetime, timedelta

from db import PROJECT_OPEN_SQL, get_db, stage_rows
from policies import local_today

RECURRENCES = {"weekly": 7, "fortnightly": 14, "monthly": None}


def add_months(day, n):
    """The same day-of-month n months on, clamped to the month's end (31 Jan + 1 month = 28/29 Feb)."""
    y, m = divmod(day.year * 12 + day.month - 1 + n, 12)
    return date(y, m + 1, min(day.day, calendar.monthrange(y, m + 1)[1]))


def next_due(due, recurrence, today=None):
    """The first occurrence after `due` that is not in the past: a task ticked
    weeks late (or a pass that did not run) does not leave a trail of
    already-late copies. Monthly steps count from `due`'s own day of the month."""
    today = today or local_today()
    k = 1
    while True:
        nxt = due + timedelta(days=RECURRENCES[recurrence] * k) if RECURRENCES[recurrence] else add_months(due, k)
        if nxt >= today:
            return nxt
        k += 1


def clean_repeat(form, due, stage, project_stage, existing=None):
    """(recurrence, recur_until, stage) from a posted task, or raise ValueError.
    Only the keys sent change; 'stage' for recur_until pins the task to the
    stage it is in, so 'until the stage is done' names a stage."""
    from core import parse_date
    recurrence = form.get("recurrence", existing["recurrence"] if existing else None) or None
    until = form.get("recur_until", existing["recur_until"] if existing else None) or None
    if any(v is not None and not isinstance(v, str) for v in (recurrence, until)):
        raise ValueError("Send Repeats and Repeat until as text")
    if recurrence is None:
        return None, None, stage
    if recurrence not in RECURRENCES:
        raise ValueError("A task repeats weekly, fortnightly or monthly")
    if not due:
        raise ValueError("A repeating task needs a due date")
    if until == "stage":
        return recurrence, until, stage or project_stage
    if until is not None:
        try:
            until = parse_date(until)
        except ValueError as exc:
            raise ValueError(f"Repeat until: {exc}") from None
        if until and until < due:
            raise ValueError("Repeat until must be on or after the due date")
    return recurrence, until, stage


def _stage_done(db, project_id, stage, current):
    """The task's stage is behind the rollout's current one (or no longer in its list)."""
    names = [r["name"] for r in stage_rows(project_id)]
    if stage not in names:
        return stage is not None   # a stage taken off the list is over; none named is never done
    return current in names and names.index(stage) < names.index(current)


def _open_earlier(db, task_id):
    """An earlier occurrence of this repeating task (up its recur_from chain) is still open."""
    return db.execute(
        "WITH RECURSIVE up(id) AS (SELECT recur_from FROM tasks WHERE id = ? "
        "UNION SELECT t.recur_from FROM tasks t JOIN up ON t.id = up.id WHERE t.recur_from IS NOT NULL) "
        "SELECT 1 FROM tasks WHERE id IN (SELECT id FROM up) AND done = 0 LIMIT 1", (task_id,)).fetchone() is not None


def stalled_in(db, project_ids, today=None):
    """{project id: [task ids]} of the open repeating tasks that are past due with no
    next occurrence because an earlier one is still open (the cap in spawn_next):
    a series nobody is ticking. Shown on the rollout, in its health and as an alert."""
    if not project_ids:
        return {}
    today = (today or local_today(db)).isoformat()
    marks = ",".join("?" * len(project_ids))
    rows = db.execute(
        "SELECT t.id, t.project_id, t.recur_from, t.done, t.recurrence, t.recur_spawned, t.due_date "
        "FROM tasks t JOIN projects p ON p.id = t.project_id "
        f"WHERE p.deleted_at IS NULL AND {PROJECT_OPEN_SQL} AND t.project_id IN ({marks}) "
        "AND (t.recurrence IS NOT NULL OR t.recur_from IS NOT NULL) ORDER BY t.id",
        tuple(project_ids),
    ).fetchall()
    meta = {r["id"]: (r["recur_from"], r["done"]) for r in rows}
    # Load any ancestor tasks that may no longer carry recurrence flags (defensive)
    missing = {parent for parent, _ in meta.values() if parent is not None and parent not in meta}
    while missing:
        m = ",".join("?" * len(missing))
        extra = db.execute(f"SELECT id, recur_from, done FROM tasks WHERE id IN ({m})", tuple(missing)).fetchall()
        missing = set()
        for er in extra:
            meta[er["id"]] = (er["recur_from"], er["done"])
            if er["recur_from"] is not None and er["recur_from"] not in meta:
                missing.add(er["recur_from"])

    def has_open_earlier(tid):
        seen, cur = {tid}, meta.get(tid, (None, 1))[0]
        while cur is not None and cur not in seen:
            seen.add(cur)
            parent, done = meta.get(cur, (None, 1))
            if not done:
                return True
            cur = parent
        return False

    out = {}
    for r in rows:
        if r["recurrence"] is not None and r["recur_spawned"] == 0 and r["done"] == 0 and r["due_date"] and r["due_date"] < today:
            if has_open_earlier(r["id"]):
                out.setdefault(r["project_id"], []).append(r["id"])
    return out


def stalled(db, project_id, today=None):
    """The stalled task ids of one rollout, in order."""
    return stalled_in(db, [project_id], today).get(project_id, [])


def spawn_next(db, task_id, today=None, actor=None):
    """Make the next occurrence of a repeating task, once. Returns its id, or
    None: not repeating, already made, the rollout is closed or gone, the last
    day has passed, or the stage is done. The first call claims the task, so a
    tick and the nightly pass racing each other make one copy between them."""
    task = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None or not task["recurrence"] or task["recurrence"] not in RECURRENCES or not task["due_date"]:
        return None
    if not task["done"] and _open_earlier(db, task_id):
        # neglected: an earlier occurrence is still open, so this one passing makes no third. It is not
        # claimed: once the earlier one is done, this one spawns when it passes or is ticked
        return None
    project = db.execute(f"SELECT p.* FROM projects p WHERE p.id = ? AND p.deleted_at IS NULL AND {PROJECT_OPEN_SQL}", (task["project_id"],)).fetchone()
    if project is None:   # not claimed: once the rollout reopens, the nightly pass makes it
        return None
    if db.execute("UPDATE tasks SET recur_spawned = 1 WHERE id = ? AND recur_spawned = 0", (task_id,)).rowcount == 0:
        return None
    today = today or local_today(db)
    nxt = next_due(date.fromisoformat(task["due_date"]), task["recurrence"], today)
    until = task["recur_until"]
    if (until == "stage" and _stage_done(db, project["id"], task["stage"], project["stage"])) or (until and until != "stage" and nxt.isoformat() > until):
        db.commit()
        return None
    assignee = task["assignee_id"] if task["assignee_id"] and db.execute("SELECT 1 FROM users WHERE id = ? AND active = 1", (task["assignee_id"],)).fetchone() else None
    cur = db.execute(   # the same ask each time: a tick, an upload of one category, or the same form (services/asks.py)
        "INSERT OR IGNORE INTO tasks (project_id, title, assignee_id, due_date, created_at, created_by, stage, done, estimate_hours, recurrence, recur_until, recur_from, "
        "kind, ask_category, ask_form) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
        (task["project_id"], task["title"], assignee, nxt.isoformat(), datetime.utcnow().isoformat(), "Odin (repeats)", task["stage"],
         task["estimate_hours"], task["recurrence"], until, task_id, task["kind"], task["ask_category"], task["ask_form"]))
    if cur.rowcount:   # the next one waits on what this one waited on (services/task_links.py); it has no successors, so no loop
        db.execute("INSERT OR IGNORE INTO task_links (project_id, task_id, depends_on_task_id) "
                   "SELECT project_id, ?, depends_on_task_id FROM task_links WHERE task_id = ?", (cur.lastrowid, task_id))
    db.commit()
    if cur.rowcount == 0:
        return None
    from services.audit import audit_log
    audit_log("repeat_task", "project", project["id"], project["name"], f"{task['title'][:80]}: next due {nxt.isoformat()}", actor=actor, db=db)
    return cur.lastrowid


def run_recurring(db=None, today=None):
    """The nightly pass: the next occurrence of every repeating task that is done
    or past its due day and has none yet. Returns how many were made."""
    import logging
    db = db or get_db()
    today = today or local_today(db)
    due = [r[0] for r in db.execute(
        "SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.recurrence IS NOT NULL AND t.recur_spawned = 0 AND t.due_date IS NOT NULL "
        f"AND (t.done = 1 OR t.due_date < ?) AND p.deleted_at IS NULL AND {PROJECT_OPEN_SQL} ORDER BY t.id", (today.isoformat(),))]
    made = 0
    for tid in due:
        try:
            if spawn_next(db, tid, today, actor="scheduler"):
                made += 1
        except Exception:  # noqa: BLE001 — one bad task row must not stop the rest of the workspace
            db.rollback()
            logging.getLogger(__name__).exception("recurrence failed for task %s", tid)
    return made
