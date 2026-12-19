"""Regression test for the Discord/Cloudflare 403 "error code: 1010" failure.

urllib sends no User-Agent by default. Discord's edge rejects such requests with
HTTP 403, which reads like a dead webhook in the logs but is really a missing
header, so every outbound provider call must carry an explicit UA.
"""
import agentiqt.providers as providers


def test_request_sends_a_user_agent(monkeypatch):
    captured = {}

    class FakeResponse:
        status = 200

        def read(self, *_a):
            return b'{"id": "1"}'

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def fake_open(req, timeout=None):
        captured["headers"] = dict(req.headers)
        return FakeResponse()

    monkeypatch.setattr(providers.OPENER, "open", fake_open)
    providers.request("https://discord.com", "/api/webhooks/1/x", body={"content": "hi"}, method="POST")

    # urllib title-cases header names.
    ua = captured["headers"].get("User-agent") or captured["headers"].get("User-Agent")
    assert ua, "no User-Agent sent: Discord answers 403 'error code: 1010'"
    assert "AgentIQT" in ua


def test_caller_can_override_the_user_agent(monkeypatch):
    captured = {}

    class FakeResponse:
        status = 200

        def read(self, *_a):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def fake_open(req, timeout=None):
        captured["headers"] = dict(req.headers)
        return FakeResponse()

    monkeypatch.setattr(providers.OPENER, "open", fake_open)
    providers.request("https://discord.com", "/api/webhooks/1/x",
                      headers={"User-Agent": "custom/1.0"}, body={}, method="POST")

    ua = captured["headers"].get("User-agent") or captured["headers"].get("User-Agent")
    assert ua == "custom/1.0"
