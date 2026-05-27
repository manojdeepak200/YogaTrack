import sqlite3
import json
import csv
import io
import os
import secrets
import calendar
from datetime import date, timedelta, datetime
from flask import Flask, render_template, request, redirect, url_for, jsonify, Response, g, session

app = Flask(__name__)

# ── Paths — always absolute, relative to this file ───────────────────────────
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB        = os.path.join(_BASE_DIR, "yoga_attendance.db")
_KEY_FILE = os.path.join(_BASE_DIR, ".secret_key")

# ── Secret key — persistent across restarts ───────────────────────────────────
def _get_secret_key():
    # Prefer env var (set this in Azure App Settings for production)
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    try:
        if os.path.exists(_KEY_FILE):
            return open(_KEY_FILE).read().strip()
        key = secrets.token_hex(32)
        open(_KEY_FILE, "w").write(key)
        return key
    except OSError:
        # Fallback if filesystem is read-only
        return secrets.token_hex(32)

app.secret_key = _get_secret_key()

# ── DB helpers ────────────────────────────────────────────────────────────────

def get_db():
    """Return a per-request cached DB connection (Flask g pattern)."""
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")   # better concurrent read/write
        g.db.execute("PRAGMA synchronous=NORMAL")
    return g.db


@app.teardown_appcontext
def close_db(exc=None):
    db = g.pop("db", None)
    if db:
        db.close()


