# Contém as regras de negócio para criar/enviar o convite e aceitá-lo.
import uuid
from datetime import datetime, timedelta
from src.domain.entities.invite import Invite

class CreateInviteUseCase:
    def __init__(self, invite_repository, notification_service):
        self.invite_repo = invite_repository
        self.notification_service = notification_service

    def execute(self, current_user, email: str, role: str) -> Invite:
        # Apenas administradores podem enviar convites
        if current_user.role not in ["admin", "super_admin"]:
            raise PermissionError("Apenas administradores podem enviar convites.")

        # Cria token único e validade de 48 horas
        token = str(uuid.uuid4())
        expires_at = datetime.utcnow() + timedelta(hours=48)

        invite = Invite(
            id=str(uuid.uuid4()),
            email=email,
            tenant_id=current_user.tenant_id,
            role=role,
            token=token,
            expires_at=expires_at,
            status="pending"
        )

        saved_invite = self.invite_repo.save(invite)

        # Dispara notificação / Log
        invite_link = f"http://localhost:5173/accept-invite?token={token}"
        self.notification_service.send_invite_email(email, invite_link)

        return saved_invite

class AcceptInviteUseCase:
    def __init__(self, invite_repository, user_repository):
        self.invite_repo = invite_repository
        self.user_repo = user_repository

    def execute(self, token: str, password: str):
        invite = self.invite_repo.get_by_token(token)
        if not invite:
            raise ValueError("Convite não encontrado ou inválido.")

        if invite.status != "pending":
            raise ValueError("Este convite já foi utilizado ou cancelado.")

        if datetime.utcnow() > invite.expires_at:
            invite.status = "expired"
            self.invite_repo.save(invite)
            raise ValueError("Este convite expirou.")

        # Cria o usuário associado ao tenant e papel do convite
        new_user = self.user_repo.create_user(
            email=invite.email,
            password=password,
            tenant_id=invite.tenant_id,
            role=invite.role
        )

        # Atualiza status para aceito
        invite.status = "accepted"
        self.invite_repo.save(invite)

        return new_user