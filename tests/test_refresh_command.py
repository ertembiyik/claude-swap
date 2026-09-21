"""``cswap refresh``: fetch usage on demand, one account at a time.

``list`` serves a cached measurement while an account is fresh, not poll-due,
or backing off after a failure. After a usage-endpoint 429 that backoff is an
hour or more, and nothing lets the user ask again. ``refresh`` bypasses those
gates, keeps every account's fetch independent, and reports a rate-limited
account's server-side ``Retry-After`` deadline.
"""

import json
import re
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from claude_swap import cli
from claude_swap.json_output import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED
from claude_swap.settings import settings_path
from claude_swap.switcher import (
    ClaudeAccountSwitcher,
    _deadline_note,
    _refresh_outcome_lines,
)
from claude_swap.usage_store import FetchRecord

USAGE_1 = {"five_hour": {"pct": 40.0}, "seven_day": {"pct": 10.0}}
USAGE_2 = {"five_hour": {"pct": 90.0}, "seven_day": {"pct": 60.0}}


def _creds(tag: str) -> str:
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"at-{tag}", "refreshToken": f"rt-{tag}",
        "expiresAt": int((time.time() + 3600) * 1000),
    }})


INFOS = [
    (1, "account1@example.com", "", "", True, _creds("1"), ""),
    (2, "account2@example.com", "", "", False, _creds("2"), ""),
]


@pytest.fixture
def switcher(temp_home, sample_sequence_data):
    sw = ClaudeAccountSwitcher()
    sw._setup_directories()
    sw._write_json(sw.sequence_file, sample_sequence_data)
    return sw


def _run(sw, outcomes: dict[str, FetchRecord], identifiers=None, capsys=None):
    """Run ``refresh_usage`` with canned per-account fetch outcomes; returns
    ``(exit_code, output, fetched slot numbers)``."""
    fetched: list[str] = []

    def fetch(info, rejected_fp=None, last_usage=None):
        fetched.append(str(info[0]))
        return outcomes[str(info[0])]

    with patch.object(sw, "_build_accounts_info", return_value=list(INFOS)), \
         patch.object(sw, "_fetch_account_usage", side_effect=fetch):
        code = sw.refresh_usage(identifiers)
    captured = capsys.readouterr() if capsys else None
    text = (captured.out + captured.err) if captured else ""
    return code, re.sub(r"\x1b\[[0-9;]*m", "", text), fetched


