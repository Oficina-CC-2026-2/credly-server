import enum
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import (
    String,
    Boolean,
    ForeignKey,
    ForeignKeyConstraint,
    DateTime,
    UniqueConstraint,
    CheckConstraint,
    text,
    Enum,
    Index,
    Integer,
    JSON,
    Numeric,
    Date,
    event,
    inspect,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, synonym
from sqlalchemy.sql import func

from app.db.postgres.encrypted_types import EncryptedString
from app.infrastructure.field_encryption import get_field_cipher


@compiles(UUID, "sqlite")
def _compile_pg_uuid_for_sqlite(_type: UUID, _compiler: object, **_kw: object) -> str:
    return "CHAR(32)"



class Base(DeclarativeBase):
    pass


class UserRole(str, enum.Enum):
    super_admin = "super_admin"
    admin = "admin"
    financeiro = "financeiro"
    colaborador = "colaborador"


class PolicyRuleType(str, enum.Enum):
    limite_por_despesa = "limite_por_despesa"
    limite_por_dia = "limite_por_dia"
    teto_por_viagem = "teto_por_viagem"
    comprovante_obrigatorio = "comprovante_obrigatorio"
    categoria_nao_reembolsavel = "categoria_nao_reembolsavel"


class InvitationStatus(str, enum.Enum):
    pending = "pending"
    accepted = "accepted"
    expired = "expired"
    revoked = "revoked"


class TripStatus(str, enum.Enum):
    aberta = "aberta"
    encerrada = "encerrada"
    aguardando_aprovacao = "aguardando_aprovacao"
    aprovada = "aprovada"
    rejeitada = "rejeitada"


class PaymentStatus(str, enum.Enum):
    pendente = "pendente"
    em_lote = "em_lote"
    paga = "paga"
    falhou = "falhou"


class ReceiptOcrStatus(str, enum.Enum):
    pendente = "pendente"
    processando = "processando"
    concluido = "concluido"
    falhou = "falhou"
    erro = "erro"


class Tenant(Base):
    __tablename__ = "tenant"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    cnpj: Mapped[str] = mapped_column(String(14), nullable=False, unique=True)
    plan: Mapped[str] = mapped_column(String(50), nullable=False, server_default="free")
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="pendente")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    onboarding_progress: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    onboarding_completed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))

    # Relacionamentos
    users: Mapped[List["User"]] = relationship(
        "User", back_populates="tenant", cascade="all, delete-orphan"
    )
    reimbursement_policies: Mapped[List["ReimbursementPolicy"]] = relationship(
        "ReimbursementPolicy", back_populates="tenant", cascade="all, delete-orphan"
    )
    invitations: Mapped[List["Invitation"]] = relationship(
        "Invitation", back_populates="tenant", cascade="all, delete-orphan"
    )
    trips: Mapped[List["Trip"]] = relationship(
        "Trip", back_populates="tenant", cascade="all, delete-orphan", overlaps="trips,user"
    )

    __table_args__ = (
        CheckConstraint("status IN ('pendente', 'ativo', 'suspenso')", name="chk_tenant_status"),
    )


class Invitation(Base):
    __tablename__ = "invitation"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role", native_enum=True), nullable=False,
        default=UserRole.admin,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[InvitationStatus] = mapped_column(
        Enum(InvitationStatus, name="invitation_status", native_enum=True),
        nullable=False,
        default=InvitationStatus.pending,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    tenant: Mapped["Tenant"] = relationship("Tenant", back_populates="invitations")

    __table_args__ = (
        Index("ix_invitation_tenant_email", "tenant_id", "email"),
        Index("ix_invitation_tenant_status", "tenant_id", "status"),
    )


class PasswordResetToken(Base):
    """Token de recuperação de senha: só o hash SHA-256 é guardado, uso único, expira em 1 h."""

    __tablename__ = "password_reset_token"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["user.tenant_id", "user.id"],
            name="fk_password_reset_tenant_user",
            ondelete="CASCADE",
        ),
        Index("ix_password_reset_tenant_user", "tenant_id", "user_id"),
    )


