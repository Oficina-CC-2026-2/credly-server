"""O README descreve o que o código faz hoje: se divergir, estes testes quebram.

Cobre as divergências apontadas na avaliação técnica (comando do seed, empresas e usuários
do seed, número de endpoints, trecho sobre SQLite, estrutura de pastas) e impede que voltem.
"""
import ast
import importlib.util
import re
import sqlite3
from pathlib import Path

import pytest

from app.db import seed, seed_demo
from app.db.postgres.models import TripStatus
from app.infrastructure.settings import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
METHODS = "GET|POST|PUT|PATCH|DELETE"
HTTP_METHODS = ("get", "post", "put", "patch", "delete")


def section(start: str, end: str) -> str:
    """Trecho do README entre dois títulos."""
    begin = README.index(start)
    stop = README.find(end, begin + len(start))
    return README[begin:] if stop == -1 else README[begin:stop]


def normalized(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path.split("?")[0].rstrip("/") or "/")


@pytest.fixture(scope="module")
def openapi() -> dict:
    return create_app(Settings(jwt_secret="x" * 40, _env_file=None)).openapi()


def test_every_python_module_command_in_the_readme_exists():
    modules = set(re.findall(r"-m (app(?:\.\w+)+)", README))
    assert {"app.db.seed", "app.db.seed_demo"} <= modules
    for module in sorted(modules):
        assert importlib.util.find_spec(module) is not None, f"README manda rodar {module}, que não existe"


def test_quick_start_without_docker_runs_the_same_seeds_as_the_compose_seed_service():
    compose_command = re.search(r'command: \["sh", "-c", "(.+)"\]', COMPOSE).group(1)
    expected = re.findall(r"python -m (app\.db\.\w+)", compose_command)
    assert expected == ["app.db.seed", "app.db.seed_demo", "app.db.seed_notifications"]

    option_b = section("#### Opção B", "### 3. Acessar o sistema")
    assert re.findall(r"-m (app\.db\.\w+)", option_b) == expected


def test_demo_companies_and_accounts_in_the_readme_are_the_ones_the_seeds_create():
    for tenant in seed_demo.TENANTS:
        assert tenant.nome in README, f"empresa de demonstração {tenant.nome!r} ausente no README"
        assert f"admin@{tenant.dominio}" in README
    assert "Aurora Alimentos" not in README and "Boreal Tecnologia" not in README


