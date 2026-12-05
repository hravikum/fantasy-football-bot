"""Tests for placing a waiver claim (ESPN.claim) and the probe that tries it. Run: python3 test_claim.py
Nothing here reaches ESPN."""
import contextlib
import io
import sys
import tempfile
from pathlib import Path

import requests

import claim
import claim_probe
from espn import BENCH, ESPN, ESPNError, ESPNWriteRejected, claim_body


class Reply:
    def __init__(self, status_code, body):
        self.status_code, self._body, self.text = status_code, body, str(body)

    def json(self):
        return self._body


class Session:
    def __init__(self, reply):
        self.reply, self.sent = reply, []

    def post(self, url, json=None, headers=None, timeout=None):
        self.sent.append((url, json))
        return self.reply


def espn_with(reply, owner=13):
    espn = ESPN(league_id=4242, espn_s2="s2", swid="{SWID}", season=2026)
    espn.session, espn.my_team_id = Session(reply), owner
    return espn


def test_a_claim_adds_to_your_team_and_drops_from_it_for_the_bid():
    assert claim_body(13, 12, 111, 222, 0) == {
        "isLeagueManager": False, "teamId": 13, "type": "WAIVER", "bidAmount": 0, "scoringPeriodId": 12,
        "executionType": "EXECUTE", "items": [{"playerId": 111, "type": "ADD", "toTeamId": 13},
                                              {"playerId": 222, "type": "DROP", "fromTeamId": 13}]}
    assert claim_body(13, 12, 111, bid=7)["items"] == [{"playerId": 111, "type": "ADD", "toTeamId": 13}], \
        "no drop with room on the roster"


def test_a_claim_goes_to_the_write_host_and_comes_back_pending():
    espn = espn_with(Reply(200, {"id": "abc", "status": "PENDING", "isPending": True}))
    assert espn.claim(13, 12, 111, 222, bid=4)["id"] == "abc"
    (url, body), = espn.session.sent
    assert url == "https://lm-api-writes.fantasy.espn.com/apis/v3/games/ffl/seasons/2026/segments/0/leagues/4242/transactions/"
    assert body == claim_body(13, 12, 111, 222, 4)


def test_a_claim_is_refused_for_any_team_but_yours_and_before_ownership_is_checked():
    for owner, team in ((13, 4), (None, 13)):
        espn = espn_with(Reply(200, {"status": "PENDING"}), owner=owner)
        try:
            espn.claim(team, 12, 111, 222)
            raise AssertionError("should have refused")
        except ESPNError:
            assert espn.session.sent == [], "refused before anything was sent"


def test_espns_refusal_and_an_unexpected_answer_both_raise():
    espn = espn_with(Reply(409, {"details": [{"type": "TRAN_PLAYER_NOT_ON_WAIVERS"}], "messages": ["no"]}))
    try:
        espn.claim(13, 12, 111, 222)
        raise AssertionError("should have raised")
    except ESPNWriteRejected as error:
        assert error.status == 409 and error.kind == "TRAN_PLAYER_NOT_ON_WAIVERS"
    espn = espn_with(Reply(200, {"id": "abc", "status": "EXECUTED"}))
    try:
        espn.claim(13, 12, 111, 222)
        raise AssertionError("should have raised")
    except ESPNError as error:
        assert "EXECUTED, not PENDING" in str(error) and "Check your roster" in str(error)


def test_the_probe_finds_a_claim_and_its_cancellation_anywhere_in_an_answer():
    answer = {"teams": [{"pendingTransactions": [{"id": "abc", "status": "PENDING"}]}],
              "transactions": [{"id": "zzz", "status": "CANCELED", "relatedTransactionId": "abc"},
                               {"id": "other", "status": "PENDING"}]}
    assert [hit["id"] for hit in claim_probe.find(answer, "abc")] == ["abc", "zzz"]


