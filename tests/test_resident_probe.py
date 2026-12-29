import pytest

from scripts.resident_probe import resident_context, request_body


def test_probe_preserves_only_the_requested_resident_context():
    model = {"name": "fixture", "context_length": 98304}
    context = resident_context({"models": [model]}, "fixture")
    body = request_body("fixture", context, extended=True)
    assert body["options"]["num_ctx"] == 98304
    assert body["options"]["num_predict"] == 12
    assert len(body["messages"]) == 1
    assert len(body["messages"][0]["content"]) < 3000
    for rows in ([], [model, model], [dict(model, name="another")], [dict(model, context_length=None)]):
        with pytest.raises(ValueError):
            resident_context({"models": rows}, "fixture")
