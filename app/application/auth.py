"""Login policy. Depends only on Python and domain entities."""
from dataclasses import dataclass, field
from typing import Protocol

from app.domain.auth import AuthUser


class InvalidCredentials(Exception):
    pass


class AuthUnavailable(Exception):
    pass


class LoginBlocked(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__("Login temporarily blocked")


@dataclass(frozen=True)
class Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    token_type: str = "bearer"
    expires_in: int = 300
    session_id: str | None = None
    remember_me: bool = False
    # Só o painel usa (cookie legível + cabeçalho X-CSRF-Token); o corpo do app não o expõe.
    csrf_token: str | None = None


class UserRepository(Protocol):
    async def find_by_email(
        self, email: str, tenant_cnpj: str | None = None,
    ) -> AuthUser | None: ...


class PasswordVerifier(Protocol):
    async def verify(self, password: str, password_hash: str | None) -> bool: ...


class TokenIssuer(Protocol):
    def issue(self, user: AuthUser, remember_me: bool = False) -> Tokens: ...


class RateLimiter(Protocol):
    async def transition(self, ip: str, event: str = "check") -> int: ...
    async def transition_account(self, account: str, event: str = "check") -> int: ...


def account_key(email: str, tenant_cnpj: str | None) -> str:
    """Chave de bloqueio por conta: e-mail + tenant, normalizados como na busca do usuário.

    Depende só do que foi digitado, nunca de a conta existir: conta inexistente é limitada
    exatamente como uma existente, então o bloqueio não revela quem tem cadastro.
    """
    return f"{email.strip().lower()}\0{tenant_cnpj.strip() if tenant_cnpj else '-'}"


class Login:
    def __init__(self, users: UserRepository, passwords: PasswordVerifier,
                 tokens: TokenIssuer, limiter: RateLimiter):
        self.users = users
        self.passwords = passwords
        self.tokens = tokens
        self.limiter = limiter

    async def execute(
        self, email: str, password: str, ip: str, tenant_cnpj: str | None = None,
        remember_me: bool = False,
    ) -> Tokens:
        account = account_key(email, tenant_cnpj)
        # Bloqueio consultado ANTES de verificar a senha: durante o backoff nem a senha
        # certa passa, senão o bloqueio da conta não impediria ninguém de continuar chutando.
        retry_after = await self.limiter.transition(ip)
        if not retry_after:
            retry_after = await self.limiter.transition_account(account)
        if retry_after:
            raise LoginBlocked(retry_after)
        user = await self.users.find_by_email(
            email.strip().lower(), tenant_cnpj.strip() if tenant_cnpj else None,
        )
        valid = await self.passwords.verify(password, user.password_hash if user else None)
        if not valid or user is None or not user.is_active:
            retry_after = max(
                await self.limiter.transition(ip, "failure"),
                await self.limiter.transition_account(account, "failure"),
            )
            if retry_after:
                raise LoginBlocked(retry_after)
            raise InvalidCredentials()
        # A senha correta zera só as falhas desta conta. As do IP permanecem até o fim da
        # janela: podem ter sido contra outras contas e um login válido não as anula.
        await self.limiter.transition_account(account, "success")
        return self.tokens.issue(user, remember_me)
