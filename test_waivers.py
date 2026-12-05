"""Tests for the waiver report. Run: python3 test_waivers.py"""
import os
import sys

import bids
import keepers
import waivers
from espn import BENCH, IR
from test_lineup import GAMES, SLOTS, full_roster, player
from lineup import plan


def free_agent(position, projection, season=None, status="ACTIVE", owned=12.0, change=0.0):
    person = player(position, BENCH, projection, status=status, season=season)
    person.update({"percent_owned": owned, "percent_change": change})
    return person


def test_candidate_gain_is_what_he_adds_to_the_starting_lineup():
    roster = list(full_roster().values())          # weakest starter projects 10.0
    pool = [free_agent("WR", 14.0), free_agent("WR", 4.0)]
    ranked = waivers.score_pool(roster, pool, SLOTS, GAMES)
    assert round(ranked[0]["gain"], 1) == 4.0 and ranked[0]["would_start"]
    assert ranked[1]["gain"] == 0.0 and not ranked[1]["would_start"], "a bench-quality add gains nothing"


def test_a_player_who_adds_nothing_is_not_listed():
    """Nov 16: seven of the eight rows were the most widely rostered free agents at +0.0, +0.0, +0, each
    for $0-1, Justin Herbert among them."""
    roster = list(full_roster().values())          # weakest starter projects 10.0
    useful = free_agent("WR", 14.0, season=238.0)
    pool = [useful] + [free_agent("QB", 12.0, season=100.0, owned=30.0), free_agent("WR", 4.0, owned=25.0)]
    scored = waivers.score_pool(roster, pool, SLOTS, GAMES)
    assert [waivers.bid_band(c) for c in scored] == [0, 3, 3]
    assert [c["id"] for c in waivers.shortlist_from(scored)] == [useful["id"]]
    assert waivers.shortlist_from(scored[1:]) == [], "and an empty list is a fine answer"


def test_both_reports_say_so_when_nobody_is_worth_a_bid():
    context = _sample_context(candidates=[])
    assert waivers.NOBODY in waivers.build_report(context)
    html = waivers.build_html(context)
    assert waivers.NOBODY in html and "<table" not in html


def test_backup_quarterbacks_do_not_crowd_out_the_list():
    """The bug from the first live run: with every gain at zero, QBs won on raw season points."""
    roster = list(full_roster().values())          # starting QB projects 20.0 a week, 340 a season
    pool = [free_agent("QB", 17.0, season=290.0 - i) for i in range(6)]
    pool += [free_agent("WR", 9.5, season=200.0), free_agent("RB", 9.0, season=190.0)]
    ranked = waivers.candidates(roster, pool, SLOTS, GAMES)
    assert sum(1 for c in ranked if c["position"] == "QB") <= waivers.PER_POSITION
    assert ranked[0]["position"] in ("WR", "RB"), "a startable flex piece outranks a backup QB"


def test_season_gain_ignores_points_you_would_never_start():
    roster = list(full_roster().values())
    backup_qb = free_agent("QB", 17.0, season=300.0)   # huge season total, still behind your starter
    flex_help = free_agent("WR", 9.5, season=200.0)    # behind your flex this week, ahead of him all season
    ranked = {c["position"]: c for c in waivers.score_pool(roster, [backup_qb, flex_help], SLOTS, GAMES)}
    assert ranked["QB"]["season_gain"] == 0, "a season total is not an upgrade if he never starts"
    assert ranked["WR"]["season_gain"] > 0


def test_a_better_kicker_is_worth_nothing_while_yours_plays():
    """Kicker projections predicted nothing over 2025 and 2026, so a better one isn't better."""
    scored = waivers.score_pool(list(full_roster().values()), [free_agent("K", 11.0)], SLOTS, GAMES)
    assert scored[0]["gain"] == 0.0 and scored[0]["season_gain"] == 0     # your kicker projects 8.0
    assert waivers.shortlist_from(scored) == [], "so he isn't on the list at all"


def test_a_kicker_is_worth_plenty_when_yours_is_on_bye():
    roster = full_roster(k=player("K", 17, 8.0, bye=True))
    ranked = waivers.candidates(list(roster.values()), [free_agent("K", 11.0)], SLOTS, GAMES)
    assert round(ranked[0]["gain"], 1) == 11.0


def test_a_kicker_for_a_later_week_waits_for_that_week():
    """Jason Myers is on bye next week. The report listed two kickers for it a week early, at the top."""
    roster = list(full_roster(k=dict(player("K", 17, 8.0), pro_team=2)).values())   # he plays this week
    scored = waivers.score_pool(roster, [free_agent("K", 9.0), free_agent("WR", 14.0)], SLOTS, GAMES,
                                byes={2: {6}}, week=5)
    waiting = next(c for c in scored if c["position"] == "K")
    assert waiting["gain"] == 0 and waiting["ahead_gain"] == 9.0 and waivers.held(waiting)
    assert [c["position"] for c in waivers.shortlist_from(scored)] == ["WR"]
    games_without_his = {team: game for team, game in GAMES.items() if team != 2}
    needed_now = waivers.score_pool(roster, [free_agent("K", 9.0)], SLOTS, games_without_his, byes={2: {5}}, week=5)
    assert needed_now[0]["gain"] == 9.0 and not waivers.held(needed_now[0]), "the week he's needed, he is listed"


def test_a_player_who_has_played_this_week_is_free_to_move_in_later_weeks():
    """Monday morning: Sunday's players are locked, and next week's lineup must not inherit that."""
    starter = dict(player("TE", 6, 9.0, locked=True), pro_team=2)      # your tight end, idle in week 6
    backup = player("TE", BENCH, 8.0, locked=True)                     # his backup played on Sunday too
    roster = list(full_roster(te=starter, bench_wr=backup).values())
    byes = {2: {6}}
    assert waivers.bye_gaps(roster, SLOTS, waivers.schedule_ahead(GAMES, byes, 5), 5) == [], \
        "the backup covers week 6, so there is no hole"
    fill_in = waivers.score_pool(roster, [free_agent("TE", 8.5)], SLOTS, GAMES, byes=byes, week=5)[0]
    assert fill_in["gain"] == 0 and fill_in["ahead_gain"] == 0.5, "half a point over your backup, in week 6 only"


def test_a_free_agent_whose_game_has_started_adds_nothing_until_next_week():
    from datetime import datetime, timedelta
    kickoff = datetime(2026, 11, 15, 13)
    played = free_agent("WR", 14.0)
    tonight, idle = dict(free_agent("WR", 14.0), pro_team=2), dict(free_agent("WR", 14.0), pro_team=3)
    games = dict(GAMES)
    games.update({1: (9, kickoff), 2: (8, kickoff + timedelta(hours=31))})
    del games[3]                                                       # team 3 has a bye
    waivers.lock_started([played, tonight, idle], games, kickoff + timedelta(hours=20))     # Monday morning
    assert [p["locked"] for p in (played, tonight, idle)] == [True, False, False]
    roster = list(full_roster().values())                              # your weakest starter projects 10.0
    scored = {c["id"]: c for c in waivers.score_pool(roster, [played, tonight], SLOTS, games, byes={}, week=5)}
    assert scored[played["id"]]["gain"] == 0 and scored[played["id"]]["ahead_gain"] == 16.0, "four later weeks at +4"
    assert scored[tonight["id"]]["gain"] == 4.0 and scored[tonight["id"]]["ahead_gain"] == 20.0
    waivers.lock_started([played], {1: (9, None)}, kickoff)
    assert played["locked"] is False, "with no kickoff time there is nothing to go on"


def test_who_is_held_back_and_who_is_not():
    base = {"position": "WR", "gain": 0.0, "ahead_gain": 9.0, "season_gain": 0, "weeks_helped": 1}
    assert waivers.held(base), "a receiver who fills one later week and nothing else"
    assert not waivers.held(dict(base, season_gain=4)), "he also makes your lineup better all season"
    assert not waivers.held(dict(base, weeks_helped=3)), "three weeks of help is not a fill-in"
    assert not waivers.held(dict(base, gain=2.0)), "he helps this week"
    assert not waivers.held(dict(base, role={"touches": 19})), "a next man up is the exception that pays"
    assert not waivers.held(dict(base, ahead_gain=0.0, weeks_helped=0)), "a row that adds nothing is left as it was"
    assert waivers.held(dict(base, position="D/ST", weeks_helped=3)), "a defense waits whatever it adds later"
    assert waivers.held(dict(base, position="K", ahead_gain=0.0, weeks_helped=0))
    assert not waivers.held(dict(base, position="K", gain=8.0))


def test_held_kickers_leave_their_places_to_players_you_can_use():
    roster = list(full_roster(k=dict(player("K", 17, 8.0), pro_team=2),
                              dst=dict(player("D/ST", 16, 7.0), pro_team=2)).values())
    pool = [free_agent("K", 9.0), free_agent("K", 8.5), free_agent("D/ST", 6.5), free_agent("D/ST", 6.0)] \
        + [free_agent("WR", 10.7 + n / 10) for n in range(2)] + [free_agent("RB", 10.7 + n / 10) for n in range(2)]
    scored = waivers.score_pool(roster, pool, SLOTS, GAMES, byes={2: {6}}, week=5)   # both idle in week 6
    assert [c["position"] for c in scored[:4]] == ["K", "K", "D/ST", "D/ST"], "they used to lead the list"
    assert sorted(c["position"] for c in waivers.shortlist_from(scored)) == ["RB", "RB", "WR", "WR"]


def test_a_free_agent_who_cleared_waivers_is_added_not_bid_on():
    context = _sample_context()
    assert waivers.FREE_NOTE not in waivers.build_report(context) and "$8&ndash;15" in waivers.build_html(context)
    assert waivers.brief_for_claude(context)["available"][0]["availability"].startswith("on waivers")
    context["candidates"][0]["free_now"] = True
    text, html = waivers.build_report(context), waivers.build_html(context)
    row = next(line for line in text.splitlines() if line.startswith(context["candidates"][0]["name"]))
    assert f" {waivers.FREE} " in row and "$8" not in row, "no bid is shown for a player who costs nothing"
    assert waivers.FREE_NOTE in text and f">{waivers.FREE}<" in html and "$8&ndash;15" not in html
    assert waivers.brief_for_claude(context)["available"][0]["availability"].startswith("free agent")


def test_the_holes_block_says_fill_ins_wait():
    context = _sample_context()                                # has a week-5 hole
    assert waivers.HELD_NOTE in waivers.build_report(context) and waivers.HELD_NOTE in waivers.build_html(context)
    context["gaps"] = []
    assert waivers.HELD_NOTE not in waivers.build_report(context)


def test_espn_marks_who_can_be_added_on_the_spot():
    from espn import ESPN
    from test_lineup import ELIGIBLE
    def entry(pid, status):
        return {"status": status, "player": {"id": pid, "fullName": f"P{pid}", "eligibleSlots": ELIGIBLE["WR"],
                                             "proTeamId": 1, "stats": [], "ownership": {}}}
    espn = ESPN(1, "s2", "{swid}", season=2026)
    espn.league = lambda *views, **kwargs: {"players": [entry(1, "FREEAGENT"), entry(2, "WAIVERS"), entry(3, None)]}
    assert [p["free_now"] for p in espn.free_agents(5)] == [True, False, False], "unknown is treated as on waivers"


def _prompt_sent():
    """The text ask_claude sends to the Messages API."""
    import os
    sent = []
    def capture(url, json=None, headers=None, timeout=None):
        sent.append(json["messages"][0]["content"])
        class Reply:
            status_code = 200
            def json(self):
                return {"content": [{"type": "text", "text": "ok"}]}
        return Reply()
    saved = waivers.requests.post
    waivers.requests.post = capture
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    try:
        waivers.ask_claude({"week": 2})
    finally:
        waivers.requests.post = saved
        os.environ["ANTHROPIC_API_KEY"] = ""
    return sent[0]


def test_claude_is_told_to_wait_for_the_week_and_not_to_carry_two_kickers():
    prompt = _prompt_sent()
    assert "claiming a few days" not in prompt and "early rather than scrambling" not in prompt
    assert "A hole in a later week is not a claim today" in prompt
    assert "never drop another position to carry two" in prompt
    assert "early on Wednesday" in prompt and "Waivers process daily" not in prompt
    assert "should be added today" not in prompt, "Dec 2: read as 'add every free agent'"
    assert "not whether he is worth a roster spot" in prompt and "is added today" in prompt


# What this league's claims took to win through week 10 of 2026, after a breakout game and otherwise.
PAID = {bids.IN_DEMAND: [0, 2, 3, 3, 5, 6, 6, 6, 7, 7, 8, 11, 11, 14, 17, 19, 28, 30, 33, 37],
        bids.OTHER: [0] * 20 + [1] * 9 + [2] * 8 + [3] * 8 + [4] * 5 + [5, 5, 6, 8, 9, 11, 11, 11, 12, 13, 25, 39],
        bids.STREAMED: [0, 0, 1, 2, 3]}


