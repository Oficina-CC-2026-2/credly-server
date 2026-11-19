from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[1]


def test_alembic_graph_has_a_single_head() -> None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))

    heads = ScriptDirectory.from_config(config).get_heads()

    # `alembic upgrade head` (CI, README, serviço `migrate` da homologação) falha
    # com "Multiple head revisions" se duas branches ficarem sem merge.
    assert len(heads) == 1, f"merge as heads do alembic: {heads}"
