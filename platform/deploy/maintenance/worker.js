// Only the trusted deployment controller replaces these three JSON literals.
const owner = "__MAINTENANCE_OWNER__";
const page = "__MAINTENANCE_HTML__";
const style = "__MAINTENANCE_STYLE__";

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const headers = request.headers;
    if (url.origin === "https://old-sparky.com" &&
        request.cf && !request.cf.worker &&
        !headers.has("CF-Worker") && !headers.has("CF-EW-Via") &&
        [env.QA_IPV4, env.QA_IPV6].some(address =>
          typeof address === "string" && address && headers.get("CF-Connecting-IP") === address)) {
      return fetch(request);
    }

    const api = url.pathname === "/api" || url.pathname.startsWith("/api/");
    const body = api ? '{"status":"maintenance"}' : page;
    return new Response(request.method === "HEAD" ? null : body, {
      status: 503,
      headers: {
        "Content-Type": (api ? "application/json" : "text/html") + "; charset=utf-8",
        "Content-Language": "ru",
        "Content-Security-Policy": "default-src 'none'; style-src 'sha256-" + style +
          "'; img-src data:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        "Cache-Control": "no-store, no-transform",
        "Cloudflare-CDN-Cache-Control": "no-store",
        "Retry-After": "60",
        "X-Content-Type-Options": "nosniff",
        "X-Old-Sparky-Maintenance": owner,
        "X-Robots-Tag": "noindex, nofollow",
      },
    });
  },
};
