"""Places the waiver claim you submit from a Bid button in Slack, or changes or cancels one from its Change
bid and Cancel claim buttons, and says how it went in the report's thread.

The Cloudflare Worker (slack-worker/worker.js) starts this on GitHub with what you submitted, as JSON in
CLAIM_ARGS: {"player", "name", "bid", "drop", "drop_name", "ts"} for a bid, ts being the report's message;
{"action": "change" or "cancel", "claim", "name", "bid", "drop_name", "ts"} for a claim already placed.
Hours may have passed since the report, so it checks again on ESPN first. For a bid: he is still on
waivers (one who has cleared would be added at once, and the Add button comes later), you have no claim
on him already, the drop is still yours (on the bench or IR, or a starter whose game is still to come:
espn.droppable), and the bid is within the FAAB you have left. For a change or cancel: the claim is still
pending. Then it reads your pending claims back to settle what happened. The reply says how much of your
FAAB all your pending claims promise, and warns when they add up to more than you have or two of them drop
the same player (ESPN would fail all but the first). With SLACK_BUTTONS on, it carries the claim's buttons.

    python3 claim.py           checks and says what it would send, sends nothing
    python3 claim.py --live    places the claim (hosted_run.sh adds --live when BOT_LIVE is true)

ESPN.claim's request was confirmed in this league by claim_probe.py (Nov 26, 2026).
"""
import json
import os
import sys

import requests

import bids
import slack
from espn import ESPN, ESPNError, ESPNWriteRejected, droppable, parse_roster_entry


def _available(espn, week, player_ids):
    """{player id: ("WAIVERS" or "FREEAGENT", his name)} for those of them not on a roster."""
    rules = {"players": {"filterStatus": {"value": ["FREEAGENT", "WAIVERS"]}, "filterIds": {"value": list(player_ids)}}}
    data = espn.league("kona_player_info", week=week, headers={"x-fantasy-filter": json.dumps(rules)})
    return {(entry.get("player") or {}).get("id"): (entry.get("status"), (entry.get("player") or {}).get("fullName"))
            for entry in data.get("players", []) if (entry.get("player") or {}).get("id") in player_ids}


def availability(espn, week, player_id):
    """"WAIVERS", "FREEAGENT", or None once he is on a roster."""
    return (_available(espn, week, [player_id]).get(player_id) or (None,))[0]


def pending_bid(espn, team_id, player_id):
    """Your pending claim on him, if you have one (bids.pending)."""
    return next((c for c in bids.pending(espn, team_id) if c["player_id"] == player_id), None)


def _int(value, field):
    """Parse an integer argument strictly, rejecting booleans and fractional values."""
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a whole number, not boolean")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    raise ValueError(f"{field} must be a whole number")


def faab_left(league, team, espn=None, week=None):
    """Remaining FAAB. Reconciles against executed waiver claims because ESPN's spend counter
    can read zero in some leagues (same rule as waivers.faab_spent)."""
    acquisition = league["settings"]["acquisitionSettings"]
    budget = acquisition.get("acquisitionBudget", 0)
    counter = team.get("transactionCounter", {}).get("acquisitionBudgetSpent") or 0
    executed = 0
    if espn is not None and week is not None:
        try:
            executed = sum(
                bid["bid"] for bid in bids.all_bids(espn, week)
                if bid["status"] == "EXECUTED" and bid["team_id"] == team["id"]
            )
        except (ESPNError, requests.exceptions.RequestException):
            executed = 0
    return max(0, budget - max(counter, executed))


def problem_with(espn, league, team, week, player, bid, drop, left=None):
    """Why the claim shouldn't be sent, or None. ESPN checks the budget and roster again itself."""
    status = availability(espn, week, player)
    if status is None:
        return "he's no longer available."
    if status != "WAIVERS":
        return "he has cleared waivers, so a claim would add him at once. Add him in ESPN (the Add button comes later)."
    if drop is not None:
        roster = {p["id"]: p for p in (parse_roster_entry(e, week, espn.season) for e in espn.roster_entries(team["id"], week))}
        if drop not in roster:
            return "the player to drop is no longer on your roster."
        if not droppable(roster[drop]):
            return (f"{roster[drop]['name']} is in your starting lineup and his game has started, so the bot won't "
                    "drop him this week. Pick someone on your bench.")
    left = faab_left(league, team, espn, week) if left is None else left
    if not 0 <= bid <= left:
        return f"${bid} is more than the ${left} of FAAB you have left."
    return None


def _names(espn, team, week, ids, known=None):
    """{player id: name} for free agents and your own players, starting from those already known."""
    names = dict(known or {})
    unknown = sorted({pid for pid in ids if pid and pid not in names})
    if unknown:
        names.update({pid: name for pid, (_, name) in _available(espn, week, unknown).items() if name})
        names.update({p["id"]: p["name"] for p in (parse_roster_entry(e, week, espn.season)
                                                  for e in espn.roster_entries(team["id"], week)) if p["id"] in unknown})
    return names


