"""O Starlette renomeou 422 e 413; os nomes antigos avisam em toda execução e somem na próxima versão."""
from pathlib import Path

import pytest
from starlette import status

APP = Path(__file__).resolve().parent.parent / "app"
DEPRECATED = {
    "HTTP_422_UNPROCESSABLE_ENTITY": "HTTP_422_UNPROCESSABLE_CONTENT",
    "HTTP_413_REQUEST_ENTITY_TOO_LARGE": "HTTP_413_CONTENT_TOO_LARGE",
}


def test_app_does_not_use_the_deprecated_constants():
    found = {
        f"{path.relative_to(APP.parent)}: {name}"
        for path in APP.rglob("*.py")
        for name in DEPRECATED
        if name in path.read_text(encoding="utf-8")
    }
    assert not found, f"Use o nome novo ({', '.join(DEPRECATED.values())}): {sorted(found)}"


def test_the_new_names_exist_and_keep_the_status_codes():
    assert status.HTTP_422_UNPROCESSABLE_CONTENT == 422
    assert status.HTTP_413_CONTENT_TOO_LARGE == 413


@pytest.mark.filterwarnings("error::DeprecationWarning")
def test_the_new_names_do_not_warn():
    assert getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT") == 422
    assert getattr(status, "HTTP_413_CONTENT_TOO_LARGE") == 413
