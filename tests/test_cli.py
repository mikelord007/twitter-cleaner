from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from twitter_cleaner.cli import (
    _build_llm_filter,
    _parse_date,
    _parse_date_range,
    main,
)
from twitter_cleaner.config import Config
import click


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def runner():
    return CliRunner()


def _js(varname: str, data: list) -> str:
    return f"window.YTD.{varname}.part0 = {json.dumps(data)}"


@pytest.fixture
def patched_config(monkeypatch, tmp_path):
    """Make Config() always use tmp_path as state_dir and 'testuser' as username."""
    monkeypatch.setenv("TWITTER_USERNAME", "testuser")
    monkeypatch.setattr(
        "twitter_cleaner.cli.Config",
        partial(Config, state_dir=tmp_path, username="testuser"),
    )
    return tmp_path


# ---------------------------------------------------------------------------
# _parse_date
# ---------------------------------------------------------------------------

class TestParseDate:
    def test_valid_date(self):
        dt = _parse_date("2023-06-15", "--before")
        assert dt.year == 2023
        assert dt.month == 6
        assert dt.day == 15

    def test_none_returns_none(self):
        assert _parse_date(None, "--before") is None

    def test_invalid_format_raises(self):
        with pytest.raises(click.ClickException, match="Invalid date"):
            _parse_date("15/06/2023", "--before")

    def test_invalid_value_raises(self):
        with pytest.raises(click.ClickException, match="Invalid date"):
            _parse_date("not-a-date", "--before")


# ---------------------------------------------------------------------------
# _parse_date_range
# ---------------------------------------------------------------------------

class TestParseDateRange:
    def test_valid_range(self):
        before, after = _parse_date_range("2024-01-01", "2022-01-01")
        assert before.year == 2024
        assert after.year == 2022

    def test_both_none(self):
        before, after = _parse_date_range(None, None)
        assert before is None
        assert after is None

    def test_only_before(self):
        before, after = _parse_date_range("2024-01-01", None)
        assert before is not None
        assert after is None

    def test_after_equal_to_before_raises(self):
        with pytest.raises(click.ClickException, match="earlier"):
            _parse_date_range("2023-01-01", "2023-01-01")

    def test_after_newer_than_before_raises(self):
        with pytest.raises(click.ClickException, match="earlier"):
            _parse_date_range("2022-01-01", "2024-01-01")


# ---------------------------------------------------------------------------
# _build_llm_filter
# ---------------------------------------------------------------------------

class TestBuildLlmFilter:
    def test_no_description_returns_none(self):
        # No --filter → no LLM needed, regardless of the other flags.
        assert _build_llm_filter(None, None, None, None) is None
        assert _build_llm_filter("openai", "key", None, None) is None

    def test_description_without_provider_raises(self):
        with pytest.raises(click.ClickException, match="--llm-provider"):
            _build_llm_filter(None, "key", "angry tweets", None)

    def test_description_without_api_key_raises(self):
        # clean_llm_env (conftest) guarantees no provider key is set.
        with pytest.raises(click.ClickException, match="--llm-api-key"):
            _build_llm_filter("openai", None, "angry tweets", None)

    def test_valid_builds_filter(self):
        from twitter_cleaner.filters.llm_filter import OpenAIFilter
        f = _build_llm_filter("openai", "fake-key", "angry tweets", None)
        assert isinstance(f, OpenAIFilter)

    def test_explicit_key_wins(self):
        from twitter_cleaner.filters.llm_filter import OpenAIFilter
        f = _build_llm_filter("openai", "explicit-key", "tweets", None)
        assert isinstance(f, OpenAIFilter)
        assert f._api_key == "explicit-key"

    @pytest.mark.parametrize("provider,env_var,cls_name", [
        ("openai", "OPENAI_API_KEY", "OpenAIFilter"),
        ("anthropic", "ANTHROPIC_API_KEY", "AnthropicFilter"),
        ("openrouter", "OPENROUTER_API_KEY", "OpenRouterFilter"),
    ])
    def test_falls_back_to_provider_env_var(self, provider, env_var, cls_name, monkeypatch):
        monkeypatch.setenv(env_var, "from-env")
        f = _build_llm_filter(provider, None, "tweets", None)
        assert type(f).__name__ == cls_name
        assert f._api_key == "from-env"

    def test_wrong_provider_env_var_not_used(self, monkeypatch):
        # An OpenAI key must not satisfy an Anthropic request.
        monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
        with pytest.raises(click.ClickException, match="ANTHROPIC_API_KEY"):
            _build_llm_filter("anthropic", None, "tweets", None)

    def test_passes_model_and_debug(self):
        f = _build_llm_filter("openai", "k", "tweets", "gpt-4o", debug=True)
        assert f._model == "gpt-4o"
        assert f._debug is True


