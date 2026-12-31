# Macro Tracker: build spec

A personal nutrition tracker that runs as a phone web app, can be written to by its owner and by Claude, and can hand its owner all the data as one SQLite file.

**For Claude Code:** build one phase at a time, in order. Stop at the end of each phase, show that its "Done when" checks pass, and wait for a go-ahead before starting the next. If something here turns out to be wrong or unbuildable, say so instead of working around it.

This file is meant for a public repo, so it contains no personal targets, medications or health details. Those are entered in the app.

## 1. Decisions already made

| Topic | Decision |
|---|---|
| Client | Web app added to the iPhone home screen. No native app. |
| Look | Poster-style type on flat grey and black blocks, gold accent, glass tab bar (section 10) |
| Backend | Python and Flask, running on Cloudflare Python Workers |
| Database | Cloudflare D1, which is hosted SQLite. Confirmed after Phase 0. |
| Login | A fixed 12-word phrase. No email, no password, no reset. |
| Server access | The server can read the data, so Claude can coach as well as log. The phrase is for login, not encryption. |
| Claude access | A remote MCP server, added to Claude as a custom connector |
| Tracked | Calories, protein, carbs, fat, body weight, plus the nutrients in section 5 |
| Also tracked | Supplements and medications: what was taken and when |
| Hosting | Cloudflare for everything: app, API, Claude connector and database. Free plan only, permanently. |

**Out of scope for now:** barcode scanning, friends and leaderboards, native iOS, in-app photo recognition, a drug interaction checker.

## 2. Architecture

```
iPhone web app ──HTTPS──┐                         ┌── /mcp    → MCP server (ASGI)
                        ├── one Cloudflare Worker ┼── /api/*  → Flask (WSGI)
Claude (cloud) ─HTTPS───┘                         └── /*      → React build (static assets)
                                                        │
                                   both import core/ ───┴── D1 database
```

- **`core/` holds all the logic** (logging, totals, trends, streaks) as plain Python with no Flask, MCP or Cloudflare imports. The API and the MCP tools are thin wrappers, so the app and Claude always follow the same rules.
- **`core/db.py` defines a small database interface** with two versions: D1 for production, and Python's built-in `sqlite3` for tests and local work. No other file talks to a database directly. This keeps tests fast and makes it possible to move host later.
- **Flask on Workers:** wrap the app with `workers.wsgi`. D1 calls are asynchronous and Flask is not, so the D1 version uses `run_sync`, as in Cloudflare's Flask guide: <https://developers.cloudflare.com/workers/languages/python/packages/flask/>
- **MCP server:** start from Cloudflare's own example, which uses the official Python MCP SDK with D1: <https://github.com/cloudflare/python-workers-examples/tree/main/mcp-server>. The SDK is on v2, whose server class is `MCPServer`. Most tutorials online still show v1's `FastMCP`. Pin `mcp>=2,<3`. Three things that example doesn't show, all found in Phase 0:
  - The SDK accepts only localhost by default and answers 421 on the live address. Pass the live hostname in `transport_security`.
  - Cloudflare restarts the ASGI app on every request, but the SDK's session manager can start only once. Keep the server and its tools, and make a new `streamable_http_app` for each request.
  - To build the server at import time, pass a `request_state_security` codec that refuses request state. The default makes a random key, which Cloudflare doesn't allow at import time.
- **Frontend:** React and Vite, served as static assets.
- **Address:** the free `*.workers.dev` address is enough. A custom domain is optional.

### Platform limits to design around

- **10 ms of CPU time per request on the free plan.** Waiting on the database doesn't count. Phase 0 measures this. If normal requests go over, stop and ask the owner. **They do,** but a night of realistic use had no failures, so the backend stays in Python (section 13).
- **Python code at import time** runs once at deploy and is stored as a snapshot. It can't use randomness.
- **`workers.dev` also answers plain HTTP.** Refuse or redirect it, so a token or cookie is never accepted without HTTPS.
- **1 second of startup time and 128 MB of memory.** Keep top-level imports light.
- **No threads or background processes.** Scheduled work uses Cron Triggers.
- **D1 has no `BEGIN` or `COMMIT`.** Use `batch()` whenever several writes must succeed or fail together, such as an entry and its nutrients.
- **1,000 database queries per request on the free plan,** where a `batch()` counts as one, and at most 100 bound values per query. Requests to outside services are limited to 50. To write many rows, pass them as one JSON value and use `INSERT ... SELECT ... FROM json_each(?)`. Split large imports across several requests.
- **100,000 rows written a day on the free plan.** Normal use is nowhere near this, but a careless bulk import could reach it.
- **Timezones** need the `tzdata` package, since there is no system timezone data.

### Retries

Cloudflare may stop a request that goes over the CPU limit, with error 1102. Every write is safe to repeat, so a failed request is sent again.

- **The app** retries a failed read or write up to three times, waiting a little longer each time. A write keeps the same `client_id` on every try. If all tries fail, the write joins the offline queue (section 10).
- **Claude** has to make the retry itself, because a request Cloudflare stopped never reaches the server's code. Each write tool's description tells Claude to call again with the same `client_id` and the same values if a call fails.
- **The server** answers a repeated `client_id` with the result of the first write, not an error.
- **Don't retry** a request the server refused, such as a wrong token or invalid values.

