from app.infrastructure.settings import Settings
from app.main import OPENAPI_TAGS, create_app


def _used_tags(schema: dict) -> set[str]:
    return {
        tag
        for path_item in schema["paths"].values()
        for operation in path_item.values()
        for tag in operation.get("tags", [])
    }


def test_declared_openapi_tags_match_the_tags_used_by_routers() -> None:
    schema = create_app(Settings(_env_file=None)).openapi()

    declared = {tag["name"] for tag in OPENAPI_TAGS}
    used = _used_tags(schema)

    assert used - declared == set(), "tags usadas sem descrição no Swagger"
    assert declared - used == set(), "tags declaradas que nenhum router usa"
    assert len(declared) == len(OPENAPI_TAGS)
    assert all(tag["description"] for tag in OPENAPI_TAGS)