class User(Base):
    __tablename__ = "user"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    # Compatibility with the authentication module's original public name.
    password_hash = synonym("hashed_password")

    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role", native_enum=True), nullable=False
    )

    # LGPD: CPF, telefone e chave PIX ficam cifrados no banco (AES-GCM por campo, ver
    # EncryptedString). Para buscar ou exigir unicidade use o índice cego, nunca a coluna.
    cpf: Mapped[Optional[str]] = mapped_column(EncryptedString("user.cpf"), nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(EncryptedString("user.phone"), nullable=True)
    cpf_blind_index: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    department: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    manager_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )

    pix_key: Mapped[Optional[str]] = mapped_column(EncryptedString("user.pix_key"), nullable=True)
    pix_key_blind_index: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    pix_key_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Sobe a cada evento que invalida as sessões (troca de senha, desativação,
    # mudança de papel, anonimização). Vai nos tokens (claim "tv"); token com
    # versão diferente da gravada aqui é recusado.
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # Quando a conta foi desativada; a retenção (app/modules/retention) conta os dias a partir daqui.
    deactivated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Constraints
    __table_args__ = (
        UniqueConstraint("tenant_id", "email", name="uq_user_tenant_email"),
        UniqueConstraint("tenant_id", "id", name="uq_user_tenant_id_id"),
        Index("ix_user_tenant_cpf_blind_index", "tenant_id", "cpf_blind_index"),
        Index("ix_user_tenant_pix_key_blind_index", "tenant_id", "pix_key_blind_index"),
        CheckConstraint(
            "(role = 'super_admin' AND tenant_id IS NULL) OR (role != 'super_admin' AND tenant_id IS NOT NULL)",
            name="chk_user_tenant_id_by_role"
        ),
    )

    # Relacionamentos
    tenant: Mapped[Optional["Tenant"]] = relationship("Tenant", back_populates="users")

    manager: Mapped[Optional["User"]] = relationship(
        "User", remote_side="User.id", back_populates="subordinates"
    )
    subordinates: Mapped[List["User"]] = relationship(
        "User", back_populates="manager"
    )
    trips: Mapped[List["Trip"]] = relationship(
        "Trip", back_populates="user", cascade="all, delete-orphan", overlaps="tenant,trips"
    )


class ExpenseCategory(Base):
    __tablename__ = "expense_category"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    expenses: Mapped[List["Expense"]] = relationship(
        "Expense", back_populates="category", overlaps="expenses,trip"
    )
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_expense_category_tenant_name"),
        UniqueConstraint("tenant_id", "id", name="uq_expense_category_tenant_id_id"),
        Index("ix_expense_category_tenant_id", "tenant_id", "id"),
    )


class ReimbursementPolicy(Base):
    __tablename__ = "reimbursement_policy"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    nome: Mapped[str] = mapped_column(String(200), nullable=False)
    versao: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    vigente_desde: Mapped[date] = mapped_column(Date, nullable=False)
    ativa: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    tenant: Mapped["Tenant"] = relationship(
        "Tenant", back_populates="reimbursement_policies"
    )
    rules: Mapped[List["PolicyRule"]] = relationship(
        "PolicyRule", back_populates="policy", cascade="all, delete-orphan"
    )

    __table_args__ = (
        CheckConstraint("versao > 0", name="chk_reimbursement_policy_version_positive"),
        Index("ix_reimbursement_policy_tenant_id", "tenant_id", "id"),
        Index(
            "uq_reimbursement_policy_one_active_per_tenant",
            "tenant_id",
            unique=True,
            postgresql_where=text("ativa = true"),
            sqlite_where=text("ativa = 1"),
        ),
    )


class PolicyRule(Base):
    """Persisted category rule, including the two S3-11 blocking rules."""

    __tablename__ = "policy_rule"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    policy_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("reimbursement_policy.id", ondelete="CASCADE"),
        nullable=False,
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("expense_category.id", ondelete="RESTRICT"),
        nullable=False,
    )
    tipo: Mapped[PolicyRuleType] = mapped_column(
        Enum(PolicyRuleType, name="policy_rule_type", native_enum=True), nullable=False
    )
    valor: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)
    unidade: Mapped[str] = mapped_column(String(3), nullable=False, default="BRL")

    policy: Mapped["ReimbursementPolicy"] = relationship(
        "ReimbursementPolicy", back_populates="rules"
    )

    __table_args__ = (
        CheckConstraint(
            "(tipo = 'categoria_nao_reembolsavel' AND valor IS NULL) OR "
            "(tipo != 'categoria_nao_reembolsavel' AND valor > 0)",
            name="chk_policy_rule_value_by_type",
        ),
        CheckConstraint("unidade = 'BRL'", name="chk_policy_rule_unit_brl"),
        Index("ix_policy_rule_policy_id", "policy_id", "id"),
    )