class FakeLeague:
    """Just enough of ESPN for --send: one player on waivers, one bench player, the claim pending."""
    season = 2026

    def __init__(self):
        self.claimed, self.my_team_id = [], None

    def league(self, *views, week=None, headers=None):
        if "kona_player_info" in views:
            entry = {"status": "WAIVERS", "waiverProcessDate": 1795000000000,
                     "player": {"id": 111, "fullName": "Nobody Wanted", "eligibleSlots": [4], "proTeamId": 5}}
            return {"players": [entry] if "111" in headers["x-fantasy-filter"] else []}
        if "mPendingTransactions" in views:
            return {"transactions": [{"id": "abc", "status": "PENDING"}]}
        if "mTransactions2" in views:
            return {"transactions": [{"id": "abc", "status": "PENDING", "bidAmount": 0}]}
        return {"scoringPeriodId": 12, "teams": [{"id": 13, "owners": ["{SWID}"]}],
                "settings": {"acquisitionSettings": {"acquisitionBudget": 100}}}

    def my_team(self, teams):
        self.my_team_id = 13
        return teams[0]

    def roster_entries(self, team_id, week):
        return [{"lineupSlotId": BENCH, "playerPoolEntry": {"lineupLocked": False, "player": {
            "id": 222, "fullName": "Bench Guy", "eligibleSlots": [2], "proTeamId": 3}}}]

    def claim(self, team_id, week, add_id, drop_id=None, bid=0):
        self.claimed.append((team_id, week, add_id, drop_id, bid))
        return {"id": "abc", "status": "PENDING"}


def probe(argv, league):
    saved = claim_probe.ESPN.from_env, claim_probe.LOG
    claim_probe.ESPN.from_env = lambda: league
    claim_probe.LOG = Path(tempfile.mkdtemp()) / "claim_probe.log"
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = claim_probe.main(argv)
        return code, out.getvalue(), claim_probe.LOG.read_text()
    finally:
        claim_probe.ESPN.from_env, claim_probe.LOG = saved


def test_the_probe_sends_only_a_zero_dollar_claim_on_a_waiver_player_for_a_bench_drop():
    league = FakeLeague()
    code, printed, logged = probe(["--send", "111", "222"], league)
    assert code == 0 and league.claimed == [(13, 12, 111, 222, 0)]
    assert "Pending: yes. Claim id abc" in printed and "--check abc" in printed
    assert printed == logged, "the log has everything printed, so it can be read back later"


def test_the_probe_refuses_a_player_not_on_waivers_or_a_drop_not_on_your_bench():
    for argv, why in ((["--send", "999", "222"], "isn't on waivers"), (["--send", "111", "999"], "isn't on your bench")):
        league = FakeLeague()
        code, printed, _ = probe(argv, league)
        assert code == 1 and why in printed and league.claimed == [], argv


def test_the_check_says_plainly_whether_the_claim_is_still_pending():
    code, printed, _ = probe(["--check", "abc"], FakeLeague())
    assert code == 1 and "STILL PENDING" in printed
    league = FakeLeague()
    league.league = lambda *views, week=None, headers=None: (
        {"transactions": [{"id": "zzz", "status": "CANCELED", "relatedTransactionId": "abc"}]}
        if "mTransactions2" in views else {"transactions": []} if "mPendingTransactions" in views
        else FakeLeague.league(league, *views, week=week, headers=headers))
    code, printed, _ = probe(["--check", "abc"], league)
    assert code == 0 and "Not in your pending claims any more: cancelled." in printed


class ProbeWire(FakeLeague):
    """ESPN as --change and --cancel see it: your pending claims, and what each write does to them."""

    def __init__(self, on_change="in place", refuse=False):
        super().__init__()
        self.pending = [{"id": "abc", "teamId": 13, "type": "WAIVER", "status": "PENDING", "bidAmount": 0,
                         "subOrder": 1, "items": [{"type": "ADD", "playerId": 111}, {"type": "DROP", "playerId": 222}]}]
        self.on_change, self.refuse, self.sent = on_change, refuse, []

    def league(self, *views, week=None, headers=None):
        if "mPendingTransactions" in views:
            return {"pendingTransactions": self.pending}
        return FakeLeague.league(self, *views, week=week, headers=headers)

    def change_bid(self, team_id, claim_id, bid):
        self.sent.append(("change", team_id, claim_id, bid))
        if self.refuse:
            raise ESPNWriteRejected(409, "TRAN_INVALID", "no")
        new = dict(self.pending[0], bidAmount=bid)
        self.pending = {"in place": [new], "replaced": [dict(new, id="def")],
                        "second": self.pending + [dict(new, id="def")]}[self.on_change]
        return {"status": "PENDING", "bidAmount": bid}

    def cancel_claim(self, team_id, week, claim_id):
        self.sent.append(("cancel", team_id, week, claim_id))
        if self.refuse:
            raise ESPNWriteRejected(409, "TRAN_INVALID", "no")
        self.pending = [t for t in self.pending if t["id"] != claim_id]
        return {"id": "zzz", "status": "CANCELED"}


