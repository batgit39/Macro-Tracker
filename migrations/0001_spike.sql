-- Phase 0 only. Throwaway tables that prove D1 works from Flask and MCP.
-- They hold made-up data and are replaced by the real schema in Phase 1.

CREATE TABLE spike_notes (
  id INTEGER PRIMARY KEY,
  text TEXT NOT NULL,
  created_by TEXT NOT NULL CHECK (created_by IN ('app','claude')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE spike_entries (
  id INTEGER PRIMARY KEY,
  local_day TEXT NOT NULL,
  label TEXT NOT NULL
);
CREATE INDEX spike_entries_by_day ON spike_entries (local_day);

CREATE TABLE spike_entry_nutrients (         -- no row = unknown, as in SPEC.md
  entry_id INTEGER NOT NULL REFERENCES spike_entries(id) ON DELETE CASCADE,
  nutrient TEXT NOT NULL,
  amount REAL NOT NULL CHECK (amount >= 0),
  PRIMARY KEY (entry_id, nutrient)
);
