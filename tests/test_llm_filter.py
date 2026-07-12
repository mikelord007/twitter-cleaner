from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from io import BytesIO
from unittest.mock import MagicMock, patch

import click
import pytest

from twitter_cleaner.filters.llm_filter import (
    CLASSIFY_BATCH_SIZE,
    AnthropicFilter,
    KeywordFilter,
    OpenAIFilter,
    OpenRouterFilter,
    _strip_code_fence,
    build_llm_filter,
)


# ---------------------------------------------------------------------------
# Helpers
#
# The real filters batch up to CLASSIFY_BATCH_SIZE tweets per HTTP call and
# expect a JSON array of booleans back — one per tweet, in order. These helpers
# fake an LLM "server" that reads the outgoing prompt, counts/extracts the
# numbered tweets, and answers with a correctly-sized array so we can exercise
# batching, ordering, and content-dependent decisions realistically.
# ---------------------------------------------------------------------------

def _mock_ctx(body: bytes) -> MagicMock:
    m = MagicMock()
    m.read.return_value = body
    m.__enter__ = lambda s: s
    m.__exit__ = MagicMock(return_value=False)
    return m


def _wrap(provider: str, content: str) -> bytes:
    if provider == "anthropic":
        return json.dumps({"content": [{"text": content}]}).encode()
    return json.dumps({"choices": [{"message": {"content": content}}]}).encode()


def _openai_resp(content: str) -> MagicMock:
    return _mock_ctx(_wrap("openai", content))


def _anthropic_resp(content: str) -> MagicMock:
    return _mock_ctx(_wrap("anthropic", content))


# Prompt lines look like:  1. "the tweet text"
_TWEET_LINE = re.compile(r'^\s*\d+\.\s"(.*)"\s*$', re.M)


def _tweets_in_prompt(req) -> list[str]:
    payload = json.loads(req.data.decode())
    content = payload["messages"][0]["content"]
    return _TWEET_LINE.findall(content)


def _fake_server(match_fn, provider="openai", fence=False):
    """Return (fake_urlopen, calls). match_fn(text) -> bool decides each tweet.

    Each call answers with a JSON array sized to the tweets in that chunk, so
    batching splits are handled automatically. `fence` wraps the array in a
    ```json code fence to exercise fence-stripping."""
    calls: list = []

    def fake_open(req, timeout=None):
        calls.append(req)
        texts = _tweets_in_prompt(req)
        arr = json.dumps([bool(match_fn(t)) for t in texts])
        if fence:
            arr = f"```json\n{arr}\n```"
        return _mock_ctx(_wrap(provider, arr))

    return fake_open, calls


def _http_error(code: int, body: bytes = b"") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url="", code=code, msg="err", hdrs=None, fp=BytesIO(body))


ALL_OPENAI_LIKE = [
    ("openai", OpenAIFilter),
    ("openrouter", OpenRouterFilter),
]


# ---------------------------------------------------------------------------
# _strip_code_fence
# ---------------------------------------------------------------------------

class TestStripCodeFence:
    def test_plain_passthrough(self):
        assert _strip_code_fence("[true, false]") == "[true, false]"

    def test_strips_json_fence(self):
        assert _strip_code_fence("```json\n[true]\n```") == "[true]"

    def test_strips_bare_fence(self):
        assert _strip_code_fence("```\n[false]\n```") == "[false]"

    def test_strips_surrounding_whitespace(self):
        assert _strip_code_fence("   [true]   ") == "[true]"


# ---------------------------------------------------------------------------
# KeywordFilter
# ---------------------------------------------------------------------------

