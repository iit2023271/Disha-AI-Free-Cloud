// Pages Function. A fixed upstream, a production-origin check and a small allowlist.
const fail = (status, detail) =>
  Response.json({ detail }, { status, headers: { "Cache-Control": "no-store" } });
export async function onRequest({ request, env }) {
  const url = new URL(request.url);
  if (
    !/^https:\/\/[a-z0-9-]+\.onrender\.com$/.test(env.BACKEND_ORIGIN || "") ||
    !/^[A-Za-z0-9_-]{43,96}$/.test(env.DISHA_EDGE_SECRET || "") ||
    url.protocol !== "https:" ||
    url.origin !== env.DISHA_PUBLIC_ORIGIN
  )
    return fail(403, "deployment_unavailable");
  const post = request.method === "POST";
  if (!post && request.method !== "GET") return fail(405, "method_not_allowed");
  if (
    (post && request.headers.get("Origin") !== url.origin) ||
    (request.headers.has("Sec-Fetch-Site") &&
      !["same-origin", "none"].includes(request.headers.get("Sec-Fetch-Site")))
  )
    return fail(403, "origin_not_allowed");
  const care =
    /^\/api\/care\/(me|logout|members|invite|manage|library|draft|transition|audit|feedback|connection)$/.test(
      url.pathname,
    );
  const auth = /^\/api\/auth\/(begin|finish)$/.test(url.pathname);
  if (
    !care &&
    !auth &&
    !/^\/api\/patient\/[a-z][a-z0-9/-]*$/.test(url.pathname) &&
    url.pathname !== "/health/live"
  )
    return fail(404, "not_found");
  if (url.pathname.includes("//") || url.pathname.startsWith("/api/patient/provider"))
    return fail(404, "not_found");
  const h = new Headers({ "X-Disha-Edge": env.DISHA_EDGE_SECRET, Accept: "application/json" });
  if (post) h.set("Origin", url.origin);
  const session = (request.headers.get("Cookie") || "")
    .split(";")
    .map((x) => x.trim())
    .find((x) =>
      care
        ? /^disha_care_session=ds2_[a-zA-Z0-9_-]{43}$/.test(x)
        : !auth && /^disha_personal_session=dpt_[a-zA-Z0-9_-]{43}$/.test(x),
    );
  if (session) h.set("Cookie", session);
  for (const key of [
    "Content-Type",
    "X-Disha-View",
    "X-Disha-Session",
    "X-Disha-Version",
    "X-Disha-Language",
    "X-Disha-Clip-Consent",
  ])
    if (request.headers.has(key)) h.set(key, request.headers.get(key));
  const size = Number(request.headers.get("Content-Length"));
  if (size > 385000) return fail(413, "payload_too_large");
  try {
    const upstream = await fetch(env.BACKEND_ORIGIN + url.pathname + url.search, {
      method: request.method,
      headers: h,
      body: post ? request.body : undefined,
      redirect: "manual",
      cf: { cacheEverything: false, cacheTtl: 0 },
    });
    if (upstream.status >= 300 && upstream.status < 400) return fail(502, "unexpected_redirect");
    if (!upstream.headers.get("content-type")?.startsWith("application/json"))
      return fail(502, "service_unavailable");
    const headers = new Headers({
      "Cache-Control": "no-store",
      "Content-Type": "application/json",
      "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "no-referrer",
    });
    for (const k of ["Set-Cookie", "Retry-After", "X-Request-ID"])
      if (upstream.headers.has(k)) headers.set(k, upstream.headers.get(k));
    return new Response(upstream.body, { status: upstream.status, headers });
  } catch {
    return fail(503, "service_unavailable");
  }
}