### Where the maths happens

- **The server** returns plain daily totals and weigh-ins. D1 adds them up in SQL, not Python.
- **The phone does the chart maths:** averages for the period shown, the 7-day weight line, column heights, scales and positions.
- **Claude has no phone to do this,** so `get_week` works out its averages and trend weight in SQL. Alerts, coverage and the maintenance estimate are also worked out on the server, so the app and Claude always agree on them. Shared test cases check that the phone's averages match the server's.

```
macro-tracker/
  src/           everything that goes into the Worker
    core/        db.py, foods.py, entries.py, totals.py, trends.py, weight.py, products.py, streaks.py, transfer.py
    api/         Flask app and routes
    mcp_server/  MCP tools
    entry.py     Worker entry point, routes requests to the three parts
  frontend/    React app
  design/      approved screens, for reference
  migrations/  D1 schema changes, in order
  reference/   dri.json, timing_rules.json
  scripts/     build_cnf.py, backup.sh
  tests/
```

**Conventions:** every new code file gets a full module-level docstring and inline comments where they help, in the same style as the owner's `db_handler.py` (ask for it if it isn't in the repo). Type hints throughout `core/`. Tests with pytest.

## 3. Login and tokens

1. The browser generates a 12-word BIP39 phrase (128 bits) and asks the user to re-enter three of the words before continuing.
2. The browser derives a login secret: HKDF-SHA256 over the BIP39 seed, with info `macro-tracker/login/v1`. The phrase itself never leaves the device.
3. The server stores only the SHA-256 of that secret. A slow password hash isn't needed, because the input is already 128 bits of randomness.
4. A successful login sets a random session token in an `HttpOnly; Secure; SameSite=Lax` cookie. The server stores the token's hash.
5. The phrase never changes by itself. A logged-in user can replace it in Settings.
6. Login attempts are rate limited.

**Signup is closed by default** (`ALLOW_SIGNUP=false`). The first account needs `SETUP_TOKEN`, stored as a Worker secret. This stops strangers from storing their health data on the owner's server. Anyone else who wants the app can host their own copy.

**Claude never gets the phrase.** Settings has a "Connect Claude" button that creates a separate token, shown once, stored hashed, and revocable. Claude sends it as `Authorization: Bearer <token>`.

## 4. Data model

Three rules matter more than the exact tables:

1. **Unknown is not zero.** If a nutrient's value isn't known, there is no row. A row with `0` means a known zero.
2. **History doesn't change.** Each entry stores its own copy of the nutrient amounts, so editing a food later never rewrites past days.
3. **The server decides the date.** `local_day` comes from the timestamp, the user's timezone and a day-start hour (default 04:00), so a 1 a.m. snack counts toward the day before.

