import csv
import io
import re
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.application.invitations import CreatedInvitation, InvitationService


class UserManagementError(Exception):
    pass


class UserAlreadyExists(UserManagementError):
    pass


class ManagedUserNotFound(UserManagementError):
    pass


class InvalidManagedRole(UserManagementError):
    pass


class InvalidCSVHeader(UserManagementError):
    pass


class EmptyCSVError(UserManagementError):
    pass


MANAGED_ROLES = frozenset({"admin", "user"})
PERSISTED_ROLE = {"admin": "admin", "user": "colaborador"}
EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True)
class AcceptedRow:
    line: int
    name: str
    email: str
    role: str
    invitation_id: UUID | None = None


@dataclass(frozen=True)
class RejectedRow:
    line: int
    name: str
    email: str
    role: str
    reasons: list[str]


@dataclass(frozen=True)
class UserImportReport:
    total_rows: int
    accepted_count: int
    rejected_count: int
    accepted: list[AcceptedRow]
    rejected: list[RejectedRow]


class UserRepository(Protocol):
    async def find_by_email(self, tenant_id: UUID, email: str): ...
    async def list_by_tenant(self, tenant_id: UUID): ...
    async def update(self, tenant_id: UUID, user_id: UUID, changes: dict): ...
    async def deactivate(self, tenant_id: UUID, user_id: UUID): ...


@dataclass
class UserManagementService:
    repository: UserRepository
    invitations: InvitationService

    @staticmethod
    def validate_role(role: str) -> None:
        if role not in MANAGED_ROLES:
            raise InvalidManagedRole("Role inválida para usuário de tenant")

    async def invite(self, tenant_id: UUID, email: str, role: str) -> CreatedInvitation:
        self.validate_role(role)
        normalized = email.strip().lower()
        if await self.repository.find_by_email(tenant_id, normalized) is not None:
            raise UserAlreadyExists("Já existe um usuário com este e-mail no tenant")
        return await self.invitations.issue(
            tenant_id, normalized, PERSISTED_ROLE[role]
        )

    async def list(self, tenant_id: UUID):
        return await self.repository.list_by_tenant(tenant_id)

    async def update(self, tenant_id: UUID, user_id: UUID, changes: dict):
        if "role" in changes:
            self.validate_role(changes["role"])
            changes = {**changes, "role": PERSISTED_ROLE[changes["role"]]}
        return await self.repository.update(tenant_id, user_id, changes)

    async def deactivate(self, tenant_id: UUID, user_id: UUID):
        return await self.repository.deactivate(tenant_id, user_id)

    async def import_csv(self, tenant_id: UUID, csv_content: str | bytes) -> UserImportReport:
        if isinstance(csv_content, bytes):
            try:
                decoded = csv_content.decode("utf-8-sig")
            except UnicodeDecodeError:
                decoded = csv_content.decode("latin-1")
        else:
            decoded = csv_content
            if decoded.startswith("\ufeff"):
                decoded = decoded[1:]

        lines = [line for line in decoded.splitlines() if line.strip()]
        if not lines:
            raise EmptyCSVError("O arquivo CSV está vazio")

        header_line = lines[0]
        delimiter = ";" if header_line.count(";") > header_line.count(",") else ","

        reader = csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter)
        try:
            raw_headers = next(reader)
        except StopIteration:
            raise EmptyCSVError("O arquivo CSV está vazio")

        header_map: dict[str, int] = {}
        for idx, h in enumerate(raw_headers):
            normalized_h = h.strip().lower()
            if normalized_h in {"nome", "name"}:
                header_map["name"] = idx
            elif normalized_h in {"email", "e-mail", "e_mail"}:
                header_map["email"] = idx
            elif normalized_h in {"role", "cargo", "funcao", "função"}:
                header_map["role"] = idx

        if "name" not in header_map or "email" not in header_map:
            raise InvalidCSVHeader(
                "O cabeçalho do CSV deve conter ao menos as colunas 'nome' e 'e-mail'"
            )

        name_idx = header_map["name"]
        email_idx = header_map["email"]
        role_idx = header_map.get("role")

        seen_emails: set[str] = set()
        preliminary_valid: list[dict] = []
        rejected: list[RejectedRow] = []

        line_number = 1
        for row in reader:
            line_number += 1
            if not row or not any(cell.strip() for cell in row):
                continue

            raw_name = row[name_idx].strip() if name_idx < len(row) else ""
            raw_email = row[email_idx].strip() if email_idx < len(row) else ""
            raw_role = (
                row[role_idx].strip()
                if role_idx is not None and role_idx < len(row)
                else ""
            )

            reasons: list[str] = []

            # Validação do nome
            if not raw_name:
                reasons.append("Nome não pode ser vazio")
            elif len(raw_name) > 200:
                reasons.append("Nome não pode exceder 200 caracteres")

            # Validação do e-mail
            normalized_email = raw_email.lower()
            if not raw_email:
                reasons.append("E-mail não pode ser vazio")
            elif not EMAIL_REGEX.match(normalized_email):
                reasons.append("E-mail com formato inválido")
            elif len(normalized_email) > 320:
                reasons.append("E-mail excede o tamanho máximo permitido")
            elif normalized_email in seen_emails:
                reasons.append("E-mail duplicado na planilha")
            else:
                seen_emails.add(normalized_email)

            # Validação da role
            normalized_role = raw_role.lower() if raw_role else "user"
            if normalized_role not in MANAGED_ROLES:
                reasons.append(
                    f"Role '{raw_role}' inválida. Roles permitidas: {', '.join(sorted(MANAGED_ROLES))}"
                )

            if reasons:
                rejected.append(
                    RejectedRow(
                        line=line_number,
                        name=raw_name,
                        email=raw_email,
                        role=raw_role or "user",
                        reasons=reasons,
                    )
                )
            else:
                preliminary_valid.append({
                    "line": line_number,
                    "name": raw_name,
                    "email": normalized_email,
                    "role": normalized_role,
                })

        # Validação contra o banco do tenant antes de qualquer gravação
        approved_to_save: list[dict] = []
        for candidate in preliminary_valid:
            existing = await self.repository.find_by_email(tenant_id, candidate["email"])
            if existing is not None:
                rejected.append(
                    RejectedRow(
                        line=candidate["line"],
                        name=candidate["name"],
                        email=candidate["email"],
                        role=candidate["role"],
                        reasons=["Já existe um usuário com este e-mail no tenant"],
                    )
                )
            else:
                approved_to_save.append(candidate)

        # Gravação das linhas aceitas
        accepted: list[AcceptedRow] = []
        for item in approved_to_save:
            try:
                invitation = await self.invitations.issue(
                    tenant_id,
                    item["email"],
                    PERSISTED_ROLE[item["role"]],
                    name=item["name"],
                )
                invitation_id = getattr(invitation, "id", None)
                accepted.append(
                    AcceptedRow(
                        line=item["line"],
                        name=item["name"],
                        email=item["email"],
                        role=item["role"],
                        invitation_id=invitation_id,
                    )
                )
            except Exception as exc:
                rejected.append(
                    RejectedRow(
                        line=item["line"],
                        name=item["name"],
                        email=item["email"],
                        role=item["role"],
                        reasons=[str(exc)],
                    )
                )

        accepted.sort(key=lambda r: r.line)
        rejected.sort(key=lambda r: r.line)

        total_rows = len(accepted) + len(rejected)
        return UserImportReport(
            total_rows=total_rows,
            accepted_count=len(accepted),
            rejected_count=len(rejected),
            accepted=accepted,
            rejected=rejected,
        )