class Trip(Base):
    __tablename__ = "trip"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    origin_city: Mapped[str] = mapped_column(String(150), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    status: Mapped[TripStatus] = mapped_column(
        Enum(TripStatus, name="trip_status", native_enum=True),
        nullable=False,
        default=TripStatus.aberta,
        server_default=TripStatus.aberta.value,
    )
    approval_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="pendente",
        server_default="pendente",
    )
    closed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    approved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # S6-06: instantes do envio (S5-07) e da decisão (S5-08) para o tempo médio de aprovação.
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Quem decidiu e por quê, para a API devolver sem consultar a trilha de auditoria (Mongo).
    # Sem FK: um segundo caminho para "user" tornaria ambíguo o relationship Trip.user.
    rejection_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    decided_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    payment_status: Mapped[Optional[PaymentStatus]] = mapped_column(
        Enum(PaymentStatus, name="payment_status", native_enum=True), nullable=True
    )
    # Chave de idempotência de POST /trips (fila offline do app): única por colaborador do tenant.
    idempotency_key: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )

    tenant: Mapped["Tenant"] = relationship(
        "Tenant", back_populates="trips", overlaps="trips,user"
    )
    user: Mapped["User"] = relationship(
        "User", back_populates="trips", overlaps="tenant,trips"
    )
    expenses: Mapped[List["Expense"]] = relationship(
        "Expense",
        back_populates="trip",
        cascade="all, delete-orphan",
        overlaps="category,expenses",
    )

    __table_args__ = (
        CheckConstraint(
            "end_date IS NULL OR end_date >= start_date",
            name="chk_trip_end_not_before_start",
        ),
        CheckConstraint(
            "(status = 'aberta' AND end_date IS NULL) OR "
            "(status IN ('encerrada', 'aguardando_aprovacao', 'aprovada', "
            "'rejeitada') AND end_date IS NOT NULL)",
            name="chk_trip_status_end_date",
        ),
        CheckConstraint(
            "payment_status IS NULL OR status = 'aprovada'",
            name="chk_trip_payment_only_when_approved",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["user.tenant_id", "user.id"],
            name="fk_trip_tenant_user",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("tenant_id", "id", name="uq_trip_tenant_id_id"),
        UniqueConstraint(
            "tenant_id", "user_id", "idempotency_key", name="uq_trip_tenant_user_idempotency"
        ),
        Index("ix_trip_tenant_user", "tenant_id", "user_id"),
        Index("ix_trip_tenant_status", "tenant_id", "status"),
    )


class PaymentBatch(Base):
    __tablename__ = "payment_batch"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[PaymentStatus] = mapped_column(
        Enum(PaymentStatus, name="payment_status", native_enum=True),
        nullable=False,
        default=PaymentStatus.em_lote,
        server_default=PaymentStatus.em_lote.value,
    )
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # `default` (relógio da aplicação, com microssegundos) além do `server_default`: a ordem
    # "último lote da viagem" não pode empatar nem depender da resolução do relógio do banco.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_reference: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    paid_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    failed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('em_lote', 'paga', 'falhou')",
            name="chk_payment_batch_status",
        ),
        CheckConstraint(
            "(status = 'em_lote' AND paid_at IS NULL AND payment_reference IS NULL "
            "AND paid_by_user_id IS NULL AND failed_at IS NULL AND failure_reason IS NULL) OR "
            "(status = 'paga' AND paid_at IS NOT NULL AND payment_reference IS NOT NULL "
            "AND paid_by_user_id IS NOT NULL AND failed_at IS NULL AND failure_reason IS NULL) OR "
            "(status = 'falhou' AND paid_at IS NULL AND payment_reference IS NULL "
            "AND paid_by_user_id IS NULL AND failed_at IS NOT NULL AND failure_reason IS NOT NULL)",
            name="chk_payment_batch_settlement_fields",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "created_by_user_id"],
            ["user.tenant_id", "user.id"],
            name="fk_payment_batch_tenant_creator",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "paid_by_user_id"],
            ["user.tenant_id", "user.id"],
            name="fk_payment_batch_tenant_payer",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("tenant_id", "id", name="uq_payment_batch_tenant_id_id"),
        Index("ix_payment_batch_tenant_created", "tenant_id", "created_at"),
        Index("ix_payment_batch_tenant_status", "tenant_id", "status"),
    )


class PaymentBatchTrip(Base):
    __tablename__ = "payment_batch_trip"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    batch_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    trip_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("amount >= 0", name="chk_payment_batch_trip_amount_non_negative"),
        ForeignKeyConstraint(
            ["tenant_id", "batch_id"],
            ["payment_batch.tenant_id", "payment_batch.id"],
            name="fk_payment_batch_trip_tenant_batch",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "trip_id"],
            ["trip.tenant_id", "trip.id"],
            name="fk_payment_batch_trip_tenant_trip",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "tenant_id", "batch_id", "trip_id", name="uq_payment_batch_trip_membership"
        ),
        Index("ix_payment_batch_trip_tenant_batch", "tenant_id", "batch_id"),
        Index(
            "uq_payment_batch_trip_one_active",
            "tenant_id",
            "trip_id",
            unique=True,
            postgresql_where=text("active = true"),
            sqlite_where=text("active = 1"),
        ),
    )


