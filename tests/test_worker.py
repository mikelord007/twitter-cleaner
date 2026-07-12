from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from twitter_cleaner.config import Config
from twitter_cleaner.store.progress_db import ItemStats, ProgressDB
from twitter_cleaner.worker.runner import (
    _apply_filters,
    _count_filtered_totals,
    _process_one,
    run_deletion,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def cfg():
    return Config(username="testuser", dry_run=False, min_delay=0, max_delay=0, stealth=False)


@pytest.fixture
def dry_cfg():
    return Config(username="testuser", dry_run=True, min_delay=0, max_delay=0, stealth=False)


def _insert(db: ProgressDB, items: list[tuple]) -> None:
    """Insert (id, type, date, text) rows as pending."""
    rows = [(id_, type_, f"http://x.com/u/status/{id_}", date, text)
            for id_, type_, date, text in items]
    db.bulk_insert_pending(rows)


DATE_2022 = "Mon Jan 01 00:00:00 +0000 2022"
DATE_2023 = "Sun Jan 01 00:00:00 +0000 2023"
DATE_2024 = "Mon Jan 01 00:00:00 +0000 2024"

BEFORE_2024 = datetime(2024, 1, 1, tzinfo=timezone.utc)
AFTER_2022 = datetime(2022, 1, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# _count_filtered_totals
# ---------------------------------------------------------------------------

class TestCountFilteredTotals:
    def test_all_in_range(self, db):
        _insert(db, [("1", "tweet", DATE_2023, "hi"), ("2", "like", DATE_2023, "x")])
        counts = _count_filtered_totals(db, None, BEFORE_2024, AFTER_2022)
        assert counts.get("tweet", 0) == 1
        assert counts.get("like", 0) == 1

    def test_none_in_range(self, db):
        _insert(db, [("1", "tweet", DATE_2024, "hi")])  # not before 2024
        counts = _count_filtered_totals(db, None, BEFORE_2024, None)
        assert counts.get("tweet", 0) == 0

    def test_type_filter_respected(self, db):
        _insert(db, [("1", "tweet", DATE_2023, "t"), ("2", "like", DATE_2023, "l")])
        counts = _count_filtered_totals(db, ["tweet"], BEFORE_2024, None)
        assert "tweet" in counts
        assert "like" not in counts

    def test_unknown_date_not_counted(self, db):
        _insert(db, [("1", "tweet", None, "hi")])
        counts = _count_filtered_totals(db, None, BEFORE_2024, None)
        assert counts.get("tweet", 0) == 0


# ---------------------------------------------------------------------------
# _apply_filters
# ---------------------------------------------------------------------------

class TestApplyFilters:
    def _rows(self, db: ProgressDB) -> list:
        return db.get_pending(limit=999_999)

    def test_no_filters_returns_all(self, db):
        _insert(db, [("1", "tweet", DATE_2023, "hi"), ("2", "like", DATE_2022, "x")])
        rows = _apply_filters(db, self._rows(db), None, None, None, "")
        assert len(rows) == 2

    def test_date_filter_before(self, db):
        _insert(db, [
            ("1", "tweet", DATE_2022, "old"),
            ("2", "tweet", DATE_2024, "new"),
        ])
        rows = _apply_filters(db, self._rows(db), BEFORE_2024, None, None, "")
        ids = [r["id"] for r in rows]
        assert "1" in ids
        assert "2" not in ids

    def test_date_filter_after(self, db):
        _insert(db, [
            ("1", "tweet", DATE_2022, "old"),
            ("2", "tweet", DATE_2024, "new"),
        ])
        rows = _apply_filters(db, self._rows(db), None, AFTER_2022, None, "")
        ids = [r["id"] for r in rows]
        assert "2" in ids
        assert "1" not in ids

    def test_date_filter_range(self, db):
        _insert(db, [
            ("1", "tweet", DATE_2022, "old"),
            ("2", "tweet", DATE_2023, "mid"),
            ("3", "tweet", DATE_2024, "new"),
        ])
        rows = _apply_filters(db, self._rows(db), BEFORE_2024, AFTER_2022, None, "")
        ids = [r["id"] for r in rows]
        assert ids == ["2"]

    def test_llm_filter_match(self, db):
        _insert(db, [("1", "tweet", None, "crypto tweet")])
        llm = MagicMock()
        llm.classify_batch.return_value = [True]
        rows = _apply_filters(db, self._rows(db), None, None, llm, "about crypto")
        assert len(rows) == 1

    def test_llm_filter_no_match_marks_skipped(self, db):
        _insert(db, [("1", "tweet", None, "good morning")])
        llm = MagicMock()
        llm.classify_batch.return_value = [False]
        rows = _apply_filters(db, self._rows(db), None, None, llm, "about crypto")
        assert rows == []
        assert db.stats().skipped == 1

    def test_llm_filter_no_match_dry_run_does_not_skip(self, db):
        _insert(db, [("1", "tweet", None, "good morning")])
        llm = MagicMock()
        llm.classify_batch.return_value = [False]
        rows = _apply_filters(db, self._rows(db), None, None, llm, "about crypto", dry_run=True)
        assert rows == []
        assert db.stats().skipped == 0  # not written to DB in dry_run

    def test_llm_called_with_correct_texts(self, db):
        _insert(db, [("1", "tweet", None, "hello world")])
        llm = MagicMock()
        llm.classify_batch.return_value = [True]
        _apply_filters(db, self._rows(db), None, None, llm, "the description")
        # The runner passes an on_progress callback alongside the texts + description.
        args, kwargs = llm.classify_batch.call_args
        assert args[0] == ["hello world"]
        assert args[1] == "the description"
        assert "on_progress" in kwargs

    def test_llm_passes_progress_callback(self, db):
        _insert(db, [("1", "tweet", None, "a")])
        llm = MagicMock()
        llm.classify_batch.return_value = [True]
        _apply_filters(db, self._rows(db), None, None, llm, "desc")
        _, kwargs = llm.classify_batch.call_args
        assert callable(kwargs["on_progress"])

    def test_llm_partial_matches_preserves_order(self, db):
        _insert(db, [
            ("3", "tweet", None, "keep A"),
            ("2", "tweet", None, "drop"),
            ("1", "tweet", None, "keep B"),
        ])
        rows = self._rows(db)  # sorted by id desc → 3, 2, 1
        llm = MagicMock()
        llm.classify_batch.return_value = [True, False, True]
        out = _apply_filters(db, rows, None, None, llm, "desc")
        assert [r["id"] for r in out] == ["3", "1"]
        assert db.stats().skipped == 1  # the "drop" row

    def test_llm_applied_to_likes(self, db):
        _insert(db, [("9", "like", None, "liked crypto post")])
        llm = MagicMock()
        llm.classify_batch.return_value = [True]
        out = _apply_filters(db, self._rows(db), None, None, llm, "crypto")
        assert len(out) == 1
        assert out[0]["type"] == "like"
        # the like's stored text is what gets classified
        texts, _ = llm.classify_batch.call_args.args
        assert texts == ["liked crypto post"]

    def test_date_filter_leaves_out_of_range_pending(self, db):
        _insert(db, [("1", "tweet", DATE_2024, "new")])  # excluded by before-2024
        rows = _apply_filters(db, self._rows(db), BEFORE_2024, None, None, "")
        assert rows == []
        # Out-of-range items are NOT skipped — they stay pending for a future run.
        assert db.stats().pending == 1
        assert db.stats().skipped == 0

    def test_llm_and_date_only_classifies_in_range(self, db):
        _insert(db, [
            ("1", "tweet", DATE_2023, "in range"),
            ("2", "tweet", DATE_2024, "out of range"),
        ])
        llm = MagicMock()
        llm.classify_batch.return_value = [True]  # one item reaches the LLM
        out = _apply_filters(db, self._rows(db), BEFORE_2024, None, llm, "desc")
        assert [r["id"] for r in out] == ["1"]
        texts, _ = llm.classify_batch.call_args.args
        assert texts == ["in range"]  # the 2024 item never reaches the LLM

    def test_empty_text_defaults_to_empty_string(self, db):
        _insert(db, [("1", "tweet", None, None)])
        llm = MagicMock()
        llm.classify_batch.return_value = [True]
        _apply_filters(db, self._rows(db), None, None, llm, "desc")
        texts, _ = llm.classify_batch.call_args.args
        assert texts == [""]

    def test_date_and_llm_combined(self, db):
        _insert(db, [
            ("1", "tweet", DATE_2023, "crypto"),
            ("2", "tweet", DATE_2024, "crypto"),  # too new
        ])
        llm = MagicMock()
        llm.classify_batch.return_value = [True]
        rows = _apply_filters(db, self._rows(db), BEFORE_2024, None, llm, "crypto")
        assert len(rows) == 1
        assert rows[0]["id"] == "1"

    def test_empty_batch_with_llm_not_called(self, db):
        llm = MagicMock()
        rows = _apply_filters(db, [], None, None, llm, "desc")
        assert rows == []
        llm.classify_batch.assert_not_called()


# ---------------------------------------------------------------------------
# _process_one
# ---------------------------------------------------------------------------

class TestProcessOne:
    async def test_like_calls_unlike_tweet(self, cfg):
        page = MagicMock()
        with patch("twitter_cleaner.worker.runner.actions.unlike_tweet", new_callable=AsyncMock) as mock:
            mock.return_value = "done"
            result = await _process_one(page, "123", "like", cfg)
        assert result == "done"
        args, kwargs = mock.call_args
        assert args[0] is page
        assert args[1] == "123"
        assert kwargs["dry_run"] is False

    async def test_retweet_calls_undo_retweet(self, cfg):
        page = MagicMock()
        with patch("twitter_cleaner.worker.runner.actions.undo_retweet", new_callable=AsyncMock) as mock:
            mock.return_value = "done"
            result = await _process_one(page, "123", "retweet", cfg)
        assert result == "done"
        args, kwargs = mock.call_args
        assert args[0] is page
        assert args[1] == "123"
        assert args[2] == "testuser"
        assert kwargs["dry_run"] is False

    async def test_tweet_calls_delete_tweet(self, cfg):
        page = MagicMock()
        with patch("twitter_cleaner.worker.runner.actions.delete_tweet", new_callable=AsyncMock) as mock:
            mock.return_value = "done"
            result = await _process_one(page, "123", "tweet", cfg)
        assert result == "done"
        args, kwargs = mock.call_args
        assert args[0] is page
        assert args[1] == "123"
        assert args[2] == "testuser"
        assert kwargs["dry_run"] is False

    async def test_reply_calls_delete_tweet(self, cfg):
        with patch("twitter_cleaner.worker.runner.actions.delete_tweet", new_callable=AsyncMock) as mock:
            mock.return_value = "skipped"
            result = await _process_one(MagicMock(), "55", "reply", cfg)
        assert result == "skipped"

    async def test_quote_calls_delete_tweet(self, cfg):
        with patch("twitter_cleaner.worker.runner.actions.delete_tweet", new_callable=AsyncMock) as mock:
            mock.return_value = "failed"
            result = await _process_one(MagicMock(), "66", "quote", cfg)
        assert result == "failed"

    async def test_dry_run_forwarded(self, dry_cfg):
        with patch("twitter_cleaner.worker.runner.actions.delete_tweet", new_callable=AsyncMock) as mock:
            mock.return_value = "done"
            await _process_one(MagicMock(), "1", "tweet", dry_cfg)
        _, kwargs = mock.call_args
        assert kwargs["dry_run"] is True


# ---------------------------------------------------------------------------
# run_deletion — end-to-end orchestration across command/filter combinations.
#
# We stub the live progress UI and _process_one (no browser), then drive the
# real filtering + DB-marking logic against a real ProgressDB so we can assert
# exactly which items get deleted / skipped / left pending for every combo of
# --type, --before/--after, --filter (LLM), and --dry-run.
# ---------------------------------------------------------------------------

class _StubProgress:
    """Drop-in for DeletionProgress: a no-op context manager."""

    def __init__(self, *_a, **_k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def update(self, *_a, **_k):
        pass

    def stop(self):
        pass


def _llm(returns):
    m = MagicMock()
    m.classify_batch.return_value = returns
    return m


def _llm_matching(predicate):
    """A fake LLM that decides by tweet content, so tests don't depend on the
    DB's id-DESC ordering of the batch it's handed."""
    m = MagicMock()

    def classify(texts, desc, on_progress=None):
        return [bool(predicate(t)) for t in texts]

    m.classify_batch.side_effect = classify
    return m


async def _run(db, cfg, results_by_id=None, **kwargs):
    """Drive run_deletion with a stubbed UI and a scripted _process_one."""
    results_by_id = results_by_id or {}

    async def fake_process(page, tweet_id, row_type, config):
        return results_by_id.get(tweet_id, "done")

    with patch("twitter_cleaner.worker.runner._process_one", side_effect=fake_process), \
         patch("twitter_cleaner.worker.runner.DeletionProgress", _StubProgress):
        await run_deletion(page=MagicMock(), db=db, config=cfg, **kwargs)


class TestRunDeletionIntegration:
    async def test_no_filters_deletes_all_pending(self, db, cfg):
        _insert(db, [("1", "tweet", None, "a"), ("2", "like", None, "b")])
        await _run(db, cfg)
        assert db.stats().done == 2
        assert db.stats().pending == 0

    async def test_type_filter_only_touches_that_type(self, db, cfg):
        _insert(db, [("1", "tweet", None, "a"), ("2", "like", None, "b")])
        await _run(db, cfg, item_types=["like"])
        by_type = db.stats_by_type()
        assert by_type["like"].done == 1
        assert by_type["tweet"].pending == 1  # untouched
        assert by_type["tweet"].done == 0

    async def test_multiple_type_filter(self, db, cfg):
        _insert(db, [
            ("1", "tweet", None, "a"),
            ("2", "reply", None, "b"),
            ("3", "like", None, "c"),
        ])
        await _run(db, cfg, item_types=["tweet", "reply"])
        by_type = db.stats_by_type()
        assert by_type["tweet"].done == 1
        assert by_type["reply"].done == 1
        assert by_type["like"].pending == 1

    async def test_date_filter_deletes_only_in_range(self, db, cfg):
        _insert(db, [
            ("1", "tweet", DATE_2022, "old"),
            ("2", "tweet", DATE_2023, "mid"),
            ("3", "tweet", DATE_2024, "new"),
        ])
        await _run(db, cfg, before_date=BEFORE_2024, after_date=AFTER_2022)
        # only 2023 is strictly between 2022 and 2024
        assert db._conn.execute("SELECT status FROM items WHERE id='2'").fetchone()[0] == "done"
        assert db._conn.execute("SELECT status FROM items WHERE id='1'").fetchone()[0] == "pending"
        assert db._conn.execute("SELECT status FROM items WHERE id='3'").fetchone()[0] == "pending"

    async def test_llm_filter_deletes_matches_skips_rest(self, db, cfg):
        _insert(db, [
            ("1", "tweet", None, "crypto scam"),
            ("2", "tweet", None, "good morning"),
        ])
        await _run(db, cfg, llm_filter=_llm_matching(lambda t: "crypto" in t),
                   llm_description="crypto")
        assert db._conn.execute("SELECT status FROM items WHERE id='1'").fetchone()[0] == "done"
        assert db._conn.execute("SELECT status FROM items WHERE id='2'").fetchone()[0] == "skipped"

    async def test_llm_and_date_combined(self, db, cfg):
        _insert(db, [
            ("1", "tweet", DATE_2023, "crypto"),   # in range + match → deleted
            ("2", "tweet", DATE_2024, "crypto"),   # out of range → left pending
            ("3", "tweet", DATE_2023, "hello"),    # in range, no match → skipped
        ])
        await _run(db, cfg, before_date=BEFORE_2024,
                   llm_filter=_llm_matching(lambda t: "crypto" in t), llm_description="crypto")
        status = lambda i: db._conn.execute("SELECT status FROM items WHERE id=?", (i,)).fetchone()[0]
        assert status("1") == "done"
        assert status("2") == "pending"
        assert status("3") == "skipped"

    async def test_llm_filter_on_likes(self, db, cfg):
        _insert(db, [
            ("10", "like", None, "liked a crypto post"),
            ("11", "like", None, "liked a puppy pic"),
        ])
        await _run(db, cfg, item_types=["like"],
                   llm_filter=_llm_matching(lambda t: "crypto" in t), llm_description="crypto")
        status = lambda i: db._conn.execute("SELECT status FROM items WHERE id=?", (i,)).fetchone()[0]
        assert status("10") == "done"
        assert status("11") == "skipped"

    async def test_failed_item_retried_until_exhausted(self, db, cfg):
        # No filters → the batching path re-fetches pending/failed items with
        # retry_count < 3, so a perpetually-failing item burns all 3 attempts
        # in a single run and ends 'failed'.
        _insert(db, [("1", "tweet", None, "a")])
        await _run(db, cfg, results_by_id={"1": "failed"})
        row = db._conn.execute("SELECT status, retry_count FROM items WHERE id='1'").fetchone()
        assert row[0] == "failed"
        assert row[1] == 3

    async def test_failed_item_with_filter_processed_once(self, db, cfg):
        # Filtered path pre-fetches a fixed work list, so each item is attempted
        # exactly once even if it fails.
        _insert(db, [("1", "tweet", DATE_2023, "a")])
        await _run(db, cfg, before_date=BEFORE_2024, results_by_id={"1": "failed"})
        row = db._conn.execute("SELECT status, retry_count FROM items WHERE id='1'").fetchone()
        assert row[0] == "failed"
        assert row[1] == 1

    async def test_skipped_item_marked_skipped(self, db, cfg):
        _insert(db, [("1", "tweet", None, "a")])
        await _run(db, cfg, results_by_id={"1": "skipped"})
        assert db._conn.execute("SELECT status FROM items WHERE id='1'").fetchone()[0] == "skipped"

    async def test_blocked_stops_and_leaves_rest_pending(self, db, cfg):
        # With filters active the whole work list is pre-fetched; a block on the
        # first item must leave everything (including itself) pending.
        _insert(db, [
            ("1", "tweet", DATE_2023, "a"),
            ("2", "tweet", DATE_2023, "b"),
        ])
        await _run(db, cfg, before_date=BEFORE_2024,
                   results_by_id={"2": "blocked"})  # id 2 sorts first (desc)
        # id 2 blocked → stop immediately; id 1 never processed.
        assert db.stats().done == 0
        assert db.stats().pending == 2


class TestRunDeletionDryRun:
    async def test_dry_run_writes_nothing_to_db(self, db, dry_cfg):
        _insert(db, [("1", "tweet", None, "a"), ("2", "like", None, "b")])
        await _run(db, dry_cfg)
        # Dry run must not mutate the DB — everything stays pending.
        assert db.stats().pending == 2
        assert db.stats().done == 0

    async def test_dry_run_llm_does_not_skip(self, db, dry_cfg):
        _insert(db, [("1", "tweet", None, "match"), ("2", "tweet", None, "nomatch")])
        await _run(db, dry_cfg, llm_filter=_llm([True, False]), llm_description="x")
        # Non-matches are excluded from the run but NOT persisted as skipped.
        assert db.stats().skipped == 0
        assert db.stats().pending == 2

    async def test_dry_run_with_date_filter_runs_clean(self, db, dry_cfg):
        _insert(db, [
            ("1", "tweet", DATE_2022, "old"),
            ("2", "tweet", DATE_2024, "new"),
        ])
        await _run(db, dry_cfg, before_date=BEFORE_2024)
        assert db.stats().pending == 2
        assert db.stats().done == 0
