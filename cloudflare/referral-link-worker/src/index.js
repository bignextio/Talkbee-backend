// Referral share links: https://emotalker.com/go/ref/<CODE>
//
// <CODE> is a friend's ten-character code or a marketing campaign code
// (3-40 letters, digits, "-" or "_"). Campaign links also carry UTM tags,
// e.g. ?utm_source=qr_code&utm_medium=qr&utm_campaign=tea-cup&utm_content=batch-1.
//
// Android visitors go to the Play Store with the code and the UTM tags in the
// install referrer, which the app reads once after install. Everyone else goes
// to the website. The code is only format-checked here; the API decides
// whether it is valid when the new account signs up, so nothing in the link
// is trusted.
//
// Bound only to emotalker.com/go/ref/* so /app and other /go/* paths keep
// their existing handlers.

const CODE_RE = /^[A-Z0-9][A-Z0-9_-]{2,39}$/;
const UTM_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;
const UTM_KEYS = ["utm_source", "utm_medium", "utm_campaign", "utm_content"];
const DEFAULT_PACKAGE = "io.bignext.emotalker";
const DEFAULT_FALLBACK = "https://emotalker.com/";

export function parseCode(pathname) {
  const match = /^\/go\/ref\/([^/]+)\/?$/.exec(pathname);
  if (!match) return null;
  let raw;
  try {
    raw = decodeURIComponent(match[1]);
  } catch {
    return null;
  }
  const code = raw.trim().toUpperCase();
  return CODE_RE.test(code) ? code : null;
}

export function isAndroid(userAgent) {
  return /android/i.test(userAgent || "");
}

/** Well-formed UTM tags from the link; anything else is dropped. */
export function parseUtm(searchParams) {
  const utm = {};
  for (const key of UTM_KEYS) {
    const value = (searchParams.get(key) || "").trim();
    if (UTM_RE.test(value)) utm[key] = value;
  }
  return utm;
}

export function playStoreUrl(packageName, code, utm = {}) {
  const url = new URL("https://play.google.com/store/apps/details");
  url.searchParams.set("id", packageName);
  if (code) {
    // Friends' links have no tags and keep the original referrer exactly.
    const referrer = new URLSearchParams({
      utm_source: utm.utm_source || "referral",
      utm_medium: utm.utm_medium || "app_invite",
    });
    if (utm.utm_campaign) referrer.set("utm_campaign", utm.utm_campaign);
    if (utm.utm_content) referrer.set("utm_content", utm.utm_content);
    referrer.set("referral_code", code);
    url.searchParams.set("referrer", referrer.toString());
  }
  return url.toString();
}

/**
 * A per-visitor, per-day key for estimating unique clicks. A SHA-256 of the
 * network address, browser and UTC day: the raw address never leaves the
 * Worker, and the API hashes the key again with its own secret.
 */