class Expense(Base):
    __tablename__ = "expense"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    trip_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    expense_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="registrada", server_default="registrada"
    )
    has_receipt: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    policy_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    policy_reasons: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    idempotency_key: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    issuer_cnpj: Mapped[Optional[str]] = mapped_column(String(14), nullable=True)

    trip: Mapped["Trip"] = relationship(
        "Trip", back_populates="expenses", overlaps="category,expenses"
    )
    category: Mapped["ExpenseCategory"] = relationship(
        "ExpenseCategory", back_populates="expenses", overlaps="expenses,trip"
    )
    receipt: Mapped[Optional["Receipt"]] = relationship(
        "Receipt", back_populates="expense", cascade="all, delete-orphan", uselist=False
    )
    ocr_corrections: Mapped[List["ExpenseOcrCorrection"]] = relationship(
        "ExpenseOcrCorrection",
        back_populates="expense",
        cascade="all, delete-orphan",
        order_by="ExpenseOcrCorrection.corrected_at",
    )

    __table_args__ = (
        CheckConstraint("amount > 0", name="chk_expense_amount_positive"),
        CheckConstraint(
            "issuer_cnpj IS NULL OR length(issuer_cnpj) = 14",
            name="chk_expense_issuer_cnpj_length",
        ),
        CheckConstraint(
            "policy_status IS NULL OR policy_status IN ('conforme', 'alerta', 'violacao')",
            name="chk_expense_policy_status",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "trip_id"],
            ["trip.tenant_id", "trip.id"],
            name="fk_expense_tenant_trip",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "category_id"],
            ["expense_category.tenant_id", "expense_category.id"],
            name="fk_expense_tenant_category",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("tenant_id", "id", name="uq_expense_tenant_id_id"),
        UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_expense_tenant_idempotency"
        ),
        Index("ix_expense_tenant_date", "tenant_id", "expense_date"),
        Index("ix_expense_tenant_trip", "tenant_id", "trip_id"),
    )


class ExpenseOcrCorrection(Base):
    __tablename__ = "expense_ocr_correction"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    expense_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    corrected_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    corrected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    before_values: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False)
    after_values: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False)

    expense: Mapped["Expense"] = relationship("Expense", back_populates="ocr_corrections")

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "expense_id"],
            ["expense.tenant_id", "expense.id"],
            name="fk_ocr_correction_tenant_expense",
            ondelete="CASCADE",
        ),
        Index("ix_ocr_correction_tenant_expense", "tenant_id", "expense_id"),
    )


class Receipt(Base):
    __tablename__ = "receipt"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    expense_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    ocr_status: Mapped[ReceiptOcrStatus] = mapped_column(
        Enum(ReceiptOcrStatus, name="receipt_ocr_status", native_enum=True),
        nullable=False,
        default=ReceiptOcrStatus.pendente,
        server_default=ReceiptOcrStatus.pendente.value,
    )
    mongo_ref_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # SHA-256 (hex minúsculo) dos bytes do arquivo no armazenamento. Calculado pelo servidor
    # ao ler o objeto (S3ReceiptStorage.fetch_verified_receipt), nunca vem do cliente.
    # NULL = o servidor ainda não leu o arquivo. Base da detecção de nota duplicada.
    content_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    nfce_access_key: Mapped[Optional[str]] = mapped_column(String(44), nullable=True)
    issuer_cnpj: Mapped[Optional[str]] = mapped_column(String(14), nullable=True)
    ocr_extracted_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)
    ocr_extracted_category_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    ocr_extracted_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    ocr_confidence: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 4), nullable=True)
    # "ocr" (Tesseract + LLM) ou "sefaz" (NFC-e lida no portal pelo QR code).
    ocr_source: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # Sinais de risco para o aprovador: [{"code", "message", "details"}], ver
    # app/modules/expenses/antifraud.py. Lista vazia = nenhum alerta.
    risk_alerts: Mapped[list[dict]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Controle da varredura de OCR parado: quando o estado do OCR mudou ou a nota foi
    # reenfileirada pela última vez (nulo = desde a criação) e quantas vezes foi reenfileirada.
    ocr_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    ocr_requeue_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    expense: Mapped["Expense"] = relationship("Expense", back_populates="receipt")

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "expense_id"],
            ["expense.tenant_id", "expense.id"],
            name="fk_receipt_tenant_expense",
            ondelete="CASCADE",
        ),
        UniqueConstraint("tenant_id", "expense_id", name="uq_receipt_tenant_expense"),
        UniqueConstraint("tenant_id", "object_key", name="uq_receipt_tenant_object_key"),
        UniqueConstraint(
            "tenant_id", "content_sha256", name="uq_receipt_tenant_content_sha256"
        ),
        CheckConstraint(
            "object_key LIKE CAST(tenant_id AS VARCHAR) || '/receipts/%' OR "
            "REPLACE(object_key, '-', '') LIKE tenant_id || '/receipts/%'",
            name="chk_receipt_object_key_tenant_prefix",
        ),
        Index("ix_receipt_tenant_expense", "tenant_id", "expense_id"),
        Index("ix_receipt_tenant_ocr_status", "tenant_id", "ocr_status"),
        Index("ix_receipt_tenant_nfce_access_key", "tenant_id", "nfce_access_key"),
        Index(
            "ix_receipt_tenant_fiscal_identity",
            "tenant_id",
            "issuer_cnpj",
            "ocr_extracted_date",
            "ocr_extracted_amount",
        ),
        Index(
            "ix_receipt_ocr_unfinished",
            "created_at",
            postgresql_where=text("ocr_status IN ('pendente', 'processando')"),
        ),
    )


