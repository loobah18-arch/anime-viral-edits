#!/usr/bin/env python3
"""Upload gate: run before the YouTube upload step.

1. 20h guard: asks the YouTube API for the channel's newest upload
   (channels.list mine -> uploads playlist -> newest publishedAt). If the last
   upload is less than 20 hours old, the upload is skipped. If the API errors
   in any way, the gate FAILS CLOSED (exit code 1, so the job stops and nothing
   is uploaded).
2. Slot: when waiting is on, sleeps until 7:00 PM America/New_York (EST or EDT
   via zoneinfo). If it is already later than slot + 20 min, the upload is
   skipped. If the slot is unreasonably far away (more than MAX_WAIT), the
   upload is skipped instead of waiting.

Waiting is on for scheduled runs, and for manual runs only when the
`wait_for_slot` input is true (default false).

The decision is written to $GITHUB_OUTPUT as `proceed=true|false`.
"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
SLOT_HOUR = 19
SLOT_MINUTE = 0
LATE_TOLERANCE = timedelta(minutes=20)
MAX_WAIT = timedelta(minutes=180)
GUARD = timedelta(hours=20)


class GateError(Exception):
    """Anything that must fail the gate closed."""


def slot_for(now_utc):
    """7:00 PM New York on the New York calendar date of now_utc, as UTC."""
    local = now_utc.astimezone(NY)
    slot_local = datetime(local.year, local.month, local.day,
                          SLOT_HOUR, SLOT_MINUTE, tzinfo=NY)
    return slot_local.astimezone(timezone.utc)


def slot_decision(now_utc):
    """Return ('wait', seconds) | ('go', 0) | ('skip', reason)."""
    slot = slot_for(now_utc)
    if now_utc > slot + LATE_TOLERANCE:
        return ("skip", f"too late: now {now_utc.isoformat()} is past slot "
                        f"{slot.isoformat()} + 20 min")
    if now_utc >= slot:
        return ("go", 0)
    wait = slot - now_utc
    if wait > MAX_WAIT:
        return ("skip", f"too early: slot {slot.isoformat()} is "
                        f"{wait} away (max wait {MAX_WAIT})")
    return ("wait", wait.total_seconds())


def _parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def newest_upload_time(youtube):
    """Newest publishedAt on the channel's uploads playlist, or None if empty.

    Raises GateError on any API problem (fail closed).
    """
    try:
        ch = youtube.channels().list(part="contentDetails", mine=True).execute()
        items = ch.get("items") or []
        if not items:
            raise GateError("channels.list(mine) returned no channel")
        uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        pl = youtube.playlistItems().list(
            part="snippet,contentDetails", playlistId=uploads, maxResults=50
        ).execute()
    except GateError:
        raise
    except Exception as e:  # HttpError, network, KeyError, ...
        raise GateError(f"YouTube API error: {e!r}") from e

    times = []
    try:
        for it in pl.get("items") or []:
            for v in (it.get("contentDetails", {}).get("videoPublishedAt"),
                      it.get("snippet", {}).get("publishedAt")):
                if v:
                    times.append(_parse_ts(v))
    except Exception as e:
        raise GateError(f"could not parse publishedAt: {e!r}") from e
    return max(times) if times else None


def guard_decision(youtube, now_utc):
    """Return ('go', msg) or ('skip', msg). Raises GateError on API failure."""
    newest = newest_upload_time(youtube)
    if newest is None:
        return ("go", "no previous uploads")
    age = now_utc - newest
    if age < GUARD:
        return ("skip", f"last upload {newest.isoformat()} is only {age} old (< 20h)")
    return ("go", f"last upload {newest.isoformat()} is {age} old")


def build_youtube():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    creds = Credentials(
        token=None,
        refresh_token=os.getenv("REFRESH_TOKEN"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.getenv("CLIENT_ID"),
        client_secret=os.getenv("CLIENT_SECRET"),
    )
    return build("youtube", "v3", credentials=creds)


def should_wait(event_name, wait_input):
    if event_name == "schedule":
        return True
    return str(wait_input).strip().lower() == "true"


def run(youtube, wait, now=None, sleep=time.sleep):
    """Return True to upload, False to skip. Raises GateError to fail closed."""
    now = now or (lambda: datetime.now(timezone.utc))

    verdict, msg = guard_decision(youtube, now())
    print(f"🛡️ 20h guard: {msg}")
    if verdict == "skip":
        return False

    if not wait:
        print("⏩ Not waiting for slot (manual run, wait_for_slot=false)")
        return True

    while True:
        action, val = slot_decision(now())
        if action == "skip":
            print(f"⏭️ Skipping upload: {val}")
            return False
        if action == "go":
            print(f"✅ In slot window (7:00 PM New York ±20 min): {now().isoformat()}")
            return True
        print(f"⏳ Waiting {int(val)}s for 7:00 PM New York slot")
        sleep(min(val, 600))


def write_output(proceed):
    line = f"proceed={'true' if proceed else 'false'}\n"
    path = os.getenv("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(line)
    print(line.strip())


def main():
    wait = should_wait(os.getenv("GITHUB_EVENT_NAME", ""),
                       os.getenv("WAIT_FOR_SLOT", "false"))
    try:
        proceed = run(build_youtube(), wait)
    except GateError as e:
        print(f"❌ Upload gate failed closed: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"❌ Upload gate failed closed (unexpected): {e!r}")
        sys.exit(1)
    write_output(proceed)


if __name__ == "__main__":
    main()