def test_both_reports_say_what_bids_have_won_here():
    context = _sample_context(past_claims=PAID)
    text, html = waivers.build_report(context), waivers.build_html(context)
    for piece in ("next men up (20 claims): $8 won half, $18 won three in four, $31 won nine in ten",
                  "tight end (62 claims): $3 won half, $5 won three in four, $12 won nine in ten",
                  "Kickers and defenses: 5 claims so far, so a share of your budget until there are 10"):
        assert piece in " ".join(text.split()) and piece in html, piece      # the text report wraps long notes
    said = ("For a player who would start for you, the range runs from the bid that won three in four to the one that "
            "won nine in ten; for a stash, from half to three in four.")
    assert said in " ".join(text.split()) and said in html
    assert max(len(line) for line in text.splitlines() if "$" in line and "PLAYER" not in line) <= 110
    assert "Priced as in demand" not in text + html, "nobody on this list is"
    context["candidates"][0]["breakout"] = {"week": 2, "points": 21.0, "before": 4.0}
    named = f"Priced as in demand today: {context['candidates'][0]['name']} (21.0 points in week 2, 4.0 a game before)"
    assert named in waivers.build_report(context) and named in waivers.build_html(context)
    context["candidates"][0]["free_now"] = True
    assert "Priced as in demand" not in waivers.build_report(context), "a free add has no price"


def test_the_notes_read_the_odds_from_the_same_settings_the_bids_use():
    assert set(waivers.STARTER + waivers.STASH) == set(waivers.ODDS), "every share a bid uses has its words"
    assert waivers.STARTER[0] > waivers.STASH[0] and waivers.STARTER[1] > waivers.STARTER[0]
    notes = waivers.bid_notes(_sample_context(past_claims=PAID))
    low, high = waivers.suggest_bid({"position": "RB", "gain": 4.0, "season_gain": 60, "role": {"touches": 19}}, 100, 0, PAID)
    assert f"${low} won three in four, ${high} won nine in ten" in notes[1], "the range is two of the printed steps"
    unpriced = waivers.bid_notes(_sample_context())
    assert len(unpriced) == 4 and all(note.endswith("until there are 10") for note in unpriced[1:]), \
        "no history: every kind says so, and nothing is said about odds a budget share doesn't have"


def test_the_pace_line_says_what_is_left_a_week_and_what_has_gone():
    context = _sample_context(week=11, budget=100, budget_left=65, weeks_left=7)
    assert waivers.faab_pace(context) == ("$9 a week for the 7 weeks of waivers left, this one included; "
                                          "$4 a week spent so far")
    assert waivers.faab_pace(context) in waivers.build_report(context)
    assert waivers.faab_pace(context) in waivers.build_html(context)
    assert waivers.faab_pace(dict(context, week=1)) == "$9 a week for the 7 weeks of waivers left, this one included"
    assert waivers.faab_pace(dict(context, weeks_left=1)).startswith("$65 a week for the 1 week of waivers left")
    assert waivers.faab_pace(dict(context, weeks_left=0)) is None, "ESPN didn't say when the season ends"
    assert "a week" not in waivers.build_report(_sample_context()), "and then the report says nothing about pace"


def test_claude_is_told_what_the_ranges_mean_and_when_to_go_high():
    context = _sample_context(past_claims=PAID, week=11, budget_left=65, weeks_left=7)
    brief = waivers.brief_for_claude(context)
    assert brief["note_on_bids"] == waivers.bid_notes(context) and brief["faab_pace"] == waivers.faab_pace(context)
    assert "Tuesday that week starts" in brief["note_on_holes"]
    prompt = _prompt_sent()
    for piece in ("note_on_bids says what each end of a suggested range has won", "faab_pace shows money to spare",
                  "FAAB left over when the season ends buys nothing", "bid from the in-demand line and say why"):
        assert piece in prompt, piece
    assert "inside the suggested range" not in prompt


def roster_at_capacity(**overrides):
    """Sixteen players, so an add has to cost a drop, the way it does in a real league."""
    roster = full_roster(**overrides)
    for spare in range(16 - sum(1 for p in roster.values() if p["slot"] != IR)):
        roster[f"filler{spare}"] = player("WR", BENCH, 1.0, season=17.0)
    return roster


def test_an_add_costs_nobody_when_there_is_a_spare_roster_spot():
    ranked = waivers.score_pool(list(full_roster().values()), [free_agent("WR", 14.0, season=238.0)],
                                SLOTS, GAMES)
    assert ranked[0]["drop"] is None and ranked[0]["gain"] == 4.0


def test_adding_a_kicker_pairs_with_your_kicker():
    roster = list(roster_at_capacity().values())             # your kicker projects 8.0
    better = free_agent("K", 11.0, season=187.0)
    ranked = waivers.score_pool(roster, [better], SLOTS, GAMES)
    assert ranked[0]["drop"]["position"] == "K", "swap kicker for kicker, don't carry two"
    assert ranked[0]["gain"] == 0.0, "both play, so the swap is worth nothing"


def test_a_worse_kicker_still_pairs_with_yours_and_gains_nothing():
    roster = list(roster_at_capacity().values())
    worse = free_agent("K", 6.0, season=102.0)
    ranked = waivers.score_pool(roster, [worse], SLOTS, GAMES)
    assert ranked[0]["drop"]["position"] == "K" and ranked[0]["ahead_gain"] == 0.0, "so he's never recommended"


def test_a_kicker_swap_counts_only_the_week_yours_cannot_play():
    """Your kicker's bye three weeks out is the one week a new kicker is worth anything."""
    roster = roster_at_capacity(k=on_team(player("K", 17, 8.0), 30))       # NFL team 30 is off in week 3
    better = on_team(free_agent("K", 11.0, season=187.0), 31)
    ranked = waivers.score_pool(list(roster.values()), [better], SLOTS, GAMES, byes={30: {3}}, week=2)
    assert ranked[0]["drop"]["position"] == "K"
    assert ranked[0]["gain"] == 0.0, "this week both play"
    assert ranked[0]["ahead_gain"] == 11.0 and ranked[0]["weeks_helped"] == 1, "week 3 is worth his average"


def test_a_starter_is_only_dropped_for_someone_better_all_season():
    roster = roster_at_capacity()
    hot_week = free_agent("WR", 20.0, season=85.0)           # big week, poor season
    ranked = waivers.score_pool(list(roster.values()), [hot_week], SLOTS, GAMES)
    dropped = ranked[0]["drop"]
    assert dropped is not None and dropped["season_projection"] <= 85.0, "no starter is worth this much less"


def test_an_injured_player_is_never_the_suggested_drop():
    roster = roster_at_capacity(bench_rb=player("RB", BENCH, 0.0, status="OUT", season=1.0),
                                stashed=player("WR", IR, 0.0, status="INJURY_RESERVE", season=1.0))
    ranked = waivers.score_pool(list(roster.values()), [free_agent("WR", 14.0, season=238.0)], SLOTS, GAMES)
    assert ranked[0]["drop"]["name"] != roster["bench_rb"]["name"]


def test_injured_free_agents_are_skipped():
    pool = [free_agent("RB", 0.0, status="OUT"), free_agent("RB", 0.0, status="INJURY_RESERVE")]
    assert waivers.candidates(list(full_roster().values()), pool, SLOTS, GAMES) == []


def test_bid_scales_with_what_is_left():
    starter = {"gain": 4.0, "season_gain": 60}
    assert waivers.suggest_bid(starter, 100, 0) == (20, 35)
    assert waivers.suggest_bid(starter, 40, 0) == (8, 14), "same player, less budget, smaller bid"


def test_bid_tiers_separate_a_starter_from_a_stash():
    useful = waivers.suggest_bid({"gain": 2.0, "ahead_gain": 6.0, "season_gain": 10}, 100, 0)
    speculative = waivers.suggest_bid({"gain": 0.0, "season_gain": 40}, 100, 0)
    nothing = waivers.suggest_bid({"gain": 0.0, "season_gain": 2}, 100, 0)
    assert useful == (8, 15) and speculative == (2, 5) and nothing == (0, 1)
    assert waivers.suggest_bid({"gain": 0.0, "season_gain": 2}, 100, 1) == (1, 1), "minimum bid is respected"


def test_claude_retries_a_dropped_connection_once():
    import requests
    calls = []
    def flaky(url, json=None, headers=None, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise requests.exceptions.ConnectionError("connection reset")
        class Reply:
            status_code = 200
            def json(self):
                return {"content": [{"type": "text", "text": "Bid $3 on Somebody."}]}
        return Reply()
    saved_post, saved_sleep = waivers.requests.post, waivers.time.sleep
    waivers.requests.post, waivers.time.sleep = flaky, lambda seconds: None
    import os
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    try:
        assert waivers.ask_claude({"week": 2}) == "Bid $3 on Somebody." and len(calls) == 2
    finally:
        waivers.requests.post, waivers.time.sleep = saved_post, saved_sleep
        os.environ["ANTHROPIC_API_KEY"] = ""


def _ask_through(failures):
    """ask_claude against a Messages API that raises each failure in turn, then answers.
    Returns (what it returned, how many calls it made, the waits between them)."""
    import os
    calls, waits = [], []
    def flaky(url, json=None, headers=None, timeout=None):
        calls.append(1)
        if len(calls) <= len(failures):
            raise failures[len(calls) - 1]
        class Reply:
            status_code = 200
            def json(self):
                return {"content": [{"type": "text", "text": "Bid $3 on Somebody."}]}
        return Reply()
    saved_post, saved_sleep = waivers.requests.post, waivers.time.sleep
    waivers.requests.post, waivers.time.sleep = flaky, waits.append
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    try:
        return waivers.ask_claude({"week": 2}), len(calls), waits
    finally:
        waivers.requests.post, waivers.time.sleep = saved_post, saved_sleep
        os.environ["ANTHROPIC_API_KEY"] = ""


def test_a_call_that_died_while_the_mac_slept_is_tried_again_and_waits_longer_the_second_time():
    import requests
    asleep = requests.exceptions.ReadTimeout("read timed out")          # what a mid-call sleep looks like on waking
    no_wifi = requests.exceptions.ConnectionError("connection reset")   # and the first try after it
    assert _ask_through([asleep, no_wifi]) == ("Bid $3 on Somebody.", 3, [3, 20])
    assert _ask_through([asleep]) == ("Bid $3 on Somebody.", 2, [3])


def test_three_failures_in_a_row_send_the_report_without_a_write_up():
    import requests
    reset = requests.exceptions.ConnectionError("connection reset")
    assert _ask_through([reset, reset, reset]) == (None, 3, [3, 20])


def _with_replies(replies):
    """Swap in a fake Messages API that returns the given bodies in order, recording requests."""
    sent = []
    def fake(url, json=None, headers=None, timeout=None):
        sent.append(json)
        body = replies[len(sent) - 1]
        class Reply:
            status_code = 200
            def json(self):
                return body
        return Reply()
    return fake, sent


def _ask_with(replies):
    import os
    fake, sent = _with_replies(replies)
    saved = waivers.requests.post
    waivers.requests.post = fake
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    try:
        return waivers.ask_claude({"week": 2}), sent
    finally:
        waivers.requests.post = saved
        os.environ["ANTHROPIC_API_KEY"] = ""


def test_cited_passages_are_joined_as_one_sentence():
    """The early reports broke sentences in two wherever Claude cited a source."""
    cite = {"type": "web_search_result_location", "url": "https://example.com/allen", "title": "Allen news"}
    text, _ = _ask_with([{"stop_reason": "end_turn", "content": [
        {"type": "text", "text": "Skip Allen: he "},
        {"type": "text", "text": "faces a deferred suspension", "citations": [cite]},
        {"type": "text", "text": ", but plays until October."}]}])
    assert text.startswith("Skip Allen: he faces a deferred suspension, but plays until October.")


def test_sources_are_listed_once_each():
    cite = {"type": "web_search_result_location", "url": "https://example.com/a", "title": "Story A"}
    text, _ = _ask_with([{"stop_reason": "end_turn", "content": [
        {"type": "text", "text": "One claim.", "citations": [cite]},
        {"type": "text", "text": " Same source again.", "citations": [cite]}]}])
    assert text.count("https://example.com/a") == 1 and "Sources:" in text and "Story A" in text


def test_a_paused_search_turn_is_resumed_not_truncated():
    """Unhandled, pause_turn is how "working behind Egbuka/Godw" happened."""
    first = {"stop_reason": "pause_turn", "content": [
        {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "x"}},
        {"type": "text", "text": "McMillan is working behind Egbuka and Godw"}]}
    rest = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "in, so skip him."}]}
    text, sent = _ask_with([first, rest])
    assert len(sent) == 2, "the paused turn is sent back to continue"
    assert sent[1]["messages"][-1] == {"role": "assistant", "content": first["content"]}
    assert text == "McMillan is working behind Egbuka and Godwin, so skip him."


def test_a_cut_off_write_up_says_so():
    text, _ = _ask_with([{"stop_reason": "max_tokens", "content": [{"type": "text", "text": "Bid $4 on"}]}])
    assert text.endswith("[Cut off: the write-up hit the 16,000-token output limit.]")


def test_claude_sees_the_same_numbers_for_the_bench_as_for_free_agents():
    """The Jaguars-vs-Broncos error: the bench had season numbers only, so Claude guessed the rest."""
    roster = list(full_roster().values())
    target, _ = plan(roster, SLOTS, GAMES)
    ranked = waivers.candidates(roster, [free_agent("WR", 14.0)], SLOTS, GAMES)
    ranked[0]["bid"] = (0, 1)
    brief = waivers.brief_for_claude({"week": 2, "budget_left": 100, "rivals": [], "gaps": [],
                                      "candidates": ranked, "drops": [], "roster": roster, "target": target})
    for group in ("my_starters", "my_bench"):
        assert brief[group] and all({"week_projection", "level_per_game"} <= set(p) for p in brief[group])
    assert {"week_projection", "level_per_game"} <= set(brief["available"][0])