export async function visitorKey(request, now = new Date()) {
  const ip = request.headers.get("CF-Connecting-IP") || "";
  if (!ip) return null;
  const day = now.toISOString().slice(0, 10);
  const data = new TextEncoder().encode(`${ip}|${request.headers.get("User-Agent") || ""}|${day}`);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

// In-app browsers name their app in the User-Agent.
const IN_APP = [
  [/Instagram/i, "instagram"],
  [/FBAN|FBAV|FB_IAB|FBIOS|Messenger/i, "facebook"],
  [/WhatsApp/i, "whatsapp"],
  [/Telegram/i, "telegram"],
  [/LinkedInApp/i, "linkedin"],
  [/Snapchat/i, "snapchat"],
  [/Twitter/i, "x"],
];

// Android apps that open links in the browser show as android-app://<package>.
const APP_PACKAGES = {
  "com.whatsapp": "whatsapp",
  "com.whatsapp.w4b": "whatsapp",
  "com.instagram.android": "instagram",
  "com.facebook.katana": "facebook",
  "com.facebook.orca": "facebook",
  "com.facebook.lite": "facebook",
  "org.telegram.messenger": "telegram",
  "com.twitter.android": "x",
  "com.linkedin.android": "linkedin",
  "com.snapchat.android": "snapchat",
  "com.google.android.youtube": "youtube",
  "com.google.android.gm": "email",
  "com.google.android.googlequicksearchbox": "google",
};

// Referring websites, matched on the host and its parent domains.
const SITES = {
  "instagram.com": "instagram",
  "facebook.com": "facebook",
  "fb.com": "facebook",
  "messenger.com": "facebook",
  "whatsapp.com": "whatsapp",
  "t.me": "telegram",
  "telegram.org": "telegram",
  "t.co": "x",
  "x.com": "x",
  "twitter.com": "x",
  "linkedin.com": "linkedin",
  "lnkd.in": "linkedin",
  "snapchat.com": "snapchat",
  "youtube.com": "youtube",
  "youtu.be": "youtube",
  "mail.google.com": "email",
  "outlook.live.com": "email",
  "mail.yahoo.com": "email",
};

function siteSource(host) {
  const parts = host.split(".");
  for (let i = 0; i < parts.length - 1; i += 1) {
    const domain = parts.slice(i).join(".");
    if (SITES[domain]) return SITES[domain];
  }
  if (/(^|\.)google\.[a-z.]+$/.test(host)) return "google";
  return null;
}

/**
 * Where a click came from: the in-app browser, the app that opened the
 * browser, or the referring website. "direct" when nothing says (typed,
 * scanned QR code, or an app that hides it); UTM tags still tell those apart.
 */
export function clickSource(userAgent, referer, ownHost = "emotalker.com") {
  for (const [pattern, source] of IN_APP) {
    if (pattern.test(userAgent || "")) return { click_source: source };
  }
  let url;
  try {
    url = new URL(referer || "");
  } catch {
    return { click_source: "direct" };
  }
  if (url.protocol === "android-app:") {
    const app = APP_PACKAGES[url.hostname.toLowerCase()];
    return { click_source: app || "other_app" };
  }
  if (url.protocol !== "https:" && url.protocol !== "http:") return { click_source: "direct" };
  const host = url.hostname.toLowerCase().replace(/^www\./, "");
  if (host === ownHost || host.endsWith(`.${ownHost}`)) return { click_source: "direct" };
  const source = siteSource(host);
  return source ? { click_source: source, referrer_host: host } : { click_source: "other_website", referrer_host: host };
}

export function deviceOf(userAgent) {
  const ua = userAgent || "";
  if (/android/i.test(ua)) return "android";
  if (/iphone|ipad|ipod/i.test(ua)) return "ios";
  if (/windows|macintosh|linux|cros/i.test(ua)) return "desktop";
  return "other";
}

/** Cloudflare's approximate location of the visitor; nothing more precise. */
export function approxLocation(cf) {
  const place = {};
  if (!cf) return place;
  if (typeof cf.country === "string" && /^[A-Z]{2}$/.test(cf.country) && cf.country !== "XX" && cf.country !== "T1") {
    place.country = cf.country;
  }
  if (typeof cf.region === "string" && cf.region.trim()) place.region = cf.region.trim().slice(0, 80);
  if (typeof cf.city === "string" && cf.city.trim()) place.city = cf.city.trim().slice(0, 80);
  return place;
}

/** Source, device and location of a click, sent with it to the API. */
export function clickContext(request) {
  const userAgent = request.headers.get("User-Agent");
  return {
    ...clickSource(userAgent, request.headers.get("Referer")),
    device: deviceOf(userAgent),
    ...approxLocation(request.cf),
  };
}

function redirect(location) {
  return new Response(null, {
    status: 302,
    headers: {
      Location: location,
      // Every open is a separate click; never let a cache answer for us.
      "Cache-Control": "no-store",
      "Referrer-Policy": "no-referrer",
      "X-Robots-Tag": "noindex",
    },
  });
}

async function recordClick(env, request, code, utm) {
  try {
    const body = { referral_code: code, ...utm, ...clickContext(request) };
    const visitor = await visitorKey(request);
    if (visitor) body.visitor_key = visitor;
    const response = await fetch(new URL("/api/v1/referrals/link-opened", env.API_BASE_URL).toString(), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Referral-Worker-Secret": env.REFERRAL_WORKER_SECRET,
      },
      body: JSON.stringify(body),
    });
    if (!response.ok) console.warn(`link-opened returned ${response.status}`);
  } catch (error) {
    // Click tracking must never delay or break the redirect.
    console.warn(`link-opened failed: ${error && error.name}`);
  }
}

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method Not Allowed", { status: 405, headers: { Allow: "GET, HEAD" } });
    }
    const url = new URL(request.url);
    const code = parseCode(url.pathname);
    const utm = code ? parseUtm(url.searchParams) : {};
    const packageName = env.PLAY_PACKAGE || DEFAULT_PACKAGE;

    if (code && request.method === "GET" && env.API_BASE_URL && env.REFERRAL_WORKER_SECRET) {
      ctx.waitUntil(recordClick(env, request, code, utm));
    }

    if (isAndroid(request.headers.get("User-Agent"))) {
      // An unknown or malformed code still installs the app, just unattributed.
      return redirect(playStoreUrl(packageName, code, utm));
    }
    return redirect(env.FALLBACK_URL || DEFAULT_FALLBACK);
  },
};
