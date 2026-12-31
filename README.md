# Macro Tracker

A personal nutrition tracker: a web app for the phone, with a server that Claude can log to and read from. It's built to run entirely on Cloudflare's free plan.

<p>
  <img src="design/today.png" width="240" alt="Today screen: 1,270 calories in large type, with a gold line showing the level">
  <img src="design/week.png" width="240" alt="Week screen: average of 1,995 calories a day, with a column for each day">
  <img src="design/nutrients.png" width="240" alt="Nutrients screen: sodium is high this week, with other nutrients listed below">
</p>

These are the approved designs, showing made-up data. The app itself isn't built yet.

## Status

**Phase 0: the hosting test.** It's done: the hosting works, and a night of realistic use had no failures. The code here is a throwaway test that runs Flask, an MCP server and a D1 database in one Cloudflare Worker. It saves test notes and summarises made-up data. You can't track food with it yet.

| Phase | What it adds |
|---|---|
| 0 | Hosting test (done) |
| 1 | Database, login, food and entry API, export and backup |
| 2 | Claude connector |
| 3 | Phone app |
| 4 | Nutrient alerts, supplements and medications |
| 5 | Streaks and weekly review |

## What it will do

- Track calories, macros, 14 other nutrients and body weight
- Log a repeat meal in two taps, with or without a connection
- Let Claude log meals and answer questions about your day
- Treat an unknown nutrient as unknown, never as zero
- Export everything, so the data stays yours

It records supplements and medications, but it doesn't give dose advice or check for interactions.

## How it fits together

```
Phone web app ──┐                         ┌── /mcp    MCP server
                ├── one Cloudflare Worker ┼── /api/*  Flask
Claude ─────────┘                         └── /*      web app (Phase 3)
                                                │
                                           D1 database
```

## Run it locally

You need [uv](https://docs.astral.sh/uv/) and [Node.js](https://nodejs.org/). You don't need a Cloudflare account.

```sh
npm install
uv sync

# Make a private token. .dev.vars is ignored by git.
python3 -c "import secrets; print('SPIKE_TOKEN=' + secrets.token_urlsafe(32))" > .dev.vars

# Create the local database and add made-up data.
uv run pywrangler d1 migrations apply macro-tracker-spike --local
python3 scripts/spike_load.py seed > .wrangler/seed.sql
uv run pywrangler d1 execute macro-tracker-spike --local --file .wrangler/seed.sql

uv run pywrangler dev
```

Then, in another terminal, run the checks:

```sh
python3 scripts/spike_load.py check http://localhost:8787
```

## More

- [SPEC.md](SPEC.md): the full design, and the source of truth
- [CLAUDE.md](CLAUDE.md): working rules for Claude Code
- [design/](design/): the approved screens