def test_a_paused_turn_that_never_finishes_says_so():
    paused = {"stop_reason": "pause_turn", "content": [{"type": "text", "text": "Still searching"}]}
    text, sent = _ask_with([paused] * (1 + waivers.MAX_CONTINUATIONS))
    assert len(sent) == 1 + waivers.MAX_CONTINUATIONS
    assert text.endswith("[Cut off: the web search was still running after the last resume.]")


def _sample_context(**overrides):
    roster = list(full_roster().values())
    target, _ = plan(roster, SLOTS, GAMES)
    ranked = waivers.candidates(roster, [free_agent("WR", 14.0, season=190.0, owned=41.0)], SLOTS, GAMES)
    ranked[0]["bid"] = (8, 15)
    ranked[0]["drop"] = roster[-1]
    context = {"week": 3, "budget": 100, "budget_left": 92, "minimum_bid": 0, "rivals": [100, 88],
               "last_runs": [], "gaps": ["week 5: WR short by 1"], "candidates": ranked,
               "drops": [roster[-1]], "advice": None, "roster": roster, "target": target}
    context.update(overrides)
    return context


def keeper(person, surplus, rank=40):
    person["keeper"] = {"rank": rank, "value": 3000.0, "age": 22.0, "worth_round": 3, "cost_round": 9,
                        "surplus": surplus}
    return person


def test_a_better_keeper_is_listed_whatever_he_adds():
    roster = list(full_roster().values())          # weakest starter projects 10.0
    rookie = keeper(free_agent("WR", 4.0, owned=2.0), 3000.0)
    pool = [rookie, free_agent("WR", 4.0, owned=30.0)]
    best, marked = keepers.watch(pool, roster)
    assert best is None and marked == [rookie] and rookie["keeper_watch"] == 3000.0
    scored = waivers.score_pool(roster, pool, SLOTS, GAMES)
    listed = waivers.shortlist_from(scored)
    assert [c["id"] for c in listed] == [rookie["id"]], "he adds nothing to your lineup, but he's listed"
    assert waivers.bid_band(listed[0]) == 2, "priced at stash odds"
    assert not waivers.held(listed[0]) and not waivers.this_week_only(listed[0])


def test_only_a_free_agent_better_than_your_keeper_is_marked():
    mine = keeper(player("WR", BENCH, 5.0), 2260.0)
    better, worse = keeper(free_agent("WR", 4.0), 2500.0), keeper(free_agent("WR", 4.0), 2000.0)
    best, marked = keepers.watch([better, worse], [mine])
    assert best is mine and marked == [better] and round(better["keeper_watch"]) == 240
    assert "keeper_watch" not in worse
    assert keepers.watch_line(better, mine).endswith(f": a better keeper than {mine['name']} (+2260)")


def test_keeper_watch_is_capped():
    roster = list(full_roster().values())
    pool = [keeper(free_agent("WR", 4.0, owned=1.0), 1000.0 + n) for n in range(4)]
    keepers.watch(pool, roster)
    listed = waivers.shortlist_from(waivers.score_pool(roster, pool, SLOTS, GAMES))
    assert len(listed) == waivers.KEEPER_SLOTS and listed[0]["keeper_watch"] == 1003.0, "the best keepers first"


def test_keeper_watch_in_every_version_of_the_report():
    mine = keeper(player("WR", BENCH, 5.0), 2260.0)
    rookie = keeper(free_agent("WR", 4.0), 3000.0)
    hurt = keeper(free_agent("RB", 0.0, status="OUT"), 2600.0)
    best, marked = keepers.watch([rookie, hurt], [mine])
    context = _sample_context(keeper_best=best, keeper_watch=marked)
    text = waivers.build_report(context)
    assert "Keeper watch:\n  " + rookie["name"] in text and "a better keeper than" in text
    assert "(out now, so not in the table; bid in ESPN)" in text, "an injured one can't be scored for the table"
    assert "Keeper watch" in waivers.build_html(context)
    blocks, _ = waivers.slack_layout(context, "Waivers week 3", text)
    assert any("*Keeper watch*" in str(b) for b in blocks)
    assert "Keeper watch" not in waivers.build_report(_sample_context()), "nothing to watch, no section"


def test_claude_is_told_why_a_keeper_is_listed():
    context = _sample_context()
    keeper(context["candidates"][0], 3000.0)
    context["candidates"][0]["keeper_watch"] = 3000.0
    brief = waivers.brief_for_claude(context)
    assert "a better keeper than anyone on your roster" in brief["available"][0]["keeper_watch"]
    assert "keeper league" in brief["note_on_keepers"]
    assert "keeper_watch" not in str(waivers.brief_for_claude(_sample_context())["available"][0]["keeper_watch"] or "")


RESULTS = [("won", "Won Chargers D/ST for $0 (nobody else claimed him); dropped Jets D/ST"),
           ("lost", "Lost Tyler Shipley to One Week of Puka: $14 against your $4")]


def test_last_nights_claims_lead_every_version_of_the_report():
    context = _sample_context(results=RESULTS, record=(11, 17))
    text = waivers.build_report(context)
    assert "Your claims last night:\n  Won Chargers D/ST for $0" in text and "This season: 11 won of 17" in text
    html = waivers.build_html(context)
    assert "Your claims last night: Won Chargers D/ST" in html and "Lost Tyler Shipley" in html
    blocks, _ = waivers.slack_layout(context, "Waivers week 3", text)
    section = next(b for b in blocks if "Last night" in str(b))
    assert ":white_check_mark: Won Chargers D/ST" in section["text"]["text"] and ":x: Lost" in section["text"]["text"]
    assert blocks.index(section) < next(i for i, b in enumerate(blocks) if b.get("type") == "divider"), \
        "before the player cards"


def test_no_claims_last_night_no_section():
    context = _sample_context(results=[], record=(11, 17))
    assert "last night" not in waivers.build_report(context)
    assert "Last night" not in str(waivers.slack_layout(context, "Waivers week 3", "")[0])


def test_html_table_carries_the_numbers_and_the_drop():
    html = waivers.build_html(_sample_context())
    assert "<table" in html and "Drop for him" in html
    assert waivers.LOOKAHEAD == 4 and "Next 5" in html
    for piece in ("$8&ndash;15", "week 5: WR short by 1", "Place claims yourself"):
        assert piece in html, piece


def test_html_escapes_names_and_links_sources():
    context = _sample_context(advice="Bid $3.\n\nSources:\n- Story\n  https://example.com/a")
    context["candidates"][0]["name"] = "A&W <script>"
    html = waivers.build_html(context)
    assert "A&amp;W &lt;script&gt;" in html and "<script>" not in html
    assert '<a href="https://example.com/a"' in html


def test_email_carries_both_a_text_and_an_html_version():
    import smtplib, os
    captured = {}
    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, context=None): pass
        def login(self, user, password): pass
        def send_message(self, message):
            captured["types"] = [p.get_content_type() for p in message.walk()]
            captured["subject"] = message["Subject"]
    saved_smtp = smtplib.SMTP
    saved_env = {k: os.environ.get(k) for k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "SLACK_BOT_TOKEN")}
    smtplib.SMTP = FakeSMTP
    os.environ.update({"GMAIL_ADDRESS": "x@gmail.com", "GMAIL_APP_PASSWORD": "abcd efgh ijkl mnop",
                       "SLACK_BOT_TOKEN": ""})   # set but empty, so a token in .env can't make a test post to Slack
    try:
        import mailer
        assert mailer.send("subject", "plain body", "<div>rich body</div>") is True
        assert "text/plain" in captured["types"] and "text/html" in captured["types"]
        assert captured["subject"] == "Fantasy Football: subject", "every email carries the filterable prefix"
    finally:
        smtplib.SMTP = saved_smtp
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_a_shadow_run_prints_the_subject_and_sends_nothing():
    import contextlib, io, os, smtplib
    import mailer
    class NoSMTP:
        def __init__(self, *a, **k): raise AssertionError("a shadow run connected to Gmail")
    saved_smtp, printed = smtplib.SMTP, io.StringIO()
    smtplib.SMTP = NoSMTP
    os.environ["MAIL_TO_LOG"] = "1"
    try:
        with contextlib.redirect_stdout(printed):
            assert mailer.send("Waiver report, week 11", "body", "<p>body</p>") is True, \
                "counts as delivered, so the trade watch marks a proposal as reported"
        assert printed.getvalue() == '(shadow run: would have emailed "Fantasy Football: Waiver report, week 11")\n'
    finally:
        smtplib.SMTP = saved_smtp
        del os.environ["MAIL_TO_LOG"]


def test_faab_spend_falls_back_to_the_claims_when_espn_reports_zero():
    """Your league: the counter said nothing was spent while 27 claims had been paid for."""
    from collections import Counter as Tally
    silent = {"id": 13, "transactionCounter": {"acquisitionBudgetSpent": 0}}
    assert waivers.faab_spent(silent, Tally({13: 15})) == 15
    assert waivers.faab_spent(silent, Tally()) == 0
    counting = {"id": 4, "transactionCounter": {"acquisitionBudgetSpent": 30}}
    assert waivers.faab_spent(counting, Tally({4: 22})) == 30, "trust the larger record"
    assert waivers.faab_spent({"id": 9}, Tally({9: 7})) == 7, "no counter at all"


def test_drop_list_is_bench_only_and_cheapest_first():
    roster = full_roster(bench_wr=player("WR", BENCH, 3.0, season=30.0),
                         bench_rb=player("RB", BENCH, 2.0, season=200.0))
    target, _ = plan(list(roster.values()), SLOTS, GAMES)
    drops = waivers.drop_candidates(list(roster.values()), target, SLOTS, [(2, GAMES)], 2)
    assert drops[0]["name"] == roster["bench_wr"]["name"], "the 30-point season projection goes first"
    assert all(target[p["id"]] == BENCH for p in drops), "never suggests dropping a starter"


WIRE = {"K": 145.0, "D/ST": 115.0, "WR": 40.0, "RB": 30.0, "TE": 35.0, "QB": 200.0}


def test_a_kicker_add_is_paid_for_by_your_kicker_not_a_receiver():
    """Hari's question: adding a kicker should never cost you a bench wideout."""
    roster = spread(full_roster())                      # kicker season 136, bench WR 51, bench RB 34
    horizon = waivers.schedule_ahead(GAMES, {}, 2)
    better_kicker = on_team(free_agent("K", 9.5, season=161.5), 30)
    cut = waivers.drop_for(better_kicker, list(roster.values()), SLOTS, horizon, 2, WIRE)
    assert cut["name"] == roster["k"]["name"], "swap like for like; the wire always has another kicker"


def test_a_kicker_add_still_costs_a_kicker_when_the_wire_is_deep_at_receiver():
    """Even when a bench receiver scores as the cheaper cut, two kickers is the wasted spot."""
    roster = spread(full_roster(bench_wr=player("WR", BENCH, 5.0, season=60.0)))
    deep_at_receiver = dict(WIRE, WR=190.0)             # a better receiver is sitting on the wire
    horizon = waivers.schedule_ahead(GAMES, {}, 2)
    assert waivers.surplus(roster["bench_wr"], deep_at_receiver) < waivers.surplus(roster["k"], deep_at_receiver)
    cut = waivers.drop_for(on_team(free_agent("K", 9.5, season=161.5), 30),
                           list(roster.values()), SLOTS, horizon, 2, deep_at_receiver)
    assert cut["name"] == roster["k"]["name"]


def test_a_receiver_add_never_costs_you_the_only_kicker():
    roster = spread(full_roster())
    horizon = waivers.schedule_ahead(GAMES, {}, 2)
    receiver = on_team(free_agent("WR", 11.0, season=187.0), 30)
    cut = waivers.drop_for(receiver, list(roster.values()), SLOTS, horizon, 2, WIRE)
    assert cut["name"] != roster["k"]["name"], "dropping him would leave the K slot unfillable"


def test_the_second_defense_goes_before_the_receiver():
    """Raw season points said drop Jeudy (97) over the Broncos (118); replacement level says otherwise."""
    roster = spread(full_roster(bench_wr=player("WR", BENCH, 5.0, season=97.0),
                                spare_dst=player("D/ST", BENCH, 6.0, season=118.0)))
    players = list(roster.values())
    target, _ = plan(players, SLOTS, GAMES)
    order = [p["name"] for p in waivers.drop_candidates(players, target, SLOTS, [(2, GAMES)], 2, WIRE)]
    assert order.index(roster["spare_dst"]["name"]) < order.index(roster["bench_wr"]["name"])


def test_surplus_measures_a_player_against_his_own_position():
    kicker, receiver = player("K", BENCH, 8.0, season=136.0), player("WR", BENCH, 5.0, season=97.0)
    assert waivers.surplus(kicker, WIRE) < 0 < waivers.surplus(receiver, WIRE)
    assert waivers.replacement_level([free_agent("K", 9.0, season=150.0),
                                      free_agent("K", 8.0, season=120.0)]) == {"K": 150.0}


def test_never_drops_your_only_kicker():
    roster = full_roster(k=player("K", 17, 8.0, season=5.0))   # cheapest player on the roster by far
    players = list(roster.values())
    target, _ = plan(players, SLOTS, GAMES)
    names = [p["name"] for p in waivers.drop_candidates(players, target, SLOTS, [(2, GAMES)], 2)]
    assert roster["k"]["name"] not in names, "dropping him would leave the K slot unfillable"


def spread(roster):
    """The shared fixture puts everyone on one NFL team; byes need them on different ones."""
    for pro_team, person in enumerate(roster.values(), start=1):
        person["pro_team"] = pro_team
    return roster