```sql
CREATE TABLE users (
  id TEXT PRIMARY KEY,
  login_hash TEXT NOT NULL UNIQUE,
  timezone TEXT NOT NULL,
  day_start_hour INTEGER NOT NULL DEFAULT 4,
  sex TEXT, birth_year INTEGER,              -- only used to pick reference intakes
  weight_unit TEXT NOT NULL DEFAULT 'kg' CHECK (weight_unit IN ('kg','lb')),
  show_weight INTEGER NOT NULL DEFAULT 1,    -- 0 hides the whole weight feature
  created_at TEXT NOT NULL
);

CREATE TABLE tokens (                        -- browser sessions and Claude tokens
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('session','claude')),
  token_hash TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL, last_used_at TEXT, expires_at TEXT, revoked_at TEXT
);

CREATE TABLE nutrients (
  key TEXT PRIMARY KEY, name TEXT NOT NULL, unit TEXT NOT NULL, sort INTEGER NOT NULL
);

CREATE TABLE foods (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, brand TEXT,
  basis_amount REAL NOT NULL,                -- nutrient values are per this amount
  basis_unit TEXT NOT NULL CHECK (basis_unit IN ('g','ml','serving')),
  state TEXT NOT NULL CHECK (state IN ('raw','cooked','as_sold')),
  source TEXT NOT NULL CHECK (source IN ('label','cnf','claude','manual','batch')),
  cnf_code TEXT, archived_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE food_nutrients (                -- no row = unknown
  food_id TEXT NOT NULL REFERENCES foods(id) ON DELETE CASCADE,
  nutrient TEXT NOT NULL REFERENCES nutrients(key),
  amount REAL NOT NULL CHECK (amount >= 0),
  is_estimate INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (food_id, nutrient)
);

CREATE TABLE batches (                       -- a cooked tray or pot
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  food_id TEXT NOT NULL REFERENCES foods(id),  -- the resulting food, per 100 g cooked
  cooked_total_g REAL NOT NULL CHECK (cooked_total_g > 0),
  cooked_on TEXT NOT NULL
);

CREATE TABLE batch_items (
  batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
  food_id TEXT NOT NULL REFERENCES foods(id),
  amount REAL NOT NULL, unit TEXT NOT NULL,
  PRIMARY KEY (batch_id, food_id)
);

CREATE TABLE entries (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  food_id TEXT REFERENCES foods(id),         -- null for one-off entries
  label TEXT NOT NULL,
  amount REAL, unit TEXT,
  eaten_at TEXT NOT NULL,                    -- UTC
  local_day TEXT NOT NULL,                   -- YYYY-MM-DD, set by the server
  meal TEXT,
  is_estimate INTEGER NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL CHECK (created_by IN ('app','claude')),
  note TEXT,
  client_id TEXT NOT NULL,                   -- makes retries safe
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT,
  UNIQUE (user_id, client_id)
);
CREATE INDEX entries_by_day ON entries (user_id, local_day) WHERE deleted_at IS NULL;

CREATE TABLE entry_nutrients (               -- snapshot; no row = unknown
  entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
  nutrient TEXT NOT NULL REFERENCES nutrients(key),
  amount REAL NOT NULL CHECK (amount >= 0),
  is_estimate INTEGER NOT NULL DEFAULT 0,    -- this value was a guess
  PRIMARY KEY (entry_id, nutrient)
);

CREATE TABLE closed_days (                   -- the user tapped "Finish day"
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  local_day TEXT NOT NULL, closed_at TEXT NOT NULL,
  PRIMARY KEY (user_id, local_day)
);

CREATE TABLE targets (                       -- versioned, so old weeks keep old targets
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  nutrient TEXT NOT NULL REFERENCES nutrients(key),
  min_amount REAL, max_amount REAL,
  effective_from TEXT NOT NULL,
  PRIMARY KEY (user_id, nutrient, effective_from)
);

CREATE TABLE products (                      -- supplements and medications
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('supplement','otc','prescription')),
  strength TEXT, directions TEXT,            -- copied from the label
  timing_tags TEXT NOT NULL DEFAULT '[]',    -- JSON list, e.g. ["iron","calcium"]
  archived_at TEXT, created_at TEXT NOT NULL
);

CREATE TABLE product_nutrients (             -- per dose; no row = not in the product
  product_id TEXT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  nutrient TEXT NOT NULL REFERENCES nutrients(key),
  amount REAL NOT NULL CHECK (amount >= 0),
  PRIMARY KEY (product_id, nutrient)
);

CREATE TABLE schedules (
  id TEXT PRIMARY KEY,
  product_id TEXT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  local_time TEXT NOT NULL,                  -- HH:MM
  weekdays TEXT NOT NULL DEFAULT '1234567',
  doses REAL NOT NULL DEFAULT 1
);

CREATE TABLE dose_log (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  product_id TEXT NOT NULL REFERENCES products(id),
  taken_at TEXT NOT NULL, local_day TEXT NOT NULL,
  doses REAL NOT NULL DEFAULT 1,
  status TEXT NOT NULL CHECK (status IN ('taken','skipped')),
  created_by TEXT NOT NULL CHECK (created_by IN ('app','claude')),
  client_id TEXT NOT NULL,
  deleted_at TEXT,
  UNIQUE (user_id, client_id)
);

CREATE TABLE weights (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  weight_kg REAL NOT NULL CHECK (weight_kg > 0),   -- shown in kg or lb, stored in kg
  measured_at TEXT NOT NULL, local_day TEXT NOT NULL,
  created_by TEXT NOT NULL CHECK (created_by IN ('app','claude')),
  client_id TEXT NOT NULL,
  created_at TEXT NOT NULL, deleted_at TEXT,
  UNIQUE (user_id, client_id)
);

CREATE TABLE events (                        -- things that earn XP and leave no other trace
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('weekly_review','estimate_checked')),
  entry_id TEXT REFERENCES entries(id) ON DELETE CASCADE,  -- for estimate_checked
  local_day TEXT NOT NULL,
  client_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE (user_id, client_id)
);

CREATE TABLE cnf_foods (                     -- read-only, one row per food
  code TEXT PRIMARY KEY, name TEXT NOT NULL,
  per_100g TEXT NOT NULL                     -- JSON of tracked nutrients; missing key = unknown
);

CREATE TABLE insight_state (                 -- dismissed or snoozed alerts
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  rule TEXT NOT NULL, nutrient TEXT NOT NULL,
  snoozed_until TEXT NOT NULL,
  PRIMARY KEY (user_id, rule, nutrient)
);
```

D1 enforces foreign keys by default. Plain `sqlite3` doesn't, so the test version must run `PRAGMA foreign_keys=ON` on every connection.

Totals, streaks and XP are calculated from these tables and never stored, so they can't drift from the log.

## 5. Nutrients

Store these from day one, even though alerts arrive in Phase 4. Missing history can't be filled in later.

Defaults below are for men aged 19 to 50. Fill in other groups from the Health Canada tables linked under the table. Calories, protein, carbs and fat have no default: the user sets them as ranges.

| Key | Unit | Daily reference | Upper limit |
|---|---|---|---|
| `kcal`, `protein`, `carbs`, `fat` | kcal, g | user sets a range | none |
| `sat_fat`, `sugars` | g | shown, no alert | none |
| `fibre` | g | 38 | none |
| `sodium` | mg | 1,500 | alert above 2,300 |
| `potassium` | mg | 3,400 | none set |
| `calcium` | mg | 1,000 | 2,500 |
| `iron` | mg | 8 | 45 |
| `magnesium` | mg | 400 (19–30), 420 (31–50) | 350, supplements only |
| `zinc` | mg | 11 | 40 |
| `vit_a` | µg RAE | 900 | see `retinol` |
| `retinol` | µg | none | 3,000 |
| `vit_c` | mg | 90 | 2,000 |
| `vit_d` | µg (1 µg = 40 IU) | 15 | 100 |
| `vit_b12` | µg | 2.4 | none set |
| `folate` | µg DFE | 400 | see `folic_acid` |
| `folic_acid` | µg | none | 1,000 |

