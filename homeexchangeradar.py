#!/usr/bin/env python3
"""
homeexchangeradar.py

Checks your saved HomeExchange searches (fetched from a public GitHub-hosted
searches.json) against HomeExchange's search API and notifies you via
Telegram when a new listing shows up for one of them.

All secrets (Telegram bot token/chat id, HomeExchange session cookie, the
calendar API bearer token) and the local notification-history path live in a
local secrets.json next to this script -- never in this file, never in git.
See secrets.example.json for the shape.

Each search in searches.json can set "exchange_types" to a list of the
site's own exchange-type filters: "all" ("All types"), "gp" ("Guest
points"), or both. Leave it unset for no filter at all -- see
EXCHANGE_TYPE_TOKENS below.

A search can also set "home_type": "house" (houses only) or "apartment"
(apartments only) -- see HOME_TYPE_TOKENS below. Unset = both.

TODO Calendar check
"""

import json
import os
import sys
from datetime import datetime, timedelta

import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SECRETS_PATH = os.environ.get("HOMEEXCHANGERADAR_SECRETS", os.path.join(SCRIPT_DIR, "secrets.json"))

# search["exchange_types"] entries -> values for the HomeExchange search API's
# search_query.calendar.exchange_types field (as sent by the site's own
# "Exchange type" filter at homeexchange.com/search-v2):
#   "all" -> "available"    ("All types")
#   "gp"  -> "guest-wanted" ("Guest points")
# Ticking both on the site sends both. A search that sets neither omits the
# field entirely, which is unfiltered (includes reciprocal homes too).
#
# NOTE: do NOT send availability.reciprocal. The old hardcoded
# "reciprocal": False silently excluded every reciprocal home (London Dec
# 2026: 6 results vs 34 unfiltered), so no reciprocal match was ever seen.
EXCHANGE_TYPE_TOKENS = {
    "all": "available",
    "gp": "guest-wanted",
}

# search["home_type"] -> value for search_query.home.type. Not shown in the
# site's filters; found by testing the API on 2026-12-18 (Menorca, 1-4 Jun
# 2027: 34 unfiltered = 18 "home" (all "House ..." titles) + 16 "flat"
# (all "Apartment ..."); other strings return 0, non-strings HTTP 500).
HOME_TYPE_TOKENS = {
    "house": "home",
    "apartment": "flat",
}


def load_secrets(path):
    if not os.path.exists(path):
        sys.exit(
            f"secrets.json not found at {path}.\n"
            "Copy secrets.example.json to secrets.json next to this script "
            "and fill in your real values first."
        )
    with open(path) as f:
        return json.load(f)


def build_home_exchange_headers(secrets):
    return {
        'Content-Type': 'application/json',
        'Accept': '*/*',
        'Accept-Language': 'en',
        'Accept-Encoding': 'gzip, deflate, br, zstd',
        'Origin': 'https://www.homeexchange.com',
        'Referer': 'https://www.homeexchange.com/search-v2/everywhere',
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.4 Safari/605.1.15',
        'Sec-Fetch-Site': 'same-site',
        'Sec-Fetch-Mode': 'cors',
        'Sec-Fetch-Dest': 'empty',
        'X-LEGACY-RESPONSE': 'false',
        'X-HE-PAGE-NAME': 'SEARCH_PAGE',
        'he_web_version': '20.5.0',
        'X-SEARCH-API-VERSION': 'v2',
        'Cookie': secrets['home_exchange_cookie'],
    }


def history_key(search):
    # Searches that share a "history_key" (e.g. several date windows of one
    # trip) share their notified-homes list, so a home is announced once.
    return search.get("history_key") or search["name"]


def load_notification_history(path):
    if not os.path.exists(path):
        return {"homes": {}, "calendars": {}}
    with open(path, 'r') as f:
        return json.load(f)


def save_notification_history(path, data):
    with open(path, 'w') as f:
        json.dump(data, f)