# ---------------------------------------------------------------------------
# status command
# ---------------------------------------------------------------------------

class TestStatusCommand:
    def test_no_database(self, runner, patched_config, tmp_path):
        result = runner.invoke(main, ["status"])
        assert result.exit_code == 0
        assert "No progress database" in result.output

    def test_empty_database(self, runner, patched_config, tmp_path):
        from twitter_cleaner.store.progress_db import ProgressDB
        db_path = tmp_path / "progress.db"
        db = ProgressDB(db_path)
        db.close()
        result = runner.invoke(main, ["status"])
        assert result.exit_code == 0
        assert "No records" in result.output

    def test_with_data(self, runner, patched_config, tmp_path):
        from twitter_cleaner.store.progress_db import ProgressDB
        db_path = tmp_path / "progress.db"
        db = ProgressDB(db_path)
        db.bulk_insert_pending([("1", "tweet", "http://x.com/u/status/1", None, "hi")])
        db.close()
        result = runner.invoke(main, ["status"])
        assert result.exit_code == 0
        assert "tweet" in result.output


# ---------------------------------------------------------------------------
# reset command
# ---------------------------------------------------------------------------

class TestResetCommand:
    def test_no_database(self, runner, patched_config):
        result = runner.invoke(main, ["reset"])
        assert result.exit_code == 0
        assert "No progress database" in result.output

    def test_reset_failed_items(self, runner, patched_config, tmp_path):
        from twitter_cleaner.store.progress_db import ProgressDB
        db_path = tmp_path / "progress.db"
        db = ProgressDB(db_path)
        db.bulk_insert_pending([("1", "tweet", None, None, None)])
        db.mark_failed("1", "tweet", "err")
        db.close()

        result = runner.invoke(main, ["reset"])
        assert result.exit_code == 0
        assert "1" in result.output

    def test_reset_specific_type(self, runner, patched_config, tmp_path):
        from twitter_cleaner.store.progress_db import ProgressDB
        db_path = tmp_path / "progress.db"
        db = ProgressDB(db_path)
        db.bulk_insert_pending([("1", "tweet", None, None, None)])
        db.mark_failed("1", "tweet", "err")
        db.close()

        result = runner.invoke(main, ["reset", "--type", "tweets"])
        assert result.exit_code == 0

    def test_reset_skipped_status(self, runner, patched_config, tmp_path):
        from twitter_cleaner.store.progress_db import ProgressDB
        db_path = tmp_path / "progress.db"
        db = ProgressDB(db_path)
        db.bulk_insert_pending([("1", "tweet", None, None, None)])
        db.mark_skipped("1", "tweet")
        db.close()

        result = runner.invoke(main, ["reset", "--status", "skipped"])
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# parse command
# ---------------------------------------------------------------------------