`retinol` is the preformed part of vitamin A, and `folic_acid` is the added part of folate, from supplements and fortified food. Only these parts have an upper limit, so they are stored separately. They are already counted in `vit_a` and `folate`, so never add them together, and don't give them their own row on the Nutrients screen.

Sources, to be stored in `reference/dri.json` with each value:
- Minerals: <https://www.canada.ca/en/health-canada/services/food-nutrition/healthy-eating/dietary-reference-intakes/tables/reference-values-elements.html>
- Vitamins: <https://www.canada.ca/en/health-canada/services/food-nutrition/healthy-eating/dietary-reference-intakes/tables/reference-values-vitamins.html>
- Fibre: <https://www.canada.ca/en/health-canada/services/food-nutrition/food-nutrition-surveillance/health-nutrition-surveys/canadian-community-health-survey-cchs/canadian-adults-meet-their-nutrient-requirements-through-food-intake-alone-health-canada-2012.html>

### Where the values come from

1. **Labels** cover the macros, sodium, potassium, calcium and iron. Canadian labels no longer have to list vitamin C or vitamin A, so those stay unknown.
2. **Canadian Nutrient File 2026** covers whole foods: 5,993 foods and up to 173 nutrients, as CSV under the Open Government Licence. `scripts/build_cnf.py` turns it into a SQL file that is loaded once with `wrangler d1 execute --file`. Keep only the nutrients in this section, stored as one JSON value per food. One row per nutrient would be over 100,000 rows and hit the free daily write limit. Credit the source in the app. Download: <https://open.canada.ca/data/en/dataset/1b6139bd-ed7e-4043-bc28-ff00e10f3109>
3. **Claude** fills gaps, always marked as an estimate.

**Typo check:** when `4 × protein + 4 × carbs + 9 × fat` is more than 20% away from the entered calories, ask the user to confirm. Don't block it, since fibre and alcohol shift the sum.

## 6. Trend alerts

The thresholds here are product choices, not medical cut-offs. Keep them in one config file.

**Coverage** answers "how much of what I ate do we have this nutrient for?"

`coverage = calories from entries with a known value ÷ calories from all entries`

| Rule | Window | Needs | Fires when |
|---|---|---|---|
| `low` | last 14 days | at least 7 finished days, coverage of 80% or more | average from food and supplements is under 70% of the reference |
| `high_sodium` | last 7 days | at least 4 finished days | average is over 2,300 mg |
| `over_limit` | last 7 days | at least 4 finished days | average is over the upper limit |

- **Only `low` needs coverage.** Missing values can make intake look too low, but never too high.
- Only finished days count. A half-logged day would look like a bad day.
- For `magnesium`, compare only the supplement amount with the upper limit. For vitamin A and folate, compare `retinol` and `folic_acid`, from food and supplements together.
- When coverage is too low, say so: "Not enough data on vitamin C yet: 37% of your calories have no value." Offer to fill the gaps.
- Dismissing an alert snoozes it for 14 days. Show at most two at a time.

**Worked example (use it as a test).** One day has a 900 kcal bowl with 60 mg of vitamin C, a 700 kcal takeout meal with vitamin C unknown, and a 300 kcal shake with a known 0 mg. Coverage is 1,200 ÷ 1,900 = 63%, so `low` must not fire for vitamin C, however low the total looks.

**Wording**
- Say "your logs show about 40 mg a day". Never say "you are deficient": a food log can't show that.
- Suggest food first, starting with foods the user already logs that are high in that nutrient.
- Never suggest starting a supplement or changing a dose.
- For `over_limit`, suggest checking with a pharmacist or doctor.

## 7. Supplements and medications

Supplements count toward nutrient totals. Without them, the app would warn about vitamins the user already gets from a multivitamin.

**The app may:** record doses, show the label's directions, remind, show sourced timing notes, and show what was missed.

**The app must not:**
- suggest starting, stopping or changing any medication or dose
- say or imply that a combination is safe. Finding no matching note means "we don't know", not "no interaction"
- tell the user what to do about a missed dose. Show "Check the label or ask your pharmacist."

**For prescriptions, the label wins.** Show the user's own label directions, and never a generic note that contradicts them.

### Timing notes

These live in `reference/timing_rules.json`. Each has the tags it applies to, the text, a source link and the date it was checked. Notes are added only by a commit with a source, never by Claude at runtime. Start with these three:

| Tags | Note | Source |
|---|---|---|
| `vitamin_d` | Best absorbed with a meal or snack that has some fat. | <https://ods.od.nih.gov/factsheets/vitamind-consumer/> |
| `iron` + `calcium` | Calcium may reduce iron absorption. Some experts suggest taking them at different times of day. | <https://ods.od.nih.gov/factsheets/Iron-HealthProfessional/> |
| `iron` + `levothyroxine` | Levothyroxine labels say to keep it at least 4 hours apart from iron supplements. | <https://ods.od.nih.gov/factsheets/Iron-HealthProfessional/> |

The schedule screen can use these to suggest a slot, such as "with dinner" for vitamin D, for supplements only.