class TestKeywordFilter:
    def test_match(self):
        assert KeywordFilter(["crypto"]).classify_batch(["buy crypto now"], "") == [True]

    def test_no_match(self):
        assert KeywordFilter(["crypto"]).classify_batch(["good morning"], "") == [False]

    def test_case_insensitive(self):
        assert KeywordFilter(["Crypto"]).classify_batch(["CRYPTO moon"], "") == [True]

    def test_multiple_keywords_any_match(self):
        f = KeywordFilter(["nft", "crypto"])
        assert f.classify_batch(["buy an nft"], "") == [True]
        assert f.classify_batch(["crypto only"], "") == [True]

    def test_batch_mixed(self):
        f = KeywordFilter(["nft"])
        assert f.classify_batch(["nft drop", "good morning", "nft sale"], "") == [True, False, True]

    def test_empty_keywords_never_match(self):
        assert KeywordFilter([]).classify_batch(["anything"], "") == [False]

    def test_empty_tweet_text(self):
        assert KeywordFilter(["hi"]).classify_batch([""], "") == [False]

    def test_description_param_ignored(self):
        # description is unused by KeywordFilter — should not error
        assert KeywordFilter(["x"]).classify_batch(["x"], "some description") == [True]

    def test_partial_word_match(self):
        assert KeywordFilter(["crypto"]).classify_batch(["cryptocurrency"], "") == [True]

    def test_empty_batch(self):
        assert KeywordFilter(["x"]).classify_batch([], "") == []

    def test_large_batch_no_chunking(self):
        # KeywordFilter is local — it classifies the whole list at once.
        tweets = [f"nft {i}" if i % 2 == 0 else f"clean {i}" for i in range(100)]
        out = KeywordFilter(["nft"]).classify_batch(tweets, "")
        assert out == [i % 2 == 0 for i in range(100)]


