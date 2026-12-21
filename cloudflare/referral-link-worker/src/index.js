// Referral share links: https://emotalker.com/go/ref/<CODE>
//
// Android visitors go to the Play Store with the code in the install
// referrer, which the app reads once after install. Everyone else goes to the
// website. The code is only format-checked here; the API decides whether it
// is valid when the new account signs up, so nothing in the link is trusted.
//
// Bound only to emotalker.com/go/ref/* so /app and other /go/* paths keep
// their existing handlers.

const CODE_RE = /^[A-Z0-9]{10}$/;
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

export function playStoreUrl(packageName, code) {
  const url = new URL("https://play.google.com/store/apps/details");
  url.searchParams.set("id", packageName);
  if (code) {
    const referrer = new URLSearchParams({
      utm_source: "referral",
      utm_medium: "app_invite",
      referral_code: code,
    }).toString();
    url.searchParams.set("referrer", referrer);
  }
  return url.toString();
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

async function recordClick(env, code) {
  try {
    const response = await fetch(new URL("/api/v1/referrals/link-opened", env.API_BASE_URL).toString(), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Referral-Worker-Secret": env.REFERRAL_WORKER_SECRET,
      },
      body: JSON.stringify({ referral_code: code }),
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
    const packageName = env.PLAY_PACKAGE || DEFAULT_PACKAGE;

    if (code && request.method === "GET" && env.API_BASE_URL && env.REFERRAL_WORKER_SECRET) {
      ctx.waitUntil(recordClick(env, code));
    }

    if (isAndroid(request.headers.get("User-Agent"))) {
      // An unknown or malformed code still installs the app, just unattributed.
      return redirect(playStoreUrl(packageName, code));
    }
    return redirect(env.FALLBACK_URL || DEFAULT_FALLBACK);
  },
};
