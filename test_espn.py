"""Tests for ESPN client HTTP retries, error handling, ownership checks, and SITE_HEADERS.
Run: python3 test_espn.py. Nothing here reaches ESPN."""
import sys

import requests

from espn import BENCH, ESPN, ESPNError, ESPNWriteRejected, SITE_HEADERS


class Reply:
    def __init__(self, status_code, body=None, headers=None):
        self.status_code = status_code
        self._body = {} if body is None else body
        self.headers = headers or {}
        self.text = str(self._body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}", response=self)


class FakeSession:
    def __init__(self, replies):
        self.replies = list(replies)
        self.gets = []
        self.posts = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.gets.append((url, params, headers, timeout))
        nxt = self.replies.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append((url, json, headers, timeout))
        nxt = self.replies.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def test_get_retries_timeout_429_and_503_with_backoff():
    waits = []
    espn = ESPN(42, "s2", "{SWID}", season=2026, sleep=waits.append)
    espn.session = FakeSession([
        requests.exceptions.ReadTimeout("slow"),
        Reply(429, headers={"Retry-After": "6"}),
        Reply(200, {"ok": True}),
    ])
    assert espn.league("mSettings") == {"ok": True}
    assert len(espn.session.gets) == 3 and waits == [1, 6]

    waits.clear()
    espn.session = FakeSession([Reply(503), Reply(200, {"ok": "recovered"})])
    assert espn.league("mSettings") == {"ok": "recovered"}
    assert len(espn.session.gets) == 2 and waits == [1]


def test_get_fails_immediately_on_401_and_404_without_retrying():
    waits = []
    espn = ESPN(42, "s2", "{SWID}", season=2026, sleep=waits.append)
    for status, expected in ((401, "cookies (401)"), (404, "not found")):
        espn.session = FakeSession([Reply(status)])
        try:
            espn.league("mSettings")
            raise AssertionError(f"expected ESPNError for {status}")
        except ESPNError as err:
            assert expected in str(err)
            assert len(espn.session.gets) == 1 and waits == []


def test_my_team_requires_exactly_one_matching_owner():
    espn = ESPN(42, "s2", "{ABC-123}", season=2026)
    for teams in ([], [{"id": 1, "owners": ["{abc-123}"]}, {"id": 2, "owners": ["abc-123"]}]):
        try:
            espn.my_team(teams)
            raise AssertionError("expected ESPNError")
        except ESPNError as err:
            assert "Expected exactly one team" in str(err)
    mine = espn.my_team([{"id": 7, "owners": ["abc-123"]}, {"id": 8, "owners": ["other"]}])
    assert mine["id"] == 7 and espn.my_team_id == 7


def test_set_slots_and_claim_require_ownership_and_send_site_headers_without_blind_retry():
    espn = ESPN(42, "s2", "{SWID}", season=2026)
    espn.session = FakeSession([Reply(200, {"status": "EXECUTED"})])
    try:
        espn.set_slots(7, 5, [(1, BENCH, 4)])
        raise AssertionError("must refuse before my_team()")
    except ESPNError as err:
        assert "Ownership not confirmed" in str(err)

    espn.my_team_id = 7
    assert espn.set_slots(7, 5, [(1, BENCH, 4)])["status"] == "EXECUTED"
    assert espn.session.posts[0][2] == SITE_HEADERS

    espn.session = FakeSession([Reply(409, {"details": [{"type": "TRAN_LOCKED"}], "messages": ["locked"]})])
    try:
        espn.claim(7, 5, 111, 222, 5)
        raise AssertionError("expected ESPNWriteRejected")
    except ESPNWriteRejected as err:
        assert err.status == 409 and err.kind == "TRAN_LOCKED"
        assert len(espn.session.posts) == 1 and espn.session.posts[0][2] == SITE_HEADERS


def test_parse_roster_entry_ignores_split_2_season_projection_even_when_listed_first():
    from espn import parse_roster_entry
    entry = {
        "lineupSlotId": BENCH,
        "playerPoolEntry": {
            "lineupLocked": False,
            "player": {
                "id": 999, "fullName": "Split Test", "eligibleSlots": [4, 23, 20], "proTeamId": 1,
                "stats": [
                    {"seasonId": 2026, "scoringPeriodId": 0, "statSourceId": 1, "statSplitTypeId": 2, "appliedTotal": 85.0},
                    {"seasonId": 2026, "scoringPeriodId": 0, "statSourceId": 1, "statSplitTypeId": 0, "appliedTotal": 220.0},
                ],
            },
        },
    }
    parsed = parse_roster_entry(entry, week=12, season=2026)
    assert parsed["season_projection"] == 220.0

    # If ONLY split 2 exists, season_projection must be None rather than a partial-season split.
    entry["playerPoolEntry"]["player"]["stats"] = [entry["playerPoolEntry"]["player"]["stats"][0]]
    assert parse_roster_entry(entry, week=12, season=2026)["season_projection"] is None


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(vars().items()) if name.startswith("test_")]
    failures = 0
    for name, fn in tests:
        try:
            fn()
            print(f"pass  {name}")
        except AssertionError as e:
            failures += 1
            print(f"FAIL  {name}: {e}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    sys.exit(1 if failures else 0)