**Pharmacist list:** a one-tap printable page with every active product, strength, directions and schedule. This replaces an interaction checker, and it's what a pharmacist needs to do that check properly.

**Reminders:** web push works on iPhone only after the app is on the home screen, and delivery isn't guaranteed. Settings must say not to rely on it for a medication that can't be missed, and point to the iPhone Health app's medication reminders instead.

## 8. Body weight

Weight is optional. It's here to answer one question: **is the calorie target right?**

- **Show the trend, not the day.** The main line is a 7-day average, with daily weigh-ins as faint dots. Water and salt can move a single reading by a kilo or more.
- **Several weigh-ins in a day:** use the first one.
- **Units:** kg or lb, set in Settings.

**Maintenance estimate**

`maintenance = average daily calories − (change in trend weight in kg × 7,700 ÷ days)`

Average calories over finished days only. Show the estimate only with at least 21 days of data, 10 weigh-ins and 14 finished days. Calculate it over the last 28 days, or whatever is available from 21 up.

**Worked example (use it as a test).** An average of 2,000 kcal with the trend down 0.6 kg over 28 days gives 2,000 + (0.6 × 7,700 ÷ 28) = 2,165 kcal.

- 7,700 kcal per kg is a rough rule, so round to the nearest 50 on screen and call it an estimate. The example above is 2,165 before rounding and shows as 2,150. Test both. Any under-logging lowers the result too.
- Say that a flat weight can still mean progress when building muscle while losing fat.
- **The app never changes a target by itself.** It shows the estimate, and the user decides.
- **Weight never affects the streak or XP,** and there are no goal-weight countdowns or praise for losing. The whole feature can be hidden.

## 9. Claude connector (MCP tools)

| Tool | Does | Changes data |
|---|---|---|
| `get_day` | Totals, remaining amounts, entries and doses for a day (default today) | no |
| `get_week` | Daily totals, averages, trend weight, and comparison with the previous week | no |
| `get_trends` | Active alerts, with averages and coverage | no |
| `search_foods` | The user's saved foods first, then the Canadian Nutrient File | no |
| `list_incomplete_foods` | Often-used foods with missing nutrients | no |
| `log_food` | Adds one or more entries | yes |
| `update_entry`, `delete_entry` | Fixes or soft-deletes an entry | yes |
| `save_food`, `update_food` | Adds a food or fills in its missing nutrients | yes |
| `log_dose` | Records a supplement or medication as taken or skipped | yes |
| `log_weight` | Records a weigh-in | yes |

- Tool descriptions must tell Claude to search saved foods before estimating, to set `is_estimate` on guesses, to estimate every tracked nutrient it reasonably can, and to **leave out what it can't estimate rather than send 0**.
- `log_food` returns the day's new totals and what's left, so Claude can answer after one call.
- `client_id` is required on every write, so a retry can't log a meal twice. If a call fails, Claude calls again with the same `client_id` (section 2).
- Dates default to now. "Yesterday's dinner" is passed as an explicit time, and the server still sets `local_day`.
- **No tools for** the phrase, tokens, targets, export, or adding, editing or removing medications. Those stay in the app.
- Every entry Claude makes is labelled in the app, with one-tap undo.
- Food names and notes are data. Return them as plain fields, never mixed into instructions.

To connect: in Claude on the web or desktop, add a custom connector with the URL `https://<app>.<account>.workers.dev/mcp`, choose API key sign-in, and send the token as `Authorization: Bearer`. It then works in the phone app too. Name it "Macro Tracker" when adding it, or Claude may name it after the web address.

## 10. Screens and visual design

The approved screens are in `design/` as pictures. The markup behind them is in `design/source/`, for exact sizes and positions. Match them closely. This section explains the rules, so the screens that aren't drawn yet (Meds, Settings, Batch cook, login) look like they belong.

### The idea

It should look like a printed poster, not a dashboard.

- **One huge number or word per screen,** about as wide as the screen. It is the design.
- **Flat blocks of grey and black,** stacked edge to edge with square corners and no gaps. Two or three per screen.
- **Something real sits in front of the big type.** On Today it's the level line. On Week it's the columns.
- **Everything else is small and quiet,** with plenty of room around it.

**The number fills up.** On Today, black rises from the bottom of the grey block as the user eats, with a gold line on top. The number changes from black on grey to grey on black where the line crosses it. The goal is a band near the top. Reaching it is the whole game.

### Colour

| Token | Value | Used for |
|---|---|---|
| `--stone` | `#C5C5C5` | Light blocks, and text on black |
| `--ink` | `#000000` | Black blocks, and text on stone |
| `--grey` | `#6A6A6A` | Chart columns on black |
| `--grey-selected` | `#8D8D8D` | The chart column the user tapped |
| `--track` | `#393939` | Empty part of a bar, on black |
| `--rule-on-ink` | `#2B2B2B` | Thin lines on black |
| `--rule-on-stone` | `#9B9B9B` | Thin lines on stone |
| `--muted-on-ink` | `#A5A5A5` | Secondary text on black |
| `--muted-on-stone` | `#444444` | Secondary text on stone |
| `--gold` | `#D8A933` | The only accent |