def on_team(person, pro_team):
    person["pro_team"] = pro_team
    return person


def test_a_bye_hole_is_reported_with_who_could_fill_it():
    roster = spread(full_roster())                       # the only QB is on NFL team 1
    byes = {roster["qb"]["pro_team"]: {4}, 31: {4}}
    horizon = waivers.schedule_ahead(GAMES, byes, 2)
    pool = [on_team(free_agent("QB", 15.0, season=255.0), 30),
            on_team(free_agent("QB", 16.0, season=270.0), 31)]   # better, but off the same week
    gaps = waivers.bye_gaps(list(roster.values()), SLOTS, horizon, 2, pool)
    assert len(gaps) == 1 and gaps[0].startswith("week 4: QB short by 1")
    assert pool[0]["name"] in gaps[0] and pool[1]["name"] not in gaps[0], "he's on bye that week too"


def test_the_flex_spot_covers_a_receiver_bye():
    """The old check counted positions one at a time, so it reported this as a hole."""
    roster = spread(full_roster())
    byes = {roster["wr1"]["pro_team"]: {4}, roster["wr2"]["pro_team"]: {4}}
    horizon = waivers.schedule_ahead(GAMES, byes, 2)
    assert waivers.bye_gaps(list(roster.values()), SLOTS, horizon, 2) == []


def test_covering_a_bye_outranks_a_player_who_adds_nothing():
    roster = spread(full_roster())
    byes = {roster["qb"]["pro_team"]: {4}}
    cover = on_team(free_agent("QB", 15.0, season=255.0, owned=3.0), 30)
    popular = on_team(free_agent("WR", 1.0, season=17.0, owned=60.0), 31)
    ranked = waivers.score_pool(list(roster.values()), [popular, cover], SLOTS, GAMES, byes, 2)
    assert ranked[0]["name"] == cover["name"], "the week-4 fill-in ranks first despite 3% rostered"
    assert ranked[0]["gain"] == 0.0 and ranked[0]["ahead_gain"] == 15.0


def test_a_free_agent_on_bye_that_week_gets_no_credit_for_it():
    roster = spread(full_roster())
    byes = {roster["qb"]["pro_team"]: {4}, 30: {4}}
    same_bye = on_team(free_agent("QB", 15.0, season=255.0), 30)
    ranked = waivers.score_pool(list(roster.values()), [same_bye], SLOTS, GAMES, byes, 2)
    assert ranked[0]["ahead_gain"] == 0.0


def test_never_drops_the_player_covering_a_bye():
    roster = spread(full_roster(backup_qb=player("QB", BENCH, 1.0, season=10.0)))   # the cheapest player
    players = list(roster.values())
    horizon = waivers.schedule_ahead(GAMES, {roster["qb"]["pro_team"]: {4}}, 2)
    target, _ = plan(players, SLOTS, GAMES)
    names = [p["name"] for p in waivers.drop_candidates(players, target, SLOTS, horizon, 2)]
    assert roster["backup_qb"]["name"] not in names, "he's the only QB playing in week 4"
    assert names, "other bench players can still go"


def test_repeat_value_earns_real_money_and_a_one_week_fill_does_not():
    recurring = {"gain": 0.0, "season_gain": 0, "ahead_gain": 7.0, "weeks_helped": 3}
    one_week = {"gain": 0.0, "season_gain": 0, "ahead_gain": 14.7, "weeks_helped": 1}
    assert waivers.suggest_bid(recurring, 100, 0) == (8, 15)
    assert waivers.suggest_bid(one_week, 100, 0) == (2, 5), "a bye rental: cheap, even if the week is big"


def test_a_streamer_for_this_week_only_is_also_cheap():
    streamer = {"gain": 3.5, "season_gain": 0, "ahead_gain": 3.5, "weeks_helped": 1}
    assert waivers.suggest_bid(streamer, 100, 0) == (2, 5)


def test_a_kicker_or_defense_upgrade_is_still_bid_cheap():
    """Now that they count as upgrades, a good matchup must not earn starter money."""
    defense = {"position": "D/ST", "gain": 4.0, "season_gain": 20, "ahead_gain": 9.0, "weeks_helped": 3}
    assert waivers.suggest_bid(defense, 100, 0) == (2, 5)
    assert waivers.suggest_bid(dict(defense, position="WR"), 100, 0)[1] > 5, "the same numbers at WR do"


def test_claude_is_optional(monkey_key=None):
    import os
    saved = os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ["ANTHROPIC_API_KEY"] = ""
    try:
        assert waivers.ask_claude({"week": 2}) is None, "no key means no write-up, not a crash"
    finally:
        if saved:
            os.environ["ANTHROPIC_API_KEY"] = saved


def test_a_kicker_swap_still_counts_the_week_the_new_one_cannot_play():
    """Interchangeable only while both play: his bye with yours gone is a real hole."""
    yours, his = on_team(player("K", 17, 8.0), 1), on_team(free_agent("K", 11.0), 31)
    everyone = {team: None for team in range(1, 35)}
    horizon = [(2, everyone), (3, {team: None for team in everyone if team != 31})]    # he's off in week 3
    assert waivers.kicker_weeks([3.0, -8.0], [yours], his, yours, horizon) == [0.0, -8.0]


def test_pool_log_keeps_every_free_agent_with_what_the_report_made_of_him():
    """auctions.py matches each night's claims to these rows, players the report skipped included."""
    import csv, tempfile
    from pathlib import Path
    path = Path(tempfile.mkdtemp()) / "logs" / "pool.csv"
    roster = list(full_roster().values())                         # weakest starter projects 10.0
    listed = free_agent("WR", 14.0, season=238.0, owned=31.0, change=12.5)
    skipped = free_agent("RB", 1.0, season=17.0, owned=2.0, change=-0.4)
    hurt = free_agent("TE", 0.0, status="OUT", owned=6.0, change=3.1)      # never scored
    pool = [listed, skipped, hurt]
    scored = waivers.score_pool(roster, pool, SLOTS, GAMES)
    scored[0]["bid"] = (8, 15)                                    # only the shortlist carries bids
    assert waivers.log_pool(5, pool, scored, path) == 3
    assert waivers.log_pool(6, pool[:1], scored, path) == 1      # the next run appends
    rows = list(csv.DictReader(open(path)))
    assert len(rows) == 4 and open(path).read().count("logged_at") == 1
    assert rows[0]["name"] == listed["name"] and rows[0]["percent_change"] == "12.5"
    assert rows[0]["band"] == "0" and rows[0]["bid"] == "8-15"
    assert rows[1]["band"] == "3" and rows[1]["bid"] == "", "scored, not worth money, not on the list"
    assert rows[2]["band"] == "" and rows[2]["percent_owned"] == "6.0", "in the pool, never scored"
    assert rows[3]["week"] == "6"


def test_both_reports_show_the_add_rate():
    """ESPN's change in rostered %, the earliest sign of who rivals are about to bid on."""
    context = _sample_context()
    context["candidates"][0]["percent_change"] = 18.4
    assert "+/-" in waivers.build_report(context) and "+18.4" in waivers.build_report(context)
    html = waivers.build_html(context)
    assert ">+/-<" in html and "+18.4" in html


def test_report_reads_correctly_without_advice():
    roster = list(full_roster().values())
    ranked = waivers.candidates(roster, [free_agent("WR", 14.0, season=190.0, owned=41.0)], SLOTS, GAMES)
    ranked[0]["bid"] = waivers.suggest_bid(ranked[0], 100, 0)
    target, _ = plan(roster, SLOTS, GAMES)
    report = waivers.build_report({
        "week": 3, "budget": 100, "budget_left": 100, "minimum_bid": 0, "rivals": [100, 88, 100],
        "last_runs": [], "gaps": [], "candidates": ranked, "drops": waivers.drop_candidates(roster, target, SLOTS, [(2, GAMES)], 2),
        "advice": None, "roster": roster, "target": target})
    assert "Waiver report" in report and "$20-35" in report
    assert "Place claims yourself" in report, "the report must never imply it bid for you"
    assert "No write-up" not in report, "with no API key, a report without a write-up is the normal one"


def test_one_waiver_run_is_listed_once():
    from datetime import datetime, timedelta
    sat = datetime(2026, 11, 28, 3, 11, 2)
    times = [sat, sat + timedelta(seconds=40), datetime(2026, 11, 26, 3, 52), sat + timedelta(minutes=3)]
    runs = waivers.waiver_runs(times)
    assert runs == [datetime(2026, 11, 26, 3, 52), sat], runs
    report = waivers.build_report(_sample_context(last_runs=runs))
    assert "Claims processed: Thu 3:52 AM, Sat 3:11 AM\n" in report


def test_with_bid_buttons_the_footer_says_who_places_a_claim():
    saved = os.environ.get("SLACK_BUTTONS")
    os.environ["SLACK_BUTTONS"] = "true"
    try:
        text, html = waivers.build_report(_sample_context()), waivers.build_html(_sample_context())
    finally:
        os.environ.pop("SLACK_BUTTONS") if saved is None else os.environ.update(SLACK_BUTTONS=saved)
    for report in (text, html):
        assert "Bid on a player's card in Slack places a claim" in report and "never bids on its own" in report
        assert "Bids are suggestions only" not in report


def test_both_reports_say_so_when_the_write_up_failed():
    context = _sample_context(advice=None)
    assert "No write-up" not in waivers.build_report(context) and "No write-up" not in waivers.build_html(context)
    context["advice_failed"] = True
    assert "No write-up today: the call to Claude failed" in waivers.build_report(context)
    assert "No write-up today: the call to Claude failed" in waivers.build_html(context)
    context.update(advice="Bid $3 on Somebody.", advice_failed=False)
    assert "No write-up" not in waivers.build_report(context) and "Bid $3 on Somebody." in waivers.build_html(context)



def test_this_weeks_hole_is_named_with_who_is_out():
    """Week 11: Myers (Seattle) and Fannin (Cleveland) were both off, and the write-up was never told."""
    from espn import PRO_TEAMS
    roster = full_roster(k=player("K", 17, 8.0, bye=True), te=player("TE", 6, 9.0, status="OUT"))
    assert waivers.holes_now(list(roster.values()), SLOTS, GAMES, 11) == [
        f"week 11: TE short by 1 — {roster['te']['name']} ({PRO_TEAMS.get(1, '?')}, out)",
        f"week 11: K short by 1 — {roster['k']['name']} ({PRO_TEAMS.get(0, '?')}, bye)"]
    assert waivers.holes_now(list(full_roster().values()), SLOTS, GAMES, 11) == []


def test_both_reports_and_the_brief_carry_this_weeks_holes():
    hole = "week 3: K short by 1 — Jason Myers (SEA, bye)"
    context = _sample_context(holes_now=[hole])
    text, html = waivers.build_report(context), waivers.build_html(context)
    assert "Lineup holes this week:" in text and hole in text
    assert "Lineup holes this week<" in html and "Jason Myers (SEA, bye)" in html
    assert waivers.brief_for_claude(context)["lineup_holes_this_week"] == [hole]
    assert "Lineup holes this week" not in waivers.build_report(_sample_context()), "none, so no block"
    prompt = _prompt_sent()
    assert "lineup_holes_this_week names each starting slot" in prompt
    assert "compare him with zero, not with that starter" in prompt
    assert "Kickers are interchangeable in any week both play" in prompt


def test_a_kicker_add_drops_your_kicker_even_when_his_bye_comes_later():
    """Week 11: Jason Sanders (off in week 13) was offered for Treylon Burks, so you'd carry two kickers."""
    roster = roster_at_capacity(k=on_team(player("K", 17, 8.0), 30))
    this_week = {team: game for team, game in GAMES.items() if team != 30}        # yours is off this week
    sanders = on_team(free_agent("K", 9.9, season=131.0), 31)                     # and he is off in week 4
    ranked = waivers.score_pool(list(roster.values()), [sanders], SLOTS, this_week, byes={30: {2}, 31: {4}}, week=2)
    assert ranked[0]["drop"]["name"] == roster["k"]["name"], "a kicker pays for a kicker, never a receiver"
    assert ranked[0]["gain"] == 9.9 and ranked[0]["ahead_gain"] < ranked[0]["gain"], "his own bye counts against him"


CALLS_TEXT = ('Add Cade Otton: Fannin is off.\n\n```json\n{"calls": [{"player": "Cade Otton", "call": "add", '
              '"drop": "Treylon Burks", "why": "Fannin is on bye"}, {"player": "Jets D/ST", "call": "skip", '
              '"why": "Eagles are better"}, {"player": "Somebody", "call": "maybe"}]}\n```'
              '\n\nSources:\n- Story\n  https://example.com/a')


def test_the_write_ups_calls_are_read_and_taken_out_of_its_text():
    import contextlib, io
    prose, calls = waivers.split_calls(CALLS_TEXT)
    assert prose == "Add Cade Otton: Fannin is off.\n\nSources:\n- Story\n  https://example.com/a"
    assert set(calls) == {"Cade Otton", "Jets D/ST"}, "a call that isn't add, bid or skip is ignored"
    assert waivers.split_calls("No block here.") == ("No block here.", {})
    assert waivers.split_calls(None) == (None, {})
    with contextlib.redirect_stdout(io.StringIO()) as log:
        broken = waivers.split_calls('Text.\n\n```json\n{"calls": [oops]}\n```')
    assert broken == ("Text.", {}) and "didn't parse" in log.getvalue(), "the table falls back to the numbers"


