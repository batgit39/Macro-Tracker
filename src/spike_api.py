"""Flask half of the Phase 0 spike.

Routes:

- ``POST /api/spike/notes``  saves a row to D1
- ``GET  /api/spike/notes``  reads the latest rows
- ``GET  /api/spike/week``   builds a week summary shaped like the real
  ``get_week``: daily totals, averages, coverage, and a comparison with the
  week before

The week summary exists to measure CPU time, so it has two versions. The
default lets D1 add up the numbers. ``?mode=rows`` fetches every nutrient row
and adds them up in Python. Comparing them shows where ``core/`` should do its
sums in Phase 1.

D1 calls are asynchronous and Flask is not, so each one goes through
``run_sync``. Authentication happens in ``entry.py``, before this app runs.
"""

from collections import defaultdict
from datetime import date, timedelta

from flask import Flask, jsonify, request
from pyodide.ffi import run_sync

app = Flask(__name__)

MAX_NOTE_LENGTH = 500

# One row per day and nutrient: the total, and the calories of the entries that
# have a known value for that nutrient. The second number is what coverage needs.
WEEK_SQL = """
SELECT e.local_day AS local_day, n.nutrient AS nutrient,
       SUM(n.amount) AS total, SUM(k.amount) AS known_kcal
FROM spike_entries e
JOIN spike_entry_nutrients n ON n.entry_id = e.id
LEFT JOIN spike_entry_nutrients k ON k.entry_id = e.id AND k.nutrient = 'kcal'
WHERE e.local_day BETWEEN ? AND ?
GROUP BY e.local_day, n.nutrient
"""

ROWS_SQL = """
SELECT e.id AS entry_id, e.local_day AS local_day,
       n.nutrient AS nutrient, n.amount AS amount
FROM spike_entries e
JOIN spike_entry_nutrients n ON n.entry_id = e.id
WHERE e.local_day BETWEEN ? AND ?
"""


def _db():
    """Return the D1 binding for this request."""
    return request.environ["workers.env"].DB


@app.post("/api/spike/notes")
def create_note():
    """Save one note and return the stored row."""
    body = request.get_json(silent=True)
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not 0 < len(text) <= MAX_NOTE_LENGTH:
        return jsonify({"error": f"text must be 1 to {MAX_NOTE_LENGTH} characters"}), 400
    row = run_sync(
        _db()
        .prepare(
            "INSERT INTO spike_notes (text, created_by) VALUES (?, 'app') "
            "RETURNING id, text, created_by, created_at"
        )
        .bind(text)
        .first()
    )
    return jsonify(_note(row)), 201


@app.get("/api/spike/notes")
def list_notes():
    """Return the ten latest notes, newest first."""
    result = run_sync(
        _db()
        .prepare(
            "SELECT id, text, created_by, created_at FROM spike_notes "
            "ORDER BY id DESC LIMIT 10"
        )
        .all()
    )
    return jsonify([_note(row) for row in result.results])


@app.get("/api/spike/week")
def week():
    """Summarise the seven days up to ``end`` and compare them with the seven before."""
    try:
        end = date.fromisoformat(request.args.get("end", ""))
    except ValueError:
        return jsonify({"error": "end must be YYYY-MM-DD"}), 400

    in_python = request.args.get("mode") == "rows"
    start = end - timedelta(days=13)
    result = run_sync(
        _db()
        .prepare(ROWS_SQL if in_python else WEEK_SQL)
        .bind(start.isoformat(), end.isoformat())
        .all()
    )
    daily, known_kcal = (_sum_rows if in_python else _read_sums)(result.results)

    split = (end - timedelta(days=6)).isoformat()
    this_week = _summarise(daily, known_kcal, [d for d in daily if d >= split])
    last_week = _summarise(daily, known_kcal, [d for d in daily if d < split])
    change = {
        key: round(value - last_week["average"][key], 1)
        for key, value in this_week["average"].items()
        if key in last_week["average"]
    }
    return jsonify({"this_week": this_week, "last_week": last_week, "change": change})


def _read_sums(rows):
    """Index the totals D1 already added up, by day and then nutrient."""
    daily, known_kcal = defaultdict(dict), defaultdict(dict)
    for row in rows:
        daily[row.local_day][row.nutrient] = row.total
        known_kcal[row.local_day][row.nutrient] = row.known_kcal or 0
    return daily, known_kcal


def _sum_rows(rows):
    """Do the same sums in Python from the raw nutrient rows."""
    entries, days = defaultdict(dict), {}
    for row in rows:
        entries[row.entry_id][row.nutrient] = row.amount
        days[row.entry_id] = row.local_day
    daily = defaultdict(lambda: defaultdict(float))
    known_kcal = defaultdict(lambda: defaultdict(float))
    for entry_id, nutrients in entries.items():
        day, kcal = days[entry_id], nutrients.get("kcal", 0)
        for key, amount in nutrients.items():
            daily[day][key] += amount
            known_kcal[day][key] += kcal
    return daily, known_kcal


def _summarise(daily, known_kcal, days):
    """Return daily totals, averages and coverage for the given days.

    A nutrient with no value on any day is left out rather than shown as zero.
    """
    totals, known = defaultdict(float), defaultdict(float)
    for day in days:
        for key, amount in daily[day].items():
            totals[key] += amount
            known[key] += known_kcal[day][key]
    all_kcal = totals.get("kcal", 0)
    return {
        "days": {
            day: {key: round(value, 1) for key, value in sorted(daily[day].items())}
            for day in sorted(days)
        },
        "average": {key: round(value / len(days), 1) for key, value in totals.items()},
        "coverage": {
            key: round(value / all_kcal, 3) if all_kcal else None
            for key, value in known.items()
        },
    }


def _note(row):
    """Turn a D1 row into a plain dict."""
    return {
        "id": row.id,
        "text": row.text,
        "created_by": row.created_by,
        "created_at": row.created_at,
    }
