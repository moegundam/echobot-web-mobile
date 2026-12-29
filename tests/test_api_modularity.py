"""Guard the API split in source bundles and shallow checkouts alike."""
import ast
from pathlib import Path


def test_api_split_keeps_unique_cases():
    root = Path(__file__).parent
    owners = {}
    for path in [root / "test_app_api.py", *sorted(root.glob("test_api_*.py"))]:
        for cls in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(cls, ast.ClassDef):
                continue
            for method in cls.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith("test_"):
                    assert method.name not in owners, (method.name, owners.get(method.name), path)
                    owners[method.name] = path
    assert len(owners) >= 144


def test_old_fixture_imports_are_still_available():
    import app_api_fixtures
    import test_app_api

    for name in ("build_test_context", "build_test_tts_service", "FakeASRService"):
        assert getattr(test_app_api, name) is getattr(app_api_fixtures, name)