def test_a_call_is_held_to_what_the_table_knows():
    """Nov 18: the write-up said to bid $5 on Cade Otton, who had cleared waivers and cost nothing."""
    otton = dict(free_agent("TE", 6.0), name="Cade Otton", free_now=True, bid=(3, 5))
    hutchinson = dict(free_agent("WR", 9.4), name="Xavier Hutchinson", bid=(8, 18))
    demercado = dict(free_agent("RB", 7.6), name="Emari Demercado", bid=(18, 31))
    jets = dict(free_agent("D/ST", 6.2), name="Jets D/ST", bid=(1, 4))
    unnamed = dict(free_agent("WR", 3.0), name="Not Mentioned", bid=(0, 1))
    waivers.attach_calls([otton, hutchinson, demercado, jets, unnamed], {
        "Cade Otton": {"call": "bid", "bid": 5, "drop": "Treylon Burks", "why": "Fannin is on bye"},
        "xavier hutchinson": {"call": "bid", "bid": "$11"},
        "Emari Demercado": {"call": "add", "drop": "Keaton Mitchell"},
        "Jets D/ST": {"call": "skip", "drop": "Giants D/ST"}})
    assert otton["call"] == {"call": "add", "bid": None, "drop": "Treylon Burks", "why": "Fannin is on bye"}
    assert hutchinson["call"]["bid"] == 11, "matched whatever the case, and the dollar sign read"
    assert demercado["call"]["call"] == "bid" and demercado["call"]["bid"] == 18, "on waivers: a bid, the low end"
    assert jets["call"]["drop"] is None, "a skip drops nobody"
    assert "call" not in unnamed


def test_this_weeks_fill_ins_sit_under_the_players_worth_more():
    """Week 11: two kickers covering Myers' bye headed the table and read as the picks of the day."""
    context = _sample_context()
    keeper = context["candidates"][0]                          # helps this week and all season
    kicker = dict(free_agent("K", 10.1), name="Cairo Santos", gain=10.1, ahead_gain=10.1, weeks_helped=1,
                  season_gain=0, bid=(1, 4), drop=None)
    context["candidates"] = [kicker, keeper]
    assert waivers.this_week_only(kicker) and not waivers.this_week_only(keeper)
    assert not waivers.this_week_only(dict(kicker, role={"touches": 9})), "a next man up is never a rental"
    text, html = waivers.build_report(context), waivers.build_html(context)
    assert text.index(keeper["name"]) < text.index(waivers.THIS_WEEK_ONLY) < text.index("Cairo Santos")
    assert html.index(keeper["name"]) < html.index(waivers.THIS_WEEK_ONLY) < html.index("Cairo Santos")
    assert ">Call<" not in html and "CALL" not in text, "no write-up, no call column"
    context["candidates"] = [kicker]
    assert waivers.THIS_WEEK_ONLY in waivers.build_report(context), "the heading stands even with nothing above it"


def test_the_table_shows_each_call_with_adds_and_bids_first():
    context = _sample_context()
    first = context["candidates"][0]
    skipped = dict(free_agent("WR", 12.0, season=170.0), name="Skipped Guy", gain=2.0, ahead_gain=4.0,
                   weeks_helped=2, season_gain=5, bid=(3, 5), drop=None)
    context["candidates"] = [skipped, first]
    waivers.attach_calls(context["candidates"], {
        "Skipped Guy": {"call": "skip", "why": "the other one is better"},
        first["name"]: {"call": "bid", "bid": 9, "drop": "Somebody Else", "why": "news: <starter> is out"}})
    text, html = waivers.build_report(context), waivers.build_html(context)
    assert text.index(first["name"] + " ") < text.index("Skipped Guy") and html.index(first["name"] + "<") < html.index("Skipped Guy")
    row = next(line for line in text.splitlines() if line.startswith(first["name"] + " "))
    assert "bid $9" in row and "$8-15" in row and "Somebody Else" in row, "the call beside the range it leaves"
    assert "    the other one is better" in text
    assert ">Call<" in html and "bid $9" in html and "news: &lt;starter&gt; is out" in html


def test_a_skipped_player_offers_nobody_to_drop():
    """Nov 19: Baker Mayfield, skipped, still showed Emari Demercado, the drop for Herbert above him."""
    context = _sample_context()
    scored = dict(free_now=True, bid=(3, 5), gain=0.0, ahead_gain=6.0, season_gain=20, weeks_helped=4,
                  drop={"name": "Emari Demercado"})
    herbert = dict(free_agent("QB", 14.7), name="Justin Herbert", **scored)
    mayfield = dict(free_agent("QB", 0.0), name="Baker Mayfield", **scored)
    context["candidates"] = [herbert, mayfield]
    waivers.attach_calls(context["candidates"], {"Justin Herbert": {"call": "add"},
                                                 "Baker Mayfield": {"call": "skip", "drop": "Emari Demercado"}})
    text, html = waivers.build_report(context), waivers.build_html(context)
    rows = {line.split()[1]: line for line in text.splitlines() if line.startswith(("Justin", "Baker"))}
    assert rows["Herbert"].endswith("Emari Demercado") and rows["Mayfield"].rstrip().endswith(" -")
    assert html.count("Emari Demercado") == 1

def test_the_subject_counts_the_write_ups_adds_and_bids():
    a, b, c = {"gain": 1.0}, {"gain": 0.0}, {"gain": 3.0}
    assert waivers.headline([a, b, c]) == "2 worth a claim", "no calls: the table's count, as before"
    a["call"], b["call"], c["call"] = {"call": "add"}, {"call": "skip"}, {"call": "bid"}
    assert waivers.headline([a, b, c]) == "1 to add, 1 to bid on"
    a["call"] = c["call"] = {"call": "skip"}
    assert waivers.headline([a, b, c]) == "nothing to add or bid on"
    assert waivers.headline([]) == "nothing worth a claim"


def test_claude_is_asked_for_a_call_on_every_row_and_told_the_table_shows_them():
    prompt = _prompt_sent()
    assert "```json" in prompt and '"call": "add" (a free agent)' in prompt
    assert "the text must agree with those calls" in prompt and "doesn't count toward the three" in prompt
    brief = waivers.brief_for_claude(_sample_context())
    assert brief["available"][0]["helps_only_this_week"] is False


def test_main_puts_the_write_ups_calls_in_the_table_and_the_subject():
    import contextlib, io
    context = _sample_context()
    name = context["candidates"][0]["name"]
    reply = (f"Bid on {name}.\n\n```json\n" + '{"calls": [{"player": "' + name + '", "call": "bid", "bid": 9, '
             '"why": "starter out"}]}\n```')
    sent = []
    saved = (waivers.ESPN.__dict__["from_env"], waivers.gather, waivers.ask_claude, waivers.mailer.send)
    waivers.ESPN.from_env = lambda: None
    waivers.gather = lambda espn, rate_shadow=False: context
    waivers.ask_claude = lambda brief: reply
    waivers.mailer.send = lambda subject, body, html=None, **slack_parts: sent.append(
        (subject, body, html, slack_parts)) or True
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            waivers.main(email=True)
    finally:
        waivers.ESPN.from_env, waivers.gather, waivers.ask_claude, waivers.mailer.send = saved
    subject, body, html, slack_parts = sent[0]
    assert subject == "Waivers week 3: 1 to bid on"
    assert "bid $9" in body and "bid $9" in html and "starter out" in html
    assert "```" not in body and "```" not in html and f"Bid on {name}." in body
    card = next(b["text"]["text"] for b in slack_parts["blocks"] if name in b.get("text", {}).get("text", ""))
    assert "*bid $9*" in card and "_starter out_" in card, "Slack's card carries the same call"
    assert len(slack_parts["thread"]) == 2, "a table under the message, and the text report if Slack won't take it"


def _texts(blocks):
    """Every piece of text in a Slack layout, in order."""
    found = []
    for block in blocks:
        if block["type"] in ("section", "header"):
            found += [block["text"]["text"]] if "text" in block else [f["text"] for f in block["fields"]]
        elif block["type"] == "context":
            found += [element["text"] for element in block["elements"]]
    return found


def _within_slacks_limits(blocks):
    assert len(blocks) <= 50, f"{len(blocks)} blocks, Slack takes 50"
    assert all(len(text) <= 3000 for text in _texts(blocks)), "a section over Slack's 3,000 characters"
    assert sum(b["type"] == "table" for b in blocks) <= 1, "Slack takes one table a message"


def test_slack_shows_a_card_a_player_with_the_call_and_the_numbers_in_the_thread():
    context = _sample_context(advice="Bid on him: his starter is out.\n\nSources:\n- Injury news\n  https://example.com/n",
                              last_runs=[], rivals=[100, 88, 95, 40])
    first = context["candidates"][0]
    waivers.attach_calls(context["candidates"], {first["name"]: {"call": "bid", "bid": 9, "why": "starter <out>"}})
    blocks, (table_layout, plain) = waivers.slack_layout(context, "Waivers week 3: 1 to bid on", "the text report")
    for layout in (blocks, table_layout, plain):
        _within_slacks_limits(layout)
    texts = _texts(blocks)
    assert texts[0] == "Waivers week 3: 1 to bid on"
    assert texts[1].startswith("FAAB $92 of $100 · minimum bid $0 · rivals with the most: $100, $95, $88")
    assert any(t.startswith("*Holes in the next 4 weeks*\n• week 5: WR short by 1") for t in texts)
    card = next(t for t in texts if t.startswith(f"*{first['name']}*"))
    assert "*bid $9*" in card and "range $8-15" in card and f"drop {first['drop']['name']}" in card
    assert card.endswith("_starter &lt;out&gt;_"), "the write-up's reason, escaped for Slack"
    assert "Bid on him: his starter is out." in texts
    assert "Sources: <https://example.com/n|Injury news>" in texts
    table = next(b for b in table_layout if b["type"] == "table")
    assert [cell["text"] for cell in table["rows"][0]][:3] == ["Player", "Pos", "Team"]
    assert len(table["rows"]) == 2 and table["rows"][1][0]["text"] == first["name"]
    assert table["column_settings"][0] == {"align": "left"} and table["column_settings"][3] == {"align": "right"}
    assert plain == waivers.slack.monospace("the text report")


def test_slack_puts_every_add_and_bid_first_even_a_one_week_fill_in():
    """Tuesday Nov 24: Watson, the day's only bid, a one-week fill-in, sat below two skipped defenses."""
    base = _sample_context()["candidates"][0]
    defense = dict(base, id=1, name="Giants D/ST", gain=0.5, ahead_gain=5.8, weeks_helped=3, season_gain=2)
    fill_in = dict(base, id=2, name="Deshaun Watson", gain=5.7, ahead_gain=5.7, weeks_helped=1, season_gain=0)
    other = dict(base, id=3, name="J.J. McCarthy", gain=2.4, ahead_gain=2.4, weeks_helped=1, season_gain=0)
    context = _sample_context(candidates=[defense, fill_in, other])
    waivers.attach_calls(context["candidates"], {"Giants D/ST": {"call": "skip"}, "Deshaun Watson": {"call": "bid", "bid": 4},
                                                 "J.J. McCarthy": {"call": "skip"}})
    assert waivers.this_week_only(fill_in) and not waivers.this_week_only(defense)
    blocks, (table_layout, _) = waivers.slack_layout(context, "Waivers week 12: 1 to bid on", "report")
    texts = _texts(blocks)
    cards = [t.split("*")[1] for t in texts if t.startswith("*") and "   ·   " in t.split("\n")[0]]
    assert cards == ["Deshaun Watson", "Giants D/ST", "J.J. McCarthy"]
    heading = texts.index(f"*{waivers.THIS_WEEK_ONLY}*")
    assert texts.index(next(t for t in texts if t.startswith("*J.J. McCarthy*"))) > heading, \
        "the skipped fill-in keeps his heading"
    table = next(b for b in table_layout if b["type"] == "table")
    assert [row[0]["text"] for row in table["rows"][1:]] == cards, "the thread's table in the same order"
    lines = waivers.build_report(context).splitlines()
    assert next(i for i, l in enumerate(lines) if l.startswith("Giants D/ST")) < \
        next(i for i, l in enumerate(lines) if l.startswith("Deshaun Watson")), "the email's table is unchanged"


def _with_buttons(context):
    import os
    os.environ["SLACK_BUTTONS"] = "true"
    try:
        return waivers.slack_layout(context, "Waivers week 3: 1 to bid on", "report")[0]
    finally:
        del os.environ["SLACK_BUTTONS"]


def test_a_card_gets_a_bid_button_once_the_worker_is_on():
    import json
    context = _sample_context()
    first = context["candidates"][0]
    waivers.attach_calls(context["candidates"], {first["name"]: {"call": "bid", "bid": 9, "why": "starter out"}})
    card = next(b for b in waivers.slack_layout(context, "s", "r")[0] if first["name"] in b.get("text", {}).get("text", ""))
    assert "accessory" not in card, "no button until SLACK_BUTTONS is true"
    blocks = _with_buttons(context)
    card = next(b for b in blocks if first["name"] in b.get("text", {}).get("text", ""))
    assert card["accessory"]["action_id"] == "bid" and card["accessory"]["text"]["text"] == "Bid"
    value = json.loads(card["accessory"]["value"])
    roster = context["roster"]
    assert value["p"] == first["id"] and value["n"] == first["name"] and value["r"] == [8, 15]
    assert value["k"] == "bid" and value["c"] == 9 and value["y"] == "starter out"
    assert value["d"] == first["drop"]["id"], "the report's drop, as the form's suggestion"
    assert {o[0] for o in value["o"]} == {p["id"] for p in roster if not p.get("locked")}
    bench_first = [o[0] for o in value["o"]][:sum(p["slot"] in (waivers.BENCH, waivers.IR) for p in roster)]
    assert all(next(p for p in roster if p["id"] == pid)["slot"] in (waivers.BENCH, waivers.IR) for pid in bench_first)
    assert value["f"] == 92 and value["w"] == 3
    assert any("Bid places a claim in ESPN" in t for t in _texts(blocks))


