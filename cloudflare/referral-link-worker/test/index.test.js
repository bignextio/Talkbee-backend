import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import worker, {
  approxLocation, clickSource, deviceOf, isAndroid, parseCode, parseUtm, playStoreUrl, visitorKey,
} from "../src/index.js";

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

async function open(path, { ua = ANDROID, method = "GET", env = ENV, ip = "203.0.113.9", referer, cf } = {}) {
  const headers = { "User-Agent": ua };
  if (ip) headers["CF-Connecting-IP"] = ip;
  if (referer) headers.Referer = referer;
  const request = new Request(`https://emotalker.com${path}`, { method, headers });
  // Cloudflare adds request.cf at the edge.
  if (cf) Object.defineProperty(request, "cf", { value: cf });
  const response = await worker.fetch(request, env, ctx);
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
      utm_content: "chennai-1", visitor_key: undefined, click_source: "direct", device: "android" },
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

const INSTAGRAM = `${IPHONE} Instagram 312.0.0.0 (iPhone15,2; iOS 17_0; en_IN)`;
const FACEBOOK = `${ANDROID} [FB_IAB/FB4A;FBAV/450.0.0.0;]`;

test("clickSource reads the in-app browser first", () => {
  assert.deepEqual(clickSource(INSTAGRAM, "https://www.google.com/"), { click_source: "instagram" });
  assert.deepEqual(clickSource(FACEBOOK, null), { click_source: "facebook" });
  assert.deepEqual(clickSource(`${ANDROID} WhatsApp/2.24`, null), { click_source: "whatsapp" });
});

test("clickSource reads the app that opened the browser on Android", () => {
  assert.deepEqual(clickSource(ANDROID, "android-app://com.whatsapp/"), { click_source: "whatsapp" });
  assert.deepEqual(clickSource(ANDROID, "android-app://org.telegram.messenger"), { click_source: "telegram" });
  assert.deepEqual(clickSource(ANDROID, "android-app://com.google.android.gm/"), { click_source: "email" });
  assert.deepEqual(clickSource(ANDROID, "android-app://com.example.notes/"), { click_source: "other_app" });
});

test("clickSource reads the referring website, host only", () => {
  assert.deepEqual(clickSource(ANDROID, "https://l.instagram.com/?u=x"), { click_source: "instagram", referrer_host: "l.instagram.com" });
  assert.deepEqual(clickSource(ANDROID, "https://lm.facebook.com/l.php?u=secret"), { click_source: "facebook", referrer_host: "lm.facebook.com" });
  assert.deepEqual(clickSource(ANDROID, "https://t.co/abc"), { click_source: "x", referrer_host: "t.co" });
  assert.deepEqual(clickSource(ANDROID, "https://www.google.co.in/search?q=a"), { click_source: "google", referrer_host: "google.co.in" });
  assert.deepEqual(clickSource(ANDROID, "https://m.youtube.com/watch?v=1"), { click_source: "youtube", referrer_host: "m.youtube.com" });
  assert.deepEqual(clickSource(ANDROID, "https://www.teablog.in/post/1?ref=me"), { click_source: "other_website", referrer_host: "teablog.in" });
  assert.deepEqual(clickSource(ANDROID, "https://emotalker.com/"), { click_source: "direct" });
  assert.deepEqual(clickSource(ANDROID, null), { click_source: "direct" });
  assert.deepEqual(clickSource(ANDROID, "not a url"), { click_source: "direct" });
  // Not a lookalike domain.
  assert.equal(clickSource(ANDROID, "https://notinstagram.com/").click_source, "other_website");
});

test("deviceOf", () => {
  assert.equal(deviceOf(ANDROID), "android");
  assert.equal(deviceOf(IPHONE), "ios");
  assert.equal(deviceOf("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120"), "desktop");
  assert.equal(deviceOf(null), "other");
});

test("approxLocation keeps only Cloudflare's country, region and city", () => {
  assert.deepEqual(
    approxLocation({ country: "IN", region: "Tamil Nadu", city: "Chennai", latitude: "13.08", longitude: "80.27", postalCode: "600001" }),
    { country: "IN", region: "Tamil Nadu", city: "Chennai" },
  );
  assert.deepEqual(approxLocation({ country: "XX" }), {});
  assert.deepEqual(approxLocation({ country: "T1", city: " " }), {});
  assert.deepEqual(approxLocation(undefined), {});
});

test("a click is sent with its source, device and location", async () => {
  await open("/go/ref/teacup-2027?utm_source=instagram", {
    ua: INSTAGRAM, cf: { country: "IN", region: "Kerala", city: "Kochi", latitude: "9.9" },
  });
  const body = JSON.parse(calls[0].init.body);
  assert.equal(body.click_source, "instagram");
  assert.equal(body.device, "ios");
  assert.equal(body.country, "IN");
  assert.equal(body.region, "Kerala");
  assert.equal(body.city, "Kochi");
  assert.equal(body.latitude, undefined);
  assert.ok(!calls[0].init.body.includes("203.0.113.9"));
});

test("a referring page is sent as its host only", async () => {
  await open("/go/ref/TEACUP", { referer: "https://lm.facebook.com/l.php?u=https%3A%2F%2Fsecret" });
  const body = JSON.parse(calls[0].init.body);
  assert.equal(body.click_source, "facebook");
  assert.equal(body.referrer_host, "lm.facebook.com");
  assert.ok(!calls[0].init.body.includes("secret"));
});