def check_exchanges(search, secrets, headers, notified_flag, first_run=None, new_found=None):
    """first_run: {history_key: [(home_id, search_name), ...]} for keys with no
    history before this run. Their homes are collected there and announced
    later in one summary message (see send_first_run_summaries) instead of
    one message per home.
    new_found: {history_key: [(home_id, search_name), ...]} collects new homes
    of known keys; main() sends them one by one, or as one summary when a run
    finds more than MAX_SINGLE_MESSAGES for a key."""
    url = "https://bff.homeexchange.com/search/homes?offset=0&limit=100"
    payload = {
        "search_query": {
            "location": {
                "bounds": search["bounds"]
            },
            "home": {
                "is_private_room": False,
                "size": {
                    "beds": {
                        "adults": 1
                    }
                }
            },
            "extended": False
        }
    }

    home_type = search.get("home_type")
    if home_type:
        api_value = HOME_TYPE_TOKENS.get(home_type)
        if api_value is None:
            print(f"Unknown home_type {home_type!r} for search {search['name']!r} "
                  f"(expected one of {sorted(HOME_TYPE_TOKENS)}), ignoring it", file=sys.stderr)
        else:
            payload["search_query"]["home"]["type"] = api_value

    try:
        flexibility = int(search.get("flexibility", 0))
    except Exception:
        flexibility = 0

    requested = search.get("exchange_types") or []
    if isinstance(requested, str):
        requested = [requested]
    exchange_types = []
    for token in requested:
        api_value = EXCHANGE_TYPE_TOKENS.get(token)
        if api_value is None:
            print(f"Unknown exchange_types value {token!r} for search "
                  f"{search['name']!r} (expected one of "
                  f"{sorted(EXCHANGE_TYPE_TOKENS)}), ignoring it", file=sys.stderr)
        elif api_value not in exchange_types:
            exchange_types.append(api_value)

    calendar = {}
    if flexibility > 0:
        calendar["flexibility"] = flexibility
    if exchange_types:
        calendar["exchange_types"] = exchange_types
    if calendar:
        payload["search_query"]["calendar"] = calendar

    # Anytime searches (no "from") must omit "availability" entirely: the API
    # returns HTTP 500 for an empty availability object.
    if search.get("from"):
        payload["search_query"]["availability"] = {
            "date_range": {"from": search["from"], "to": search["to"]},
        }

    homes_list = fetch_homes(url, headers, payload)
    if not homes_list:
        return

    # The API's date_range also returns homes that are not free every night
    # (Paris 8-12 Jan 2027: 376 results, only 335 free each single night).
    # Keep only homes that also show up in a one-night search for every
    # night of the stay. Opt out with "exact_dates": false.
    nights = stay_nights(search)
    if nights and search.get("exact_dates", True):
        for night_from, night_to in nights:
            night_payload = json.loads(json.dumps(payload))
            night_payload["search_query"]["availability"] = {
                "date_range": {"from": night_from, "to": night_to}}
            night_homes = fetch_homes(url, headers, night_payload)
            if night_homes is None:
                return  # a failed check must not notify anything
            free = {x.get("homeId") or x.get("id") for x in night_homes}
            homes_list = [x for x in homes_list if (x.get("homeId") or x.get("id")) in free]

    json_data = load_notification_history(secrets['notification_history_file'])

    key = history_key(search)
    for x in homes_list:
        home_id = x.get("homeId") or x.get("id")
        if home_id is None:
            continue
        if first_run is not None and key in first_run:
            if home_id not in [h for h, _ in first_run[key]]:
                first_run[key].append((home_id, search["name"]))
            continue
        known_ids = json_data["homes"].get(key, [])
        if home_id in known_ids:
            continue
        if new_found is not None:
            found = new_found.setdefault(key, [])
            if home_id not in [h for h, _ in found]:
                found.append((home_id, search["name"]))
        else:
            notify_new_home(home_id, search, secrets, notified_flag)


MAX_RESULTS = 1000  # pages of 100; the API returned at most 100 per call


def fetch_homes(url, headers, payload):
    """All result pages of one search, or None if any call fails."""
    homes, offset = [], 0
    base = url.split("?")[0]
    while offset < MAX_RESULTS:
        try:
            resp = requests.post(f"{base}?offset={offset}&limit=100", headers=headers,
                                 data=json.dumps(payload), timeout=15)
        except requests.RequestException:
            return None
        if resp.status_code != 200 or 'application/json' not in resp.headers.get('Content-Type', '').lower():
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        page = data.get("homes") if isinstance(data, dict) else None
        if not page:
            break
        homes.extend(page)
        offset += 100
        if offset >= (data.get("total") or 0):
            break
    return homes


def stay_nights(search, max_nights=14):
    """[(night, next day), ...] for a dated search of 2..max_nights nights."""
    try:
        start = datetime.strptime(search.get("from") or "", "%Y-%m-%d")
        end = datetime.strptime(search.get("to") or "", "%Y-%m-%d")
    except ValueError:
        return []
    count = (end - start).days
    if count < 2 or count > max_nights:
        return []
    return [((start + timedelta(days=i)).strftime("%Y-%m-%d"),
             (start + timedelta(days=i + 1)).strftime("%Y-%m-%d")) for i in range(count)]


def send_telegram(secrets, text, silent=False):
    # POST, so long texts and special characters are sent intact.
    try:
        requests.post(
            f"https://api.telegram.org/bot{secrets['telegram_token']}/sendMessage",
            data={"chat_id": secrets["telegram_chat_id"], "text": text,
                  "disable_web_page_preview": "true",
                  "disable_notification": "true" if silent else "false"},
            timeout=15,
        )
    except Exception:
        pass


MAX_SINGLE_MESSAGES = 5