def test_a_player_who_has_cleared_waivers_gets_no_bid_button():
    context = _sample_context()
    context["candidates"][0]["free_now"] = True
    assert waivers.bid_button(context["candidates"][0], context) is None
    assert not any("accessory" in b for b in _with_buttons(context))


def test_a_bid_button_stays_within_what_slack_lets_it_carry():
    import json
    context = _sample_context()
    first = context["candidates"][0]
    waivers.attach_calls(context["candidates"], {first["name"]: {"call": "bid", "bid": 9, "why": "w" * 400}})
    context["roster"] = context["roster"] + [dict(p, id=1000 + n, name="Somebody With A Long Name " + "x" * 60)
                                             for n, p in enumerate(context["roster"] * 2)]
    value = waivers.bid_button(first, context)
    assert len(value) <= waivers.BID_VALUE
    assert json.loads(value)["o"][0][0] == first["drop"]["id"], "the suggested drop always stays"


def test_slack_says_so_on_a_day_with_nobody_and_no_write_up():
    context = _sample_context(candidates=[], advice=None, advice_failed=True)
    blocks, (table_layout, _) = waivers.slack_layout(context, "Waivers week 3: nothing worth a claim", "report")
    texts = _texts(blocks)
    assert waivers.NOBODY in texts and any(t.startswith(":warning: No write-up today") for t in texts)
    assert not any(b["type"] == "table" for b in table_layout), "no table with nobody in it"


def test_slack_shows_ten_cards_and_leaves_the_rest_to_the_thread():
    context = _sample_context()
    first = context["candidates"][0]
    context["candidates"] = [dict(first, id=n, name=f"Player {n}") for n in range(13)]
    blocks, (table_layout, _) = waivers.slack_layout(context, "Waivers week 3: 13 worth a claim", "report")
    _within_slacks_limits(blocks)
    texts = _texts(blocks)
    assert sum(t.startswith("*Player ") for t in texts) == waivers.CARDS
    assert "3 more in the table in the thread." in texts
    assert len(next(b for b in table_layout if b["type"] == "table")["rows"]) == 14


def pending_claim(person, bid, drop=None, order=1):
    return {"id": f"claim-{person['id']}", "player_id": person["id"], "drop_id": drop["id"] if drop else None,
            "bid": bid, "order": order}


def test_a_player_you_have_claimed_is_not_listed_again_and_his_drop_is_spoken_for():
    """Before Nov 30 the report never read pending claims, so it would list a player you had already
    claimed and offer his claim's drop again."""
    roster = roster_at_capacity()
    claimed, other = free_agent("WR", 14.0, season=238.0), free_agent("WR", 13.5, season=230.0)
    claims = [pending_claim(claimed, 1, drop=roster["bench_rb"])]
    planned = waivers.planning_roster(list(roster.values()), claims, {claimed["id"]: claimed})
    planned_claimed = next((p for p in planned if p["id"] == claimed["id"]), None)
    assert planned_claimed is not None and roster["bench_rb"] not in planned, "planned as if the claim goes through"
    assert planned_claimed["claim"] is claims[0] and planned_claimed["slot"] == BENCH
    assert "claim" not in claimed, "planning_roster must not mutate pool entries in place"
    scored = waivers.score_pool(planned, [other], SLOTS, GAMES)
    assert [c["id"] for c in scored] == [other["id"]]
    assert scored[0]["drop"]["id"] not in (claimed["id"], roster["bench_rb"]["id"]), \
        "a claimed player isn't yours to drop yet, and his drop is already promised"
    target, _ = plan(planned, SLOTS, GAMES)
    drops = waivers.drop_candidates(planned, target, SLOTS, [(0, GAMES)], 0)
    assert all(d["id"] not in (claimed["id"], roster["bench_rb"]["id"]) for d in drops)


def test_a_claim_on_someone_espn_no_longer_lists_is_not_planned_on():
    roster = roster_at_capacity()
    gone = free_agent("WR", 14.0)
    planned = waivers.planning_roster(list(roster.values()), [pending_claim(gone, 3, drop=roster["bench_rb"])], {})
    assert planned == list(roster.values()), "he can't arrive, so his drop stays"


def judge(roster, person, bid, drop, band=(8, 18), games=GAMES, byes=None, week=0):
    """One pending claim scored and given the numbers' verdict, the way gather does it."""
    planned = waivers.planning_roster(list(roster.values()), [pending_claim(person, bid, drop)], {person["id"]: person})
    judged, = waivers.judge_claims(planned, list(roster.values()), SLOTS, games, byes, week)
    judged["bid"] = band
    judged["verdict"] = waivers.claim_verdict(judged)
    return judged


def test_a_pending_claim_is_scored_after_its_own_drop():
    roster = roster_at_capacity()
    judged = judge(roster, free_agent("WR", 14.0, season=238.0), 1, roster["bench_rb"])
    assert judged["drop"] is roster["bench_rb"] and judged["gain"] == 4.0, "the same gain a new claim would show"


def test_a_bid_under_todays_range_says_raise_one_over_says_lower_and_one_inside_says_keep():
    roster = roster_at_capacity()
    for bid, said in ((1, {"call": "raise", "bid": 8, "why": "$1 is under today's range"}),
                      (25, {"call": "lower", "bid": 18, "why": "$25 is over today's range"}),
                      (12, {"call": "keep", "bid": None, "why": "in today's range"})):
        assert judge(roster, free_agent("WR", 14.0, season=238.0), bid, roster["bench_rb"])["verdict"] == said, bid


def test_a_one_week_fill_in_whose_game_is_over_says_cancel():
    """Brian Thomas Jr.: a $1 claim placed Sunday morning for one week's flex, still pending on Monday with his
    game over, due to run Wednesday at the cost of Quentin Johnston."""
    from datetime import datetime, timedelta
    kickoff = datetime(2026, 11, 29, 13)
    rental = free_agent("WR", 14.0, season=51.0)                     # 3 a game after this week
    games = dict(GAMES)
    games[1] = (9, kickoff)
    waivers.lock_started([rental], games, kickoff + timedelta(hours=20))
    roster = roster_at_capacity()
    judged = judge(roster, rental, 1, roster["bench_wr"], band=(0, 1), games=games, byes={}, week=12)
    assert judged["gain"] == 0 and judged["ahead_gain"] == 0
    assert judged["verdict"] == {"call": "cancel", "bid": None,
                                 "why": "his game this week has kicked off and he adds nothing after it"}


def test_a_kicker_claimed_before_the_week_he_is_needed_says_cancel():
    roster = roster_at_capacity(k=on_team(player("K", 17, 8.0), 30))      # NFL team 30 is off in week 3
    judged = judge(roster, on_team(free_agent("K", 9.0, season=150.0), 31), 2, roster["k"], band=(1, 4),
                   byes={30: {3}}, week=1)
    assert judged["gain"] == 0 and judged["weeks_helped"] == 1
    assert judged["verdict"] == {"call": "cancel", "bid": None,
                                 "why": "a fill-in for a later week: claim one on that week's Tuesday"}


def test_a_claimed_player_ruled_out_says_cancel():
    roster = roster_at_capacity()
    judged = judge(roster, free_agent("WR", 14.0, season=238.0, status="OUT"), 5, roster["bench_rb"])
    assert judged["verdict"]["call"] == "cancel" and judged["verdict"]["why"] == "he is out now"


def test_a_next_man_up_claim_is_kept_even_with_no_lineup_gain():
    roster = roster_at_capacity()
    back = free_agent("RB", 4.2, season=26.0)
    back["role"] = {"lead": "Saquon Barkley", "lead_touches": 5, "lead_usual": 15, "lead_status": "ACTIVE",
                    "week": 12, "touches": 11, "usual": 1}
    judged = judge(roster, back, 12, roster["bench_rb"])
    assert judged["verdict"]["call"] == "keep"


def test_what_a_pending_bid_would_have_won():
    judged = {"position": "WR", "claim": {"bid": 8}}
    past = {bids.OTHER: [2] * 10 + [8] * 5 + [12] * 5}
    assert waivers.claim_odds(judged, past) == (10, 20), "a tie at $8 goes to waiver order, so it isn't won"
    assert waivers.claim_odds(judged, {bids.OTHER: [2] * 3}) is None, "too few claims to say"


def _with_claims(**overrides):
    """The sample context with a pending claim of each kind: Shipley's to raise, Thomas's to cancel."""
    from datetime import datetime
    context = _sample_context(**overrides)
    roster = context["roster"]
    shipley = dict(free_agent("RB", 4.2, season=26.0), name="Will Shipley", pro_team=21, gain=0.0, ahead_gain=0.0,
                   season_gain=0, weeks_helped=0, bid=(8, 18), drop=roster[-1], clears=datetime(2026, 12, 2, 3),
                   claim={"id": "a", "player_id": 1, "drop_id": roster[-1]["id"], "bid": 1, "order": 1},
                   role={"lead": "Saquon Barkley", "lead_touches": 5, "lead_usual": 15, "lead_status": "ACTIVE",
                         "week": 12, "touches": 11, "usual": 1})
    shipley["verdict"] = waivers.claim_verdict(shipley)
    thomas = dict(free_agent("WR", 10.2, season=93.0), name="Brian Thomas Jr.", pro_team=30, gain=0.0, ahead_gain=0.0,
                  season_gain=0, weeks_helped=0, bid=(0, 1), drop=roster[-2], clears=datetime(2026, 12, 2, 3),
                  locked=True, claim={"id": "b", "player_id": 2, "drop_id": roster[-2]["id"], "bid": 1, "order": 2})
    thomas["verdict"] = waivers.claim_verdict(thomas)
    context.update(claims=[shipley, thomas], committed=2, budget_left=55,
                   past_claims={bids.IN_DEMAND: [8] * 12 + [18] * 6 + [31] * 5})
    return context


def test_pending_claims_lead_every_version_of_the_report():
    context = _with_claims()
    report = waivers.build_report(context)
    assert "Your FAAB: $55 of $100, $2 of it in pending bids" in report
    assert "Your pending claims:" in report and report.index("Your pending claims:") < report.index("PLAYER")
    assert "Will Shipley (RB, PHI): $1, dropping " in report and "; runs Wed 3:00 AM" in report
    assert "raise to $8: $1 is under today's range. Range today $8-18; $1 would have won 0 of 23 claims like it." \
        in report.replace("\n    ", " ")
    assert "cancel: his game this week has kicked off and he adds nothing after it." in report.replace("\n    ", " ")
    assert "$2 of your $55 FAAB is in these bids, so $53 is free to bid." in report
    html = waivers.build_html(context)
    assert "Your pending claims" in html and "$2 of it in pending bids" in html and "raise to $8" in html
    blocks, _ = waivers.slack_layout(context, "Waivers week 3", report)
    texts = _texts(blocks)
    first = texts.index("*Your pending claims*")
    shipley, thomas = texts[first + 1:first + 3]
    assert shipley.startswith("*Will Shipley* (RB, PHI): $1, dropping") and "\n*raise to $8*: $1 is under" in shipley
    assert thomas.startswith("*Brian Thomas Jr.* (WR, JAX)") and "\n*cancel*: his game" in thomas
    assert not any(b["type"] == "actions" for b in blocks), "no buttons until the Worker is on"
    assert any("$53 is free to bid" in t and "Change or cancel a claim in ESPN." in t for t in _contexts(blocks))
    assert "FAAB $55 of $100, $2 of it in pending bids" in _contexts(blocks)[0]
    _within_slacks_limits(blocks)


def test_with_buttons_each_pending_claim_can_be_changed_or_cancelled_from_slack():
    import json
    context = _with_claims()
    os.environ["SLACK_BUTTONS"] = "true"
    try:
        blocks, _ = waivers.slack_layout(context, "Waivers week 3", "report")
    finally:
        del os.environ["SLACK_BUTTONS"]
    actions = [b for b in blocks if b["type"] == "actions"]
    assert len(actions) == 2, "one row of buttons a claim"
    change, cancel = actions[0]["elements"]
    assert [change["text"]["text"], change["action_id"], cancel["text"]["text"], cancel["action_id"]] == \
        ["Change bid", "change", "Cancel claim", "cancel"]
    assert cancel["style"] == "danger" and "Cancel your $1 claim on *Will Shipley*" in cancel["confirm"]["text"]["text"]
    value = json.loads(change["value"])
    assert value == {"a": "a", "n": "Will Shipley", "t": "RB · PHI", "b": 1, "d": value["d"],
                     "r": [8, 18], "k": "raise", "c": 8, "y": "$1 is under today's range", "f": 55}
    assert value["d"] == context["claims"][0]["drop"]["name"]
    assert json.loads(actions[1]["elements"][0]["value"])["r"] is None, "nothing to range a claim to cancel"
    assert any("Change bid or Cancel claim does it in ESPN" in t for t in _contexts(blocks))
    _within_slacks_limits(blocks)


def _contexts(blocks):
    return [element["text"] for block in blocks if block["type"] == "context" for element in block["elements"]]


