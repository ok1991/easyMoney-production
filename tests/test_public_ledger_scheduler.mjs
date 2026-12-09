import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";

import worker from "../ops/public-ledger-scheduler/worker.mjs";

const dispatchCron = "52 10 * * MON-FRI";
const freshnessCron = "55 11 * * MON-FRI";
const token = "offline-workflow-fixture";

function snapshot(day) {
  return Response.json({ account: { as_of: day } });
}

async function checkSite(context, time, fetchResponse) {
  const request = context.mock.method(globalThis, "fetch", fetchResponse);
  const results = context.mock.method(console, "log", () => {});
  const reminders = context.mock.method(console, "warn", () => {});
  await worker.scheduled({ cron: freshnessCron, scheduledTime: Date.parse(time) }, {});
  assert.equal(results.mock.callCount(), 1);
  return { result: results.mock.calls[0].arguments[0], requests: request.mock.calls, reminders: reminders.mock.calls };
}

test("sets weekday 18:52 dispatch and 19:55 log-only check without a public route", async () => {
  const configPath = new URL("../ops/public-ledger-scheduler/wrangler.toml", import.meta.url);
  const config = (await readFile(configPath, "utf8")).replace(/\r\n/g, "\n");
  assert.match(config, /^crons = \["52 10 \* \* MON-FRI", "55 11 \* \* MON-FRI"\]$/m);
  assert.match(config, /^workers_dev = false$/m);
  assert.match(config, /^preview_urls = false$/m);
  assert.match(config, /^\[observability\]\nenabled = true$/m);
  assert.equal(worker.fetch, undefined);
});

test("dispatches production on main with the automatic source marker", async (context) => {
  const request = context.mock.method(globalThis, "fetch", async () => new Response(null, { status: 204 }));
  await worker.scheduled({ cron: dispatchCron }, { GITHUB_ACTIONS_TOKEN: token });

  assert.equal(request.mock.callCount(), 1);
  const [url, options] = request.mock.calls[0].arguments;
  assert.equal(url, "https://api.github.com/repos/ok1991/easyMoney-production/actions/workflows/public-ledger.yml/dispatches");
  assert.equal(options.method, "POST");
  assert.equal(options.redirect, "manual");
  assert.equal(options.headers.Authorization, `Bearer ${token}`);
  assert.deepEqual(JSON.parse(options.body), { ref: "main", inputs: { source: "cloudflare" } });
});

test("does not dispatch when the Worker secret is missing", async (context) => {
  const request = context.mock.method(globalThis, "fetch", async () => new Response());
  await assert.rejects(worker.scheduled({ cron: dispatchCron }, {}), /Missing GITHUB_ACTIONS_TOKEN/);
  assert.equal(request.mock.callCount(), 0);
});

test("reports GitHub rejection without leaking the credential or response body", async (context) => {
  context.mock.method(globalThis, "fetch", async () => new Response(token, { status: 403 }));
  await assert.rejects(worker.scheduled({ cron: dispatchCron }, { GITHUB_ACTIONS_TOKEN: token }), {
    message: "GitHub workflow dispatch failed (HTTP 403)"
  });
});

test("rejects GitHub redirects without sending credentials to the redirect destination", async (context) => {
  const request = context.mock.method(globalThis, "fetch", async () => new Response(null, {
    status: 307, headers: { Location: "https://redirect.example/dispatch" }
  }));
  await assert.rejects(worker.scheduled({ cron: dispatchCron }, { GITHUB_ACTIONS_TOKEN: token }), {
    message: "GitHub workflow dispatch was redirected (HTTP 307)"
  });
  assert.equal(request.mock.callCount(), 1);
});

test("freshness check only reads the published site without cache or credentials", async (context) => {
  const { result, requests, reminders } = await checkSite(context, "2026-11-30T11:55:00Z", async () => snapshot("2026-11-30"));
  assert.deepEqual(result, {
    event: "public_snapshot_check", date: "2026-11-30", status: "updated",
    expected: "2026-11-30", as_of: "2026-11-30", calendar: "exchange_confirmed"
  });
  assert.equal(reminders.length, 0);
  assert.equal(requests.length, 1);
  const [url, options] = requests[0].arguments;
  assert.equal(url, "https://etf.imlam.com/data/public-snapshot.json");
  assert.equal(options.cache, "no-store");
  assert.equal(options.redirect, "manual");
  assert.equal(options.method, undefined);
  assert.equal(options.headers, undefined);
});