def test_every_account_in_the_readme_exists_in_a_seed():
    tree = ast.parse((ROOT / "app/db/seed.py").read_text(encoding="utf-8"))
    seeded = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.fullmatch(r"[\w.+-]+@[\w.-]+\.\w+", node.value)
    }
    for tenant in seed_demo.TENANTS:
        seeded |= {f"{local}@{tenant.dominio}" for local in ("admin", "financeiro1", "colaborador")}
    mentioned = set(re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", README))
    placeholders = {email for email in mentioned if email.endswith("@exemplo.com")}
    unknown = mentioned - seeded - placeholders
    assert not unknown, f"contas citadas no README que nenhum seed cria: {sorted(unknown)}"


@pytest.fixture(scope="module")
def seeded_sqlite(tmp_path_factory) -> sqlite3.Connection:
    """Roda o seed como o README manda para SQLite e abre o banco resultante."""
    path = tmp_path_factory.mktemp("seed") / "credly_dev.db"
    seed._seed_sqlite_sync(f"sqlite:///{path}")
    connection = sqlite3.connect(path)
    yield connection
    connection.close()


def test_seed_users_table_matches_the_database_the_seed_creates(seeded_sqlite):
    table = section("## Usuários do seed", "## API HTTP")
    rows = re.findall(r"^\| (.+?) \| `(.+?)` \| `(.+?)` \| (.+?) \|$", table, re.M)
    assert len(rows) == 7
    for name, email, role, tenant in rows:
        found = seeded_sqlite.execute(
            'SELECT u.name, u.role, t.name FROM "user" u LEFT JOIN tenant t ON t.id = u.tenant_id '
            "WHERE u.email = ?",
            (email,),
        ).fetchone()
        assert found is not None, f"{email} não foi criado pelo seed"
        assert (found[0], found[1]) == (name, role)
        assert (found[2] or "sem tenant") == tenant
    assert seeded_sqlite.execute('SELECT count(*) FROM "user"').fetchone()[0] == len(rows)


def test_sqlite_section_only_promises_what_the_code_does(seeded_sqlite):
    """O seed cria as tabelas sozinho no SQLite (create_all); as migrations do Alembic são do Postgres."""
    block = section("## Rodando sem Docker, com SQLite", "\n## ")
    assert "sqlite+aiosqlite:///" in block and "app.db.seed" in block
    assert "Alembic" in block, "a seção de SQLite precisa dizer que as migrations do Alembic são do PostgreSQL"
    tables = {row[0] for row in seeded_sqlite.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"tenant", "user", "trip", "expense"} <= tables
    for limit in ("RLS", "Redis", "MongoDB", "MinIO"):
        assert limit in block, f"a seção de SQLite precisa dizer o que ele não cobre ({limit})"


def test_documented_routes_exist_in_the_openapi(openapi):
    real = {
        (method.upper(), normalized(path))
        for path, item in openapi["paths"].items()
        for method in item
        if method in HTTP_METHODS
    }
    documented = set()
    for method, path in re.findall(rf"\|\s*({METHODS})\s*\|\s*`(/[^`]*)`", README):
        documented.add((method, normalized(path)))
    for method, path in re.findall(rf"`({METHODS}) (/[^`\s]*)`", README):
        documented.add((method, normalized(path)))
    for method, path in re.findall(rf"-X ({METHODS}) http://localhost:8000(/[^\s'\"]*)", README):
        documented.add((method, normalized(path)))
    for path in re.findall(r"curl http://localhost:8000(/[^\s'\"]*)", README):
        documented.add(("GET", normalized(path)))
    assert len(documented) >= 20
    missing = sorted(documented - real)
    assert not missing, f"rotas do README que a API não tem: {missing}"


def test_readme_does_not_claim_a_wrong_number_of_endpoints(openapi):
    operations = sum(1 for item in openapi["paths"].values() for method in item if method in HTTP_METHODS)
    for number in re.findall(r"(\d+)\s+(?:endpoints|operações|rotas)", README, re.I):
        assert int(number) == operations, f"README diz {number}, a API tem {operations}"
    assert "68 Endpoints" not in README


def test_system_and_auth_route_tables_list_every_route_of_their_group(openapi):
    system = section("### Rotas de sistema", "### Rotas de autenticação")
    for path, item in openapi["paths"].items():
        if path == "/" or path.startswith("/health"):
            assert f"`{path}`" in system, f"{path} falta na tabela de rotas de sistema"
    auth = section("### Rotas de autenticação", "#### Login")
    for path in openapi["paths"]:
        if path.startswith("/auth/"):
            assert f"`{path}`" in auth, f"{path} falta na tabela de rotas de autenticação"


def test_paths_mentioned_in_the_readme_exist():
    paths = set(re.findall(r"`((?:app|docs|tests|alembic|scripts|deploy|docker|migrations)/[\w./-]*)`", README))
    paths |= set(re.findall(r"\]\(((?:docs|app|tests)/[\w./-]+)\)", README))
    assert "docs/adr/001-multi-tenancy.md" in paths
    for path in sorted(paths):
        assert (ROOT / path).exists(), f"README cita {path}, que não existe"
    assert "migrations/" not in README.replace("alembic/versions/", "")


def test_architecture_tree_matches_the_directories_of_app():
    block = re.search(r"```text\n(app/\n.*?)```", README, re.S).group(1)
    stack: list[str] = ["app"]
    checked = 0
    for line in block.splitlines()[1:]:
        match = re.match(r"^((?:│   |    )*)(?:├── |└── )([\w./]+)", line)
        if not match:
            continue
        depth = len(match.group(1)) // 4
        name = match.group(2).rstrip("/")
        stack = stack[: depth + 1]
        target = ROOT.joinpath(*stack, name)
        assert target.exists(), f"a árvore do README cita {'/'.join(stack + [name])}, que não existe"
        stack.append(name)
        checked += 1
    assert checked >= 20
    assert not list((ROOT / "app").rglob("test_*.py")), "app/ não deve ter módulos de teste"
    assert "test_s1_0" not in block


def test_trip_model_section_lists_every_trip_status():
    bullet = re.search(r"^- `Trip`:.*?(?=\n- |\n\n)", README, re.S | re.M).group(0)
    for status in TripStatus:
        assert f"`{status.value}`" in bullet, f"status {status.value} falta na descrição de Trip"


def test_environment_variable_table_matches_the_settings():
    """Toda variável da tabela existe em Settings e o padrão documentado é o padrão real."""
    table = section("| Variável | Finalidade | Padrão |", "O Compose sobrescreve")
    rows = re.findall(r"^\| `([A-Z0-9_]+)` \| .+? \| (.+?) \|$", table, re.M)
    assert len(rows) >= 20
    fields = Settings.model_fields
    for variable, default in rows:
        name = variable.removeprefix("CREDLY_").lower()
        if variable == "JWT_SECRET_KEY":
            name = "jwt_secret"
        assert name in fields, f"{variable} está no README mas não existe em Settings"
        documented = re.match(r"`([^`]+)`", default)
        actual = fields[name].default
        if documented and actual is not None:
            actual = getattr(actual, "get_secret_value", lambda: actual)()
            assert documented.group(1) == str(actual), f"{variable}: README {documented.group(1)!r}, código {actual!r}"
