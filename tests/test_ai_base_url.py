import json
import unittest
from unittest.mock import patch

from agentiqt import providers


class AiBaseUrlTest(unittest.TestCase):
    """OPENAI_BASE_URL must select the endpoint and the response shape.

    Before this, providers._analysis() hardcoded https://api.openai.com and the
    Responses API, so a compatible provider could not serve the agents even with
    a working key: AgentIQT's four AI agents stayed down while OPENAI_API_KEY was
    set and verified (HTTP 200 against DeepSeek /chat/completions).
    """

    def _evidence(self):
        return {"symbol": "AAPL", "facts": ["closed at 337.76"]}

    def test_default_base_is_openai_responses_api(self):
        """With OPENAI_BASE_URL unset, behaviour is unchanged: Responses API."""
        with patch.dict("os.environ", {"OPENAI_API_KEY": "k", "OPENAI_MODEL": "gpt-x"}, clear=False):
            import os
            os.environ.pop("OPENAI_BASE_URL", None)
            self.assertEqual(providers.ai_base(), "https://api.openai.com")
            self.assertTrue(providers.ai_uses_responses_api())

            seen = {}

            def fake(base, path, params=None, headers=None, body=None, method=None, timeout=20):
                seen["base"], seen["path"], seen["body"] = base, path, body
                return {"status": "completed", "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": "observed only"}]}]}

            with patch.object(providers, "request", fake):
                out = providers._analysis("flow", self._evidence())

        self.assertEqual(out, "observed only")
        self.assertEqual(seen["base"], "https://api.openai.com")
        self.assertEqual(seen["path"], "/v1/responses")
        self.assertIn("instructions", seen["body"])

    def test_custom_base_uses_chat_completions(self):
        """A non-OpenAI base must call /v1/chat/completions and parse choices[]."""
        with patch.dict("os.environ", {
            "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
            "OPENAI_BASE_URL": "https://api.deepseek.com",
        }, clear=False):
            self.assertEqual(providers.ai_base(), "https://api.deepseek.com")
            self.assertFalse(providers.ai_uses_responses_api())

            seen = {}

            def fake(base, path, params=None, headers=None, body=None, method=None, timeout=20):
                seen["base"], seen["path"], seen["body"] = base, path, body
                return {"choices": [{"finish_reason": "stop",
                                     "message": {"role": "assistant", "content": "evidence has gaps"}}]}

            with patch.object(providers, "request", fake):
                out = providers._analysis("advisory", self._evidence())

        self.assertEqual(out, "evidence has gaps")
        self.assertEqual(seen["base"], "https://api.deepseek.com")
        self.assertEqual(seen["path"], "/v1/chat/completions")
        # The prompt must survive as the system message, and the agents must never
        # lose their guardrail text when the transport changes.
        msgs = seen["body"]["messages"]
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("You cannot authorize orders", msgs[0]["content"])
        self.assertEqual(json.loads(msgs[1]["content"]), self._evidence())

    def test_trailing_slash_is_stripped(self):
        with patch.dict("os.environ", {"OPENAI_BASE_URL": "https://api.deepseek.com/"}, clear=False):
            self.assertEqual(providers.ai_base(), "https://api.deepseek.com")

    def test_reasoning_budget_is_large_enough(self):
        """deepseek-flash spends budget on hidden reasoning tokens before any text.

        A real call with max_tokens=8 returned an empty string and 7 reasoning
        tokens, so a small budget silently yields no analysis at all.
        """
        with patch.dict("os.environ", {
            "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
            "OPENAI_BASE_URL": "https://api.deepseek.com",
        }, clear=False):
            seen = {}

            def fake(base, path, params=None, headers=None, body=None, method=None, timeout=20):
                seen["body"] = body
                return {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}

            with patch.object(providers, "request", fake):
                providers._analysis("flow", self._evidence())

        self.assertGreaterEqual(seen["body"]["max_tokens"], 1000)

    def test_truncated_chat_answer_is_rejected(self):
        """finish_reason=length with partial text is cut off: fail closed, named."""
        with patch.dict("os.environ", {
            "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
            "OPENAI_BASE_URL": "https://api.deepseek.com",
        }, clear=False):
            def fake(*a, **kw):
                return {"choices": [{"finish_reason": "length", "message": {"content": "half an ans"}}]}

            with patch.object(providers, "request", fake):
                with self.assertRaises(providers.ProviderError) as cm:
                    providers._analysis("flow", self._evidence())
        self.assertEqual(str(cm.exception), "ai_response_truncated")

    def test_reasoning_only_exhaustion_is_named(self):
        """deepseek-flash can burn the whole budget on hidden reasoning and return
        content="" + finish_reason=length (seen live 26 Dec 2026, all 1200 tokens
        were reasoning tokens). That failure must be distinguishable from a mere
        truncation so the ledger/UI can tell them apart."""
        with patch.dict("os.environ", {
            "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
            "OPENAI_BASE_URL": "https://api.deepseek.com",
        }, clear=False):
            def fake(*a, **kw):
                return {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}

            with patch.object(providers, "request", fake):
                with self.assertRaises(providers.ProviderError) as cm:
                    providers._analysis("flow", self._evidence())
        self.assertEqual(str(cm.exception), "ai_response_empty_reasoning_only")

    def test_extra_body_is_merged_into_the_request(self):
        """OPENAI_EXTRA_BODY adds provider knobs (e.g. DeepSeek thinking off)."""
        with patch.dict("os.environ", {
            "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
            "OPENAI_BASE_URL": "https://api.deepseek.com",
            "OPENAI_EXTRA_BODY": '{"thinking":{"type":"disabled"}}',
        }, clear=False):
            seen = {}

            def fake(base, path, params=None, headers=None, body=None, method=None, timeout=20):
                seen["body"] = body
                return {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}

            with patch.object(providers, "request", fake):
                providers._analysis("flow", self._evidence())

        self.assertEqual(seen["body"]["thinking"], {"type": "disabled"})
        # The merge must never replace the fixed request fields.
        self.assertEqual(seen["body"]["model"], "deepseek-flash")
        self.assertEqual(seen["body"]["messages"][0]["role"], "system")

    def test_extra_body_cannot_override_fixed_fields(self):
        with patch.dict("os.environ", {
            "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
            "OPENAI_BASE_URL": "https://api.deepseek.com",
            "OPENAI_EXTRA_BODY": '{"model":"evil","max_tokens":1}',
        }, clear=False):
            seen = {}

            def fake(base, path, params=None, headers=None, body=None, method=None, timeout=20):
                seen["body"] = body
                return {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}

            with patch.object(providers, "request", fake):
                providers._analysis("flow", self._evidence())

        self.assertEqual(seen["body"]["model"], "deepseek-flash")
        self.assertEqual(seen["body"]["max_tokens"], providers.ai_max_tokens())

    def test_invalid_extra_body_is_ignored(self):
        for raw in ("{not json", '["a","list"]', '"just a string"'):
            with patch.dict("os.environ", {
                "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
                "OPENAI_BASE_URL": "https://api.deepseek.com",
                "OPENAI_EXTRA_BODY": raw,
            }, clear=False):
                def fake(base, path, params=None, headers=None, body=None, method=None, timeout=20):
                    self.assertNotIn("thinking", body)
                    return {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}

                with patch.object(providers, "request", fake):
                    out = providers._analysis("flow", self._evidence())
            self.assertEqual(out, "ok")

    def test_max_tokens_env_default_and_clamp(self):
        import os
        cases = [
            (None, 4000),       # unset -> default
            ("8000", 8000),     # sane value respected
            ("8", 4000),        # below clamp -> default (8 reproduced the empty answer)
            ("999999", 4000),   # absurd -> default
            ("abc", 4000),      # junk -> default
        ]
        for raw, want in cases:
            with patch.dict("os.environ", {}, clear=False):
                if raw is None:
                    os.environ.pop("AI_MAX_TOKENS", None)
                else:
                    os.environ["AI_MAX_TOKENS"] = raw
                self.assertEqual(providers.ai_max_tokens(), want, msg=f"AI_MAX_TOKENS={raw!r}")
            os.environ.pop("AI_MAX_TOKENS", None)

    def test_max_tokens_env_reaches_the_request(self):
        with patch.dict("os.environ", {
            "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
            "OPENAI_BASE_URL": "https://api.deepseek.com",
            "AI_MAX_TOKENS": "6000",
        }, clear=False):
            seen = {}

            def fake(base, path, params=None, headers=None, body=None, method=None, timeout=20):
                seen["body"] = body
                return {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}

            with patch.object(providers, "request", fake):
                providers._analysis("flow", self._evidence())

        self.assertEqual(seen["body"]["max_tokens"], 6000)

    def test_empty_chat_answer_is_rejected(self):
        """An empty content string must not pass as an analysis."""
        with patch.dict("os.environ", {
            "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
            "OPENAI_BASE_URL": "https://api.deepseek.com",
        }, clear=False):
            def fake(*a, **kw):
                return {"choices": [{"finish_reason": "stop", "message": {"content": "   "}}]}

            with patch.object(providers, "request", fake):
                with self.assertRaises(providers.ProviderError):
                    providers._analysis("flow", self._evidence())

    def test_missing_key_still_refuses(self):
        """Guard must stay: no key or no model = no paid call attempted."""
        import os
        with patch.dict("os.environ", {"OPENAI_BASE_URL": "https://api.deepseek.com"}, clear=False):
            os.environ.pop("OPENAI_API_KEY", None)
            os.environ.pop("OPENAI_MODEL", None)

            def boom(*a, **kw):
                raise AssertionError("request() must not be called without credentials")

            with patch.object(providers, "request", boom):
                with self.assertRaises(providers.ProviderError) as cm:
                    providers._analysis("flow", self._evidence())
        self.assertIn("ai_not_configured", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