def send_first_run_summaries(first_run, secrets, notified_flag,
                             header="{key}: {n} homes already available (first check). "
                                    "From now on you get a message only for new ones."):
    """One message per new search (history_key) listing every home it already
    finds, then record them so later runs only announce new ones."""
    for key, found in first_run.items():
        if not found:
            continue
        notified_flag["value"] = True
        if len(found) == 1:
            home_id, name = found[0]
            notify_new_home(home_id, {"name": name, "history_key": key}, secrets, notified_flag)
            continue
        lines = [header.format(key=key, n=len(found))]
        last_name = None
        for home_id, name in found:
            if name != last_name and name != key:
                lines.append(f"\n{name}:")
            last_name = name
            lines.append(f"https://www.homeexchange.com/homes/view/{home_id}")
        chunks, cur = [], ""
        for line in lines:  # Telegram caps a message at 4096 characters
            if len(cur) + len(line) + 1 > 3900:
                chunks.append(cur)
                cur = ""
            cur += line + "\n"
        chunks.append(cur)
        for i, chunk in enumerate(chunks):
            send_telegram(secrets, chunk if len(chunks) == 1 else f"({i + 1}/{len(chunks)}) {chunk}")
        print("\n".join(lines))
        data = load_notification_history(secrets['notification_history_file'])
        ids = data["homes"].setdefault(key, [])
        ids.extend(h for h, _ in found if h not in ids)
        save_notification_history(secrets['notification_history_file'], data)


def add_id_to_history(secrets, search_name, id_to_add):
    json_data = load_notification_history(secrets['notification_history_file'])
    ids_array = json_data["homes"].get(search_name, [])
    if id_to_add not in ids_array:
        ids_array.append(id_to_add)
        json_data["homes"][search_name] = ids_array
        save_notification_history(secrets['notification_history_file'], json_data)


def add_calendar_to_history(secrets, search_name, id_to_add):
    json_data = load_notification_history(secrets['notification_history_file'])
    ids_array = json_data["calendars"].get(search_name, [])
    if id_to_add not in ids_array:
        ids_array.append(id_to_add)
        json_data["calendars"][search_name] = ids_array
        save_notification_history(secrets['notification_history_file'], json_data)


def notify_new_home(home_id, search, secrets, notified_flag):
    if home_id is None:
        return
    notified_flag["value"] = True
    message = f"New home found for your search {search['name']} https://www.homeexchange.com/homes/view/{home_id}"
    notification_url = (
        f"https://api.telegram.org/bot{secrets['telegram_token']}/sendMessage"
        f"?chat_id={secrets['telegram_chat_id']}&text={message}"
    )
    try:
        requests.get(notification_url)
    except Exception:
        pass
    print(message)
    add_id_to_history(secrets, history_key(search), home_id)


def check_calendar(home_id, secrets):
    url_calendar = f"https://api.homeexchange.com/v1/homes/{home_id}/calendar"
    headers_calendar = {
        'Content-Type': 'application/json',
        'Accept': 'application/json, text/javascript, */*; q=0.01',
        'Authorization': f"Bearer {secrets['home_exchange_calendar_bearer_token']}",
        'Sec-Fetch-Site': 'same-site',
        'Accept-Encoding': 'gzip, deflate, br',
        'Accept-Language': 'en',
        'Sec-Fetch-Mode': 'cors',
        'Host': 'api.homeexchange.com',
        'Origin': 'https://www.homeexchange.com',
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15',
        'Referer': 'https://www.homeexchange.com/',
        'Connection': 'keep-alive',
        'Sec-Fetch-Dest': 'empty',
    }
    response_calendar = requests.get(url_calendar, headers=headers_calendar, timeout=15)
    return response_calendar.text


def main():
    secrets = load_secrets(SECRETS_PATH)

    response = requests.get(secrets['configuration_url'], timeout=15)
    if response.status_code != 200:
        sys.exit(1)

    searches = json.loads(response.text)
    headers = build_home_exchange_headers(secrets)
    notified_flag = {"value": False}

    known_keys = set(load_notification_history(secrets['notification_history_file'])["homes"])
    first_run = {}
    for search in searches:
        if search.get("active") is True and history_key(search) not in known_keys:
            first_run.setdefault(history_key(search), [])

    new_found = {}
    for search in searches:
        if search.get("active") is True:
            check_exchanges(search, secrets, headers, notified_flag, first_run, new_found)

    send_first_run_summaries(first_run, secrets, notified_flag)

    many = {}
    for key, found in new_found.items():
        if len(found) > MAX_SINGLE_MESSAGES:
            many[key] = found
        else:
            for home_id, name in found:
                notify_new_home(home_id, {"name": name, "history_key": key}, secrets, notified_flag)
    send_first_run_summaries(many, secrets, notified_flag,
                             header="{key}: {n} new homes in this check.")

    if not notified_flag["value"]:
        now = datetime.now()
        if now.hour == 22:
            message = f"No new Exchanges found at {now.strftime('%H:%M:%S')}"
            notification_url = (
                f"https://api.telegram.org/bot{secrets['telegram_token']}/sendMessage"
                f"?chat_id={secrets['telegram_chat_id']}&text={message}&disable_notification=true"
            )
            try:
                requests.get(notification_url)
            except Exception:
                pass


if __name__ == "__main__":
    main()
