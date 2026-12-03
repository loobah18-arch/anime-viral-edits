import os
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import upload_gate as g  # noqa: E402

UTC = timezone.utc


def utc(*a):
    return datetime(*a, tzinfo=UTC)


# ---------- slot: EST / EDT ----------

def test_slot_est_is_midnight_utc():
    # January: EST (UTC-5) -> 19:00 NY == 00:00 UTC next day
    assert g.slot_for(utc(2027, 1, 15, 21, 45)) == utc(2027, 1, 16, 0, 0)


def test_slot_edt_is_2300_utc():
    # July: EDT (UTC-4) -> 19:00 NY == 23:00 UTC
    assert g.slot_for(utc(2027, 7, 15, 21, 45)) == utc(2027, 7, 15, 23, 0)


def test_dst_transition_days():
    # 2027-03-14 spring forward, 2027-11-07 fall back
    assert g.slot_for(utc(2027, 3, 14, 21, 40)) == utc(2027, 3, 14, 23, 0)
    assert g.slot_for(utc(2027, 11, 7, 21, 40)) == utc(2027, 11, 8, 0, 0)


@pytest.mark.parametrize("now,slot", [
    (utc(2027, 1, 15, 22, 0), utc(2027, 1, 16, 0, 0)),   # EST
    (utc(2027, 7, 15, 22, 0), utc(2027, 7, 15, 23, 0)),  # EDT
])
def test_waits_until_slot(now, slot):
    action, secs = g.slot_decision(now)
    assert action == "wait"
    assert secs == (slot - now).total_seconds()


@pytest.mark.parametrize("slot", [utc(2027, 1, 16, 0, 0), utc(2027, 7, 15, 23, 0)])
def test_window_edges(slot):
    assert g.slot_decision(slot)[0] == "go"
    assert g.slot_decision(slot + timedelta(minutes=20))[0] == "go"
    assert g.slot_decision(slot + timedelta(minutes=20, seconds=1))[0] == "skip"


def test_too_early_skips_instead_of_waiting_hours():
    assert g.slot_decision(utc(2027, 7, 15, 12, 0))[0] == "skip"


class Clock:
    def __init__(self, t):
        self.t = t
        self.slept = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept += s
        self.t += timedelta(seconds=s)


def yt(published=None, error=None, no_channel=False, empty=False):
    y = mock.MagicMock()
    if error is not None:
        y.channels.return_value.list.return_value.execute.side_effect = error
        return y
    y.channels.return_value.list.return_value.execute.return_value = (
        {"items": []} if no_channel else
        {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UUx"}}}]})
    items = [] if (empty or no_channel) else [
        {"snippet": {"publishedAt": p}, "contentDetails": {"videoPublishedAt": p}}
        for p in published]
    y.playlistItems.return_value.list.return_value.execute.return_value = {"items": items}
    return y


@pytest.mark.parametrize("start,slot", [
    (utc(2027, 1, 15, 22, 10), utc(2027, 1, 16, 0, 0)),   # EST
    (utc(2027, 7, 15, 22, 10), utc(2027, 7, 15, 23, 0)),  # EDT
])
def test_run_sleeps_then_proceeds_at_slot(start, slot):
    c = Clock(start)
    y = yt(["2027-01-01T00:00:00Z"])
    assert g.run(y, wait=True, now=c.now, sleep=c.sleep) is True
    assert slot <= c.t <= slot + timedelta(minutes=20)


def test_run_late_skips():
    c = Clock(utc(2027, 7, 15, 23, 30))
    assert g.run(yt(["2027-01-01T00:00:00Z"]), wait=True, now=c.now, sleep=c.sleep) is False


def test_run_no_wait_uploads_immediately():
    c = Clock(utc(2027, 7, 15, 9, 0))
    assert g.run(yt(["2027-01-01T00:00:00Z"]), wait=False, now=c.now, sleep=c.sleep) is True
    assert c.slept == 0


# ---------- 20h guard (mocked API) ----------

NOW = utc(2027, 7, 15, 23, 0)


def test_guard_blocks_recent_upload():
    y = yt(["2027-07-15T04:00:00Z"])  # 19h ago
    assert g.guard_decision(y, NOW)[0] == "skip"
    assert g.run(y, wait=False, now=lambda: NOW) is False


def test_guard_allows_old_upload():
    assert g.guard_decision(yt(["2027-07-15T02:59:00Z"]), NOW)[0] == "go"  # 20h01m


def test_guard_uses_newest_of_many():
    y = yt(["2027-07-01T00:00:00Z", "2027-07-15T10:00:00Z", "2027-07-10T00:00:00Z"])
    assert g.guard_decision(y, NOW)[0] == "skip"


def test_guard_empty_channel_allows():
    assert g.guard_decision(yt(empty=True), NOW)[0] == "go"


def test_guard_calls_mine_and_uploads_playlist():
    y = yt(["2027-07-01T00:00:00Z"])
    g.guard_decision(y, NOW)
    y.channels.return_value.list.assert_called_with(part="contentDetails", mine=True)
    assert y.playlistItems.return_value.list.call_args.kwargs["playlistId"] == "UUx"


def test_guard_fails_closed_on_api_error():
    with pytest.raises(g.GateError):
        g.guard_decision(yt(error=RuntimeError("500")), NOW)


def test_guard_fails_closed_on_no_channel():
    with pytest.raises(g.GateError):
        g.guard_decision(yt(no_channel=True), NOW)


def test_main_exits_nonzero_on_api_error(monkeypatch, tmp_path):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setattr(g, "build_youtube", lambda: yt(error=RuntimeError("boom")))
    with pytest.raises(SystemExit) as e:
        g.main()
    assert e.value.code == 1
    assert not out.exists()


def test_main_writes_output(monkeypatch, tmp_path):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("WAIT_FOR_SLOT", "false")
    monkeypatch.setattr(g, "build_youtube", lambda: yt(["2020-01-01T00:00:00Z"]))
    g.main()
    assert out.read_text() == "proceed=true\n"


def test_should_wait():
    assert g.should_wait("schedule", "") is True
    assert g.should_wait("workflow_dispatch", "false") is False
    assert g.should_wait("workflow_dispatch", "") is False
    assert g.should_wait("workflow_dispatch", "true") is True


def test_est_fast_build_still_waits():
    # cron 21:30 UTC, build done at 21:32 -> 148 min to the EST slot: must wait, not skip
    assert g.slot_decision(utc(2027, 1, 15, 21, 32))[0] == "wait"