class TestParseCommand:
    def _make_archive(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        tweets = [{"tweet": {"id": "1", "full_text": "hi", "created_at": "Mon Jan 01 00:00:00 +0000 2022", "entities": {"urls": []}}}]
        (data_dir / "tweets.js").write_text(_js("tweets", tweets), encoding="utf-8")
        return data_dir

    def test_no_archive_files(self, runner, patched_config, tmp_path):
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        result = runner.invoke(main, ["parse", "--archive-dir", str(empty_dir)])
        assert result.exit_code != 0
        assert "No archive files" in result.output

    def test_valid_archive_inserts_records(self, runner, patched_config, tmp_path):
        data_dir = self._make_archive(tmp_path)
        result = runner.invoke(main, ["parse", "--archive-dir", str(data_dir)])
        assert result.exit_code == 0
        assert "tweet" in result.output.lower() or "Parsed" in result.output

    def test_valid_archive_with_likes(self, runner, patched_config, tmp_path):
        data_dir = tmp_path / "data2"
        data_dir.mkdir()
        likes = [{"like": {"tweetId": "99", "fullText": "liked"}}]
        (data_dir / "like.js").write_text(_js("like", likes), encoding="utf-8")
        result = runner.invoke(main, ["parse", "--archive-dir", str(data_dir)])
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# delete command — full option × filter wiring
#
# The delete command validates flags, builds a Config + (optional) LLM filter,
# and hands everything to _run_delete. We stub the browser install and
# _run_delete so we can assert *exactly* what the CLI parsed and forwarded for
# every combination of --type, --before/--after, --filter, and --dry-run —
# without a real browser or network.
# ---------------------------------------------------------------------------

class TestDeleteCommand:
    @pytest.fixture
    def run_delete(self, monkeypatch, patched_config):
        monkeypatch.setattr("twitter_cleaner.cli._ensure_browser", lambda: None)
        stub = AsyncMock()
        monkeypatch.setattr("twitter_cleaner.cli._run_delete", stub)
        return stub

    def _invoke(self, runner, args):
        return runner.invoke(main, ["delete", *args])

    def _kwargs(self, stub):
        return stub.call_args.kwargs

    def _cfg(self, stub):
        return stub.call_args.args[0]

    # --- defaults --------------------------------------------------------

    def test_no_options_defaults(self, runner, run_delete):
        result = self._invoke(runner, [])
        assert result.exit_code == 0, result.output
        kw = self._kwargs(run_delete)
        assert kw["item_types"] is None
        assert kw["before_date"] is None
        assert kw["after_date"] is None
        assert kw["llm_filter"] is None
        assert kw["llm_description"] == ""
        assert self._cfg(run_delete).dry_run is False

    # --- --type ----------------------------------------------------------

    @pytest.mark.parametrize("plural,singular", [
        ("tweets", "tweet"),
        ("replies", "reply"),
        ("quotes", "quote"),
        ("retweets", "retweet"),
        ("likes", "like"),
    ])
    def test_single_type_maps_to_singular(self, runner, run_delete, plural, singular):
        self._invoke(runner, ["--type", plural])
        assert self._kwargs(run_delete)["item_types"] == [singular]

    def test_multiple_types(self, runner, run_delete):
        self._invoke(runner, ["--type", "tweets", "--type", "likes"])
        assert self._kwargs(run_delete)["item_types"] == ["tweet", "like"]

    def test_type_is_case_insensitive(self, runner, run_delete):
        self._invoke(runner, ["--type", "LIKES"])
        assert self._kwargs(run_delete)["item_types"] == ["like"]

    def test_invalid_type_rejected(self, runner, run_delete):
        result = self._invoke(runner, ["--type", "bookmarks"])
        assert result.exit_code != 0
        run_delete.assert_not_called()

    # --- --dry-run / config flags ---------------------------------------

    def test_dry_run_flag(self, runner, run_delete):
        self._invoke(runner, ["--dry-run"])
        assert self._cfg(run_delete).dry_run is True

    def test_headless_and_stealth_and_delays_forwarded(self, runner, run_delete):
        self._invoke(runner, [
            "--headless", "--no-stealth", "--min-delay", "1.5", "--max-delay", "9",
        ])
        cfg = self._cfg(run_delete)
        assert cfg.headless is True
        assert cfg.stealth is False
        assert cfg.min_delay == 1.5
        assert cfg.max_delay == 9

    # --- dates -----------------------------------------------------------

    def test_before_only(self, runner, run_delete):
        self._invoke(runner, ["--before", "2024-01-01"])
        kw = self._kwargs(run_delete)
        assert kw["before_date"].year == 2024
        assert kw["after_date"] is None

    def test_after_only(self, runner, run_delete):
        self._invoke(runner, ["--after", "2022-01-01"])
        kw = self._kwargs(run_delete)
        assert kw["after_date"].year == 2022
        assert kw["before_date"] is None

    def test_before_and_after_range(self, runner, run_delete):
        self._invoke(runner, ["--after", "2022-01-01", "--before", "2024-01-01"])
        kw = self._kwargs(run_delete)
        assert kw["after_date"].year == 2022
        assert kw["before_date"].year == 2024

    def test_invalid_date_format_errors(self, runner, run_delete):
        result = self._invoke(runner, ["--before", "01/01/2024"])
        assert result.exit_code != 0
        assert "Invalid date" in result.output
        run_delete.assert_not_called()

    def test_after_not_earlier_than_before_errors(self, runner, run_delete):
        result = self._invoke(runner, ["--after", "2024-01-01", "--before", "2022-01-01"])
        assert result.exit_code != 0
        assert "earlier" in result.output
        run_delete.assert_not_called()

    # --- --filter / LLM --------------------------------------------------

    def test_filter_without_provider_errors(self, runner, run_delete):
        result = self._invoke(runner, ["--filter", "angry tweets"])
        assert result.exit_code != 0
        assert "--llm-provider" in result.output
        run_delete.assert_not_called()

    def test_filter_without_key_errors(self, runner, run_delete):
        result = self._invoke(runner, ["--filter", "angry", "--llm-provider", "openai"])
        assert result.exit_code != 0
        assert "--llm-api-key" in result.output
        run_delete.assert_not_called()

    def test_filter_with_key_builds_openai_filter(self, runner, run_delete):
        from twitter_cleaner.filters.llm_filter import OpenAIFilter
        self._invoke(runner, [
            "--filter", "angry tweets", "--llm-provider", "openai", "--llm-api-key", "k",
        ])
        kw = self._kwargs(run_delete)
        assert isinstance(kw["llm_filter"], OpenAIFilter)
        assert kw["llm_description"] == "angry tweets"

    def test_filter_uses_env_key(self, runner, run_delete, monkeypatch):
        from twitter_cleaner.filters.llm_filter import AnthropicFilter
        monkeypatch.setenv("ANTHROPIC_API_KEY", "env-key")
        self._invoke(runner, [
            "--filter", "spam", "--llm-provider", "anthropic",
        ])
        assert isinstance(self._kwargs(run_delete)["llm_filter"], AnthropicFilter)

    def test_llm_model_forwarded(self, runner, run_delete):
        self._invoke(runner, [
            "--filter", "x", "--llm-provider", "openai", "--llm-api-key", "k",
            "--llm-model", "gpt-4o",
        ])
        assert self._kwargs(run_delete)["llm_filter"]._model == "gpt-4o"

    def test_debug_llm_flag_sets_debug(self, runner, run_delete):
        self._invoke(runner, [
            "--filter", "x", "--llm-provider", "openai", "--llm-api-key", "k", "--debug-llm",
        ])
        assert self._kwargs(run_delete)["llm_filter"]._debug is True

    def test_invalid_provider_rejected(self, runner, run_delete):
        result = self._invoke(runner, [
            "--filter", "x", "--llm-provider", "gemini", "--llm-api-key", "k",
        ])
        assert result.exit_code != 0
        run_delete.assert_not_called()

    # --- everything at once ---------------------------------------------

    def test_all_filters_combined(self, runner, run_delete):
        from twitter_cleaner.filters.llm_filter import OpenRouterFilter
        result = self._invoke(runner, [
            "--type", "tweets", "--type", "likes",
            "--after", "2022-01-01", "--before", "2024-01-01",
            "--filter", "political rants",
            "--llm-provider", "openrouter", "--llm-api-key", "k",
            "--dry-run",
        ])
        assert result.exit_code == 0, result.output
        kw = self._kwargs(run_delete)
        assert kw["item_types"] == ["tweet", "like"]
        assert kw["before_date"].year == 2024
        assert kw["after_date"].year == 2022
        assert isinstance(kw["llm_filter"], OpenRouterFilter)
        assert kw["llm_description"] == "political rants"
        assert self._cfg(run_delete).dry_run is True