class TestRefresh:
    def test_fetches_past_the_serve_ttl_and_a_429_backoff(self, switcher, capsys):
        """A fresh measurement and an hour-long 429 backoff both gate ``list``;
        neither gates ``refresh``."""
        code, _, fetched = _run(switcher, {
            "1": FetchRecord(usage=USAGE_1),
            "2": FetchRecord(error="http-429", retry_after_s=3600.0),
        }, capsys=capsys)
        assert code == 1 and fetched == ["1", "2"]
        entries = switcher._usage_store.entries(
            {"1": ("account1@example.com", ""), "2": ("account2@example.com", "")}
        )
        assert entries["1"].fresh(time.time())
        assert entries["2"].in_backoff(time.time())
        # Right away again: slot 1 is fresh, slot 2 is backing off.
        code, _, fetched = _run(switcher, {
            "1": FetchRecord(usage=USAGE_1),
            "2": FetchRecord(usage=USAGE_2),
        }, capsys=capsys)
        assert code == 0 and fetched == ["1", "2"]

    def test_one_accounts_429_does_not_block_the_other(self, switcher, capsys):
        code, out, _ = _run(switcher, {
            "1": FetchRecord(error="http-429", retry_after_s=1800.0),
            "2": FetchRecord(usage=USAGE_2),
        }, capsys=capsys)
        assert code == 1
        one, two = out.split("  2: ")
        assert "rate limited (HTTP 429)" in one
        assert "the server allows a retry after" in one
        assert re.search(r"\(in (29|30)m\)", one)
        assert "90%" in two and "429" not in two

    def test_429_without_retry_after_reports_the_local_backoff(self, switcher, capsys):
        _, out, _ = _run(switcher, {
            "1": FetchRecord(error="http-429"),
            "2": FetchRecord(usage=USAGE_2),
        }, capsys=capsys)
        assert "no usable Retry-After from the server; backing off until" in out

    def test_a_zero_retry_after_reports_the_local_backoff(self, switcher, capsys):
        """``Retry-After: 0`` on a 429 is the saturated-budget edge: the store
        backs off on its own there, so "retry now" would send the user
        straight back into the same 429."""
        _, out, _ = _run(switcher, {
            "1": FetchRecord(error="http-429", retry_after_s=0.0),
            "2": FetchRecord(usage=USAGE_2),
        }, capsys=capsys)
        one, _two = out.split("  2: ")
        assert "the server allows a retry after" not in one
        assert "no usable Retry-After from the server; backing off until" in one

    def test_each_account_is_recorded_before_the_next_is_fetched(self, switcher, capsys):
        """One at a time: by the time account 2 is asked for, account 1's
        answer is already in the store and on screen."""
        seen: dict[str, object] = {}

        def fetch(info, rejected_fp=None, last_usage=None):
            if str(info[0]) == "2":
                entries = switcher._usage_store.entries(
                    {"1": ("account1@example.com", "")}
                )
                seen["first_recorded"] = entries["1"].fresh(time.time())
                seen["first_printed"] = capsys.readouterr().out
            return FetchRecord(usage=USAGE_1)

        with patch.object(switcher, "_build_accounts_info", return_value=list(INFOS)), \
             patch.object(switcher, "_fetch_account_usage", side_effect=fetch):
            assert switcher.refresh_usage(None) == 0
        assert seen["first_recorded"] is True
        assert "40%" in seen["first_printed"]

    def test_oversized_retry_after_falls_back_to_the_local_backoff(self, switcher, capsys):
        """A Retry-After no clock can show must not abort the command."""
        code, out, _ = _run(switcher, {
            "1": FetchRecord(error="http-429", retry_after_s=1e20),
            "2": FetchRecord(usage=USAGE_2),
        }, capsys=capsys)
        assert code == 1
        one, two = out.split("  2: ")
        assert "rate limited (HTTP 429)" in one
        assert "the server allows a retry after" not in one
        assert "90%" in two

    def test_deadline_overflowing_local_time_is_unshowable(self):
        """A year-9999 UTC deadline is valid until it moves east of UTC."""
        with patch("claude_swap.oauth.format_reset", side_effect=OverflowError):
            assert _deadline_note(time.time() + 60) is None

    def test_api_key_account_never_shows_a_last_seen_row(self):
        entry = SimpleNamespace(sentinel=USAGE_API_KEY, backoff_until=None)
        with patch("claude_swap.switcher.last_seen_note", return_value="last seen 40% used"):
            lines, ok = _refresh_outcome_lines(entry, None)
        assert not ok
        assert not any("last seen" in line for line in lines)

    def test_empty_roster_is_a_failure(self, switcher, capsys):
        with patch.object(switcher, "_build_accounts_info", return_value=[]):
            assert switcher.refresh_usage() == 1
        assert "No accounts are managed yet." in capsys.readouterr().out

    def test_failure_keeps_serving_the_last_measurement(self, switcher, capsys):
        _run(switcher, {"1": FetchRecord(usage=USAGE_1),
                        "2": FetchRecord(usage=USAGE_2)}, capsys=capsys)
        _, out, _ = _run(switcher, {
            "1": FetchRecord(error="timeout"),
            "2": FetchRecord(usage=USAGE_2),
        }, capsys=capsys)
        assert "refresh failed (timeout)" in out
        assert "last seen 40% used" in out

    def test_selects_by_number_alias_or_email(self, switcher, capsys):
        outcomes = {"1": FetchRecord(usage=USAGE_1), "2": FetchRecord(usage=USAGE_2)}
        _, out, fetched = _run(switcher, outcomes, ["2"], capsys=capsys)
        assert fetched == ["2"] and "  1: " not in out
        _, _, fetched = _run(switcher, outcomes, ["account1@example.com", "2"], capsys=capsys)
        assert fetched == ["1", "2"]

    @pytest.mark.parametrize("mode,tagged", [("auto", False), ("on", True), ("off", False)])
    def test_org_tag_follows_ui_org_tag(self, switcher, capsys, mode, tagged):
        """The rows are ``list``'s rows, so ``ui.orgTag`` decides the tag: two
        accounts with different emails carry none unless it is ``on``."""
        settings_path(switcher.backup_dir).write_text(json.dumps({"ui": {"orgTag": mode}}))
        _, out, _ = _run(switcher, {
            "1": FetchRecord(usage=USAGE_1), "2": FetchRecord(usage=USAGE_2),
        }, capsys=capsys)
        assert ("[personal]" in out) is tagged
        # A hidden tag leaves no stray space behind.
        assert ("  2: account2@example.com\n" in out) is not tagged

    def test_unknown_account_is_an_error(self, switcher, capsys):
        code, out, fetched = _run(switcher, {}, ["nobody@example.com"], capsys=capsys)
        assert code == 1 and fetched == []
        assert "account not found: nobody@example.com" in out

    def test_dead_token_is_reported_not_fetched(self, switcher, capsys):
        store = switcher._usage_store
        ident = {"1": ("account1@example.com", ""), "2": ("account2@example.com", "")}
        claims = store.reserve(["1"], ident, respect_plans=False)
        store.record({"1": FetchRecord(error="invalid_grant", struck_fp=None)}, ident, claims)
        code, out, fetched = _run(switcher, {"2": FetchRecord(usage=USAGE_2)}, capsys=capsys)
        assert code == 1 and fetched == ["2"]
        assert "re-login needed" in out


class TestRefreshCli:
    def test_dispatched_from_main(self, temp_home):
        with patch("claude_swap.cli._refresh_command") as fn, \
             patch.object(sys, "argv", ["claude-swap", "refresh", "2"]):
            cli.main()
        fn.assert_called_once_with(["2"])

    def test_exit_code_follows_the_switcher(self, temp_home):
        with patch("claude_swap.cli.ClaudeAccountSwitcher") as cls, \
             patch("claude_swap.cli._guard_root"):
            cls.return_value.refresh_usage.return_value = 1
            with pytest.raises(SystemExit) as exc:
                cli._refresh_command(["1", "--debug"])
        assert exc.value.code == 1
        cls.return_value.refresh_usage.assert_called_once_with(["1"])

    def test_listed_in_help(self, temp_home, capsys):
        with patch.object(sys, "argv", ["claude-swap", "--help"]), \
             pytest.raises(SystemExit):
            cli.main()
        assert "refresh [num|email ...]" in capsys.readouterr().out
