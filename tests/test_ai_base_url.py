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
        """finish_reason=length means the analysis was cut off: not usable."""
        with patch.dict("os.environ", {
            "OPENAI_API_KEY": "k", "OPENAI_MODEL": "deepseek-flash",
            "OPENAI_BASE_URL": "https://api.deepseek.com",
        }, clear=False):
            def fake(*a, **kw):
                return {"choices": [{"finish_reason": "length", "message": {"content": "half an ans"}}]}

            with patch.object(providers, "request", fake):
                with self.assertRaises(providers.ProviderError) as cm:
                    providers._analysis("flow", self._evidence())
        self.assertIn("incomplete", str(cm.exception))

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