def init_db():
    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE IF NOT EXISTS attendance (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                date         TEXT UNIQUE NOT NULL,
                status       TEXT NOT NULL DEFAULT 'present',
                mood         TEXT NOT NULL DEFAULT 'okay',
                notes        TEXT DEFAULT '',
                duration_mins INTEGER DEFAULT 60,
                created_at   TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Add mood column if upgrading from older schema
        try:
            conn.execute("ALTER TABLE attendance ADD COLUMN mood TEXT NOT NULL DEFAULT 'okay'")
        except Exception:
            pass

        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_profile (
                id           INTEGER PRIMARY KEY CHECK (id = 1),
                name         TEXT DEFAULT '',
                email        TEXT DEFAULT '',
                yoga_style   TEXT DEFAULT 'Vinyasa',
                monthly_goal INTEGER DEFAULT 20,
                avatar       TEXT DEFAULT '🧘',
                bio          TEXT DEFAULT '',
                updated_at   TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("INSERT OR IGNORE INTO user_profile (id) VALUES (1)")

        # Indexes for common query patterns
        conn.execute("""
            CREATE TABLE IF NOT EXISTS undo_history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                action      TEXT NOT NULL,
                backup_json TEXT NOT NULL,
                created_at  TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_att_date   ON attendance(date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_att_status ON attendance(status)")
        conn.commit()


@app.before_request
def ensure_db():
    init_db()


# ── Helpers ───────────────────────────────────────────────────────────────────

def get_profile():
    row = get_db().execute("SELECT * FROM user_profile WHERE id=1").fetchone()
    return dict(row) if row else {}


def _weekly_data(conn):
    """Return last-7-days list in ONE query instead of 7 separate queries."""
    start = (date.today() - timedelta(days=6)).isoformat()
    rows = conn.execute(
        "SELECT date, status, mood FROM attendance WHERE date >= ? ORDER BY date",
        (start,)
    ).fetchall()
    rec_map = {r["date"]: r for r in rows}
    result = []
    for i in range(6, -1, -1):
        d = (date.today() - timedelta(days=i)).isoformat()
        rec = rec_map.get(d)
        result.append({
            "date":   d,
            "status": rec["status"] if rec else "unmarked",
            "mood":   rec["mood"]   if rec else "",
        })
    return result


def _yearly_data(conn, year):
    """Return 12-item list with ONE query instead of 12."""
    rows = conn.execute("""
        SELECT CAST(strftime('%m', date) AS INTEGER) AS m, COUNT(*) AS cnt
          FROM attendance
         WHERE status='present' AND date LIKE ?
         GROUP BY m
    """, (f"{year:04d}-%",)).fetchall()
    counts = {r["m"]: r["cnt"] for r in rows}
    return [counts.get(m, 0) for m in range(1, 13)]


def _save_snapshot(conn, action_desc):
    """Save current attendance data as JSON for undo. Keeps last 10 snapshots."""
    rows = conn.execute("SELECT * FROM attendance ORDER BY date").fetchall()
    data = [dict(r) for r in rows]
    conn.execute(
        "INSERT INTO undo_history (action, backup_json) VALUES (?, ?)",
        (action_desc, json.dumps(data))
    )
    # Keep only last 10 undo states
    conn.execute("""
        DELETE FROM undo_history WHERE id NOT IN (
            SELECT id FROM undo_history ORDER BY id DESC LIMIT 10
        )
    """)



def weekday_num(date_str):
    return datetime.strptime(date_str, "%Y-%m-%d").weekday()

app.template_filter("weekday_num")(weekday_num)

# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def login():
    if session.get("logged_in"):
        return redirect(url_for("index"))
    return render_template("login.html")


@app.route("/login", methods=["POST"])
def login_post():
    name = request.form.get("name", "").strip()
    if not name:
        return render_template("login.html", error="Please enter your name to continue.")
    profile = get_profile()
    if not profile.get("name", "").strip():
        # No profile yet — send to setup
        return redirect(url_for("setup"))
    if profile["name"].strip().lower() != name.lower():
        return render_template("login.html",
            error=f"Name not recognised. Please enter the name you used when setting up your profile.")
    session["logged_in"] = True
    session["user_name"] = profile["name"]
    return redirect(url_for("index"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/tracker")
def index():
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    profile = get_profile()
    today = date.today().isoformat()
    year  = int(request.args.get("year",  date.today().year))
    month = int(request.args.get("month", date.today().month))

    conn = get_db()

    monthly_goal = max(int(profile.get("monthly_goal") or 20), 1)

    # Monthly attendance map
    rows    = conn.execute(
        "SELECT * FROM attendance WHERE date LIKE ? ORDER BY date",
        (f"{year:04d}-{month:02d}-%",)
    ).fetchall()
    monthly = {r["date"]: dict(r) for r in rows}

    # All-time stats in one query
    stats = conn.execute("""
        SELECT
            COUNT(*)                                          AS total,
            COALESCE(SUM(duration_mins), 0)                  AS total_minutes,
            COALESCE(CAST(AVG(duration_mins) AS INTEGER), 0) AS avg_duration
          FROM attendance WHERE status='present'
    """).fetchone()

    this_month = conn.execute(
        "SELECT COUNT(*) FROM attendance WHERE status='present' AND date LIKE ?",
        (f"{year:04d}-{month:02d}-%",)
    ).fetchone()[0]

    # This-week count (Mon → today)
    monday = (date.today() - timedelta(days=date.today().weekday())).isoformat()
    this_week = conn.execute(
        "SELECT COUNT(*) FROM attendance WHERE status='present' AND date >= ?",
        (monday,)
    ).fetchone()[0]

    # Attendance rate: present sessions out of days in the month so far
    days_so_far = (date.today().day if (year == date.today().year and month == date.today().month)
                   else calendar.monthrange(year, month)[1])
    attendance_rate = round((this_month / days_so_far * 100) if days_so_far else 0, 1)

    # Today's record
    today_rec = conn.execute(
        "SELECT * FROM attendance WHERE date=?", (today,)
    ).fetchone()

    # Derived stats
    remaining    = max(monthly_goal - this_month, 0)
    completion   = min(int(this_month / monthly_goal * 100), 100)

    # Charts
    weekly      = _weekly_data(conn)
    yearly_data = _yearly_data(conn, year)

    # Calendar
    cal   = calendar.Calendar(firstweekday=0)
    weeks = cal.monthdatescalendar(year, month)

    prev_m = date(year, month, 1) - timedelta(days=1)
    next_m = (date(year, month, 28) + timedelta(days=4)).replace(day=1)

    # Undo history
    undo_available = get_db().execute(
        "SELECT action FROM undo_history ORDER BY id DESC LIMIT 1"
    ).fetchone()

    return render_template(
        "index.html",
        today=today,
        year=year, month=month,
        month_name=date(year, month, 1).strftime("%B"),
        weeks=weeks,
        monthly=monthly,
        # stats
        total=stats["total"],
        total_minutes=stats["total_minutes"],
        avg_duration=stats["avg_duration"],
        this_month=this_month,
        this_week=this_week,
        attendance_rate=attendance_rate,
        remaining_sessions=remaining,
        completion_pct=completion,
        monthly_goal=monthly_goal,
        # records
        today_rec=dict(today_rec) if today_rec else None,
        weekly=weekly,
        yearly_data=json.dumps(yearly_data),
        # nav
        prev_year=prev_m.year, prev_month=prev_m.month,
        next_year=next_m.year, next_month_num=next_m.month,
        profile=profile,
        undo_action=undo_available["action"] if undo_available else None,
    )


@app.route("/setup")
def setup():
    # Allow setup only if profile has no name yet
    profile = get_profile()
    if profile.get("name", "").strip() and session.get("logged_in"):
        return redirect(url_for("index"))
    return render_template("setup.html")


@app.route("/setup", methods=["POST"])
def setup_post():
    name = request.form.get("name", "").strip()[:60]
    if not name:
        return render_template("setup.html", error="Please enter your name to continue.")
    monthly_goal = max(int(request.form.get("monthly_goal") or 20), 1)
    get_db().execute("""
        UPDATE user_profile
           SET name=?, yoga_style=?, monthly_goal=?, avatar=?, updated_at=?
         WHERE id=1
    """, (
        name,
        request.form.get("yoga_style", "Vinyasa").strip(),
        monthly_goal,
        request.form.get("avatar", "🧘").strip(),
        datetime.now().isoformat(),
    ))
    get_db().commit()
    # Log the user in immediately after setup
    session["logged_in"] = True
    session["user_name"] = name
    return redirect(url_for("index"))


@app.route("/profile/save", methods=["POST"])
def profile_save():
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    monthly_goal = max(int(request.form.get("monthly_goal") or 20), 1)
    name = request.form.get("name", "").strip()[:60]
    get_db().execute("""
        UPDATE user_profile
           SET name=?, email=?, yoga_style=?, monthly_goal=?,
               avatar=?, bio=?, updated_at=?
         WHERE id=1
    """, (
        name,
        request.form.get("email", "").strip()[:100],
        request.form.get("yoga_style", "Vinyasa").strip(),
        monthly_goal,
        request.form.get("avatar", "🧘").strip(),
        request.form.get("bio", "").strip()[:200],
        datetime.now().isoformat(),
    ))
    get_db().commit()
    if name:
        session["user_name"] = name
    return redirect(url_for("index") + "#profile")


@app.route("/mark", methods=["POST"])
def mark():
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    rec_date = request.form.get("date", date.today().isoformat())
    status   = request.form.get("status", "present")
    # Reject invalid status silently
    if status not in ("present", "rest"):
        year, month, _ = date.today().isoformat().split("-")
        return redirect(url_for("index", year=year, month=month))
    mood     = request.form.get("mood", "okay")
    notes    = request.form.get("notes", "").strip()[:500]
    duration = max(int(request.form.get("duration") or 60), 1)

    # Validate date format
    try:
        datetime.strptime(rec_date, "%Y-%m-%d")
    except ValueError:
        rec_date = date.today().isoformat()

    get_db().execute("""
        INSERT INTO attendance (date, status, mood, notes, duration_mins)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(date) DO UPDATE SET
            status=excluded.status,
            mood=excluded.mood,
            notes=excluded.notes,
            duration_mins=excluded.duration_mins
    """, (rec_date, status, mood, notes, duration))
    get_db().commit()

    year, month, _ = rec_date.split("-")
    return redirect(url_for("index", year=year, month=month))


@app.route("/delete/<rec_date>", methods=["POST"])
def delete(rec_date):
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    try:
        datetime.strptime(rec_date, "%Y-%m-%d")
    except ValueError:
        return redirect(url_for("index"))
    db = get_db()
    _save_snapshot(db, f"Deleted record for {rec_date}")
    db.execute("DELETE FROM attendance WHERE date=?", (rec_date,))
    db.commit()
    year, month, _ = rec_date.split("-")
    return redirect(url_for("index", year=year, month=month))


@app.route("/reset-month", methods=["POST"])
def reset_month():
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    year  = int(request.form.get("year",  date.today().year))
    month = int(request.form.get("month", date.today().month))
    db = get_db()
    _save_snapshot(db, f"Reset month {year}-{month:02d}")
    db.execute(
        "DELETE FROM attendance WHERE date LIKE ?",
        (f"{year:04d}-{month:02d}-%",)
    )
    db.commit()
    return redirect(url_for("index", year=year, month=month))


@app.route("/undo", methods=["POST"])
def undo():
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    db = get_db()
    last = db.execute(
        "SELECT * FROM undo_history ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not last:
        return redirect(url_for("index"))

    records = json.loads(last["backup_json"])
    # Restore: clear current data and re-insert snapshot
    db.execute("DELETE FROM attendance")
    for r in records:
        db.execute("""
            INSERT OR REPLACE INTO attendance
                (id, date, status, mood, notes, duration_mins, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (r["id"], r["date"], r["status"], r.get("mood","okay"),
              r.get("notes",""), r.get("duration_mins", 60), r.get("created_at","")))
    db.execute("DELETE FROM undo_history WHERE id=?", (last["id"],))
    db.commit()
    return redirect(url_for("index"))


@app.route("/export")
def export():
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    rows = get_db().execute(
        "SELECT date, status, mood, duration_mins, notes, created_at FROM attendance ORDER BY date DESC"
    ).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["date", "status", "mood", "duration_mins", "notes", "created_at"])
    writer.writerows(rows)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition":
                 f"attachment; filename=yoga_{date.today().isoformat()}.csv"},
    )


@app.route("/api/stats")
def api_stats():
    row = get_db().execute("""
        SELECT COUNT(*) AS sessions,
               COALESCE(SUM(duration_mins), 0) AS minutes
          FROM attendance WHERE status='present'
    """).fetchone()
    return jsonify({"sessions": row["sessions"], "minutes": row["minutes"]})


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", 5000))
    print(f"\n🧘 Yoga Tracker → http://127.0.0.1:{port}\n")
    app.run(host="0.0.0.0", debug=False, port=port)