def pending_note(espn, league, team, week, claims, names=None, left=None):
    """Where your pending claims stand now: what they promise of your FAAB, and two that would clash.
    claims: bids.pending's list. names: {player id: name} already known."""
    names = _names(espn, team, week, [pid for c in claims for pid in (c["player_id"], c["drop_id"])], names)
    name = lambda pid: slack.escape(names.get(pid) or f"player {pid}")
    left = faab_left(league, team, espn, week) if left is None else left
    committed = sum(c["bid"] for c in claims)
    lines = []
    if len(claims) > 1:
        lines.append("Your pending claims: " + "; ".join(
            f"${c['bid']} on {name(c['player_id'])}" + (f" (dropping {name(c['drop_id'])})" if c["drop_id"] else "")
            for c in claims) + ".")
    lines.append(f"${committed} of your ${left} FAAB is in pending bids, so ${max(left - committed, 0)} is free to bid.")
    if committed > left:
        lines.append(f":warning: Together they come to more than the ${left} you have: if they all win, the last "
                     "to run fails.")
    for drop in sorted({c["drop_id"] for c in claims if c["drop_id"]}):
        sharing = [c for c in claims if c["drop_id"] == drop]
        if len(sharing) > 1:
            lines.append(f":warning: {name(drop)} is the drop on your claims on "
                         + " and ".join(name(c["player_id"]) for c in sharing)
                         + ": whichever ESPN runs first takes him, and the others fail.")
    return "\n".join(lines)


def buttons_on():
    return os.getenv("SLACK_BUTTONS") == "true"   # on once the Worker behind them is deployed


def claim_buttons(claim, name, drop_name, left):
    """The Change bid and Cancel claim buttons for one pending claim, or none while buttons are off."""
    if not buttons_on():
        return []
    return [slack.claim_actions({"a": claim["id"], "n": name, "b": claim["bid"], "d": drop_name, "f": left})]


def report(text, ts, extra=(), allow_shadow=False):
    """Print it, and post it in the report's thread unless this is a shadow run (or allow_shadow is True).
    True if it reached you. extra: blocks under the text (a claim's buttons), dropped if Slack won't take them."""
    print(text)
    if (os.getenv("MAIL_TO_LOG") and not allow_shadow) or not slack.configured():
        return True
    try:
        layouts = [[slack.section(text), *extra], [slack.section(text)]] if extra else [[slack.section(text)]]
        slack.post_first(text, layouts, thread_ts=ts or None)
        return True
    except Exception as problem:  # broad on purpose: the claim, if placed, is already in ESPN
        print(f"(Slack post failed: {type(problem).__name__}: {problem})")
        print(f'(nothing delivered: "{text[:80]}" reached neither Slack nor email)')
        return False


def amend(live, args):
    """Change the bid on a pending claim, or cancel it, then read your pending claims back to settle it."""
    action, claim_id, ts = args["action"], args["claim"], args.get("ts")
    if not isinstance(claim_id, str) or not claim_id:
        raise ValueError("claim id must be a non-empty string")
    name = slack.escape(args.get("name") or "him")
    espn = ESPN.from_env()
    league = espn.league("mSettings", "mTeam")
    week = league["scoringPeriodId"]
    team = espn.my_team(league["teams"])
    mine = next((c for c in bids.pending(espn, team["id"]) if c["id"] == claim_id), None)
    if mine is None:
        return 0 if report(f":warning: Your claim on *{name}* isn't pending any more: it has run or been "
                           "cancelled. Nothing changed.", ts) else 1
    left, drop_name = faab_left(league, team, espn, week), args.get("drop_name")
    if action == "change":
        bid = _int(args["bid"], "bid")
        if not 0 <= bid <= left:
            return 0 if report(f":warning: Bid on *{name}* not changed: ${bid} is more than the ${left} of FAAB "
                               "you have left.", ts) else 1
        if bid == mine["bid"]:
            return 0 if report(f"Your claim on *{name}* is already ${bid}. Nothing changed.", ts) else 1
    if not live:
        verb = f"changed your bid on *{name}* to ${bid}" if action == "change" else f"cancelled the claim on *{name}*"
        return 0 if report(f"(shadow run: would have {verb} — BOT_LIVE is not true)", ts, allow_shadow=True) else 1
    try:
        if action == "change":
            espn.change_bid(team["id"], claim_id, bid)
        else:
            espn.cancel_claim(team["id"], week, claim_id)
    except ESPNWriteRejected as rejection:
        return 0 if report(f":warning: ESPN refused to {action} your claim on *{name}*: {rejection}", ts) else 1
    except (ESPNError, requests.exceptions.RequestException) as error:
        print(f"(unclear answer while writing: {type(error).__name__}: {error}; reading your pending claims)")
    claims = bids.pending(espn, team["id"])
    now = next((c for c in claims if c["id"] == claim_id), None)
    extra = []
    if action == "change" and now and now["bid"] == bid:
        text = (f":white_check_mark: Your claim on *{name}* is now ${bid} (was ${mine['bid']}). It keeps its "
                "place in your claims.")
        extra = claim_buttons(now, args.get("name") or "him", drop_name, left)
    elif action == "change":
        text = f":warning: Your claim on *{name}* doesn't read ${bid} in ESPN. Check your pending claims there."
    elif now is None:
        text = f":white_check_mark: Cancelled your ${mine['bid']} claim on *{name}*" + (
            f", dropping *{slack.escape(drop_name)}*" if drop_name else "") + "."
    else:
        text = f":warning: Your claim on *{name}* is still pending. Cancel it in ESPN."
    if text.startswith(":white_check_mark:"):
        try:
            text += "\n" + (pending_note(espn, league, team, week, claims, {mine["player_id"]: args.get("name")}, left=left)
                            if claims else "You have no claims pending now.")
        except Exception as problem:  # broad on purpose: the change is made; the note is an extra
            print(f"(pending-claims note unavailable: {type(problem).__name__}: {problem})")
    return 0 if report(text, ts, extra) else 1


