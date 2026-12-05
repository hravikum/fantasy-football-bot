// Fantasy bot: the Slack end of the Bid, Change bid and Cancel claim buttons. Paste this whole file into a
// Cloudflare Worker.
//
// Slack sends every tap on those buttons, and every form you submit, to this Worker's address. It checks
// the request really came from Slack and from you. Bid and Change bid open a form; submitting it, or
// confirming Cancel claim, starts the bot's "claim" job on GitHub (claim.py), which places, changes or
// cancels the claim in ESPN and says how it went in the thread. It keeps nothing itself: a button carries
// all its form needs (waivers.bid_button, slack.claim_actions), and the form carries all the job needs.
//
// Secrets, set in Cloudflare on the Worker (Settings, Variables and Secrets), never in this file:
//   SLACK_SIGNING_SECRET  the Slack app's Signing Secret (api.slack.com/apps, Basic Information)
//   SLACK_BOT_TOKEN       the same xoxb- token as the repository secret
//   SLACK_USER_ID         your Slack member ID; a tap from anyone else does nothing
//   GITHUB_TOKEN          a fine-grained token for this repository only, Actions: read and write
//
// Tests: node slack-worker/worker.test.js

const REPO = "hravikum/fantasy-football-bot";
const MAX_AGE = 300; // seconds: an older request is refused, so a copied one can't be sent again later
const INTERACTIVE_TIMEOUT_MS = 2500; // Slack requires an interactive response within 3 seconds
const BACKGROUND_TIMEOUT_MS = 8000;  // waitUntil thread replies have a longer budget

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "POST") {
      return new Response("Fantasy bot: Slack posts here.");
    }
    const body = await request.text();
    if (!(await fromSlack(request, body, env.SLACK_SIGNING_SECRET))) {
      return new Response("bad signature", { status: 401 });
    }
    const payload = parseObject(new URLSearchParams(body).get("payload"));
    if (!payload) {
      return new Response("bad payload", { status: 400 });
    }
    if (!env.SLACK_USER_ID || !payload.user || typeof payload.user.id !== "string"
        || payload.user.id !== env.SLACK_USER_ID) {
      return ok();
    }
    if (payload.type === "block_actions") {
      return tapped(payload, env, ctx);
    }
    if (payload.type === "view_submission" && payload.view && payload.view.callback_id === "bid") {
      return submit(payload, env, ctx);
    }
    if (payload.type === "view_submission" && payload.view && payload.view.callback_id === "change") {
      return submitChange(payload, env, ctx);
    }
    return ok();
  },
};

// Slack signs each request with the app's signing secret: v0= and the HMAC-SHA256 of "v0:time:body".
export async function fromSlack(request, body, secret, now = Date.now()) {
  const time = request.headers.get("x-slack-request-timestamp");
  const signature = request.headers.get("x-slack-signature") || "";
  if (!secret || !time || !/^\d+$/.test(time) || !signature.startsWith("v0=")) {
    return false;
  }
  const seconds = Number(time);
  if (!Number.isSafeInteger(seconds) || Math.abs(now / 1000 - seconds) > MAX_AGE) {
    return false;
  }
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const mac = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`v0:${time}:${body}`));
  const expected = "v0=" + [...new Uint8Array(mac)].map((b) => b.toString(16).padStart(2, "0")).join("");
  return sameText(expected, signature);
}

