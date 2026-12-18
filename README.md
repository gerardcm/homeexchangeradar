# homeexchangeradar

Checks your saved HomeExchange searches (defined in `searches.json`, hosted
in this repo) and pings you on Telegram when a new listing shows up.

https://gerardcm.github.io/homeexchangeradar/

## Setup

```bash
cp secrets.example.json secrets.json
```

Fill in `secrets.json` with your real values — Telegram bot token/chat id,
your HomeExchange session cookie, the calendar API bearer token, and the
local path for `notificationHistory.json`. This file is gitignored and
never leaves your machine/NAS.

`searches.json` (the list of active searches) stays in this repo and is
fetched at runtime from the raw GitHub URL — edit it here and every run
picks up the change automatically, no redeploy needed.

Each search entry can set `"exchange_types"` to a list matching the site's
own "Exchange type" filter chips:

| Value | Site chip | Sent to the API as |
|---|---|---|
| `"all"` | All types | `available` |
| `"gp"` | Guest points | `guest-wanted` |

Use `["all", "gp"]` to tick both, same as the site does. Leave the key out
for no filter at all, which also includes reciprocal homes.

```json
{
    "active": true,
    "name": "Central Paris 27",
    "exchange_types": ["all", "gp"],
    "bounds": { "...": "..." },
    "from": "2027-06-19",
    "to": "2027-06-20"
}
```

`"home_type": "house"` keeps only houses, `"apartment"` only apartments
(sent as `home.type` = `home` / `flat`; the site has no such chip, found by
testing the API on 2026-12-18). Leave it out for both.

**Exact dates.** HomeExchange's date filter also returns homes that are not
free every night (Paris 8-12 Jan 2027: 376 results, 335 free each night). A
search of 2-14 nights therefore also runs one single-night search per night and
keeps only homes found in all of them. `"exact_dates": false` turns this off.
All result pages are read (up to 1.000 homes; before, only the first 100).
When one run finds more than 5 new homes for a search, they come in one
summary message instead of one message each.

Several searches can share one notification history with `"history_key"`
(e.g. weekly date windows of the same trip), so a home that shows up in more
than one window is announced only once:

```json
{ "name": "Menorca 2027 01 Jun-04 Jun", "history_key": "Menorca summer 2027", "...": "..." }
```

The `from`/`to` range means "free for the whole range", so for a flexible
trip use several short windows (the Menorca search uses nine 3-night windows,
one per week, June-July 2027). `flexibility` does not change the results.

The first time a search (or `history_key`) finds homes, it sends **one**
Telegram message listing all of them, grouped by window, instead of one
message per home; later runs announce each new home on its own.

Run it:

```bash
pip install requests
python3 homeexchangeradar.py
```

## Running it on a schedule

Point Synology Task Scheduler (or cron, or a systemd timer) at `run.sh`
instead of running `homeexchangeradar.py` directly — it does a
`git pull --ff-only` before every run, so the script itself (not just
`searches.json`) always picks up the latest fix without a manual redeploy:

```bash
bash run.sh
```

It must live inside a real git checkout of this repo for the pull to work;
`secrets.json` stays local and untouched. If you were pointing the
scheduler straight at `python3 homeexchangeradar.py` before, switch it to
`run.sh` now — otherwise code fixes pushed to GitHub never reach wherever
it's actually running.

## Notes

- The HomeExchange session cookie is a login session — it will expire.
  When notifications stop working, re-capture it from a logged-in browser
  session (dev tools → Network → any request to homeexchange.com → copy the
  `Cookie` header) and update `secrets.json`.
- `check_calendar()` exists but isn't wired into the main flow yet (matches
  the original script).