def main(live, args):
    if not isinstance(args, dict):
        raise ValueError("CLAIM_ARGS must be a JSON object")
    if args.get("action") in ("change", "cancel"):
        return amend(live, args)
    player, bid = _int(args["player"], "player"), _int(args["bid"], "bid")
    drop = _int(args["drop"], "drop") if args.get("drop") not in (None, "", "none") else None
    esc = slack.escape
    what = f"${bid} on *{esc(args.get('name') or str(player))}*" + (
        f", dropping *{esc(args.get('drop_name') or str(drop))}*" if drop is not None else "")
    ts = args.get("ts")
    espn = ESPN.from_env()
    league = espn.league("mSettings", "mTeam")
    week = league["scoringPeriodId"]
    team = espn.my_team(league["teams"])
    left = faab_left(league, team, espn, week)

    already = pending_bid(espn, team["id"], player)
    if already:
        where = "with the buttons below or in ESPN" if buttons_on() else "in ESPN"
        names = _names(espn, team, week, [already["drop_id"]])
        return 0 if report(f":warning: Bid {what} not placed: you already have a ${already['bid']} claim on him. "
                           f"Change or cancel it {where}.", ts,
                           claim_buttons(already, args.get("name") or str(player), names.get(already["drop_id"]),
                                         left)) else 1
    problem = problem_with(espn, league, team, week, player, bid, drop, left=left)
    if problem:
        return 0 if report(f":warning: Bid {what} not placed: {problem}", ts) else 1
    if not live:
        return 0 if report(f"(shadow run: would have placed {what} — BOT_LIVE is not true)", ts, allow_shadow=True) else 1
    try:
        espn.claim(team["id"], week, player, drop, bid)
    except ESPNWriteRejected as rejection:
        return 0 if report(f":warning: ESPN refused the bid {what}: {rejection}", ts) else 1
    except (ESPNError, requests.exceptions.RequestException) as error:
        print(f"(connection problem while writing: {type(error).__name__}; reading your pending claims)")
    claims = bids.pending(espn, team["id"])
    placed = next((c for c in claims if c["player_id"] == player), None)
    extra = []
    if placed:
        text = (f":white_check_mark: Bid {what} placed. It goes through at the next waiver run unless someone "
                f"outbids you; change or cancel it {'below or in ESPN' if buttons_on() else 'in ESPN'} until then.")
        extra = claim_buttons(placed, args.get("name") or str(player), args.get("drop_name"), left)
        try:
            known = {player: args.get("name"), drop: args.get("drop_name")}
            text += "\n" + pending_note(espn, league, team, week, claims, {k: v for k, v in known.items() if k and v},
                                        left=left)
        except Exception as problem:  # broad on purpose: the claim is placed; the note is an extra
            print(f"(pending-claims note unavailable: {type(problem).__name__}: {problem})")
    else:
        text = f":warning: Bid {what}: it isn't in your pending claims. Check ESPN before trying again."
    return 0 if report(text, ts, extra) else 1


def _args():
    raw = os.environ.get("CLAIM_ARGS") or "{}"
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


if __name__ == "__main__":
    submitted = _args()
    try:
        sys.exit(main("--live" in sys.argv, submitted))
    except (ESPNError, KeyError, ValueError, TypeError) as error:   # unexpected: said in Slack, and the run fails too
        failed = {"change": "Bid not changed", "cancel": "Claim not cancelled"}.get(submitted.get("action"),
                                                                                 "Bid not placed")
        alerted = (slack.configured() and not os.getenv("MAIL_TO_LOG")
                   and report(f":rotating_light: {failed}: {slack.escape(f'{type(error).__name__}: {error}')}",
                              submitted.get("ts")))
        sys.exit(2 if alerted else 1)