# ---------------------------------------------------------------------------
# OpenAI / OpenRouter (OpenAI-compatible) — shared behavior
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider,cls", ALL_OPENAI_LIKE)
class TestOpenAICompatible:
    def test_single_true(self, provider, cls):
        with patch("urllib.request.urlopen", return_value=_openai_resp("[true]")):
            assert cls("k").classify_batch(["t"], "d") == [True]

    def test_single_false(self, provider, cls):
        with patch("urllib.request.urlopen", return_value=_openai_resp("[false]")):
            assert cls("k").classify_batch(["t"], "d") == [False]

    def test_mixed_batch_order_preserved(self, provider, cls):
        fake, calls = _fake_server(lambda t: "nft" in t, provider=provider)
        with patch("urllib.request.urlopen", side_effect=fake):
            out = cls("k").classify_batch(["nft a", "clean", "nft b"], "about nfts")
        assert out == [True, False, True]
        assert len(calls) == 1  # 3 tweets fit in one chunk

    def test_code_fence_response_parsed(self, provider, cls):
        fake, _ = _fake_server(lambda t: True, provider=provider, fence=True)
        with patch("urllib.request.urlopen", side_effect=fake):
            assert cls("k").classify_batch(["a", "b"], "d") == [True, True]

    def test_batching_splits_into_chunks(self, provider, cls):
        n = CLASSIFY_BATCH_SIZE * 2 + 3  # 43 → chunks of 20, 20, 3
        tweets = [f"tweet {i}" for i in range(n)]
        fake, calls = _fake_server(lambda t: True, provider=provider)
        with patch("urllib.request.urlopen", side_effect=fake):
            out = cls("k").classify_batch(tweets, "d")
        assert out == [True] * n
        assert len(calls) == 3

    def test_batching_content_dependent(self, provider, cls):
        n = 25
        tweets = [f"nft {i}" if i % 3 == 0 else f"clean {i}" for i in range(n)]
        fake, calls = _fake_server(lambda t: t.startswith("nft"), provider=provider)
        with patch("urllib.request.urlopen", side_effect=fake):
            out = cls("k").classify_batch(tweets, "nft posts")
        assert out == [i % 3 == 0 for i in range(n)]
        assert len(calls) == 2  # 20 + 5

    def test_progress_callback_reports_cumulative(self, provider, cls):
        tweets = [f"t{i}" for i in range(CLASSIFY_BATCH_SIZE + 5)]
        fake, _ = _fake_server(lambda t: False, provider=provider)
        seen: list[tuple[int, int]] = []
        with patch("urllib.request.urlopen", side_effect=fake):
            cls("k").classify_batch(tweets, "d", on_progress=lambda d, t: seen.append((d, t)))
        assert seen == [(CLASSIFY_BATCH_SIZE, len(tweets)), (len(tweets), len(tweets))]

    def test_length_mismatch_skips_chunk(self, provider, cls):
        # Model returns 1 value for 2 tweets → whole chunk treated as no-match.
        with patch("urllib.request.urlopen", return_value=_openai_resp("[true]")):
            with pytest.warns(UserWarning, match="skipping chunk"):
                assert cls("k").classify_batch(["a", "b"], "d") == [False, False]

    def test_non_array_json_skips_chunk(self, provider, cls):
        with patch("urllib.request.urlopen", return_value=_openai_resp('{"not": "array"}')):
            with pytest.warns(UserWarning, match="skipping chunk"):
                assert cls("k").classify_batch(["a"], "d") == [False]

    def test_invalid_json_skips_chunk(self, provider, cls):
        with patch("urllib.request.urlopen", return_value=_openai_resp("yes definitely")):
            with pytest.warns(UserWarning, match="not valid JSON"):
                assert cls("k").classify_batch(["a"], "d") == [False]

    def test_truthy_ints_coerced_to_bool(self, provider, cls):
        with patch("urllib.request.urlopen", return_value=_openai_resp("[1, 0]")):
            assert cls("k").classify_batch(["a", "b"], "d") == [True, False]

    def test_401_raises_click_exception(self, provider, cls):
        with patch("urllib.request.urlopen", side_effect=_http_error(401)):
            with pytest.raises(click.ClickException, match="authentication failed"):
                cls("k").classify_batch(["t"], "d")

    def test_404_raises_click_exception(self, provider, cls):
        with patch("urllib.request.urlopen", side_effect=_http_error(404)):
            with pytest.raises(click.ClickException, match="not found"):
                cls("k").classify_batch(["t"], "d")

    def test_429_raises_click_exception(self, provider, cls):
        with patch("urllib.request.urlopen", side_effect=_http_error(429)):
            with pytest.raises(click.ClickException, match="429"):
                cls("k").classify_batch(["t"], "d")

    def test_500_warns_and_skips(self, provider, cls):
        with patch("urllib.request.urlopen", side_effect=_http_error(500)):
            with pytest.warns(UserWarning):
                assert cls("k").classify_batch(["t"], "d") == [False]

    def test_url_error_warns_and_skips(self, provider, cls):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timeout")):
            with pytest.warns(UserWarning, match="unreachable"):
                assert cls("k").classify_batch(["t"], "d") == [False]

    def test_missing_choices_key_warns_and_skips(self, provider, cls):
        body = json.dumps({"error": "oops"}).encode()
        with patch("urllib.request.urlopen", return_value=_mock_ctx(body)):
            with pytest.warns(UserWarning, match="unexpected format"):
                assert cls("k").classify_batch(["t"], "d") == [False]

    def test_error_body_message_surfaced(self, provider, cls):
        body = json.dumps({"error": {"message": "your key is bad"}}).encode()
        with patch("urllib.request.urlopen", side_effect=_http_error(401, body)):
            with pytest.raises(click.ClickException, match="your key is bad"):
                cls("k").classify_batch(["t"], "d")

    def test_sends_bearer_auth_header(self, provider, cls):
        fake, calls = _fake_server(lambda t: False, provider=provider)
        with patch("urllib.request.urlopen", side_effect=fake):
            cls("secret").classify_batch(["t"], "d")
        assert calls[0].get_header("Authorization") == "Bearer secret"

    def test_sends_content_type_json(self, provider, cls):
        fake, calls = _fake_server(lambda t: False, provider=provider)
        with patch("urllib.request.urlopen", side_effect=fake):
            cls("k").classify_batch(["t"], "d")
        assert calls[0].get_header("Content-type") == "application/json"

    def test_default_model_is_cheap(self, provider, cls):
        assert cls("k")._model == "gpt-4o-mini"

    def test_custom_model_used(self, provider, cls):
        fake, calls = _fake_server(lambda t: False, provider=provider)
        with patch("urllib.request.urlopen", side_effect=fake):
            cls("k", model="my-model").classify_batch(["t"], "d")
        payload = json.loads(calls[0].data.decode())
        assert payload["model"] == "my-model"

    def test_temperature_zero_for_determinism(self, provider, cls):
        fake, calls = _fake_server(lambda t: False, provider=provider)
        with patch("urllib.request.urlopen", side_effect=fake):
            cls("k").classify_batch(["t"], "d")
        payload = json.loads(calls[0].data.decode())
        assert payload["temperature"] == 0

    def test_empty_batch_makes_no_calls(self, provider, cls):
        fake, calls = _fake_server(lambda t: True, provider=provider)
        with patch("urllib.request.urlopen", side_effect=fake):
            assert cls("k").classify_batch([], "d") == []
        assert calls == []


# ---------------------------------------------------------------------------
# OpenRouter / OpenAI provider-specific
# ---------------------------------------------------------------------------

class TestOpenRouterSpecific:
    def test_sends_x_title_header(self):
        fake, calls = _fake_server(lambda t: False, provider="openrouter")
        with patch("urllib.request.urlopen", side_effect=fake):
            OpenRouterFilter("k").classify_batch(["t"], "d")
        assert calls[0].get_header("X-title") == "twtr-cleaner"

    def test_uses_openrouter_base_url(self):
        assert "openrouter.ai" in OpenRouterFilter._base_url


