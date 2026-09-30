# Define a tabela invites no banco de dados com SQLAlchemy.
from sqlalchemy import Column, String, DateTime
from src.infrastructure.db.base import Base  # Ajuste a importação da Base se no seu projeto tiver outro nome

class InviteModel(Base):
    __tablename__ = "invites"

    id = Column(String, primary_key=True)
    email = Column(String, nullable=False, index=True)
    tenant_id = Column(String, nullable=False, index=True)
    role = Column(String, nullable=False)
    token = Column(String, nullable=False, unique=True, index=True)
    expires_at = Column(DateTime, nullable=False)
    status = Column(String, nullable=False, default="pending")