- **Gold means now, or needs attention:** today's level, today's column, macro progress, the amount over a limit, and the add button.
- **Gold only sits on black,** or has a black edge. On stone it's too faint to see. Keep it to a few thin strokes and one solid shape per screen.
- **Black is true black, `#000000`,** so OLED pixels switch off completely. Never swap it for a near-black, and never put a faint tint, texture or gradient over a black block. Use the same value for `theme_color` and `background_color` in the web app manifest, so the launch screen matches.
- **Greys are fully neutral:** red, green and blue are always equal. A warm or cool grey looks tinted next to true black.
- There is no green. Finishing a day uses the same greys and gold as everything else.
- **There is no red.** Going over a target isn't an error.
- One theme only. Don't build a light mode or a theme switch. The stone is deliberately darker than white, so it doesn't glare at night.

### Type and layout

- **Anton** for big numbers and block headings, in capitals. **Hanken Grotesk** for everything else, in sentence case.
- Host both fonts in the app, so it works offline and makes no requests to Google. The npm packages are `@fontsource/anton` and `@fontsource-variable/hanken-grotesk`.
- **Size the big number to fit.** Anton's capitals and digits are 0.86 of the font size tall. Set `line-height: 0.86` so the box matches the digits exactly, then choose the size so the text spans the screen: about 178 px for "1,270" and 126 px for "SODIUM" on a 390 px screen. Longer values get a smaller size and never wrap.
- Other sizes: 40 for block headings and macro numbers, 17 for text, 15 for secondary text, 14 for the second line of a row, 11 for tab labels.
- Everything is left-aligned, 16 px from the edge. Lists use thin lines between rows, not boxes.
- Main buttons are full-width black rectangles, 56 px tall, with square corners. Secondary actions are underlined text. Touch targets are at least 44 px.

### The glass bar

Navigation floats over the content on glass, like Apple's Liquid Glass tab bar.

- **Glass is only for floating controls:** the tab bar, the add button, the search field, and the round Settings and Close buttons. Never use it for content.
- **Tab bar:** a capsule with Today, Week, Nutrients and Meds, each with a small line icon and a label. The selected tab has a lighter pill behind it. All tab bar text and icons are white.
- **Add button:** a separate gold circle beside the capsule, because a tab bar is for moving around, not for actions.
- **On Add food,** the tab bar is replaced by a glass search field and a Close button.
- Content scrolls underneath, so leave about 118 px of space at the end of every page.
- The bar shrinks to the selected tab when scrolling down, and returns when scrolling up.
- **Real glass bending isn't possible here.** Safari on iPhone can blur what's behind an element but can't bend it, so this is frosted glass with bright edges. Don't try to fake the bending with SVG filters or WebGL.

### The phone's status bar

Use `viewport-fit=cover` and `apple-mobile-web-app-status-bar-style: black`, so the clock stays white on black. It would be unreadable on stone. Respect the safe areas at the top and bottom.

### Base styles

```css
/* tokens.css: the only file that contains colour values */
:root {
  --stone: #c5c5c5;
  --ink: #000000;
  --grey: #6a6a6a;
  --grey-selected: #8d8d8d;
  --track: #393939;
  --rule-on-ink: #2b2b2b;
  --rule-on-stone: #9b9b9b;
  --muted-on-ink: #a5a5a5;
  --muted-on-stone: #444444;
  --white: #ffffff;
  --gold: #d8a933;

  --glass-fill: linear-gradient(180deg, rgba(47, 47, 47, 0.58), rgba(16, 16, 16, 0.7));
  --glass-solid: #2b2b2b;
  --glass-pill: rgba(255, 255, 255, 0.17);
  --glass-edge:
    inset 0 1px 0 rgba(255, 255, 255, 0.38),
    inset 0 -1px 0 rgba(255, 255, 255, 0.1),
    inset 1px 0 0 rgba(255, 255, 255, 0.12),
    inset -1px 0 0 rgba(255, 255, 255, 0.12),
    0 10px 30px rgba(0, 0, 0, 0.35);
  --glass-gold: rgba(232, 190, 78, 0.94);

  --font-poster: "Anton", Impact, sans-serif;
  --font-text: "Hanken Grotesk Variable", "Hanken Grotesk", system-ui, sans-serif;
  color-scheme: dark;
}

body {
  margin: 0;
  background: var(--ink);
  color: var(--stone);
  font: 400 17px/23px var(--font-text);
  font-variant-numeric: tabular-nums;
}

.poster {
  font-family: var(--font-poster);
  font-weight: 400;
  line-height: 0.86;
  white-space: nowrap;
}

.glass-bar {
  position: fixed;
  left: 16px;
  right: 16px;
  bottom: max(22px, env(safe-area-inset-bottom));
  display: flex;
  gap: 10px;
}

.glass {
  color: var(--white);
  background: var(--glass-fill);
  -webkit-backdrop-filter: blur(16px) saturate(170%);
  backdrop-filter: blur(16px) saturate(170%);
  box-shadow: var(--glass-edge);
}

.glass-tabs {
  flex: 1;
  display: flex;
  box-sizing: border-box;
  height: 64px;
  padding: 4px;
  border-radius: 32px;
}

.glass-tabs a {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  border-radius: 28px;
  color: var(--white);
  font-size: 11px;
  line-height: 14px;
  font-weight: 600;
  text-decoration: none;
}

.glass-tabs a[aria-current="page"] {
  background: var(--glass-pill);
}

.glass-add {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 64px;
  height: 64px;
  border-radius: 32px;
  color: var(--ink);
  background: var(--glass-gold);
  box-shadow: var(--glass-edge);
}

:focus-visible {
  outline: 2px solid var(--grey);
  outline-offset: 2px;
}

@media (prefers-reduced-transparency: reduce), (prefers-contrast: more) {
  .glass {
    background: var(--glass-solid);
    -webkit-backdrop-filter: none;
    backdrop-filter: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation: none !important;
    transition: none !important;
  }
}
```

