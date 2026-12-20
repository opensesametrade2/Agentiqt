"use strict";
// Turns a failed request into ONE honest sentence for the operator.
// Before this, the UI assumed every response was JSON and read every 401 as "session expired":
// a wrong password, a login rate limit, a provider outage and a dead session all looked alike.
// Nothing here echoes a raw response body: only fixed sentences, or short server-authored text.
(function (root) {
  const CODE = /^[a-z][a-z0-9_]{2,60}$/;                 // provider codes such as provider_http_503
  // Server-authored refusals ("kill switch engaged") are shown; anything that looks like a URL,
  // markup or a long token-like run is not, whatever endpoint it came from.
  const UNSAFE = /:\/\/|[<>{}]|[A-Za-z0-9_\-]{33,}/;
  const text = v => (typeof v === "string" && !UNSAFE.test(v) ? v.slice(0, 200) : "");
  const detailOf = body => (body && typeof body === "object" && !Array.isArray(body) ? text(body.detail) : "");
  function minutes(retryAfter) {
    const s = Number(retryAfter);
    return Number.isFinite(s) && s > 0 ? Math.max(1, Math.ceil(Math.min(s, 86400) / 60)) : 5;
  }
  function upstream(detail) {
    if (detail === "provider_http_429") return {kind: "upstream_rate_limited", message: "A data or broker provider is rate limiting AgentIQT. Try again shortly."};
    if (/_not_configured/.test(detail)) return {kind: "upstream_unavailable", message: "This integration is not configured on the server."};
    return {kind: "upstream_unavailable", message: "A data or broker provider is unavailable" + (CODE.test(detail) ? " (" + detail + ")" : "") + ". Try again shortly."};
  }
  // context: "login" for the sign-in form, "api" for every signed-in request.
  // status 0 = the request never got an answer. body = parsed JSON, or null when it was not JSON.
  function explain(context, status, body, retryAfter) {
    const detail = detailOf(body);
    if (!status) return {kind: "network", message: "Cannot reach AgentIQT. Check your connection and try again."};
    if (context === "login") {
      if (status === 401) return {kind: "wrong_credentials", message: "Incorrect email or password."};
      if (status === 429) { const m = minutes(retryAfter); return {kind: "rate_limited", message: "Too many sign-in attempts. Try again in about " + m + " minute" + (m === 1 ? "" : "s") + "."}; }
      if (status === 422) return {kind: "invalid_input", message: "Enter your email and password."};
      return {kind: "upstream_unavailable", message: "AgentIQT is temporarily unavailable. Try again shortly."};
    }
    if (status === 401) return {kind: "session_expired", message: "Your session expired. Sign in again.", signOut: true};
    if (status === 429) return {kind: "rate_limited", message: "Too many requests. Wait a moment and try again."};
    if (status === 503 && body !== null && detail) return upstream(detail);
    if (status >= 500 || body === null) return {kind: "upstream_unavailable", message: "AgentIQT is temporarily unavailable. Try again shortly."};
    if (status === 422) return {kind: "invalid_input", message: "The request was not valid. Check the values and try again."};
    return {kind: "rejected", message: detail || "Request rejected"};
  }
  root.AgentErrors = {explain};
})(typeof module !== "undefined" && module.exports ? module.exports : window);
