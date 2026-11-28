import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";

import worker from "../ops/public-ledger-scheduler/worker.mjs";

test("configures the weekday 18:52 Beijing trigger without a public route", async () => {
  const configPath = new URL("../ops/public-ledger-scheduler/wrangler.toml", import.meta.url);
  const config = await readFile(configPath, "utf8");
  assert.match(config, /^crons = \["52 10 \* \* MON-FRI"\]$/m);
  assert.match(config, /^workers_dev = false$/m);
  assert.match(config, /^preview_urls = false$/m);
  assert.equal(worker.fetch, undefined);
});

test("dispatches the existing production workflow on main", async (context) => {
  const request = context.mock.method(globalThis, "fetch", async () => new Response(null, { status: 204 }));
  await worker.scheduled({}, { GITHUB_ACTIONS_TOKEN: "test-token" });

  assert.equal(request.mock.callCount(), 1);
  const [url, options] = request.mock.calls[0].arguments;
  assert.equal(url, "https://api.github.com/repos/ok1991/easyMoney-production/actions/workflows/public-ledger.yml/dispatches");
  assert.equal(options.method, "POST");
  assert.equal(options.redirect, "error");
  assert.equal(options.headers.Authorization, "Bearer test-token");
  assert.deepEqual(JSON.parse(options.body), { ref: "main" });
});

test("does not dispatch when the Worker secret is missing", async (context) => {
  const request = context.mock.method(globalThis, "fetch", async () => new Response());
  await assert.rejects(worker.scheduled({}, {}), /Missing GITHUB_ACTIONS_TOKEN/);
  assert.equal(request.mock.callCount(), 0);
});

test("reports GitHub rejection without leaking the credential or response body", async (context) => {
  context.mock.method(globalThis, "fetch", async () => new Response("test-token", { status: 403 }));
  await assert.rejects(worker.scheduled({}, { GITHUB_ACTIONS_TOKEN: "test-token" }), {
    message: "GitHub workflow dispatch failed (HTTP 403)"
  });
});