def probe_with_log(argv, league, placed=("abc",)):
    saved = claim_probe.ESPN.from_env, claim_probe.LOG
    claim_probe.ESPN.from_env = lambda: league
    claim_probe.LOG = Path(tempfile.mkdtemp()) / "claim_probe.log"
    claim_probe.LOG.write_text("".join(f"{claim_probe.PLACED}{c}\n" for c in placed))
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = claim_probe.main(argv)
        return code, out.getvalue(), claim_probe.LOG.read_text()
    finally:
        claim_probe.ESPN.from_env, claim_probe.LOG = saved


def test_the_probe_marks_the_claims_it_places_so_it_may_change_or_cancel_them():
    _, _, logged = probe(["--send", "111", "222"], FakeLeague())
    assert f"{claim_probe.PLACED}abc\n" in logged


def test_the_probe_never_changes_or_cancels_a_claim_it_did_not_place():
    for argv in (["--change", "real", "1"], ["--cancel", "real"]):
        league = ProbeWire()
        code, printed, _ = probe_with_log(argv, league)
        assert code == 1 and "wasn't placed by this probe" in printed and league.sent == [], argv


def test_the_probe_changes_a_bid_and_says_what_espn_made_of_it():
    for on_change, said in (("in place", "ESPN changed the bid in place."),
                            ("replaced", "ESPN replaced the claim with a new one, id def."),
                            ("second", "ESPN made a second claim instead of changing the first.")):
        league = ProbeWire(on_change)
        code, printed, logged = probe_with_log(["--change", "abc", "1"], league)
        assert code == 0 and said in printed and league.sent == [("change", 13, "abc", 1)], on_change
        if on_change != "in place":
            assert f"{claim_probe.PLACED}def\n" in logged, "a claim ESPN made from the probe's is the probe's too"


def test_the_probe_cancels_and_reads_it_back():
    league = ProbeWire()
    code, printed, _ = probe_with_log(["--cancel", "abc"], league)
    assert code == 0 and "Cancelled: it is no longer in your pending claims." in printed
    assert league.sent == [("cancel", 13, 12, "abc")]


def test_a_refused_write_changes_nothing_and_says_to_cancel_by_hand():
    for argv in (["--change", "abc", "1"], ["--cancel", "abc"]):
        code, printed, _ = probe_with_log(argv, ProbeWire(refuse=True))
        assert code == 1 and "TRAN_INVALID" in printed and "Nothing changed." in printed, argv


def test_the_probe_shows_every_record_of_a_claim_in_full():
    code, printed, _ = probe_with_log(["--show", "abc"], ProbeWire(), placed=())
    assert code == 0 and '"subOrder": 1' in printed and "record(s) of abc this week" in printed


def test_the_probe_hides_member_ids_and_swid_in_logs_and_output():
    secret = "{59224DF3-3D81-436F-9FB4-FF816CB8C0BF}"
    league = ProbeWire()
    league.pending[0]["memberId"] = secret
    league.pending[0]["owners"] = [secret]
    orig_cancel = league.cancel_claim
    league.cancel_claim = lambda tid, week, cid: dict(orig_cancel(tid, week, cid), memberId=secret)
    code, printed, logged = probe_with_log(["--show", "abc"], league, placed=())
    assert code == 0 and secret not in printed and secret not in logged and '"<hidden>"' in printed
    code, printed, logged = probe_with_log(["--cancel", "abc"], league)
    assert code == 0 and secret not in printed and secret not in logged and '"<hidden>"' in printed


