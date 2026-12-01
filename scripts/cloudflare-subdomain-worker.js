/**
 * Cloudflare Worker: Stay-on-Subdomain Proxy for AjayaDesign
 *
 * Serves:
 *   - web.ajayadesign.com       -> https://ajayadesign.com/web/*
 *   - ai.ajayadesign.com        -> https://ajayadesign.com/ai-automation/*
 *   - 3d-print.ajayadesign.com  -> https://ajayadesign.com/3D-print/*
 */

const ORIGIN = "https://ajayadesign.com";

const SUBDOMAINS = {
  "web.ajayadesign.com": { prefix: "/web" },
  "ai.ajayadesign.com": { prefix: "/ai-automation" },
  "3d-print.ajayadesign.com": { prefix: "/3D-print" },
};

const ROOT_ASSET_PREFIXES = ["/css/", "/js/", "/favicon"];
const ROOT_ASSET_EXACT = new Set([
  "/apple-touch-icon.png",
  "/site.webmanifest",
  "/og-image.png",
]);

const PILLAR_REWRITES = [
  { prefix: "/web", host: "web.ajayadesign.com" },
  { prefix: "/ai-automation", host: "ai.ajayadesign.com" },
  { prefix: "/3D-print", host: "3d-print.ajayadesign.com" },
];

function isRootAsset(pathname) {
  if (ROOT_ASSET_EXACT.has(pathname)) return true;
  return ROOT_ASSET_PREFIXES.some((p) => pathname.startsWith(p));
}

function hasNonHtmlExtension(pathname) {
  const lastSegment = pathname.split("/").pop() || "";
  if (!lastSegment.includes(".")) return false;
  return !lastSegment.toLowerCase().endsWith(".html");
}

function stripPrefix(pathname, prefix) {
  if (pathname === prefix) return "/";
  if (pathname.startsWith(prefix + "/")) {
    const rest = pathname.slice(prefix.length);
    return rest || "/";
  }
  return pathname || "/";
}

function rewriteHref(rawHref, currentHost) {
  if (!rawHref) return rawHref;
  const trimmed = rawHref.trim();
  if (
    trimmed.startsWith("#") ||
    trimmed.startsWith("mailto:") ||
    trimmed.startsWith("tel:") ||
    trimmed.startsWith("javascript:") ||
    trimmed.startsWith("http://") ||
    trimmed.startsWith("https://") ||
    trimmed.startsWith("//")
  ) {
    return rawHref;
  }

  if (!trimmed.startsWith("/")) {
    return rawHref;
  }

  if (trimmed === "/" || trimmed.startsWith("/?") || trimmed.startsWith("/#")) {
    return ORIGIN + trimmed;
  }

  for (const pillar of PILLAR_REWRITES) {
    if (trimmed === pillar.prefix) {
      return currentHost === pillar.host ? "/" : `https://${pillar.host}/`;
    }
    const nextChar = trimmed.charAt(pillar.prefix.length);
    if (
      trimmed.startsWith(pillar.prefix) &&
      (nextChar === "/" || nextChar === "?" || nextChar === "#")
    ) {
      let rest = trimmed.slice(pillar.prefix.length);
      if (!rest.startsWith("/")) {
        rest = "/" + rest;
      }
      return currentHost === pillar.host
        ? rest
        : `https://${pillar.host}${rest}`;
    }
  }

  return ORIGIN + trimmed;
}

function buildHeaders(sourceHeaders) {
  const headers = new Headers(sourceHeaders);
  headers.delete("content-length");
  headers.set("X-Served-By", "ajayadesign-subdomain-proxy");
  return headers;
}

export default {
  async fetch(request) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method Not Allowed", {
        status: 405,
        headers: { Allow: "GET, HEAD" },
      });
    }

    const url = new URL(request.url);
    const host = url.hostname.toLowerCase();
    const config = SUBDOMAINS[host];

    if (!config) {
      return fetch(request);
    }

    const { prefix } = config;
    const { pathname, search } = url;

    if (pathname === "/robots.txt") {
      return new Response(
        `User-agent: *\nAllow: /\nSitemap: ${ORIGIN}/sitemap.xml\n`,
        {
          status: 200,
          headers: {
            "content-type": "text/plain; charset=utf-8",
            "X-Served-By": "ajayadesign-subdomain-proxy",
          },
        }
      );
    }

    let usedPrefix = false;
    let targetPath;

    if (isRootAsset(pathname)) {
      targetPath = pathname;
    } else if (pathname === prefix || pathname.startsWith(prefix + "/")) {
      targetPath = pathname;
    } else {
      usedPrefix = true;
      targetPath = prefix + pathname;
    }

    const upstreamInit = {
      method: request.method,
      redirect: "manual",
      headers: {
        "User-Agent": request.headers.get("User-Agent") || "Cloudflare-Worker",
        Accept: request.headers.get("Accept") || "*/*",
      },
    };

    let response = await fetch(`${ORIGIN}${targetPath}${search}`, upstreamInit);

    // Handle 301/302/307/308 from GitHub Pages (e.g., trailing slash redirects)
    if (response.status >= 300 && response.status < 400) {
      const location = response.headers.get("Location");
      const headers = buildHeaders(response.headers);
      if (location) {
        try {
          const locUrl = new URL(location, ORIGIN);
          if (locUrl.origin === ORIGIN) {
            if (
              locUrl.pathname === prefix ||
              locUrl.pathname.startsWith(prefix + "/")
            ) {
              const rewrittenPath = stripPrefix(locUrl.pathname, prefix);
              headers.set(
                "Location",
                `https://${host}${rewrittenPath}${locUrl.search}${locUrl.hash}`
              );
            }
          }
        } catch {
          // Keep original Location if unparseable
        }
      }
      return new Response(null, { status: response.status, headers });
    }

    // 404 fallback when prefix was prepended
    if (response.status === 404 && usedPrefix) {
      if (hasNonHtmlExtension(pathname)) {
        const rootResp = await fetch(
          `${ORIGIN}${pathname}${search}`,
          upstreamInit
        );
        if (rootResp.ok) {
          const headers = buildHeaders(rootResp.headers);
          return new Response(rootResp.body, {
            status: rootResp.status,
            headers,
          });
        }
      }
      return Response.redirect(`${ORIGIN}${pathname}${search}`, 302);
    }

    const contentType = response.headers.get("content-type") || "";
    if (response.status === 200 && contentType.includes("text/html")) {
      const cleanPath = stripPrefix(pathname, prefix);
      const canonicalUrl = `https://${host}${cleanPath}`;
      const headers = buildHeaders(response.headers);

      const transformed = new HTMLRewriter()
        .on('link[rel="canonical"]', {
          element(el) {
            el.setAttribute("href", canonicalUrl);
          },
        })
        .on('meta[property="og:url"]', {
          element(el) {
            el.setAttribute("content", canonicalUrl);
          },
        })
        .on("a[href]", {
          element(el) {
            const href = el.getAttribute("href");
            const nextHref = rewriteHref(href, host);
            if (nextHref !== href) {
              el.setAttribute("href", nextHref);
            }
          },
        })
        .transform(response);

      return new Response(transformed.body, {
        status: response.status,
        headers,
      });
    }

    const headers = buildHeaders(response.headers);
    return new Response(response.body, {
      status: response.status,
      headers,
    });
  },
};
