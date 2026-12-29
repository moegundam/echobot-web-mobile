from unittest.mock import patch

from echobot.memory import MemoryScopeContext, ScopedMemoryService


def test_unfiltered_preview_only_fetches_the_requested_page(tmp_path):
    service = ScopedMemoryService(tmp_path / "preview.sqlite3", owner_user_id="alpha")
    try:
        context = MemoryScopeContext(owner_user_id="alpha", session_name="demo")
        repo = service.repository
        with patch.object(repo, "iter_search_candidates", wraps=repo.iter_search_candidates) as fetch:
            service.inspect_context(context=context, query="  ", max_results=7)
            assert fetch.call_args.kwargs.get("max_entries") == 7
    finally:
        service.close()
