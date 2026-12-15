// Pure Sentry scrubbing and configuration helpers (environment-agnostic).

const SENSITIVE_KEY_RE =
  /^(?:authorization|cookie|set-cookie|password|passwd|pwd|pin|transaction_pin|second_password|secret|token|access_token|refresh_token|reset_token|api[_-]?key|x-cron-secret|x-tasks-secret|signature|dsn)$/i;

const BEARER_RE = /(Bearer\s+)[A-Za-z0-9\-._~+/]+=*/gi;
const URL_CREDS_RE = /([a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^:/@\s]+:)([^@\s]+)(@)/g;
const KV_SECRET_RE =
  /((?:password|passwd|pwd|secret|token|access_token|refresh_token|reset_token|pin|transaction_pin|second_password|api[_-]?key|authorization)['"]?\s*[=:]\s*['"]?)([^'",\s;&}]+)/gi;

const TOKEN_PATH_RE =
  /(\/(?:magic-merchant|supplier-inventory|punto-de-entrega)\/)([^/?#]+)/gi;
const SENSITIVE_QUERY_RE =
  /([?&])(token|access_token|refresh_token|reset_token|secret|password|pin|signature|api[_-]?key)=([^&#]*)/gi;

export function parseSampleRate(raw, fallback = 0.1) {
  if (raw === undefined || raw === null) return fallback;
  const trimmed = String(raw).trim();
  if (!trimmed) return fallback;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) return fallback;
  return Math.max(0, Math.min(1, parsed));
}

export function scrubSensitiveText(text) {
  if (typeof text !== "string" || !text) return text;
  let redacted = text.replace(URL_CREDS_RE, "$1******$3");
  redacted = redacted.replace(BEARER_RE, "$1[REDACTED]");
  redacted = redacted.replace(KV_SECRET_RE, "$1[REDACTED]");
  return redacted;
}

export function scrubSensitiveUrl(url) {
  if (typeof url !== "string" || !url) return url;
  let cleaned = url.replace(TOKEN_PATH_RE, "$1[REDACTED]");
  cleaned = cleaned.replace(SENSITIVE_QUERY_RE, "$1$2=[REDACTED]");
  return scrubSensitiveText(cleaned);
}

export function scrubSensitiveValue(value, depth = 0) {
  if (depth > 6) return "[TRUNCATED]";
  if (typeof value === "string") return scrubSensitiveText(value);
  if (
    value === null ||
    value === undefined ||
    typeof value === "number" ||
    typeof value === "boolean"
  ) {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => scrubSensitiveValue(item, depth + 1));
  }
  if (typeof value === "object") {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      if (SENSITIVE_KEY_RE.test(k)) {
        out[k] = "[REDACTED]";
      } else if (k.toLowerCase() === "email" && typeof v === "string") {
        out[k] = "***";
      } else {
        out[k] = scrubSensitiveValue(v, depth + 1);
      }
    }
    return out;
  }
  return scrubSensitiveText(String(value));
}

export function scrubSentryBreadcrumb(crumb) {
  if (!crumb || typeof crumb !== "object") return crumb;
  const copy = { ...crumb };
  if (typeof copy.message === "string") {
    copy.message = scrubSensitiveText(copy.message);
  }
  if (copy.data && typeof copy.data === "object") {
    const cleanData = scrubSensitiveValue(copy.data);
    if (typeof cleanData.url === "string") {
      cleanData.url = scrubSensitiveUrl(cleanData.url);
    }
    if (typeof cleanData.from === "string") {
      cleanData.from = scrubSensitiveUrl(cleanData.from);
    }
    if (typeof cleanData.to === "string") {
      cleanData.to = scrubSensitiveUrl(cleanData.to);
    }
    copy.data = cleanData;
  }
  return copy;
}

export function scrubSentryEvent(event) {
  if (!event || typeof event !== "object") return event;
  const clean = { ...event };

  if (clean.request && typeof clean.request === "object") {
    const req = { ...clean.request };
    delete req.cookies;
    if (typeof req.url === "string") {
      req.url = scrubSensitiveUrl(req.url);
    }
    if ("headers" in req) {
      req.headers = scrubSensitiveValue(req.headers);
    }
    if ("query_string" in req) {
      req.query_string = scrubSensitiveValue(req.query_string);
    }
    if ("data" in req) {
      req.data = scrubSensitiveValue(req.data);
    }
    clean.request = req;
  }

  if (clean.user && typeof clean.user === "object") {
    if (clean.user.id !== undefined && clean.user.id !== null && clean.user.id !== "") {
      clean.user = { id: String(clean.user.id) };
    } else {
      delete clean.user;
    }
  }

  if (typeof clean.message === "string") {
    clean.message = scrubSensitiveText(clean.message);
  }

  if (clean.exception && Array.isArray(clean.exception.values)) {
    clean.exception = {
      ...clean.exception,
      values: clean.exception.values.map((item) => {
        if (!item || typeof item !== "object") return item;
        return typeof item.value === "string"
          ? { ...item, value: scrubSensitiveText(item.value) }
          : item;
      }),
    };
  }

  for (const section of ["extra", "contexts", "tags"]) {
    if (clean[section] !== undefined && clean[section] !== null) {
      clean[section] = scrubSensitiveValue(clean[section]);
    }
  }

  if (Array.isArray(clean.breadcrumbs)) {
    clean.breadcrumbs = clean.breadcrumbs.map((b) => scrubSentryBreadcrumb(b));
  } else if (
    clean.breadcrumbs &&
    typeof clean.breadcrumbs === "object" &&
    Array.isArray(clean.breadcrumbs.values)
  ) {
    clean.breadcrumbs = {
      ...clean.breadcrumbs,
      values: clean.breadcrumbs.values.map((b) => scrubSentryBreadcrumb(b)),
    };
  }

  return clean;
}