class Posts(Session):
    def post(self, url, json=None, headers=None, timeout=None):
        self.sent.append((url, json, headers))
        return self.reply


def espn_posting(reply, owner=13):
    espn = ESPN(league_id=4242, espn_s2="s2", swid="{59224df3-3d81-436f-9fb4-ff816cb8c0bf}", season=2026)
    espn.session, espn.my_team_id = Posts(reply), owner
    return espn


def test_a_bid_change_is_sent_to_the_claim_itself_as_espns_site_sends_it():
    """Captured in the browser on Nov 30: Pending Moves > Update Offer Amount, $0 to $1."""
    espn = espn_posting(Reply(200, {"status": "PENDING", "bidAmount": 1}))
    espn.change_bid(13, "45f42782", 1)
    (url, body, headers), = espn.session.sent
    assert url == ("https://lm-api-writes.fantasy.espn.com/apis/v3/games/ffl/seasons/2026/segments/0/leagues/4242"
                   "/teams/13/pendingTransactions/45f42782")
    assert body == {"bidAmount": 1}
    assert headers == {"X-Fantasy-Source": "kona", "X-Fantasy-Platform": "espn-fantasy-web"}


def test_a_cancel_is_a_waiver_transaction_naming_the_claim_as_espns_site_sends_it():
    """Captured in the browser on Nov 30: Pending Moves > Cancel Offer."""
    espn = espn_posting(Reply(200, {"id": "ad254c48", "status": "CANCELED"}))
    assert espn.cancel_claim(13, 12, "45f42782")["id"] == "ad254c48"
    (url, body, _), = espn.session.sent
    assert url == "https://lm-api-writes.fantasy.espn.com/apis/v3/games/ffl/seasons/2026/segments/0/leagues/4242/transactions/"
    assert body == {"isLeagueManager": False, "teamId": 13, "type": "WAIVER",
                    "memberId": "{59224DF3-3D81-436F-9FB4-FF816CB8C0BF}", "scoringPeriodId": 12,
                    "executionType": "CANCEL", "relatedTransactionId": "45f42782"}


def test_a_change_or_cancel_is_refused_for_any_team_but_yours_and_checked_when_it_comes_back():
    for owner, team in ((13, 4), (None, 13)):
        for write in (lambda e: e.change_bid(team, "x", 1), lambda e: e.cancel_claim(team, 12, "x")):
            espn = espn_posting(Reply(200, {"status": "PENDING"}), owner=owner)
            try:
                write(espn)
                raise AssertionError("should have refused")
            except ESPNError:
                assert espn.session.sent == [], "refused before anything was sent"
    for reply, write in ((Reply(200, {"status": "PENDING", "bidAmount": 0}), lambda e: e.change_bid(13, "x", 1)),
                         (Reply(200, {"status": "PENDING"}), lambda e: e.cancel_claim(13, 12, "x")),
                         (Reply(409, {"details": [{"type": "TRAN_X"}]}), lambda e: e.cancel_claim(13, 12, "x"))):
        try:
            write(espn_posting(reply))
            raise AssertionError("should have raised")
        except ESPNError as error:
            assert "Check your pending claims" in str(error) or isinstance(error, ESPNWriteRejected)


