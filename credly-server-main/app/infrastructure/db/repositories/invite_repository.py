#Realiza as consultas e gravações no banco de dados Postgres.
from sqlalchemy.orm import Session
from src.domain.entities.invite import Invite
from src.infrastructure.db.models.invite_model import InviteModel

class InviteRepository:
    def __init__(self, db: Session):
        self.db = db

    def save(self, invite: Invite) -> Invite:
        model = self.db.query(InviteModel).filter(InviteModel.id == invite.id).first()
        if not model:
            model = InviteModel(
                id=invite.id,
                email=invite.email,
                tenant_id=invite.tenant_id,
                role=invite.role,
                token=invite.token,
                expires_at=invite.expires_at,
                status=invite.status
            )
            self.db.add(model)
        else:
            model.status = invite.status

        self.db.commit()
        self.db.refresh(model)

        return Invite(
            id=model.id,
            email=model.email,
            tenant_id=model.tenant_id,
            role=model.role,
            token=model.token,
            expires_at=model.expires_at,
            status=model.status
        )

    def get_by_token(self, token: str) -> Invite | None:
        model = self.db.query(InviteModel).filter(InviteModel.token == token).first()
        if not model:
            return None
        return Invite(
            id=model.id,
            email=model.email,
            tenant_id=model.tenant_id,
            role=model.role,
            token=model.token,
            expires_at=model.expires_at,
            status=model.status
        )