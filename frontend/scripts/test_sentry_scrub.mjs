import assert from "node:assert/strict";
import {
  parseSampleRate,
  scrubSensitiveUrl,
  scrubSentryBreadcrumb,
  scrubSentryEvent,
} from "../src/utils/sentryScrub.mjs";

assert.equal(parseSampleRate("0.35", 0.1), 0.35);
assert.equal(parseSampleRate("4", 0.1), 1);
assert.equal(parseSampleRate("-1", 0.1), 0);
assert.equal(parseSampleRate("invalid", 0.1), 0.1);

const url1 = scrubSensitiveUrl(
  "https://tuempresainternacional.com/magic-merchant/secret_tok_99?token=qs_tok&page=1"
);
assert.ok(!url1.includes("secret_tok_99"));
assert.ok(!url1.includes("qs_tok"));
assert.ok(url1.includes("/magic-merchant/[REDACTED]"));
assert.ok(url1.includes("token=[REDACTED]"));
assert.ok(url1.includes("page=1"));

const url2 = scrubSensitiveUrl("/supplier-inventory/sup_secret_123");
assert.equal(url2, "/supplier-inventory/[REDACTED]");

const crumb = scrubSentryBreadcrumb({
  message: "GET with Bearer my_secret_jwt",
  data: {
    url: "https://tuempresainternacional.com/punto-de-entrega/pp_tok",
    authorization: "Bearer tok",
    ok: true,
  },
});
assert.ok(!crumb.message.includes("my_secret_jwt"));
assert.ok(!crumb.data.url.includes("pp_tok"));
assert.equal(crumb.data.authorization, "[REDACTED]");
assert.equal(crumb.data.ok, true);

const ev = scrubSentryEvent({
  request: {
    url: "https://api.tuempresainternacional.com/auth/reset-password?token=reset_abc",
    cookies: { refresh_token: "cookie_val" },
    headers: { Authorization: "Bearer header_jwt", "X-App": "tei" },
    data: { transaction_pin: "4321", note: "clean" },
  },
  user: {
    id: 91,
    email: "user@example.com",
    username: "alice",
    ip_address: "1.2.3.4",
  },
  exception: { values: [{ value: "Error with password=my_pw" }] },
});
assert.equal("cookies" in ev.request, false);
assert.ok(!ev.request.url.includes("reset_abc"));
assert.equal(ev.request.headers.Authorization, "[REDACTED]");
assert.equal(ev.request.headers["X-App"], "tei");
assert.equal(ev.request.data.transaction_pin, "[REDACTED]");
assert.deepEqual(ev.user, { id: "91" });
assert.ok(!ev.exception.values[0].value.includes("my_pw"));
console.log("FRONTEND_SENTRY_SCRUB_OK");