class Wire:
    """ESPN as claim.py sees it: one player and his status, your roster, your pending claims, the claim."""
    season = 2026

    def __init__(self, status="WAIVERS", pending=(), locked=False, spent=45, answer=None, slot=BENCH):
        self.status, self.pending, self.locked, self.spent, self.answer = status, list(pending), locked, spent, answer
        self.slot = slot
        self.claimed, self.changed, self.cancelled, self.my_team_id = [], [], [], None

    names = {}   # other free agents ESPN knows, by id

    def league(self, *views, week=None, headers=None):
        if "kona_player_info" in views:
            entry = {"status": self.status, "player": {"id": 111, "fullName": "Nobody Wanted"}}
            others = [{"status": "WAIVERS", "player": {"id": pid, "fullName": name}} for pid, name in self.names.items()]
            return {"players": ([entry] if self.status else []) + others}
        if "mPendingTransactions" in views:
            return {"transactions": self.pending}
        return {"scoringPeriodId": 12, "teams": [{"id": 13, "transactionCounter": {"acquisitionBudgetSpent": self.spent}}],
                "settings": {"acquisitionSettings": {"acquisitionBudget": 100}}}

    def my_team(self, teams):
        self.my_team_id = 13
        return teams[0]

    def roster_entries(self, team_id, week):
        return [{"lineupSlotId": self.slot, "playerPoolEntry": {"lineupLocked": self.locked, "player": {
            "id": 222, "fullName": "Bench Guy", "eligibleSlots": [2], "proTeamId": 3}}}]

    def claim(self, team_id, week, add_id, drop_id=None, bid=0):
        self.claimed.append((team_id, week, add_id, drop_id, bid))
        if isinstance(self.answer, Exception):
            if isinstance(self.answer, requests.exceptions.RequestException):
                self.pending.append(_pending_claim(bid))   # it landed, though the answer never came
            raise self.answer
        self.pending.append(_pending_claim(bid))
        return {"id": "abc", "status": "PENDING"}

    def change_bid(self, team_id, claim_id, bid):
        self.changed.append((team_id, claim_id, bid))
        if isinstance(self.answer, Exception):
            raise self.answer
        self.pending = [dict(t, bidAmount=bid) if t["id"] == claim_id else t for t in self.pending]
        return {"status": "PENDING", "bidAmount": bid}

    def cancel_claim(self, team_id, week, claim_id):
        self.cancelled.append((team_id, week, claim_id))
        if isinstance(self.answer, Exception) and not isinstance(self.answer, requests.exceptions.RequestException):
            raise self.answer
        self.pending = [t for t in self.pending if t["id"] != claim_id]
        if self.answer:
            raise self.answer   # it landed, though the answer never came
        return {"status": "CANCELED"}


def _pending_claim(bid, player=111):
    return {"id": "abc", "teamId": 13, "type": "WAIVER", "status": "PENDING", "bidAmount": bid,
            "items": [{"type": "ADD", "playerId": player, "toTeamId": 13}, {"type": "DROP", "playerId": 222}]}


BID = {"player": 111, "name": "Nobody Wanted", "bid": 3, "drop": 222, "drop_name": "Bench Guy", "ts": "1.2"}
LAYOUTS = []   # every layout list posted, latest last


def bid(wire, live=True, args=BID, slack_works=True):
    """Run claim.main against the wire; returns (exit code, what was posted to Slack, what was printed)."""
    posted = []
    def post_first(text, layouts, thread_ts=None):
        if not slack_works:
            raise RuntimeError("slack is down")
        posted.append((text, thread_ts))
        LAYOUTS.append(layouts)
    saved = claim.ESPN.from_env, claim.slack.post_first, claim.slack.configured
    claim.ESPN.from_env, claim.slack.post_first, claim.slack.configured = (lambda: wire), post_first, (lambda: True)
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = claim.main(live, dict(args))
    finally:
        claim.ESPN.from_env, claim.slack.post_first, claim.slack.configured = saved
    return code, posted, out.getvalue()


def test_a_bid_from_slack_is_placed_and_said_so_in_the_reports_thread():
    wire = Wire()
    code, posted, _ = bid(wire)
    assert code == 0 and wire.claimed == [(13, 12, 111, 222, 3)]
    assert posted == [(":white_check_mark: Bid $3 on *Nobody Wanted*, dropping *Bench Guy* placed. It goes through at "
                       "the next waiver run unless someone outbids you; change or cancel it in ESPN until then.\n"
                       "$3 of your $55 FAAB is in pending bids, so $52 is free to bid.", "1.2")]


