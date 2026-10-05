import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.application.users import (
    EmptyCSVError,
    InvalidCSVHeader,
    UserManagementService,
)
from app.domain.auth import AuthenticatedUser
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.users import get_user_management_service, router

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


class FakeUsers:
    def __init__(self, existing_emails: set[str] | None = None):
        self.existing_emails = existing_emails or set()
        self.last_tenant = None

    async def find_by_email(self, tenant_id: UUID, email: str):
        self.last_tenant = tenant_id
        if email in self.existing_emails:
            return SimpleNamespace(id=uuid4(), email=email, tenant_id=tenant_id)
        return None

    async def list_by_tenant(self, tenant_id: UUID):
        self.last_tenant = tenant_id
        return []

    async def update(self, tenant_id: UUID, user_id: UUID, changes: dict):
        return None

    async def deactivate(self, tenant_id: UUID, user_id: UUID):
        return None


class FakeInvitations:
    def __init__(self):
        self.calls = []
        self.names = []

    async def issue(self, tenant_id: UUID, email: str, role: str, name: str | None = None):
        invitation_id = uuid4()
        self.calls.append((tenant_id, email, role))
        self.names.append(name)
        return SimpleNamespace(
            id=invitation_id,
            email=email,
            role=role,
            expires_at=datetime.now(timezone.utc),
        )


def test_import_csv_all_valid():
    async def scenario():
        users = FakeUsers()
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)

        csv_data = (
            "nome,email,role\n"
            "Ana Silva,ana@empresa.com,admin\n"
            "Carlos Lima,carlos@empresa.com,financeiro\n"
            "Beatriz Souza,beatriz@empresa.com,colaborador\n"
        )

        report = await service.import_csv(TENANT_A, csv_data)

        assert report.total_rows == 3
        assert report.accepted_count == 3
        assert report.rejected_count == 0
        assert len(report.accepted) == 3
        assert len(report.rejected) == 0

        # Verifica dados aceitos
        assert report.accepted[0].name == "Ana Silva"
        assert report.accepted[0].email == "ana@empresa.com"
        assert report.accepted[0].role == "admin"
        assert report.accepted[0].line == 2
        assert report.accepted[0].invitation_id is not None

        assert report.accepted[1].name == "Carlos Lima"
        assert report.accepted[1].role == "financeiro"
        assert report.accepted[1].line == 3

        assert report.accepted[2].name == "Beatriz Souza"
        assert report.accepted[2].role == "colaborador"
        assert report.accepted[2].line == 4

        # Convites emitidos no tenant correto
        assert len(invitations.calls) == 3
        assert invitations.calls[0] == (TENANT_A, "ana@empresa.com", "admin")
        assert invitations.calls[1] == (TENANT_A, "carlos@empresa.com", "financeiro")
        assert invitations.calls[2] == (TENANT_A, "beatriz@empresa.com", "colaborador")
        assert invitations.names == ["Ana Silva", "Carlos Lima", "Beatriz Souza"]

    asyncio.run(scenario())


def test_import_csv_semicolon_delimiter_and_bom_and_header_aliases():
    async def scenario():
        users = FakeUsers()
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)

        # UTF-8 com BOM e delimitador ponto e vírgula
        csv_bytes = (
            "\ufeffNome;E-mail;Cargo\n"
            "João Pereira;joao@empresa.com;financeiro\n"
            "Mariana Dias;mariana@empresa.com;\n"  # cargo vazio -> default colaborador
        ).encode("utf-8")

        report = await service.import_csv(TENANT_A, csv_bytes)

        assert report.total_rows == 2
        assert report.accepted_count == 2
        assert report.rejected_count == 0
        assert report.accepted[0].email == "joao@empresa.com"
        assert report.accepted[0].role == "financeiro"
        assert report.accepted[1].email == "mariana@empresa.com"
        assert report.accepted[1].role == "colaborador"

    asyncio.run(scenario())