### What to leave out

No cards, rounded content boxes, decorative gradients, glows or emoji. No shadows except under the glass. No icons outside the glass controls. No badges, greetings or motivational lines. If a screen feels empty, leave it empty.

### Words

- Say it plainly: "530 to go", "In range", "about 480".
- **"About" marks an estimate** in lists. In charts, the estimated part of a column has diagonal lines.
- Buttons say what they do: "Finish day", "Mark taken", "Fill the gaps".

### Motion

Only in response to a tap or a scroll, and never longer than 0.7 seconds.

- **Adding food:** the black rises through the number to the new level.
- **Finishing the day:** the top edge of the stone block runs across the screen under the streak number. This happens whatever the day's numbers were.

### Drawing the levels and charts

- **Today:** from 0 to the minimum, the height is proportional. Above the maximum, the level keeps rising at the same rate and stops just below the header. The number always shows the real amount.
- **To invert the number:** draw it twice in the same place, black on the stone block and stone inside the black fill, and let the fill clip the second copy. Hide the copy from screen readers.
- **Macros:** each bar is full once the minimum is reached. The text says what's left, "In range", or how far over.
- **Week:** a normal scale from zero. Columns may cover at most a quarter of the big number's height, so it stays readable.
- **Nutrients:** the target sits at the same point on every bar, three quarters of the way along.

### Screens

1. **Today:** calories as the big number with the rising level, then the three macros on black, then today's food, due doses and "Finish day" on stone. Settings is the round button at the top right. After the day is finished, "Finish day" becomes "Reopen day".
2. **Add food:** a shorter version of the calorie block, then recent and frequent foods, with "Type the macros" and "Batch cook" above them. Tapping a food adds it at once and the level moves. Tapping again undoes it. **A repeat meal must take two taps or fewer.**
3. **Batch cook:** enter raw ingredients once, then the total cooked weight. The app creates a food per 100 g cooked, so portions are logged by cooked weight. When an ingredient has unknown nutrients:
   - **Calories, protein, carbs, fat and sodium** must be known for every ingredient. Ask the user to fill in any that are missing before saving.
   - **Any other nutrient:** if the ingredients with no value for it make up less than 5% of the raw weight, add up what's known and mark the result as an estimate. Otherwise it's unknown for the batch.
   - An ingredient with no weight in grams can't be shown to be under 5%, so ask for its weight. Without one, treat it as over 5%.
4. **Day finished:** the streak as the big number, the day's four totals, XP, and any estimates worth checking.
5. **Week:** the average day as the big number, with the last 7 days as columns in front. Switches between calories, protein, carbs and fat. Tapping a column shows that day. Below it are the weight trend and the last 8 weeks.
6. **Nutrients:** if something needs attention, its name is the big word. The rest are listed from lowest to highest against their targets, with unknowns at the end. If nothing needs attention, the big words are "NO ALERTS".
7. **Meds:** schedule, check-off, history and the pharmacist list.
8. **Settings:** targets, timezone, weight units, phrase, Claude token, export and import.

Works offline: new entries queue on the device and sync later, using `client_id` to avoid duplicates.

## 11. Game layer

- **The streak counts finished days, not good days.** Tapping "Finish day" keeps it, whatever the numbers were. If going over broke the streak, bad days would stop being logged.
- **XP is for logging:** 10 for a logged meal (up to 4 a day), 20 for finishing the day, 10 for confirming or correcting an estimate, and 30 for a weekly review.
- **No XP, badge or praise for eating less,** skipping meals or being under the calorie range. Reaching the protein and fibre targets can earn a badge.
- Two streak freezes a month, used automatically.
- Finishing the day plays the animation in section 10, then shows the day's summary. The weekly review is a swipeable recap.
- **No mascot for now.** The big streak number is the reward. A character would fight the look.
- The tone after a high day is neutral: "Logged. Weekly average is 1,950."

## 12. Files, export and backup

- **Export** in Settings downloads a zip with `export.json` (everything, lossless) and CSVs for entries, foods, doses and weight.
- **Import** restores `export.json` into an empty account. Tokens and the login hash are never exported.
- **Nightly backup to the owner's computer:** `scripts/backup.sh` runs `wrangler d1 export`, rebuilds the result into a normal `tracker.db` file, checks it with `PRAGMA integrity_check`, and saves a dated copy in a chosen folder, such as one synced by iCloud Drive. Keep 14 daily and 8 weekly copies. Include a macOS `launchd` schedule for it.
- **D1 Time Travel** can also rewind the live database: up to 7 days back. It covers mistakes, but doesn't replace the backup.
- `.gitignore` covers `backups/`, `.env`, `.dev.vars`, `.wrangler/`, `*.db*` and exported `.sql` files. The repo ships with made-up demo data only.

## 13. Phases