def test_a_bid_is_checked_again_before_it_is_sent():
    cases = [(Wire(status="FREEAGENT"), "he has cleared waivers"), (Wire(status=None), "no longer available"),
             (Wire(pending=[_pending_claim(5)]), "you already have a $5 claim on him"),
             (Wire(locked=True, slot=2), "Bench Guy is in your starting lineup and his game has started"),
             (Wire(spent=98), "$3 is more than the $2 of FAAB")]
    for wire, why in cases:
        code, posted, _ = bid(wire)
        assert code == 0 and wire.claimed == [] and why in posted[0][0] and posted[0][0].startswith(":warning:"), why
    wire = Wire()
    code, posted, _ = bid(wire, args=dict(BID, drop=999))
    assert wire.claimed == [] and "no longer on your roster" in posted[0][0]


def test_after_a_bid_the_thread_says_what_all_your_pending_claims_promise_and_where_they_clash():
    """Will Shipley ($1, dropping Emari Demercado) was pending when a second bid came from the same report, whose
    form still offered Demercado."""
    shipley = dict(_pending_claim(1, player=333), id="shipley")
    wire = Wire(pending=[shipley], spent=97)                    # $3 left
    wire.names = {333: "Will Shipley"}
    code, posted, _ = bid(wire)
    text = posted[0][0]
    assert code == 0 and text.startswith(":white_check_mark: Bid $3 on *Nobody Wanted*")
    assert "Your pending claims: $1 on Will Shipley (dropping Bench Guy); $3 on Nobody Wanted (dropping Bench Guy)." \
        in text
    assert "$4 of your $3 FAAB is in pending bids, so $0 is free to bid." in text
    assert ":warning: Together they come to more than the $3 you have" in text
    assert ":warning: Bench Guy is the drop on your claims on Will Shipley and Nobody Wanted" in text


def test_the_bid_is_said_placed_even_when_the_note_cannot_be_written():
    wire = Wire()
    wire.roster_entries = lambda team_id, week: (_ for _ in ()).throw(ESPNError("down"))
    code, posted, printed = bid(wire, args=dict(BID, drop="none", drop_name=None))
    assert code == 0 and posted[0][0].startswith(":white_check_mark:")


def test_a_bench_player_whose_game_has_started_can_still_be_the_drop():
    """ESPN took a claim dropping Emari Demercado, on the bench, after his game on Monday Nov 30."""
    wire = Wire(locked=True)
    code, posted, _ = bid(wire)
    assert wire.claimed == [(13, 12, 111, 222, 3)] and posted[0][0].startswith(":white_check_mark:")


SHIPLEY = dict(_pending_claim(1, player=333), id="s1")
CHANGE = {"action": "change", "claim": "s1", "name": "Will Shipley", "bid": 12, "drop_name": "Emari Demercado",
          "ts": "1.2"}
CANCEL = dict(CHANGE, action="cancel", bid=1)


def test_change_bid_changes_the_claim_in_place_and_says_what_is_pending_now():
    wire = Wire(pending=[SHIPLEY])
    code, posted, _ = bid(wire, args=CHANGE)
    assert code == 0 and wire.changed == [(13, "s1", 12)] and wire.claimed == []
    text = posted[0][0]
    assert text.startswith(":white_check_mark: Your claim on *Will Shipley* is now $12 (was $1). It keeps its place")
    assert "$12 of your $55 FAAB is in pending bids, so $43 is free to bid." in text


def test_cancel_claim_cancels_it_and_says_what_is_left():
    wire = Wire(pending=[SHIPLEY])
    code, posted, _ = bid(wire, args=CANCEL)
    assert code == 0 and wire.cancelled == [(13, 12, "s1")]
    assert posted[0][0] == (":white_check_mark: Cancelled your $1 claim on *Will Shipley*, dropping *Emari Demercado*."
                            "\nYou have no claims pending now.")


def test_a_claim_that_has_run_or_gone_is_left_alone():
    for args in (CHANGE, CANCEL):
        wire = Wire(pending=[])
        code, posted, _ = bid(wire, args=args)
        assert code == 0 and wire.changed == wire.cancelled == []
        assert posted[0][0].startswith(":warning: Your claim on *Will Shipley* isn't pending any more"), args