class TestOpenAISpecific:
    def test_uses_openai_base_url(self):
        assert "api.openai.com" in OpenAIFilter._base_url

    def test_no_extra_headers(self):
        assert OpenAIFilter("k")._extra_headers() == {}


# ---------------------------------------------------------------------------
# Anthropic
# ---------------------------------------------------------------------------

class TestAnthropicFilter:
    def test_single_true(self):
        with patch("urllib.request.urlopen", return_value=_anthropic_resp("[true]")):
            assert AnthropicFilter("k").classify_batch(["t"], "d") == [True]

    def test_single_false(self):
        with patch("urllib.request.urlopen", return_value=_anthropic_resp("[false]")):
            assert AnthropicFilter("k").classify_batch(["t"], "d") == [False]

    def test_mixed_batch_order_preserved(self):
        fake, calls = _fake_server(lambda t: "nft" in t, provider="anthropic")
        with patch("urllib.request.urlopen", side_effect=fake):
            out = AnthropicFilter("k").classify_batch(["nft a", "clean", "nft b"], "d")
        assert out == [True, False, True]
        assert len(calls) == 1

    def test_batching_splits_into_chunks(self):
        n = CLASSIFY_BATCH_SIZE + 1
        fake, calls = _fake_server(lambda t: True, provider="anthropic")
        with patch("urllib.request.urlopen", side_effect=fake):
            out = AnthropicFilter("k").classify_batch([f"t{i}" for i in range(n)], "d")
        assert out == [True] * n
        assert len(calls) == 2

    def test_progress_callback_reports_cumulative(self):
        tweets = [f"t{i}" for i in range(CLASSIFY_BATCH_SIZE + 2)]
        fake, _ = _fake_server(lambda t: False, provider="anthropic")
        seen: list[tuple[int, int]] = []
        with patch("urllib.request.urlopen", side_effect=fake):
            AnthropicFilter("k").classify_batch(
                tweets, "d", on_progress=lambda d, t: seen.append((d, t))
            )
        assert seen == [(CLASSIFY_BATCH_SIZE, len(tweets)), (len(tweets), len(tweets))]

    def test_length_mismatch_skips_chunk(self):
        with patch("urllib.request.urlopen", return_value=_anthropic_resp("[true]")):
            with pytest.warns(UserWarning, match="skipping chunk"):
                assert AnthropicFilter("k").classify_batch(["a", "b"], "d") == [False, False]

    def test_invalid_json_skips_chunk(self):
        with patch("urllib.request.urlopen", return_value=_anthropic_resp("yes")):
            with pytest.warns(UserWarning, match="not valid JSON"):
                assert AnthropicFilter("k").classify_batch(["t"], "d") == [False]

    def test_401_raises_with_anthropic_message(self):
        with patch("urllib.request.urlopen", side_effect=_http_error(401)):
            with pytest.raises(click.ClickException, match="ANTHROPIC_API_KEY"):
                AnthropicFilter("k").classify_batch(["t"], "d")

    def test_429_raises_click_exception(self):
        with patch("urllib.request.urlopen", side_effect=_http_error(429)):
            with pytest.raises(click.ClickException, match="429"):
                AnthropicFilter("k").classify_batch(["t"], "d")

    def test_500_warns_and_skips(self):
        with patch("urllib.request.urlopen", side_effect=_http_error(500)):
            with pytest.warns(UserWarning):
                assert AnthropicFilter("k").classify_batch(["t"], "d") == [False]

    def test_url_error_warns_and_skips(self):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("no net")):
            with pytest.warns(UserWarning, match="unreachable"):
                assert AnthropicFilter("k").classify_batch(["t"], "d") == [False]

    def test_missing_content_key_warns_and_skips(self):
        with patch("urllib.request.urlopen", return_value=_mock_ctx(b"{}")):
            with pytest.warns(UserWarning, match="parse error"):
                assert AnthropicFilter("k").classify_batch(["t"], "d") == [False]

    def test_default_model_contains_haiku(self):
        assert "haiku" in AnthropicFilter("k")._model.lower()

    def test_custom_model_used(self):
        fake, calls = _fake_server(lambda t: False, provider="anthropic")
        with patch("urllib.request.urlopen", side_effect=fake):
            AnthropicFilter("k", model="claude-x").classify_batch(["t"], "d")
        assert json.loads(calls[0].data.decode())["model"] == "claude-x"

    def test_sends_api_key_and_version_headers(self):
        fake, calls = _fake_server(lambda t: False, provider="anthropic")
        with patch("urllib.request.urlopen", side_effect=fake):
            AnthropicFilter("secret").classify_batch(["t"], "d")
        assert calls[0].get_header("X-api-key") == "secret"
        assert calls[0].get_header("Anthropic-version") == "2023-06-01"

    def test_empty_batch_makes_no_calls(self):
        fake, calls = _fake_server(lambda t: True, provider="anthropic")
        with patch("urllib.request.urlopen", side_effect=fake):
            assert AnthropicFilter("k").classify_batch([], "d") == []
        assert calls == []


