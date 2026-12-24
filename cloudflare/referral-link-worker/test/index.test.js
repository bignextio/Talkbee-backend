import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import worker, { isAndroid, parseCode, parseUtm, playStoreUrl, visitorKey } from "../src/index.js";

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

async function open(path, { ua = ANDROID, method = "GET", env = ENV, ip = "203.0.113.9" } = {}) {
  const headers = { "User-Agent": ua };
  if (ip) headers["CF-Connecting-IP"] = ip;
  const response = await worker.fetch(new Request(`https://emotalker.com${path}`, { method, headers }), env, ctx);
  await Promise.all(pending);
  return response;
}

test("parseCode normalizes and rejects bad codes", () => {
  assert.equal(parseCode("/go/ref/a1b2c3d4e5"), "A1B2C3D4E5");
  assert.equal(parseCode("/go/ref/A1B2C3D4E5/"), "A1B2C3D4E5");
  assert.equal(parseCode("/go/ref/%20a1b2c3d4e5"), "A1B2C3D4E5");
  for (const path of ["/go/ref/", "/go/ref/AB", "/go/ref/-TEACUP", "/go/ref/TEA%20CUP", `/go/ref/${"A".repeat(41)}`, "/go/ref/A1B2C3D4E%", "/go/ref/A1B2C3D4E5/x", "/go/other/A1B2C3D4E5", "/go/ref/<script>"]) {
    assert.equal(parseCode(path), null, path);
  }
});

test("parseCode accepts campaign codes", () => {
  assert.equal(parseCode("/go/ref/teacup-2027"), "TEACUP-2027");
  assert.equal(parseCode("/go/ref/TEA_CUP"), "TEA_CUP");
  assert.equal(parseCode(`/go/ref/${"a".repeat(40)}`), "A".repeat(40));
});

test("parseUtm keeps only well-formed tags", () => {
  const params = new URLSearchParams("utm_source=qr_code&utm_medium=qr&utm_campaign=tea-cup&utm_content=<x>&utm_term=t&other=1");
  assert.deepEqual(parseUtm(params), { utm_source: "qr_code", utm_medium: "qr", utm_campaign: "tea-cup" });
  assert.deepEqual(parseUtm(new URLSearchParams(`utm_source=${"a".repeat(101)}`)), {});
});

test("visitorKey is a stable daily hash and never the address", async () => {
  const request = new Request("https://emotalker.com/go/ref/TEACUP", { headers: { "CF-Connecting-IP": "203.0.113.9", "User-Agent": ANDROID } });
  const day = new Date("2026-12-24T10:00:00Z");
  const key = await visitorKey(request, day);
  assert.match(key, /^[0-9a-f]{64}$/);
  assert.equal(key, await visitorKey(request, new Date("2026-12-24T23:00:00Z")));
  assert.notEqual(key, await visitorKey(request, new Date("2026-12-25T00:00:00Z")));
  assert.ok(!key.includes("203.0.113.9"));
  assert.equal(await visitorKey(new Request("https://emotalker.com/")), null);
});

test("Play Store URL carries the encoded install referrer", () => {
  const url = new URL(playStoreUrl("io.bignext.emotalker", "A1B2C3D4E5"));
  assert.equal(url.searchParams.get("id"), "io.bignext.emotalker");
  const referrer = new URLSearchParams(url.searchParams.get("referrer"));
  assert.equal(referrer.get("utm_source"), "referral");
  assert.equal(referrer.get("utm_medium"), "app_invite");
  assert.equal(referrer.get("referral_code"), "A1B2C3D4E5");
  assert.equal(new URL(playStoreUrl("io.bignext.emotalker", null)).searchParams.get("referrer"), null);
  assert.deepEqual([...referrer.keys()], ["utm_source", "utm_medium", "referral_code"]);
});

test("Play Store URL carries campaign UTM tags with the code", () => {
  const url = new URL(playStoreUrl("io.bignext.emotalker", "TEACUP", {
    utm_source: "qr_code", utm_medium: "qr", utm_campaign: "tea-cup", utm_content: "batch-1",
  }));
  const referrer = new URLSearchParams(url.searchParams.get("referrer"));
  assert.equal(referrer.get("utm_source"), "qr_code");
  assert.equal(referrer.get("utm_medium"), "qr");
  assert.equal(referrer.get("utm_campaign"), "tea-cup");
  assert.equal(referrer.get("utm_content"), "batch-1");
  assert.equal(referrer.get("referral_code"), "TEACUP");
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
  const body = JSON.parse(calls[0].init.body);
  assert.equal(body.referral_code, "A1B2C3D4E5");
  assert.match(body.visitor_key, /^[0-9a-f]{64}$/);
  assert.ok(!calls[0].init.body.includes("203.0.113.9"));
});

test("campaign link forwards UTM tags to Play and to click tracking", async () => {
  const response = await open("/go/ref/teacup-2027?utm_source=qr_code&utm_medium=qr&utm_campaign=tea-cup&utm_content=chennai-1&utm_content2=x");
  const referrer = new URLSearchParams(new URL(response.headers.get("Location")).searchParams.get("referrer"));
  assert.equal(referrer.get("referral_code"), "TEACUP-2027");
  assert.equal(referrer.get("utm_content"), "chennai-1");
  const body = JSON.parse(calls[0].init.body);
  assert.deepEqual(
    { ...body, visitor_key: undefined },
    { referral_code: "TEACUP-2027", utm_source: "qr_code", utm_medium: "qr", utm_campaign: "tea-cup",
      utm_content: "chennai-1", visitor_key: undefined },
  );
});

test("without a client address no visitor key is sent", async () => {
  await open("/go/ref/A1B2C3D4E5", { ip: null });
  assert.equal(JSON.parse(calls[0].init.body).visitor_key, undefined);
});

test("invalid code goes to Play without a referrer and is not recorded", async () => {
  const response = await open("/go/ref/no");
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