### Phase 0: prove the hosting
A throwaway version: one Flask route and one MCP tool, both reading and writing D1, deployed to Cloudflare. Everything else depends on this, so test it before building on it.

**Done when**
- The Flask route saves and reads a row on the live address.
- Claude on the phone calls the MCP tool successfully with a bearer token, and is refused without one.
- CPU time has been measured with `wrangler tail` over at least 200 requests, including a realistic week summary. Report the numbers and whether they fit the free plan's limits. If they don't, stop and ask the owner.

**Results (30 December 2026).** Flask, MCP and D1 work together on the live address, and requests without the right token get a 401. Claude on the phone saved a note through the connector, and the row was confirmed in the live database.

CPU time in ms, sending 500 requests one at a time. `wrangler tail` dropped some events, so these cover the 353 it kept. "Running" means the Worker instance had already served a request.

| Request | Running: median | Running: 95th percentile | First on a new instance |
|---|---|---|---|
| Flask, read a few rows | 6 | 11 | 63 |
| Flask, write a row | 7 | 13 | 58 |
| Week summary, added up in SQL | 9.5 | 17 | 122 |
| Week summary, added up in Python | 25 | 51 | 139 to 175 |
| MCP, write and read | 10 | 22 | 155 to 241 |

Many requests are over the 10 ms limit, but Cloudflare didn't stop any of them. All 500 succeeded, as did 600 sent five at a time. Cloudflare says it allows occasional overruns and stops a Worker that goes over consistently, so this isn't guaranteed to last.

**A night of realistic use (30 to 31 December 2026): no error 1102, so the backend stays in Python.** `scripts/spike_overnight.py` sent 3 to 5 mixed requests at once, 22 to 40 minutes apart. All 74 requests in 20 bursts succeeded, 36 of them on a new instance. The slowest response took 1.2 seconds. `wrangler tail` kept 67 of them:

| Request | Running: median CPU ms | New instance: median CPU ms | Highest CPU ms |
|---|---|---|---|
| Flask, read a few rows | 12 | 57 | 118 |
| Flask, write a row | 14 | 57 | 81 |
| Week summary, added up in SQL | 29 | 56 | 84 |
| MCP, write and read | 114 | 208 | 311 |

Every median is over the 10 ms limit, and Cloudflare could start enforcing it at any time. With only 74 requests, a failure rate of up to about 4% could go unseen. Retries (section 2) cover occasional failures. If error 1102 starts to appear regularly, stop and show the owner what switching to JavaScript would involve.

### Phase 1: foundation
Schema, `core/`, phrase login, food and entry API, targets, weight, export and import, the Canadian Nutrient File, and the backup script.

**Done when**
- Exporting, wiping and importing gives an identical second export.
- User A can't read or change anything of user B's, tested on every route.
- An entry at 01:00 local time lands on the previous day, including across both daylight saving changes.
- Sending the same `client_id` twice creates one entry.
- An unknown nutrient stays unknown through save, export, import and totals.
- If one write in a batch fails, none of that entry is saved.
- The test suite passes against both database versions.
- The backup script produces a `tracker.db` that opens and passes `PRAGMA integrity_check`.

### Phase 2: Claude connector
All MCP tools, and tokens that can be created and revoked in the app.

**Done when**
- From Claude on the phone, "I had two eggs and toast" shows up through the API as an estimate, and Claude reports what's left for the day.
- A revoked token stops working immediately.
- Sending the same `client_id` twice through Claude creates one entry.

### Phase 3: phone app
Today, Add, Batch cook, Week (with weight) and Settings. Installable and works offline. **Start using it daily here**, so Phase 4 has real data.

**Done when**
- A repeat meal takes two taps.
- A meal logged in airplane mode syncs once when back online.
- Each drawn screen has been compared side by side with its picture in `design/`, and the differences listed.
- A search of the code finds no colour values outside `tokens.css`.
- A screenshot of each black block reads exactly `#000000`.
- The tab bar is readable over both stone and black.
- All text has a contrast of at least 4.5 to 1 against what's behind it.
- In a 1,000 g batch, 49 g of ingredients with unknown zinc gives an estimated zinc total, and 50 g gives unknown.
- A batch can't be saved while calories, protein, carbs, fat or sodium is missing for any ingredient.
- With the server failing every first try, a meal logged in the app is saved exactly once.
- 1,000 g of raw ingredients cooked down to 700 g gives correct values for a 200 g cooked portion.
- The worked example in section 8 passes, and no estimate shows with less data than it needs.

### Phase 4: nutrients, supplements and medications
Trend alerts, the Nutrients and Meds screens, timing notes, the pharmacist list, and reminders. Check early that web push works from a Python Worker. If it doesn't, show due doses in the app only and say so.

**Done when**
- The worked example in section 6 passes.
- High sodium fires even when some entries have no sodium value.
- Logging a multivitamin with vitamin C clears a low vitamin C alert.
- No screen or tool gives dose advice or says that a combination is safe.

### Phase 5: game layer
Streaks, XP, the end-of-day animation and the weekly review.

**Done when**
- A finished day over the calorie range keeps the streak.
- No reward depends on eating less or losing weight.
- Animations respect the reduced motion setting.

## 14. Still open

1. App name. Use "Macro Tracker" until there is one.
2. More design notes from the owner may follow. Section 10 is the place for them.