def test_import_csv_syntax_and_semantic_rejections():
    async def scenario():
        users = FakeUsers(existing_emails={"existente@empresa.com"})
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)

        csv_data = (
            "name,email,role\n"
            "Valido Um,valido1@empresa.com,colaborador\n"
            ",semnome@empresa.com,colaborador\n"
            "Email Ruim,email-invalido,colaborador\n"
            "Role Ruim,roledoida@empresa.com,diretor\n"
            ",email_e_role_ruim,super_admin\n"
            "Duplicado Arquivo,valido1@empresa.com,financeiro\n"
            "Ja Existe No Banco,existente@empresa.com,colaborador\n"
        )

        report = await service.import_csv(TENANT_A, csv_data)

        assert report.total_rows == 7
        assert report.accepted_count == 1
        assert report.rejected_count == 6

        # Linha aceita
        assert report.accepted[0].email == "valido1@empresa.com"
        assert report.accepted[0].line == 2

        # Linhas rejeitadas
        rejected_by_line = {r.line: r for r in report.rejected}

        # Linha 3: sem nome
        assert 3 in rejected_by_line
        assert any("Nome não pode ser vazio" in m for m in rejected_by_line[3].reasons)

        # Linha 4: email inválido
        assert 4 in rejected_by_line
        assert any("E-mail com formato inválido" in m for m in rejected_by_line[4].reasons)

        # Linha 5: role inválida
        assert 5 in rejected_by_line
        assert any("Role 'diretor' inválida" in m for m in rejected_by_line[5].reasons)

        # Linha 6: múltiplos erros juntos
        assert 6 in rejected_by_line
        assert any("Nome não pode ser vazio" in m for m in rejected_by_line[6].reasons)
        assert any("E-mail com formato inválido" in m for m in rejected_by_line[6].reasons)
        assert any("Role 'super_admin' inválida" in m for m in rejected_by_line[6].reasons)

        # Linha 7: duplicado dentro do próprio arquivo
        assert 7 in rejected_by_line
        assert any("E-mail duplicado na planilha" in m for m in rejected_by_line[7].reasons)

        # Linha 8: já existe no tenant
        assert 8 in rejected_by_line
        assert any("Já existe um usuário com este e-mail no tenant" in m for m in rejected_by_line[8].reasons)

        # Apenas 1 convite foi emitido (validação prévia antes de gravar)
        assert len(invitations.calls) == 1
        assert invitations.calls[0] == (TENANT_A, "valido1@empresa.com", "colaborador")

    asyncio.run(scenario())


def test_import_csv_empty_and_invalid_header_exceptions():
    async def scenario():
        users = FakeUsers()
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)

        # CSV vazio
        with pytest.raises(EmptyCSVError):
            await service.import_csv(TENANT_A, "")

        with pytest.raises(EmptyCSVError):
            await service.import_csv(TENANT_A, "   \n\n  ")

        # Cabeçalho sem email ou nome
        with pytest.raises(InvalidCSVHeader):
            await service.import_csv(TENANT_A, "idade,cidade,telefone\n30,SP,123")

        with pytest.raises(InvalidCSVHeader):
            await service.import_csv(TENANT_A, "nome,cargo\nJoão,colaborador")

    asyncio.run(scenario())


def test_http_endpoint_as_admin():
    async def scenario():
        users = FakeUsers()
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)

        app = FastAPI()
        app.include_router(router)

        async def service_override():
            return service

        async def admin():
            return AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role="admin")

        app.dependency_overrides[get_user_management_service] = service_override
        app.dependency_overrides[get_current_user] = admin

        csv_content = (
            "nome,email,role\n"
            "Alice,alice@empresa.com,admin\n"
            "Bob,bob@invalido,colaborador\n"
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/users/import",
                files={"file": ("colaboradores.csv", csv_content.encode("utf-8"), "text/csv")},
            )

        assert response.status_code == 200
        payload = response.json()
        assert payload["total_rows"] == 2
        assert payload["accepted_count"] == 1
        assert payload["rejected_count"] == 1
        assert payload["accepted"][0]["name"] == "Alice"
        assert payload["rejected"][0]["name"] == "Bob"
        assert any("E-mail com formato inválido" in r for r in payload["rejected"][0]["reasons"])
        assert invitations.calls == [(TENANT_A, "alice@empresa.com", "admin")]

    asyncio.run(scenario())


def test_http_endpoint_forbidden_for_non_admin():
    async def scenario():
        users = FakeUsers()
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)

        app = FastAPI()
        app.include_router(router)

        async def service_override():
            return service

        async def colaborador():
            return AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role="colaborador")

        app.dependency_overrides[get_user_management_service] = service_override
        app.dependency_overrides[get_current_user] = colaborador

        csv_content = "nome,email,role\nAlice,alice@empresa.com,colaborador\n"

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/users/import",
                files={"file": ("test.csv", csv_content.encode("utf-8"), "text/csv")},
            )

        assert response.status_code == 403
        assert response.json()["detail"] == "Apenas admin do tenant pode gerenciar usuários"

    asyncio.run(scenario())


def test_http_endpoint_invalid_csv_header_returns_422():
    async def scenario():
        users = FakeUsers()
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)

        app = FastAPI()
        app.include_router(router)

        async def service_override():
            return service

        async def admin():
            return AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role="admin")

        app.dependency_overrides[get_user_management_service] = service_override
        app.dependency_overrides[get_current_user] = admin

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/users/import",
                files={"file": ("bad.csv", b"coluna1;coluna2\nvalor1;valor2", "text/csv")},
            )

        assert response.status_code == 422
        assert "cabeçalho" in response.json()["detail"].lower()

    asyncio.run(scenario())


def test_http_rejects_csv_larger_than_two_megabytes():
    async def scenario():
        users = FakeUsers()
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)
        app = FastAPI()
        app.include_router(router)

        async def service_override():
            return service

        async def admin():
            return AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role="admin")

        app.dependency_overrides[get_user_management_service] = service_override
        app.dependency_overrides[get_current_user] = admin
        oversized = b"nome,email,role\n" + b"a" * (2 * 1024 * 1024)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/users/import",
                files={"file": ("large.csv", oversized, "text/csv")},
            )
        assert response.status_code == 413
        assert invitations.calls == []

    asyncio.run(scenario())