function parseObject(text) {
  if (typeof text !== "string" || !text) {
    return null;
  }
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function sameText(a, b) {
  // Compares every character whatever happens, so the time taken gives nothing away.
  if (a.length !== b.length) {
    return false;
  }
  let difference = 0;
  for (let i = 0; i < a.length; i++) {
    difference |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return difference === 0;
}

// Where to answer: the channel, and the thread the tapped message is in (its parent's ts, since Slack
// threads a reply only under the parent).
export function whereFrom(payload) {
  const container = payload.container || {};
  const message = payload.message || {};
  return {
    ch: (payload.channel && payload.channel.id) || container.channel_id,
    ts: message.thread_ts || container.thread_ts || container.message_ts || message.ts,
  };
}

async function tapped(payload, env, ctx) {
  const action = (payload.actions || [])[0];
  const forms = { bid: bidForm, change: changeForm };
  if (!action || !(action.action_id in forms || action.action_id === "cancel")) {
    return ok();
  }
  const where = whereFrom(payload);
  const data = parseObject(action.value);
  if (!data) {
    console.log(`invalid action value for ${action.action_id}`);
    return ok();
  }
  if (action.action_id === "cancel") {   // Slack has already asked "Cancel this claim?"
    if (!data.a || !Number.isInteger(data.b) || data.b < 0) {
      console.log("invalid cancel payload");
      return ok();
    }
    return cancel(data, where, env, ctx);
  }
  const view = forms[action.action_id](data, where);
  const answer = await slack("views.open", { trigger_id: payload.trigger_id, view }, env);
  if (!answer.ok) {
    console.log(`views.open failed: ${answer.error}`);
  }
  return ok();
}

// The form: who he is, Claude's call, the range and FAAB left, then the amount and the drop.
export function bidForm(bid, where) {
  const call = bid.k === "bid" ? `*bid $${bid.c}*` : bid.k === "skip" ? "skip" : "no call";
  const range = bid.r[0] === bid.r[1] ? `$${bid.r[0]}` : `$${bid.r[0]}-${bid.r[1]}`;
  const options = bid.o.map(([id, name]) => option(String(id), name));
  options.push(option("none", "Nobody: I have room on my roster"));
  const amount = { type: "number_input", action_id: "amount", is_decimal_allowed: false, min_value: "0",
    max_value: String(bid.f) };
  if (bid.c !== null && bid.c !== undefined) {
    amount.initial_value = String(Math.min(bid.c, bid.f));
  }
  const drop = { type: "static_select", action_id: "drop", options };
  const suggested = options.find((o) => o.value === String(bid.d));
  if (suggested) {
    drop.initial_option = suggested;
  }
  return {
    type: "modal",
    callback_id: "bid",
    title: plain("Bid"),
    submit: plain("Place bid"),
    close: plain("Cancel"),
    private_metadata: JSON.stringify({ p: bid.p, n: bid.n, f: bid.f, ch: where.ch, ts: where.ts }),
    blocks: [
      { type: "section", text: mrkdwn(`*${esc(bid.n)}*   ${esc(bid.t)}\nClaude: ${call}`
        + (bid.y ? ` · _${esc(bid.y)}_` : "") + `\nRange ${range} · FAAB left $${bid.f}`) },
      { type: "input", block_id: "amount", label: plain("Your bid, in dollars"), element: amount },
      { type: "input", block_id: "drop", label: plain("Drop"), element: drop },
      { type: "context", elements: [mrkdwn("This places a claim in ESPN. It goes through at the next waiver run "
        + "unless someone outbids you; until then you can change or cancel it from the buttons on the reply, "
        + "or in ESPN.")] },
    ],
  };
}

// The Change bid form: the claim as it stands, the call on it, and the new amount.
export function changeForm(claim, where) {
  const call = claim.k === "raise" || claim.k === "lower" ? `*${claim.k} to $${claim.c}*` : claim.k ? claim.k : null;
  const range = claim.r ? (claim.r[0] === claim.r[1] ? `$${claim.r[0]}` : `$${claim.r[0]}-${claim.r[1]}`) : null;
  const amount = { type: "number_input", action_id: "amount", is_decimal_allowed: false, min_value: "0",
    max_value: String(claim.f), initial_value: String(Math.min(claim.c ?? claim.b, claim.f)) };
  const lines = [`*${esc(claim.n)}*` + (claim.t ? `   ${esc(claim.t)}` : ""),
    `Your bid $${claim.b}` + (claim.d ? `, dropping ${esc(claim.d)}` : "")];
  if (call) {
    lines.push(`Call: ${call}` + (claim.y ? ` · _${esc(claim.y)}_` : ""));
  }
  lines.push((range ? `Range ${range} · ` : "") + `FAAB left $${claim.f}`);
  return {
    type: "modal",
    callback_id: "change",
    title: plain("Change bid"),
    submit: plain("Change bid"),
    close: plain("Back"),
    private_metadata: JSON.stringify({ a: claim.a, n: claim.n, b: claim.b, d: claim.d || null, f: claim.f,
      ch: where.ch, ts: where.ts }),
    blocks: [
      { type: "section", text: mrkdwn(lines.join("\n")) },
      { type: "input", block_id: "amount", label: plain("New bid, in dollars"), element: amount },
      { type: "context", elements: [mrkdwn("This changes the bid on your claim in ESPN. It keeps its place in "
        + "your claims and runs at the same time.")] },
    ],
  };
}

async function submitChange(payload, env, ctx) {
  const form = parseObject(payload.view && payload.view.private_metadata);
  if (!form || !form.a || !Number.isInteger(form.f) || form.f < 0 || !Number.isInteger(form.b)) {
    return errors({ amount: "This form is out of date. Close it and tap Change bid again." });
  }
  const rawAmount = payload.view.state?.values?.amount?.amount?.value;
  const amount = Number(rawAmount);
  if (rawAmount === undefined || rawAmount === "" || !Number.isInteger(amount) || amount < 0 || amount > form.f) {
    return errors({ amount: `A whole number of dollars from 0 to ${form.f}.` });
  }
  if (amount === form.b) {
    return errors({ amount: `That's your bid already: $${form.b}.` });
  }
  const args = { action: "change", claim: form.a, name: form.n, bid: amount, drop_name: form.d, ts: form.ts };
  const started = await startClaim(args, env);
  if (started.status !== 204) {
    return errors({ amount: `GitHub didn't start the change (HTTP ${started.status}). Try again in a minute.` });
  }
  await say(form.ch, form.ts, `Changing your bid on ${esc(form.n)} from $${form.b} to $${amount}… the answer `
    + "follows here in about half a minute.", env, ctx);
  return ok();
}

async function cancel(claim, where, env, ctx) {
  const args = { action: "cancel", claim: claim.a, name: claim.n, bid: claim.b, drop_name: claim.d || null,
    ts: where.ts };
  const started = await startClaim(args, env);
  const text = started.status === 204
    ? `Cancelling your $${claim.b} claim on ${esc(claim.n)}… the answer follows here in about half a minute.`
    : `:warning: GitHub didn't start the cancel (HTTP ${started.status}). Try again in a minute, or cancel it in ESPN.`;
  await say(where.ch, where.ts, text, env, ctx);
  return ok();
}

async function say(channel, ts, text, env, ctx) {
  const posting = slack("chat.postMessage", { channel, thread_ts: ts, unfurl_links: false, text }, env,
    BACKGROUND_TIMEOUT_MS).then((answer) => {
    if (!answer.ok) {
      console.log(`chat.postMessage failed: ${answer.error}`);
    }
    return answer;
  });
  if (ctx && ctx.waitUntil) {
    ctx.waitUntil(posting); // Slack gets its answer now; the note follows a moment later
  } else {
    await posting;
  }
}

async function submit(payload, env, ctx) {
  const form = parseObject(payload.view && payload.view.private_metadata);
  if (!form || !Number.isInteger(form.p) || !Number.isInteger(form.f) || form.f < 0) {
    return errors({ amount: "This form is out of date. Close it and tap Bid again." });
  }
  const values = payload.view.state?.values || {};
  const rawAmount = values.amount?.amount?.value;
  const amount = Number(rawAmount);
  if (rawAmount === undefined || rawAmount === "" || !Number.isInteger(amount) || amount < 0 || amount > form.f) {
    return errors({ amount: `A whole number of dollars from 0 to ${form.f}.` });
  }
  const chosen = values.drop?.drop?.selected_option;
  const drop = chosen && chosen.value !== "none" ? Number(chosen.value) : null;
  if (drop !== null && !Number.isInteger(drop)) {
    return errors({ drop: "Pick a valid player to drop." });
  }
  const dropName = drop === null ? null : chosen.text.text;
  const args = { player: form.p, name: form.n, bid: amount, drop, drop_name: dropName, ts: form.ts };
  const started = await startClaim(args, env);
  if (started.status !== 204) {
    return errors({ amount: `GitHub didn't start the bid (HTTP ${started.status}). Try again in a minute.` });
  }
  await say(form.ch, form.ts, `Placing $${amount} on ${esc(form.n)}` + (drop === null ? "" : `, dropping ${esc(dropName)}`)
    + "… the answer follows here in about half a minute.", env, ctx);
  return ok();
}

// The same request cron-job.org sends for the scheduled runs (timers.py), with the bid, change or cancel as
// the job's input.
async function startClaim(args, env) {
  try {
    return await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/bot.yml/dispatches`, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.GITHUB_TOKEN}`, Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "fantasy-bot-slack-worker",
        "Content-Type": "application/json" },
      body: JSON.stringify({ ref: "main", inputs: { job: "claim", args: JSON.stringify(args) } }),
      signal: AbortSignal.timeout(INTERACTIVE_TIMEOUT_MS),
    });
  } catch (error) {
    console.log(`GitHub dispatch failed: ${error && error.name ? error.name : error}`);
    return { status: "timeout" };
  }
}

async function slack(method, body, env, timeoutMs = INTERACTIVE_TIMEOUT_MS) {
  try {
    const resp = await fetch(`https://slack.com/api/${method}`, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.SLACK_BOT_TOKEN}`, "Content-Type": "application/json; charset=utf-8" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(timeoutMs),
    });
    return await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
  } catch (error) {
    return { ok: false, error: error && error.name ? error.name : String(error) };
  }
}

function errors(byBlock) {
  // Keeps the form open with the message under the field, rather than closing it.
  return new Response(JSON.stringify({ response_action: "errors", errors: byBlock }),
    { headers: { "Content-Type": "application/json" } });
}

function ok() {
  return new Response("");
}

function plain(text) {
  return { type: "plain_text", text };
}

function mrkdwn(text) {
  return { type: "mrkdwn", text };
}

function option(value, text) {
  return { text: plain(text.slice(0, 75)), value };
}

function esc(text) {
  return String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}
