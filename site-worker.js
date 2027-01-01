// The introduction site's Worker (wrangler.toml). It only moves the site to its new domain:
// requests to the old host get a 301 to the same path and query on the new host, and everything
// else is served from the static assets in site/ (including site/_redirects and site/_headers).
const CANONICAL_HOST = "sounding.storydrift.dev";
const OLD_HOSTS = new Set(["sounding.pathvector.dev"]);

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (OLD_HOSTS.has(url.hostname)) {
      url.protocol = "https:";
      url.hostname = CANONICAL_HOST;
      url.port = "";
      return new Response(null, {
        status: 301,
        headers: { Location: url.toString(), "Cache-Control": "public, max-age=86400" },
      });
    }
    return env.ASSETS.fetch(request);
  },
};
