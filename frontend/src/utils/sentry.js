import * as Sentry from "@sentry/react";
import {
  parseSampleRate,
  scrubSensitiveText,
  scrubSensitiveUrl,
  scrubSensitiveValue,
  scrubSentryBreadcrumb,
  scrubSentryEvent,
} from "./sentryScrub.mjs";

const SENTRY_DSN = (import.meta.env.VITE_SENTRY_DSN || "").trim();
const SENTRY_ENV = (
  import.meta.env.VITE_SENTRY_ENVIRONMENT ||
  import.meta.env.MODE ||
  "production"
).trim();
const SENTRY_RELEASE = (import.meta.env.VITE_SENTRY_RELEASE || "").trim();
const SENTRY_TRACES_SAMPLE_RATE = parseSampleRate(
  import.meta.env.VITE_SENTRY_TRACES_SAMPLE_RATE,
  0.1
);

let sentryInitialized = false;

export function isFrontendSentryEnabled() {
  return sentryInitialized;
}

export function initFrontendSentry() {
  if (sentryInitialized) return true;
  if (!SENTRY_DSN) return false;

  Sentry.init({
    dsn: SENTRY_DSN,
    environment: SENTRY_ENV,
    ...(SENTRY_RELEASE ? { release: SENTRY_RELEASE } : {}),
    integrations: [Sentry.browserTracingIntegration()],
    tracesSampleRate: SENTRY_TRACES_SAMPLE_RATE,
    tracePropagationTargets: [
      /^https:\/\/api\.tuempresainternacional\.com/,
      /^https:\/\/mlm-backend[^/]*\.run\.app/,
      /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?/,
    ],
    sendDefaultPii: false,
    maxBreadcrumbs: 50,
    ignoreErrors: [
      /ResizeObserver loop/i,
      /Failed to fetch dynamically imported module/i,
      /Importing a module script failed/i,
      /Loading chunk/i,
      /ChunkLoadError/i,
      /Non-Error promise rejection captured/i,
      /AbortError/i,
    ],
    beforeSend: scrubSentryEvent,
    beforeBreadcrumb: scrubSentryBreadcrumb,
  });

  sentryInitialized = true;
  return true;
}

export function setSentryUser(user) {
  if (!sentryInitialized) return;
  if (!user || !user.id) {
    Sentry.setUser(null);
    return;
  }
  Sentry.setUser({ id: String(user.id) });
  if (user.role) {
    Sentry.setTag("user_role", String(user.role));
  }
}

export function clearSentryUser() {
  if (!sentryInitialized) return;
  Sentry.setUser(null);
  Sentry.setTag("user_role", "anonymous");
}

function decodeJwtPayload(token) {
  try {
    const parts = token.split(".");
    if (parts.length < 2) return null;
    let base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    while (base64.length % 4) {
      base64 += "=";
    }
    return JSON.parse(window.atob(base64));
  } catch (err) {
    return null;
  }
}

export function syncSentryUserFromStorage() {
  if (!sentryInitialized || typeof window === "undefined") return;
  const storedUserId = window.localStorage.getItem("userId");
  const token = window.localStorage.getItem("access_token");
  const payload = token ? decodeJwtPayload(token) : null;

  const userId = storedUserId || (payload && payload.user_id ? String(payload.user_id) : null);
  if (!userId) {
    clearSentryUser();
    return;
  }

  let role = "user";
  if (payload && payload.is_admin) {
    role = payload.admin_role || "admin";
  }
  setSentryUser({ id: userId, role });
}

export function captureFrontendException(error, { tags, extra, level } = {}) {
  if (!sentryInitialized || !error) return null;
  return Sentry.withScope((scope) => {
    if (level) {
      scope.setLevel(level);
    }
    if (tags && typeof tags === "object") {
      for (const [k, v] of Object.entries(tags)) {
        scope.setTag(k, scrubSensitiveValue(v));
      }
    }
    if (extra && typeof extra === "object") {
      for (const [k, v] of Object.entries(extra)) {
        scope.setExtra(k, scrubSensitiveValue(v));
      }
    }
    return Sentry.captureException(error);
  });
}

export function captureApiError(error) {
  if (!sentryInitialized || !error || error.code === "ERR_CANCELED") {
    return null;
  }
  const status = error?.response?.status;
  if (status && status < 500) {
    return null;
  }

  const method = (error?.config?.method || "GET").toUpperCase();
  const safeUrl = scrubSensitiveUrl(scrubSensitiveText(String(error?.config?.url || "")));

  if (!status) {
    Sentry.addBreadcrumb({
      category: "http",
      level: "warning",
      message: `Network error on ${method} ${safeUrl}`,
      data: { method, url: safeUrl },
    });
    return null;
  }

  const headers = error?.response?.headers || {};
  const requestId = headers["x-request-id"] || headers["X-Request-ID"] || null;

  return captureFrontendException(error, {
    tags: {
      component: "api_client",
      http_status: String(status),
      api_method: method,
      ...(requestId ? { request_id: String(requestId) } : {}),
    },
    extra: {
      api_url: safeUrl,
      request_id: requestId,
    },
  });
}
