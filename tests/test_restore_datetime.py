"""Tests for session age calculation with timezone-naive and timezone-aware datetimes."""

from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from cli_orchestrator.manager_features.restore import SessionManagerRestoreMixin


class TestSessionAgeSeconds:
    mixin = SessionManagerRestoreMixin()

    def test_none_returns_none(self):
        assert self.mixin._session_age_seconds(None) is None

    def test_empty_string_returns_none(self):
        assert self.mixin._session_age_seconds("") is None

    def test_naive_datetime_returns_positive(self):
        past = (datetime.now() - timedelta(seconds=60)).isoformat(timespec="seconds")
        age = self.mixin._session_age_seconds(past)
        assert age is not None
        assert 55 < age < 70  # ~60s, allow clock drift

    def test_aware_datetime_returns_positive(self):
        past = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(timespec="seconds")
        age = self.mixin._session_age_seconds(past)
        assert age is not None
        assert 115 < age < 130

    def test_future_datetime_returns_negative(self):
        future = (datetime.now() + timedelta(seconds=30)).isoformat(timespec="seconds")
        age = self.mixin._session_age_seconds(future)
        assert age is not None
        assert age < 0

    def test_aware_with_offset(self):
        tz = timezone(timedelta(hours=8))
        past = (datetime.now(tz) - timedelta(seconds=90)).isoformat(timespec="seconds")
        age = self.mixin._session_age_seconds(past)
        assert age is not None
        assert 85 < age < 100

    def test_invalid_format_raises(self):
        try:
            self.mixin._session_age_seconds("not-a-date")
            assert False, "Expected exception"
        except (ValueError, TypeError):
            pass