def test_a_change_is_checked_against_your_faab_and_the_bid_you_have():
    for amount, said in ((56, "$56 is more than the $55 of FAAB"), (1, "is already $1. Nothing changed.")):
        wire = Wire(pending=[SHIPLEY])
        code, posted, _ = bid(wire, args=dict(CHANGE, bid=amount))
        assert code == 0 and wire.changed == [] and said in posted[0][0], amount


def test_a_shadow_run_changes_and_cancels_nothing():
    import os
    saved_mail, saved_buttons = os.environ.get("MAIL_TO_LOG"), os.environ.get("SLACK_BUTTONS")
    os.environ["MAIL_TO_LOG"], os.environ["SLACK_BUTTONS"] = "1", "true"
    try:
        for args in (CHANGE, CANCEL):
            LAYOUTS.clear()
            wire = Wire(pending=[SHIPLEY])
            code, posted, printed = bid(wire, live=False, args=args)
            assert code == 0 and wire.changed == wire.cancelled == []
            assert len(posted) == 1 and "(shadow run: would have" in posted[0][0]
            assert "BOT_LIVE is not true" in posted[0][0] and "(shadow run: would have" in printed
            assert LAYOUTS[-1] == [[LAYOUTS[-1][0][0]]], "no live Change/Cancel buttons on shadow replies"
    finally:
        os.environ.pop("MAIL_TO_LOG", None) if saved_mail is None else os.environ.update(MAIL_TO_LOG=saved_mail)
        os.environ.pop("SLACK_BUTTONS", None) if saved_buttons is None else os.environ.update(SLACK_BUTTONS=saved_buttons)


def test_espns_refusal_to_change_or_cancel_is_said_in_the_thread():
    wire = Wire(pending=[SHIPLEY], answer=ESPNWriteRejected(409, "TRAN_LOCKED", "too late"))
    code, posted, _ = bid(wire, args=CANCEL)
    assert posted[0][0].startswith(":warning: ESPN refused to cancel your claim on *Will Shipley*")


def test_a_lost_answer_to_a_cancel_is_settled_by_reading_the_pending_claims():
    wire = Wire(pending=[SHIPLEY], answer=requests.exceptions.ReadTimeout("read timed out"))
    code, posted, printed = bid(wire, args=CANCEL)
    assert "unclear answer while writing" in printed and posted[0][0].startswith(":white_check_mark: Cancelled")


def test_with_buttons_on_every_reply_about_a_pending_claim_carries_its_buttons():
    import json, os
    os.environ["SLACK_BUTTONS"] = "true"
    try:
        replies = []
        for wire, args in ((Wire(), BID), (Wire(pending=[SHIPLEY]), CHANGE),
                           (Wire(pending=[dict(_pending_claim(5), id="old")]), BID)):
            LAYOUTS.clear()
            code, posted, _ = bid(wire, args=args)
            first, plain = LAYOUTS[-1]
            assert plain == [first[0]], "a plainer layout without the buttons, in case Slack refuses them"
            replies.append((posted[0][0], first[1]))
    finally:
        del os.environ["SLACK_BUTTONS"]
    placed, changed, already = replies
    assert "change or cancel it below or in ESPN until then" in placed[0]
    assert json.loads(placed[1]["elements"][0]["value"]) == {"a": "abc", "n": "Nobody Wanted", "b": 3,
                                                              "d": "Bench Guy", "f": 55}
    assert json.loads(changed[1]["elements"][1]["value"])["b"] == 12, "the buttons carry the new bid"
    assert already[0].endswith("Change or cancel it with the buttons below or in ESPN.")
    assert json.loads(already[1]["elements"][0]["value"])["a"] == "old"


def test_without_buttons_replies_carry_none():
    LAYOUTS.clear()
    bid(Wire())
    assert LAYOUTS[-1] == [[LAYOUTS[-1][0][0]]]


def test_a_bid_with_room_on_the_roster_drops_nobody():
    wire = Wire()
    code, posted, _ = bid(wire, args=dict(BID, drop="none"))
    assert wire.claimed == [(13, 12, 111, None, 3)] and "dropping" not in posted[0][0]


