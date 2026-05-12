# Vinted Notification Monitor

Polls Vinted for a saved search every 5 minutes. When a brand-new matching item is detected, it pushes a notification to your phone via Pushover.

## How it works

1. **`vinted_monitor.py`** queries Vinted's catalog API for each search defined in `config.json`, filters by condition + price, and writes results into a local SQLite database (`vinted_monitor.db`).
2. Item IDs are deduplicated against the database, so you only get pushed *once* per item.
3. **First run is silent** — the first time a search runs, it just learns what's currently for sale and sends no pushes. From the second run onward, only genuinely new listings trigger a notification.
4. **launchd** runs the script every 5 minutes via `com.emma.vinted-monitor.plist`.
5. Notifications go to your phone through **ntfy.sh** (free, no signup) or optionally **Pushover** (paid app, ~$5 one-time).

## One-time setup

### 1. Set up notifications

The default is **ntfy.sh** because it's free and requires no account.

#### Option A: ntfy.sh (default, free)

1. Install the **ntfy** app on your phone — [iOS](https://apps.apple.com/us/app/ntfy/id1625396347) / [Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy).
2. Pick a topic name. **Treat this like a password** — anyone who knows the topic can read your notifications. Use something long and random, e.g. `vinted-emma-7f3k9q2x`.
3. In the app, tap **+** → **Subscribe to topic** → enter that exact name.
4. Open `config.json` and set the topic:

   ```json
   "notifier": {
     "type": "ntfy",
     "ntfy": {
       "server": "https://ntfy.sh",
       "topic": "vinted-emma-7f3k9q2x"
     }
   }
   ```

That's it — no API keys, no signup, no cost. (If you want a self-hosted ntfy server later, just change `server`.)

#### Option B: Pushover (paid app, more polished)

1. Sign up at https://pushover.net/. Your **User Key** is shown on the dashboard after login.
2. Install the Pushover app on your phone (iOS/Android, ~$5 one-time).
3. Create an "Application" at https://pushover.net/apps/build — name it `Vinted Monitor`. The page gives you an **API Token / App Token**.
4. Open `config.json`, set `notifier.type` to `"pushover"` and paste your keys:

   ```json
   "notifier": {
     "type": "pushover",
     "pushover": {
       "user_key": "u...your user key...",
       "app_token": "a...your app token..."
     }
   }
   ```

### 2. Install and load the launchd job

From the project folder, run:

```bash
bash setup.sh
```

This installs `requests`, copies the plist to `~/Library/LaunchAgents/`, and loads it so it starts polling every 5 minutes.

### 3. (Optional) Smoke-test it once

```bash
python3 vinted_monitor.py --dry-run
```

A `--dry-run` hits Vinted and updates the local database, but skips Pushover. Look at `vinted_monitor.log` to see what it found. The first dry-run is also a useful "silent backfill" — it seeds the database with the items currently listed so subsequent real runs only push genuinely new ones.

## Configuring searches

Edit `config.json`. The default search is the example you mentioned:

```json
{
  "name": "square ray bans women vintage",
  "query": "square ray bans women vintage",
  "max_price": 50,
  "min_price": 0,
  "allowed_conditions": ["Very good", "Good", "Très bon état", "Bon état"]
}
```

Add more searches by appending to the `searches` array — each one is tracked independently in the database.

**Condition strings** depend on the Vinted domain's locale. The script filters client-side by the `status` string Vinted returns. Common values:
- French (`www.vinted.fr`): `"Neuf avec étiquette"`, `"Neuf sans étiquette"`, `"Très bon état"`, `"Bon état"`, `"Satisfaisant"`
- English (`www.vinted.com`): `"Brand new with tags"`, `"Brand new without tags"`, `"Very good"`, `"Good"`, `"Satisfactory"`

If you're not sure which strings come back, run `python3 vinted_monitor.py --dry-run` once and check `vinted_monitor.log` — the raw items get logged with their condition values, so you can copy/paste the exact strings into `allowed_conditions`.

**Domain** — switch `vinted.domain` in `config.json` to your preferred Vinted country site (`www.vinted.fr`, `www.vinted.com`, `www.vinted.de`, etc.).

## Adjusting the polling interval

Edit `StartInterval` in `com.emma.vinted-monitor.plist` (it's in seconds, default 300 = 5 min), then re-run `bash setup.sh` to reload the job.

## Logs

- `vinted_monitor.log` — script-level log: which searches ran, how many new items, what got pushed.
- `launchd.out.log` / `launchd.err.log` — stdout/stderr from the launchd-spawned process. Useful if the script never seems to run.

Tail with:

```bash
tail -f "vinted_monitor.log"
```

## Useful commands

```bash
# Run once manually (no waiting for launchd):
python3 vinted_monitor.py

# Wipe the seen-items database (next run will re-seed silently):
python3 vinted_monitor.py --reset

# Stop the launchd job:
launchctl unload ~/Library/LaunchAgents/com.emma.vinted-monitor.plist

# Start it again:
launchctl load ~/Library/LaunchAgents/com.emma.vinted-monitor.plist

# See if it's loaded:
launchctl list | grep vinted-monitor
```

## Caveats

- Vinted has no official public API. The catalog endpoint used here is the same one their website hits, but it could change without warning. If the script suddenly returns zero items for everything, that's likely the cause — check `vinted_monitor.log` and the response shape.
- The script intentionally requests `order=newest_first` and only processes the first page (`per_page` from config). For very fast-moving searches you may want to increase `per_page` or shorten the polling interval.
- If you go a long time without running the script and a popular item is listed and sold within that window, you'll miss it. Five-minute polling is a reasonable balance between latency and not hammering Vinted.

## Files in this project

| File | Purpose |
|---|---|
| `vinted_monitor.py` | Main script — fetches, filters, dedupes, pushes |
| `config.json` | Pushover credentials + search definitions |
| `requirements.txt` | `requests` |
| `com.emma.vinted-monitor.plist` | launchd config (5-min polling) |
| `setup.sh` | One-shot installer for deps + launchd job |
| `vinted_monitor.db` | SQLite, created on first run — tracks seen items |
| `vinted_monitor.log` | Script log |
| `launchd.out.log` / `launchd.err.log` | Created by launchd on first run |