def test_no_pending_claims_no_section_and_an_unread_list_says_so():
    context = _sample_context()
    assert "pending" not in waivers.build_report(context).lower()
    context = _sample_context(claims=[], claims_unread=True)
    for text in (waivers.build_report(context), waivers.build_html(context),
                 "\n".join(_texts(waivers.slack_layout(context, "s", "r")[0]))):
        assert "be read from ESPN today" in text


def test_the_write_ups_call_on_a_pending_claim_replaces_the_numbers():
    context = _with_claims()
    shipley, thomas = context["claims"]
    reply = ('Raise Shipley.\n\n```json\n{"calls": [{"player": "Will Shipley", "call": "raise", "bid": 12, '
             '"why": "Barkley\'s stinger recurs"}, {"player": "Brian Thomas Jr.", "call": "cancel", "why": "week over"},'
             ' {"player": "' + context["candidates"][0]["name"] + '", "call": "keep"}]}\n```')
    prose, calls = waivers.split_calls(reply)
    waivers.attach_calls(context["candidates"], calls)
    waivers.attach_claim_calls(context["claims"], calls)
    assert context["candidates"][0].get("call") is None, "a keep is for a claim, never a new bid"
    assert shipley["call"] == {"call": "raise", "bid": 12, "why": "Barkley's stinger recurs"}
    assert waivers.claim_lines(shipley, context)[1].startswith("raise to $12: Barkley's stinger recurs. Range today")
    assert thomas["call"]["call"] == "cancel"
    waivers.attach_claim_calls([shipley], {"Will Shipley": {"call": "raise", "bid": 1}})
    assert shipley["call"]["call"] == "keep", "a raise to what he already bid is a keep"
    waivers.attach_claim_calls([shipley], {"Will Shipley": {"call": "raise"}})
    assert shipley["call"]["bid"] == 8, "no amount: the numbers' raise"


def test_the_subject_counts_pending_claims_to_change():
    context = _with_claims()
    assert waivers.headline(context["candidates"], context["claims"]) == "1 worth a claim, 2 pending claims to change"
    context["claims"][0]["call"] = {"call": "keep", "bid": None, "why": ""}
    assert waivers.headline(context["candidates"], context["claims"]).endswith(", 1 pending claim to change")
    assert waivers.headline(context["candidates"]) == "1 worth a claim"


def test_claude_is_told_about_pending_claims_and_asked_for_a_call_on_each():
    brief = waivers.brief_for_claude(_with_claims())
    assert brief["faab_in_my_pending_claims"] == 2
    shipley, thomas = brief["my_pending_claims"]
    assert shipley["my_bid"] == 1 and shipley["suggested_bid_today"] == [8, 18] and shipley["runs"] == "Wed 3:00 AM"
    assert shipley["my_bid_would_have_won"] == "0 of 23 past claims like it"
    assert shipley["next_man_up"].startswith("Will Shipley is next up behind Saquon Barkley")
    assert shipley["numbers_say"] == "raise to $8: $1 is under today's range"
    assert thomas["his_game_this_week_has_started"] and thomas["suggested_bid_today"] is None
    assert thomas["numbers_say"].startswith("cancel: ")
    assert "assumes each one goes through" in brief["note_on_pending_claims"]
    prompt = _prompt_sent()
    assert "never suggest claiming those players again" in prompt
    assert '"keep", "raise" or "lower" (with "bid": the new amount), or "cancel"' in prompt


def test_a_bid_form_never_offers_a_claimed_player_as_the_drop():
    import json
    context = _sample_context()
    claimed = dict(free_agent("RB", 4.0), claim={"bid": 1})
    context["roster"] = context["roster"] + [claimed]
    value = json.loads(waivers.bid_button(context["candidates"][0], context))
    assert claimed["id"] not in [option[0] for option in value["o"]]


class GatherWire:
    """ESPN as gather() sees it: your roster, one free agent in the pool and one claimed outside it."""
    season = 2026

    def __init__(self, roster, pool, extra, pending):
        self.roster, self.pool, self.extra, self.pending, self.asked = roster, pool, extra, pending, []

    def league(self, *views, week=None, headers=None):
        if "mPendingTransactions" in views:
            return {"transactions": self.pending}
        if "mSettings" in views:
            return {"scoringPeriodId": 5, "status": {"finalScoringPeriod": 17},
                    "settings": {"rosterSettings": {"lineupSlotCounts": {str(k): v for k, v in SLOTS.items()}},
                                 "acquisitionSettings": {"acquisitionBudget": 100, "minimumBid": 0}},
                    "teams": [{"id": 13, "transactionCounter": {"acquisitionBudgetSpent": 45}}]}
        if "mTransactions2" in views or "mRoster" in views:
            return {"transactions": [], "teams": []}
        raise waivers.ESPNError(f"not in this wire: {views}")

    def my_team(self, teams):
        return teams[0]

    def roster_entries(self, team_id, week):
        return self.roster

    def pro_games(self, week):
        return GAMES

    def bye_weeks(self):
        return {}

    def free_agents(self, week, limit=75, ids=None):
        self.asked.append(ids)
        return [dict(p) for p in (self.extra if ids else self.pool) if not ids or p["id"] in ids]

    def player_cards(self, ids, final_week):
        return {}


def test_gather_plans_around_pending_claims_and_caps_bids_by_faab_not_promised():
    import contextlib, io, tempfile
    from pathlib import Path
    roster = roster_at_capacity()
    claimed, useful = free_agent("WR", 14.0, season=238.0), free_agent("WR", 14.5, season=240.0)
    pending = [{"id": "x", "teamId": 13, "type": "WAIVER", "status": "PENDING", "bidAmount": 50, "subOrder": 1,
                "items": [{"type": "ADD", "playerId": claimed["id"]},
                          {"type": "DROP", "playerId": roster["bench_rb"]["id"]}]},
               {"id": "y", "teamId": 4, "type": "WAIVER", "status": "PENDING", "bidAmount": 9,
                "items": [{"type": "ADD", "playerId": useful["id"]}]}]          # a rival's: not yours
    wire = GatherWire(list(roster.values()), [useful], [claimed], pending)
    saved = (waivers.parse_roster_entry, waivers.values.attach, waivers.keepers.load, waivers.snaps.load,
             waivers.POOL_LOG)
    def unavailable(*args):
        raise RuntimeError("offline")
    waivers.parse_roster_entry = lambda entry, week, season: entry
    waivers.values.attach, waivers.keepers.load, waivers.snaps.load = (lambda *a: {}), unavailable, unavailable
    waivers.POOL_LOG = Path(tempfile.mkdtemp()) / "pool.csv"
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            context = waivers.gather(wire)
    finally:
        (waivers.parse_roster_entry, waivers.values.attach, waivers.keepers.load, waivers.snaps.load,
         waivers.POOL_LOG) = saved
    assert wire.asked == [None, [claimed["id"]]], "the claimed player is fetched by id when he isn't in the pool"
    assert context["committed"] == 50 and not context["claims_unread"]
    judged, = context["claims"]
    assert judged["id"] == claimed["id"] and judged["drop"]["id"] == roster["bench_rb"]["id"]
    assert [c["id"] for c in context["candidates"]] == [useful["id"]]
    assert context["candidates"][0]["bid"][1] <= 5, "$55 left, $50 of it promised: new bids are capped at $5"
    assert judged["verdict"]["call"] == "lower", "$50 is over the range his own claim would get today"
    assert roster["bench_rb"]["id"] not in [p["id"] for p in context["roster"]]
    assert context["candidates"][0]["drop"]["id"] != roster["bench_rb"]["id"]


def test_gather_carries_on_when_pending_claims_cannot_be_read():
    import contextlib, io, tempfile
    from pathlib import Path
    roster = roster_at_capacity()
    wire = GatherWire(list(roster.values()), [free_agent("WR", 14.5, season=240.0)], [], [])
    wire.league = lambda *views, week=None, headers=None, _real=wire.league: (
        (_ for _ in ()).throw(waivers.ESPNError("down")) if "mPendingTransactions" in views
        else _real(*views, week=week, headers=headers))
    saved = (waivers.parse_roster_entry, waivers.values.attach, waivers.keepers.load, waivers.snaps.load,
             waivers.POOL_LOG)
    def unavailable(*args):
        raise RuntimeError("offline")
    waivers.parse_roster_entry = lambda entry, week, season: entry
    waivers.values.attach, waivers.keepers.load, waivers.snaps.load = (lambda *a: {}), unavailable, unavailable
    waivers.POOL_LOG = Path(tempfile.mkdtemp()) / "pool.csv"
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            context = waivers.gather(wire)
    finally:
        (waivers.parse_roster_entry, waivers.values.attach, waivers.keepers.load, waivers.snaps.load,
         waivers.POOL_LOG) = saved
    assert context["claims_unread"] and context["claims"] == [] and context["committed"] == 0
    assert len(context["candidates"]) == 1, "the report goes on as before"


def _search(n):
    return [{"type": "server_tool_use", "id": f"s{n}", "name": "web_search", "input": {"query": "news"}},
            {"type": "web_search_tool_result", "tool_use_id": f"s{n}", "content": []}]


def test_the_write_up_is_what_claude_wrote_after_its_last_search():
    """Dec 2 printed "Lions carry a glute issue limited Andrews ... — wait, that's old": text from either
    side of a search, joined up."""
    import contextlib, io
    blocks = ([{"type": "text", "text": "Add Lions D/ST now. Lions carry "}] + _search(1)
              + [{"type": "text", "text": "a glute issue limited Andrews",
                  "citations": [{"title": "Old", "url": "https://old.example/andrews"}]},
                 {"type": "text", "text": " — wait, that's old."}] + _search(2)
              + [{"type": "thinking", "thinking": "Mayfield starts."}, {"type": "text", "text": "Mayfield is confirmed: "},
                 {"type": "text", "text": "he starts Week 13.",
                  "citations": [{"title": "CBS", "url": "https://cbs.example/mayfield"}]}])
    with contextlib.redirect_stdout(io.StringIO()) as log:
        text = waivers._render(blocks, "end_turn")
    assert text.startswith("Mayfield is confirmed: he starts Week 13."), text
    assert "Lions carry" not in text and "wait" not in text
    assert "https://cbs.example/mayfield" in text and "old.example" not in text, "sources from what's printed"
    assert "left out" in log.getvalue(), "the log says when text was dropped"
    assert waivers._render([{"type": "text", "text": "Bid $3 on Somebody."}], "end_turn") == "Bid $3 on Somebody."
    with contextlib.redirect_stdout(io.StringIO()):
        assert waivers._render([{"type": "text", "text": "Let me check."}] + _search(1), "end_turn") is None, \
            "nothing after the last search: no write-up, so the call is tried again without search"


def test_the_brief_gives_every_player_his_team_and_this_weeks_game():
    from datetime import datetime
    context = _sample_context(games={1: (8, datetime(2026, 12, 6, 13, 0))})   # team 1 (ATL) hosts Detroit
    context["candidates"][0]["pro_team"] = 33                                 # Baltimore, off this week
    brief = waivers.brief_for_claude(context)
    assert {k: brief["available"][0][k] for k in ("team", "this_week")} == {"team": "BAL", "this_week": "bye"}
    assert {k: brief["my_starters"][0][k] for k in ("team", "this_week")} == \
        {"team": "ATL", "this_week": "vs DET, Sun 1:00 PM"}
    assert brief["my_starters"][0]["injury_status"] == "ACTIVE"
    prompt = _prompt_sent()
    assert "use them, not a search, for who plays this week" in prompt
    assert "only what you write after your last search is printed" in prompt
    assert "never correct yourself" in prompt
    assert "Say plainly what to skip" not in prompt and "mention a skip in the text only when news" in prompt


def test_a_quarterback_add_costs_a_quarterback_once_you_carry_two():
    """Dec 2: Baker Mayfield was offered for Emari Demercado with two quarterbacks on the roster."""
    roster = spread(full_roster(backup_qb=player("QB", BENCH, 14.0, season=200.0)))
    horizon = waivers.schedule_ahead(GAMES, {}, 2)
    cut = waivers.drop_for(on_team(free_agent("QB", 16.6, season=205.0), 30), list(roster.values()),
                           SLOTS, horizon, 2, WIRE)
    assert cut["name"] == roster["backup_qb"]["name"], "the weaker of your two, never a back or receiver"
    one_qb = spread(full_roster())
    cut = waivers.drop_for(on_team(free_agent("QB", 16.0, season=205.0), 30), list(one_qb.values()),
                           SLOTS, horizon, 2, WIRE)
    assert cut["position"] != "QB", "a first backup doesn't cost your starter"


def test_a_gain_inside_a_projections_miss_is_not_listed():
    """Dec 2 listed Baker Mayfield (+1.3, this week only) and Mark Andrews (+0.7 over five weeks)."""
    baker = {"id": 1, "position": "QB", "gain": 1.3, "ahead_gain": 1.3, "season_gain": 0, "weeks_helped": 1}
    andrews = {"id": 2, "position": "TE", "gain": 0.0, "ahead_gain": 0.7, "season_gain": 3, "weeks_helped": 1}
    lions = {"id": 3, "position": "D/ST", "gain": 0.7, "ahead_gain": 4.5, "season_gain": 16, "weeks_helped": 3}
    bates = {"id": 4, "position": "K", "gain": 10.3, "ahead_gain": 10.3, "season_gain": 0, "weeks_helped": 1}
    assert waivers.bid_band(baker) == waivers.bid_band(andrews) == 3
    assert [c["id"] for c in waivers.shortlist_from([lions, baker, andrews, bates])] == [3, 4], \
        "a five-week gain and a hole fill-in still make it"
    assert waivers.bid_band(dict(baker, gain=3.0, ahead_gain=3.0)) == 2, "+3 is enough"
    assert waivers.bid_band(dict(baker, position="RB", role={"touches": 19})) == 2, "a next man up always is"