def test_a_shadow_run_checks_and_sends_nothing():
    import os
    saved_mail, saved_buttons = os.environ.get("MAIL_TO_LOG"), os.environ.get("SLACK_BUTTONS")
    os.environ["MAIL_TO_LOG"], os.environ["SLACK_BUTTONS"] = "1", "true"
    try:
        LAYOUTS.clear()
        wire = Wire()
        code, posted, printed = bid(wire, live=False)
        assert code == 0 and wire.claimed == []
        assert len(posted) == 1
        assert "(shadow run: would have placed $3 on *Nobody Wanted*, dropping *Bench Guy* — BOT_LIVE is not true)" in posted[0][0]
        assert posted[0][0] in printed
        assert LAYOUTS[-1] == [[LAYOUTS[-1][0][0]]], "no live Change/Cancel buttons on shadow replies"
    finally:
        os.environ.pop("MAIL_TO_LOG", None) if saved_mail is None else os.environ.update(MAIL_TO_LOG=saved_mail)
        os.environ.pop("SLACK_BUTTONS", None) if saved_buttons is None else os.environ.update(SLACK_BUTTONS=saved_buttons)


def test_faab_left_reconciles_against_executed_claims_when_counter_is_zero():
    class SilentCounterWire(Wire):
        def league(self, *views, week=None, headers=None):
            if "mTransactions2" in views and week == 5:
                return {"transactions": [
                    {"id": "t1", "teamId": 13, "type": "WAIVER", "status": "EXECUTED", "bidAmount": 85,
                     "items": [{"type": "ADD", "playerId": 900}]},
                    {"id": "t2", "teamId": 4, "type": "WAIVER", "status": "EXECUTED", "bidAmount": 50,
                     "items": [{"type": "ADD", "playerId": 901}]},
                ]}
            return super().league(*views, week=week, headers=headers)

    wire = SilentCounterWire(spent=0)
    code, posted, _ = bid(wire, args=dict(BID, bid=20))
    assert code == 0 and wire.claimed == [], "must block over-budget bid when counter reads 0"
    assert "$20 is more than the $15 of FAAB you have left." in posted[0][0]


def test_claim_rejects_boolean_bid_and_non_dict_args_and_reads_back_on_espn_error():
    for bad in ([], "not a dict", dict(BID, bid=True), dict(BID, bid=2.5)):
        try:
            claim.main(True, bad)
            raise AssertionError(f"expected ValueError for {bad!r}")
        except ValueError:
            pass

    class UnclearClaimWire(Wire):
        def claim(self, team_id, week, add_id, drop_id=None, bid=0):
            self.claimed.append((team_id, week, add_id, drop_id, bid))
            self.pending.append(_pending_claim(bid))
            raise ESPNError("ESPN answered with no status, not PENDING")

    code, posted, _ = bid(UnclearClaimWire())
    assert code == 0 and posted[0][0].startswith(":white_check_mark:"), "read-back settles unclear ESPNError"


def test_espns_refusal_is_said_in_the_thread():
    wire = Wire(answer=ESPNWriteRejected(409, "TRAN_INSUFFICIENT_FUNDS", "not enough"))
    code, posted, _ = bid(wire)
    assert code == 0 and posted[0][0].startswith(":warning: ESPN refused the bid $3 on *Nobody Wanted*")
    assert "TRAN_INSUFFICIENT_FUNDS" in posted[0][0]


def test_a_lost_answer_is_settled_by_reading_the_pending_claims():
    wire = Wire(answer=requests.exceptions.ReadTimeout("read timed out"))
    code, posted, printed = bid(wire)
    assert code == 0 and len(wire.claimed) == 1, "never sent twice"
    assert "connection problem while writing" in printed and posted[0][0].startswith(":white_check_mark:")


def test_when_slack_cannot_be_told_the_run_fails_so_github_says_so():
    code, _, printed = bid(Wire(), slack_works=False)
    assert code == 1 and "(nothing delivered:" in printed, "hosted_run.sh fails a run that prints this"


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