class CategorySpendForecast(Base):
    __tablename__ = "category_spend_forecast"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    category_name: Mapped[str] = mapped_column(String(100), nullable=False)
    forecast_month: Mapped[date] = mapped_column(Date, nullable=False)
    predicted_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    method: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="weighted_moving_average",
        server_default="weighted_moving_average",
    )
    window_months: Mapped[int] = mapped_column(
        Integer, nullable=False, default=6, server_default="6"
    )
    calculated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("predicted_amount >= 0", name="chk_forecast_amount_non_negative"),
        CheckConstraint("window_months > 0", name="chk_forecast_window_positive"),
        ForeignKeyConstraint(
            ["tenant_id", "category_id"],
            ["expense_category.tenant_id", "expense_category.id"],
            name="fk_forecast_tenant_category",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id",
            "category_id",
            "forecast_month",
            name="uq_forecast_tenant_category_month",
        ),
        Index("ix_forecast_tenant_month", "tenant_id", "forecast_month"),
    )


@event.listens_for(User, "before_insert")
@event.listens_for(User, "before_update")
def normalize_user_email(mapper, connection, target: User) -> None:
    """Persist one canonical representation for login identity."""
    target.email = target.email.strip().lower()


def _trip_status_value(trip: Trip) -> str | None:
    return trip.status.value if isinstance(trip.status, TripStatus) else trip.status


@event.listens_for(Trip, "before_insert")
def initialize_trip_payment_status_on_insert(mapper, connection, target: Trip) -> None:
    """Viagem criada já aprovada (carga, seed) entra no ciclo financeiro como pendente."""
    if _trip_status_value(target) == TripStatus.aprovada.value and target.payment_status is None:
        target.payment_status = PaymentStatus.pendente


@event.listens_for(Trip, "before_update")
def initialize_trip_payment_status_on_approval(mapper, connection, target: Trip) -> None:
    """A viagem entra no ciclo financeiro no instante em que é aprovada.

    Só age na transição de ``status``: não lê ``payment_status`` (poderia estar descarregado) e
    respeita quem já definiu a situação de pagamento no mesmo flush. Um UPDATE em massa, fora do
    ORM, não passa por aqui; as rotas de pagamento tratam ``NULL`` em viagem aprovada como pendente.
    """
    state = inspect(target)
    if not state.attrs.status.history.has_changes():
        return
    if _trip_status_value(target) != TripStatus.aprovada.value:
        return
    if state.attrs.payment_status.history.has_changes():
        return
    target.payment_status = PaymentStatus.pendente


@event.listens_for(User, "before_insert")
@event.listens_for(User, "before_update")
def index_user_pii(mapper, connection, target: User) -> None:
    """Mantém o índice cego de CPF e chave PIX igual ao valor em texto puro do objeto.

    No update só recalcula o que mudou: ler uma coluna não carregada dispararia uma consulta
    dentro do flush (e falharia numa sessão assíncrona).
    """
    state = inspect(target)
    cipher = get_field_cipher()
    for column, index_column in (("cpf", "cpf_blind_index"), ("pix_key", "pix_key_blind_index")):
        if state.persistent and not state.attrs[column].history.has_changes():
            continue
        value = getattr(target, column)
        setattr(target, index_column, cipher.blind_index(value, context=f"user.{column}") if value else None)
