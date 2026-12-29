"""Additive availability metadata should never reveal a provider error."""
import asyncio
import json
from unittest.mock import patch

from test_guided_overview import _overview, _profile, _row


def test_review_counts_distinguish_disabled_empty_partial_and_failed():
    data, calls = asyncio.run(_overview([], _profile()))
    assert calls == 1
    assert data["review_state"] == {"memory": "disabled", "tools": "disabled"}
    assert data["pending_memory"] is None and data["pending_tools"] is None
    module = "echobot.app.services.admin_overview."
    for count in (0, 3, 500):
        with patch(module + "_memory_count", return_value=count), patch(
            module + "_tool_count", side_effect=RuntimeError("private detail"),
        ):
            data, calls = asyncio.run(_overview([], _profile()))
        assert calls == 1 and data["review_state"] == {"memory": "ready", "tools": "unavailable"}
        assert data["pending_tools"] is None and data["pending_memory"] == count
        assert "private detail" not in json.dumps(data)


def test_recent_defers_only_an_untouched_default_without_removing_it():
    for default in (_row("default"), _row("default", messages=1), _row("default", role="reader")):
        rows = [default, _row("work", messages=3)]
        data, calls = asyncio.run(_overview(rows, _profile()))
        blank = default.message_count == 0 and default.metadata["role_name"] == "default"
        assert calls == 1
        assert [row["name"] for row in data["recent"]] == (["work", "default"] if blank else ["default", "work"])
        assert rows[0] == default