test("freshness check logs website redirects without following them", async (context) => {
  const { result, requests } = await checkSite(context, "2026-11-30T11:55:00Z", async () => new Response(null, {
    status: 302, headers: { Location: "https://redirect.example/snapshot.json" }
  }));
  assert.equal(result.status, "site_unreachable");
  assert.equal(result.reason, "快照地址返回重定向 (HTTP 302)");
  assert.equal(requests.length, 1);
});

test("a stale snapshot only logs the expected and actual dates", async (context) => {
  const { result, requests } = await checkSite(context, "2026-11-30T11:55:00Z", async () => snapshot("2026-11-27"));
  assert.equal(result.status, "stale");
  assert.equal(result.as_of, "2026-11-27");
  assert.equal(result.expected, "2026-11-30");
  assert.equal(requests.length, 1);
});

test("holiday check looks back into the prior year and labels the provisional result", async (context) => {
  const { result } = await checkSite(context, "2027-01-01T11:55:00Z", async () => snapshot("2026-12-31"));
  assert.equal(result.status, "updated");
  assert.equal(result.expected, "2026-12-31");
  assert.equal(result.calendar, "provisional");
  assert.match(result.calendar_note, /2027 年.*尚未经交易所确认/);
});

test("a makeup Sunday does not add a session after the spring holiday", async (context) => {
  const { result } = await checkSite(context, "2027-02-14T11:55:00Z", async () => snapshot("2027-02-04"));
  assert.equal(result.status, "updated");
  assert.equal(result.expected, "2027-02-04");
});

for (const [name, fetchResponse] of [
  ["network error", async () => { throw new Error("offline"); }],
  ["HTTP failure", async () => new Response(null, { status: 503 })],
  ["invalid snapshot date", async () => snapshot("2026-02-30")],
  ["invalid JSON", async () => new Response("<html>")]
]) {
  test(`${name} only logs that the site cannot be checked`, async (context) => {
    const { result, requests } = await checkSite(context, "2026-11-30T11:55:00Z", fetchResponse);
    assert.equal(result.status, "site_unreachable");
    assert.ok(result.reason);
    assert.equal(requests.length, 1);
  });
}

test("an unconfigured year produces no stale judgment and no dispatch", async (context) => {
  const { result, requests } = await checkSite(context, "2028-01-03T11:55:00Z", async () => snapshot("2027-12-31"));
  assert.equal(result.status, "calendar_uncertain");
  assert.match(result.reason, /2028 年/);
  assert.equal(requests.length, 0);
});

test("a snapshot later than the provisional close is a calendar conflict, not updated", async (context) => {
  const { result } = await checkSite(context, "2027-01-01T11:55:00Z", async () => snapshot("2027-01-01"));
  assert.equal(result.status, "calendar_uncertain");
  assert.equal(result.expected, "2026-12-31");
  assert.equal(result.as_of, "2027-01-01");
  assert.equal(result.calendar, "provisional");
});

test("no upcoming year reminder before December 15", async (context) => {
  const { reminders } = await checkSite(context, "2026-12-14T11:55:00Z", async () => snapshot("2026-12-14"));
  assert.equal(reminders.length, 0);
});

for (const year of [2026, 2027]) {
  test(`December 15 ${year} logs a separate reminder for the unconfirmed next year`, async (context) => {
    const date = `${year}-12-15`;
    const { result, requests, reminders } = await checkSite(context, `${date}T11:55:00Z`, async () => snapshot(date));
    assert.equal(result.status, "updated");
    assert.equal(requests.length, 1);
    assert.equal(reminders.length, 1);
    assert.equal(reminders[0].arguments[0].event, "calendar_review_reminder");
    assert.equal(reminders[0].arguments[0].year, year + 1);
  });
}