# ---------------------------------------------------------------------------
# Debug mode
# ---------------------------------------------------------------------------

class TestDebugMode:
    @pytest.fixture
    def debug_log(self, tmp_path, monkeypatch):
        path = tmp_path / "llm_debug.txt"
        monkeypatch.setattr("twitter_cleaner.filters.llm_filter.DEBUG_LOG_FILE", path)
        return path

    def test_debug_writes_log_file_openai(self, debug_log):
        fake, _ = _fake_server(lambda t: "nft" in t, provider="openai")
        with patch("urllib.request.urlopen", side_effect=fake):
            OpenAIFilter("k", debug=True).classify_batch(["nft a", "clean"], "d")
        text = debug_log.read_text(encoding="utf-8")
        assert "Batch 1" in text
        assert "[YES] nft a" in text
        assert "[NO ] clean" in text

    def test_debug_writes_log_file_anthropic(self, debug_log):
        fake, _ = _fake_server(lambda t: True, provider="anthropic")
        with patch("urllib.request.urlopen", side_effect=fake):
            AnthropicFilter("k", debug=True).classify_batch(["a"], "d")
        assert "[YES] a" in debug_log.read_text(encoding="utf-8")

    def test_debug_logs_parse_failure(self, debug_log):
        with patch("urllib.request.urlopen", return_value=_openai_resp("garbage")):
            with pytest.warns(UserWarning):
                OpenAIFilter("k", debug=True).classify_batch(["a"], "d")
        assert "PARSE FAILURE" in debug_log.read_text(encoding="utf-8")

    def test_debug_multiple_batches_appended(self, debug_log):
        fake, _ = _fake_server(lambda t: False, provider="openai")
        with patch("urllib.request.urlopen", side_effect=fake):
            OpenAIFilter("k", debug=True).classify_batch(
                [f"t{i}" for i in range(CLASSIFY_BATCH_SIZE + 1)], "d"
            )
        text = debug_log.read_text(encoding="utf-8")
        assert "Batch 1" in text
        assert "Batch 2" in text

    def test_debug_off_writes_nothing(self, debug_log):
        fake, _ = _fake_server(lambda t: True, provider="openai")
        with patch("urllib.request.urlopen", side_effect=fake):
            OpenAIFilter("k", debug=False).classify_batch(["a"], "d")
        assert not debug_log.exists()


# ---------------------------------------------------------------------------
# build_llm_filter factory
# ---------------------------------------------------------------------------

class TestBuildLlmFilter:
    def test_openai(self):
        assert isinstance(build_llm_filter("openai", "k"), OpenAIFilter)

    def test_anthropic(self):
        assert isinstance(build_llm_filter("anthropic", "k"), AnthropicFilter)

    def test_claude_alias(self):
        assert isinstance(build_llm_filter("claude", "k"), AnthropicFilter)

    def test_openrouter(self):
        assert isinstance(build_llm_filter("openrouter", "k"), OpenRouterFilter)

    def test_unknown_provider_raises(self):
        with pytest.raises(ValueError, match="Unknown LLM provider"):
            build_llm_filter("gemini", "k")

    @pytest.mark.parametrize("name", ["OpenAI", "ANTHROPIC", "OpenRouter", "Claude"])
    def test_case_insensitive(self, name):
        assert build_llm_filter(name, "k") is not None

    def test_passes_model_to_filter(self):
        assert build_llm_filter("openai", "k", model="gpt-4o")._model == "gpt-4o"

    def test_default_model_when_none(self):
        assert build_llm_filter("openai", "k", model=None)._model == "gpt-4o-mini"

    def test_passes_debug_flag(self):
        assert build_llm_filter("openai", "k", debug=True)._debug is True
        assert build_llm_filter("anthropic", "k", debug=True)._debug is True
