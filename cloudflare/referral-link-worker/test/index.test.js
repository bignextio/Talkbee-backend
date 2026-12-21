import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import worker, { isAndroid, parseCode, playStoreUrl } from "../src/index.js";

const ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36";
const IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148";
const ENV = { API_BASE_URL: "https://api.example.test", REFERRAL_WORKER_SECRET: "secret", PLAY_PACKAGE: "io.bignext.emotalker" };

let calls;
let pending;
const realFetch = globalThis.fetch;

beforeEach(() => {
  calls = [];
  pending = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return new Response("{}", { status: 200 });
  };
});

afterEach(() => {
  globalThis.fetch = realFetch;
});

const ctx = { waitUntil: (promise) => pending.push(promise) };

async function open(path, { ua = ANDROID, method = "GET", env = ENV } = {}) {
  const response = await worker.fetch(new Request(`https://emotalker.com${path}`, { method, headers: { "User-Agent": ua } }), env, ctx);
  await Promise.all(pending);
  return response;
}

test("parseCode normalizes and rejects bad codes", () => {
  assert.equal(parseCode("/go/ref/a1b2c3d4e5"), "A1B2C3D4E5");
  assert.equal(parseCode("/go/ref/A1B2C3D4E5/"), "A1B2C3D4E5");
  assert.equal(parseCode("/go/ref/%20a1b2c3d4e5"), "A1B2C3D4E5");
  for (const path of ["/go/ref/", "/go/ref/SHORT", "/go/ref/A1B2C3D4E5X", "/go/ref/A1B2C3D4E%", "/go/ref/A1B2C3D4E5/x", "/go/other/A1B2C3D4E5", "/go/ref/<script>"]) {
    assert.equal(parseCode(path), null, path);
  }
});

test("Play Store URL carries the encoded install referrer", () => {
  const url = new URL(playStoreUrl("io.bignext.emotalker", "A1B2C3D4E5"));
  assert.equal(url.searchParams.get("id"), "io.bignext.emotalker");
  const referrer = new URLSearchParams(url.searchParams.get("referrer"));
  assert.equal(referrer.get("utm_source"), "referral");
  assert.equal(referrer.get("utm_medium"), "app_invite");
  assert.equal(referrer.get("referral_code"), "A1B2C3D4E5");
  assert.equal(new URL(playStoreUrl("io.bignext.emotalker", null)).searchParams.get("referrer"), null);
});

test("isAndroid", () => {
  assert.ok(isAndroid(ANDROID));
  assert.ok(!isAndroid(IPHONE));
  assert.ok(!isAndroid(null));
});

test("Android visitor is redirected to Play with referrer and the click is recorded", async () => {
  const response = await open("/go/ref/a1b2c3d4e5");
  assert.equal(response.status, 302);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  const referrer = new URLSearchParams(new URL(response.headers.get("Location")).searchParams.get("referrer"));
  assert.equal(referrer.get("referral_code"), "A1B2C3D4E5");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "https://api.example.test/api/v1/referrals/link-opened");
  assert.equal(calls[0].init.headers["X-Referral-Worker-Secret"], "secret");
  assert.deepEqual(JSON.parse(calls[0].init.body), { referral_code: "A1B2C3D4E5" });
});

test("invalid code goes to Play without a referrer and is not recorded", async () => {
  const response = await open("/go/ref/nope");
  const location = new URL(response.headers.get("Location"));
  assert.equal(location.hostname, "play.google.com");
  assert.equal(location.searchParams.get("referrer"), null);
  assert.equal(calls.length, 0);
});

test("non-Android visitors go to the website", async () => {
  const response = await open("/go/ref/A1B2C3D4E5", { ua: IPHONE });
  assert.equal(response.headers.get("Location"), "https://emotalker.com/");
  const custom = await open("/go/ref/A1B2C3D4E5", { ua: IPHONE, env: { ...ENV, FALLBACK_URL: "https://emotalker.com/app" } });
  assert.equal(custom.headers.get("Location"), "https://emotalker.com/app");
});

test("tracking failures never break the redirect", async () => {
  globalThis.fetch = async () => {
    throw new TypeError("network down");
  };
  const response = await open("/go/ref/A1B2C3D4E5");
  assert.equal(response.status, 302);
});

test("no tracking without configuration, on HEAD, and other methods are refused", async () => {
  await open("/go/ref/A1B2C3D4E5", { env: { PLAY_PACKAGE: "io.bignext.emotalker" } });
  await open("/go/ref/A1B2C3D4E5", { method: "HEAD" });
  assert.equal(calls.length, 0);
  const post = await open("/go/ref/A1B2C3D4E5", { method: "POST" });
  assert.equal(post.status, 405);
});