def test_claude_retries_429_and_529_with_backoff_without_dropping_web_search():
    class Reply:
        def __init__(self, status, body=None, headers=None):
            self.status_code, self._body, self.headers = status, body or {}, headers or {}

        def json(self):
            return self._body

    replies = [
        Reply(429, headers={"Retry-After": "7"}),
        Reply(529),
        Reply(200, {"content": [{"type": "text", "text": "Bid $5."}], "stop_reason": "end_turn"}),
    ]
    calls, waits = [], []
    saved_post, saved_sleep, saved_key = waivers.requests.post, waivers.time.sleep, os.environ.get("ANTHROPIC_API_KEY")
    def fake(url, json=None, headers=None, timeout=None):
        calls.append(json)
        return replies[len(calls) - 1]
    waivers.requests.post, waivers.time.sleep = fake, waits.append
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    try:
        assert waivers.ask_claude({"week": 2}) == "Bid $5."
        assert len(calls) == 3 and all("tools" in c for c in calls), "retries keep web_search enabled"
        assert waits == [7, 20], waits
    finally:
        waivers.requests.post, waivers.time.sleep = saved_post, saved_sleep
        os.environ.pop("ANTHROPIC_API_KEY", None) if saved_key is None else os.environ.update(ANTHROPIC_API_KEY=saved_key)


def test_llm_calls_match_by_id_clamp_bid_to_faab_reject_inf_and_validate_drop():
    rb_a = {"id": 101, "name": "Brian Robinson", "free_now": False, "bid": (3, 6)}
    rb_b = {"id": 202, "name": "Brian Robinson", "free_now": False, "bid": (2, 4)}
    wr_c = {"id": 303, "name": "D.J. Moore", "free_now": False, "bid": (5, 10)}
    prose, calls = waivers.split_calls(
        'Summary.\n\n```json\n{"calls": ['
        '{"id": 101, "player": "Brian Robinson", "call": "bid", "bid": 999, "drop": "Hallucinated Player", "why": "big role"},'
        '{"id": 202, "player": "Brian Robinson", "call": "skip", "why": "wrong guy"},'
        '{"player": "DJ Moore", "call": "bid", "bid": "inf", "drop": "emari demercado", "why": "targets"}'
        ']}\n```'
    )
    assert prose == "Summary."
    waivers.attach_calls([rb_a, rb_b, wr_c], calls, max_bid=55, droppable_names=["Emari Demercado"])
    assert rb_a["call"]["call"] == "bid" and rb_a["call"]["bid"] == 55, "clamped to FAAB left"
    assert rb_a["call"]["drop"] is None, "non-droppable/hallucinated drop rejected"
    assert rb_b["call"]["call"] == "skip", "same-name players disambiguated by ESPN id"
    assert wr_c["call"]["call"] == "bid" and wr_c["call"]["bid"] == 5, "non-finite bid falls back safely"
    assert wr_c["call"]["drop"] == "Emari Demercado", "valid droppable name canonicalized"


def test_render_filters_non_http_citation_urls():
    blocks = [{"type": "text", "text": "News.", "citations": [
        {"title": "Good", "url": "https://espn.com/news"},
        {"title": "Evil", "url": "javascript:alert(1)"},
        {"title": "File", "url": "file:///etc/passwd"},
    ]}]
    rendered = waivers._render(blocks, "end_turn")
    assert "https://espn.com/news" in rendered
    assert "javascript:" not in rendered and "file://" not in rendered


def test_slack_layout_never_exceeds_fifty_blocks_and_preserves_buttons():
    import slack
    os.environ["SLACK_BUTTONS"] = "true"
    try:
        candidates = [
            {"id": 1000 + i, "name": f"Player {i}", "position": "WR", "pro_team": 1, "injury_status": "ACTIVE",
             "percent_owned": 20.0, "percent_change": 5.0, "projection": 10.0, "season_projection": 170.0,
             "gain": 2.0, "ahead_gain": 4.0, "season_gain": 12.0, "weeks_helped": 3, "bid": (3, 6),
             "free_now": False, "drop": {"id": 500, "name": "Bench Guy"}, "call": {"call": "bid", "bid": 4, "why": "up"}}
            for i in range(15)
        ]
        claims = [
            {"id": 2000 + i, "name": f"Claim {i}", "position": "RB", "pro_team": 2, "injury_status": "ACTIVE",
             "gain": 1.0, "ahead_gain": 2.0, "season_gain": 5.0, "weeks_helped": 2, "bid": (4, 8),
             "claim": {"id": f"c{i}", "bid": 3}, "drop": {"id": 501 + i, "name": f"Drop {i}"},
             "verdict": {"call": "keep", "bid": None, "why": "still helps"}}
            for i in range(12)
        ]
        context = {
            "week": 12, "budget": 100, "budget_left": 55, "committed": 36, "minimum_bid": 0, "rivals": [60, 40],
            "last_runs": [], "results": [("won", "Won Guy for $3")], "record": (3, 5), "claims": claims,
            "claims_unread": False, "holes_now": ["TE: empty"], "gaps": ["Week 14: K bye"], "keeper_watch": [],
            "candidates": candidates, "roster": [{"id": 500, "name": "Bench Guy", "slot": BENCH, "locked": False}],
            "advice": "Paragraph.\n\n" + "\n\n".join(f"Note {i}." for i in range(5)), "advice_failed": False,
            "past_claims": {},
        }
        blocks, _ = waivers.slack_layout(context, "Waivers week 12", "plain report")
        assert len(blocks) <= slack.MAX_BLOCKS, f"got {len(blocks)} blocks (> {slack.MAX_BLOCKS})"
        assert any(b.get("type") == "actions" for b in blocks), "pending claim buttons preserved"
    finally:
        del os.environ["SLACK_BUTTONS"]


def test_lock_started_handles_timezone_aware_utc_kickoffs_with_naive_or_aware_now():
    from datetime import datetime, timedelta, timezone
    started = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
    later = started + timedelta(hours=3)
    pool = [{"id": 1, "pro_team": 1}, {"id": 2, "pro_team": 2}, {"id": 3, "pro_team": 3}]
    games = {1: (99, started), 2: (99, later)}
    waivers.lock_started(pool, games, started + timedelta(minutes=10))
    assert pool[0]["locked"] is True and pool[1]["locked"] is False and pool[2]["locked"] is False
    # Also verify naive now against aware UTC kickoffs never raises TypeError.
    waivers.lock_started(pool, games, datetime.now())


def test_playoff_horizon_caps_at_final_week_and_scales_season_gain():
    games = {t: (99, None) for t in range(1, 35)}
    byes = {t: set() for t in range(1, 35)}
    assert [w for w, _ in waivers.schedule_ahead(games, byes, 14, final_week=17)] == [14, 15, 16, 17]
    assert [w for w, _ in waivers.schedule_ahead(games, byes, 16, final_week=17)] == [16, 17]
    assert [w for w, _ in waivers.schedule_ahead(games, byes, 17, final_week=17)] == [17]

    roster = list(spread(full_roster()).values())
    upgrade = on_team(free_agent("WR", 18.0, season=255.0), 30)   # +34+ full-season pace over WR2
    wk17 = waivers.score_pool(roster, [upgrade], SLOTS, games, byes, week=17, final_week=17)[0]
    assert len(wk17["by_week"]) == 1 and wk17["season_gain"] == 0, "Championship week sets season_gain=0"
    wk15 = waivers.score_pool(roster, [upgrade], SLOTS, games, byes, week=15, final_week=17)[0]
    uncapped = waivers.score_pool(roster, [upgrade], SLOTS, games, byes, week=15)[0]
    assert len(wk15["by_week"]) == 3 and 0 < wk15["season_gain"] < uncapped["season_gain"]


def test_drop_for_never_drops_locked_starter_ir_player_or_best_keeper_and_soft_protects_secondary_keepers():
    # 1. Locked starting kicker must not be dropped (and must not drop a skill player for a second kicker).
    roster = spread(full_roster())
    roster["k"]["locked"] = True
    horizon = waivers.schedule_ahead(GAMES, {}, 12, final_week=17)
    fa_k = on_team(free_agent("K", 11.0, season=140.0), 30)
    assert waivers.drop_for(fa_k, list(roster.values()), SLOTS, horizon, 12, WIRE) is None

    # 2. An IR defense is never dropped to free an active roster spot.
    roster_ir = spread(full_roster(ir_dst=player("D/ST", IR, 0.0, status="OUT", season=10.0)))
    roster_ir["dst"]["locked"] = True
    fa_dst = on_team(free_agent("D/ST", 10.0, season=120.0), 30)
    assert waivers.drop_for(fa_dst, list(roster_ir.values()), SLOTS, horizon, 12, WIRE) is None

    # 3. Hard-protect #1 keeper and soft-protect secondary positive-surplus keepers behind non-keepers.
    r = spread(full_roster(
        bench_rb=player("RB", BENCH, 2.0, season=30.0),   # cheapest by season_pace, but #1 keeper!
        bench_wr=player("WR", BENCH, 5.0, season=60.0),   # secondary keeper
        bench_te=player("TE", BENCH, 7.0, season=80.0),   # non-keeper (higher season_pace than both keepers)
    ))
    r["bench_rb"]["keeper"] = {"surplus": 2500.0, "cost_round": 9, "worth_round": 2, "rank": 20, "value": 4500.0, "age": 22}
    r["bench_wr"]["keeper"] = {"surplus": 400.0, "cost_round": 9, "worth_round": 7, "rank": 90, "value": 2400.0, "age": 23}
    r["bench_te"]["keeper"] = None
    players_list = list(r.values())
    target, _ = waivers.plan(players_list, SLOTS, GAMES)
    drops = waivers.drop_candidates(players_list, target, SLOTS, horizon, 12, WIRE, count=3)
    assert [p["id"] for p in drops][:2] == [r["bench_te"]["id"], r["bench_wr"]["id"]], \
        "non-keeper dropped before secondary keeper"
    assert r["bench_rb"]["id"] not in [p["id"] for p in drops], "#1 best keeper is hard-protected"

    # When only #1 keeper is on the bench, drop_candidates/drop_for returns empty/None rather than cutting him.
    only_best = spread(full_roster(bench_rb=r["bench_rb"]))
    del only_best["bench_wr"]
    ob_list = list(only_best.values())
    ob_target, _ = waivers.plan(ob_list, SLOTS, GAMES)
    assert waivers.drop_candidates(ob_list, ob_target, SLOTS, horizon, 12, WIRE) == []


def test_suggest_bid_guards_zero_budget_under_minimum_empty_history_and_rival_cap():
    assert waivers.winning_bid([], 0.75) == 0
    starter = {"gain": 6.0, "ahead_gain": 12.0, "season_gain": 20, "weeks_helped": 3, "position": "WR"}
    stash = {"gain": 0.0, "ahead_gain": 0.0, "season_gain": 0, "weeks_helped": 0, "position": "WR"}
    assert waivers.suggest_bid(starter, budget_left=0, minimum_bid=1) == (0, 0)
    assert waivers.suggest_bid(starter, budget_left=2, minimum_bid=5) == (0, 0)
    assert waivers.suggest_bid(starter, budget_left=-10, minimum_bid=0) == (0, 0)
    assert waivers.suggest_bid(stash, budget_left=0, minimum_bid=0) == (0, 0)
    # Reconciled rival cap: richest rival has $12 -> never suggest more than $13.
    uncapped = waivers.suggest_bid(starter, budget_left=100, minimum_bid=1, past=None, max_rival=None)
    capped = waivers.suggest_bid(starter, budget_left=100, minimum_bid=1, past=None, max_rival=12)
    assert uncapped[1] > 13 and capped[1] <= 13 and capped[0] <= capped[1]
    # Unreconciled (max_rival=None) leaves uncapped behavior intact.
    assert waivers.suggest_bid(starter, budget_left=100, minimum_bid=1, max_rival=0) == (1, 1)


def test_shared_drop_pending_claims_and_faab_overcommit_warnings():
    roster = roster_at_capacity()
    first = free_agent("WR", 15.0, season=240.0)
    second = free_agent("RB", 14.0, season=220.0)
    shared = roster["bench_rb"]
    c1 = pending_claim(first, 15, drop=shared)
    c2 = pending_claim(second, 12, drop=shared)
    claimed = {first["id"]: first, second["id"]: second}
    planned = waivers.planning_roster(list(roster.values()), [c1, c2], claimed)
    active = [p for p in planned if not p.get("shared_drop")]
    assert len(active) == len(roster), "shared drop only admits first pending claim to active roster"
    assert len([p for p in planned if p.get("claim")]) == 2, "both claims remain available for judge_claims"
    assert "claim" not in first and "claim" not in second, "pool entries untouched"

    judged = waivers.judge_claims(planned, list(roster.values()), SLOTS, GAMES, {}, 5)
    assert len(judged) == 2
    warnings = waivers.claim_warnings(judged, budget_left=20)
    assert any("$27" in w and "$20" in w for w in warnings), warnings
    assert any(shared["name"] in w and first["name"] in w and second["name"] in w for w in warnings), warnings
    note = waivers.claims_note({"claims": judged, "committed": 27, "budget_left": 20})
    assert shared["name"] in note and "$27" in note, note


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
