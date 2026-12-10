"""Use-cases for token refresh, logout and user profile retrieval."""
import hmac
import logging
import time
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from app.application.auth import Tokens
from app.application.tokens import TokenError
from app.domain.auth import AuthUser


class UserNotFound(Exception):
    pass


class TokenRefresher(Protocol):
    """Decode a refresh token and issue the next access/refresh pair."""

    access_token_seconds: int

    def decode_token(self, token: str, *, expected_type: str = "access") -> dict: ...
    def create_access_token(self, user: "AuthUser", session_id: str | None = None) -> str: ...
    def create_refresh_token(
        self, user: "AuthUser", session_id: str | None = None, remember_me: bool = False,
    ) -> str: ...
    def csrf_token(self, session_id: str) -> str: ...


# Resultado de `TokenRevocationStore.rotate`.
REFRESH_CONSUMED = 0   # primeira apresentação do refresh token: o par candidato foi adotado
REFRESH_REUSED = 1     # token já usado (fora da tolerância): a sessão inteira foi revogada
REFRESH_REVOKED = 2    # sessão já revogada (logout ou reuso anterior)
REFRESH_GRACE = 3      # repetição do refresh imediatamente anterior, dentro da janela


@dataclass(frozen=True)
class RotationResult:
    """Desfecho de `rotate`; o par só vem preenchido em REFRESH_GRACE (o já emitido)."""

    outcome: int
    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)


class TokenRevocationStore(Protocol):
    """Denylist de refresh tokens (por jti) e de sessões (por sid), com TTL natural."""

    async def revoke(self, jti: str, ttl_seconds: int) -> None: ...
    async def is_revoked(self, jti: str) -> bool: ...
    async def rotate(
        self, jti: str, session_id: str, ttl_seconds: int, session_ttl_seconds: int,
        access_token: str, refresh_token: str, grace_seconds: int,
    ) -> RotationResult:
        """Marca o refresh token como usado e adota o par candidato, atomicamente (REFRESH_*).

        `access_token` e `refresh_token` são o par candidato, já criado: se esta chamada vence a
        rotação ele é guardado por `grace_seconds`; se for a repetição do token imediatamente
        anterior dentro da janela, o par guardado é devolvido e o candidato é descartado. Qualquer
        outra reapresentação de um jti usado revoga a sessão inteira por `session_ttl_seconds`.
        """
    async def revoke_session(
        self, jti: str, session_id: str, ttl_seconds: int, session_ttl_seconds: int,
    ) -> None: ...
    async def is_session_revoked(self, session_id: str) -> bool: ...


class UserByIdRepository(Protocol):
    async def find_by_id(self, user_id: UUID) -> AuthUser | None: ...


@dataclass(frozen=True)
class SessionState:
    """Estado atual do usuário no banco, usado para validar um token já emitido."""

    user_id: UUID
    tenant_id: UUID | None
    role: str
    is_active: bool
    token_version: int
    tenant_status: str | None

    @property
    def tenant_suspended(self) -> bool:
        return self.tenant_id is not None and self.tenant_status in (None, "suspenso")


class UserSessionRepository(Protocol):
    async def find_state(self, user_id: UUID, tenant_id: UUID | None) -> SessionState | None:
        """Uma consulta indexada (usuário + tenant); None se o usuário não existe ou não é do tenant."""


@dataclass(frozen=True)
class MeResponse:
    id: UUID
    name: str
    email: str
    role: str
    tenant_id: UUID | None
    tenant_name: str | None


class InvalidRefreshToken(Exception):
    pass


class CsrfRejected(Exception):
    """Token CSRF ausente ou diferente do esperado para a sessão do cookie."""


_security_log = logging.getLogger("credly.security")


def _check_csrf(tokens: TokenRefresher, claims: dict, presented: str | None) -> None:
    session_id = claims.get("sid") or claims.get("jti", "")
    expected = tokens.csrf_token(session_id)
    if not presented or not hmac.compare_digest(presented.encode(), expected.encode()):
        raise CsrfRejected()


class RefreshSession:
    """Rotate a valid refresh token: each use returns a new access + refresh pair.

    O refresh token só vale uma vez. Apresentar de novo um token já trocado indica cópia
    (ou replay) e derruba a sessão inteira, inclusive o refresh token mais novo e os access
    tokens da mesma sessão (`sid`). O usuário é relido a cada renovação: conta desativada,
    tenant suspenso ou `token_version` diferente da do token (troca de senha, mudança de
    papel, anonimização) invalidam o refresh token. O papel do novo access token vem do
    banco, não das claims antigas.

    Tolerância de rotação (`reuse_grace_seconds` > 0): se a resposta se perde na rede, o cliente
    repete o refresh token antigo. Dentro da janela, a repetição do token IMEDIATAMENTE anterior
    (o último trocado da sessão, cujo filho ainda não foi usado) devolve o MESMO par que a
    primeira chamada emitiu, quantas vezes for preciso, sem emitir um terceiro par e sem revogar
    nada. Fora da janela, ou para qualquer token mais antigo (o filho já rotacionou), continua
    sendo reuso e derruba a sessão. 0 = rotação estrita.

    Como é atômico: o par candidato é criado ANTES da chamada ao Redis e `rotate` decide, num
    único script, quem vence. A chamada vencedora guarda o par por `reuse_grace_seconds`; as
    concorrentes com o mesmo token recebem o par guardado e descartam o seu candidato. O que
    fica no Redis durante a janela são só as duas strings dos tokens e o jti do token trocado
    (sem dados do usuário): é o mínimo para devolver o MESMO par byte a byte, e some sozinho
    quando a janela termina. Quem ler o Redis nesse intervalo vê tokens utilizáveis; por isso a
    janela é curta (padrão 10 s) e o painel segue exigindo o CSRF, e as mesmas checagens de
    estado do usuário valem também para a repetição tolerada.
    """

    def __init__(
        self,
        tokens: TokenRefresher,
        denylist: TokenRevocationStore,
        users: UserSessionRepository,
        refresh_token_ttl_seconds: int = 604800,
        reuse_grace_seconds: int = 0,
    ):
        self.tokens = tokens
        self.denylist = denylist
        self.users = users
        self.refresh_token_ttl_seconds = refresh_token_ttl_seconds
        self.reuse_grace_seconds = reuse_grace_seconds

    def _decode(self, refresh_token: str) -> dict:
        try:
            claims = self.tokens.decode_token(refresh_token, expected_type="refresh")
        except TokenError:
            raise InvalidRefreshToken() from None
        if not claims.get("jti"):
            raise InvalidRefreshToken()
        return claims

    async def execute(self, refresh_token: str) -> Tokens:
        """Fluxo do app (refresh no corpo)."""
        return await self._rotate(self._decode(refresh_token))

    async def execute_browser(self, refresh_token: str, csrf_token: str | None) -> Tokens:
        """Fluxo do painel (refresh em cookie httpOnly): exige o token CSRF da sessão.

        A verificação vem antes de consumir o token: uma requisição forjada não gasta nem
        rotaciona o refresh token da vítima.
        """
        claims = self._decode(refresh_token)
        _check_csrf(self.tokens, claims, csrf_token)
        return await self._rotate(claims)

    async def _rotate(self, claims: dict) -> Tokens:
        jti = claims["jti"]
        session_id = claims.get("sid") or jti

        tenant_id = UUID(claims["tenant_id"]) if claims.get("tenant_id") else None
        state = await self.users.find_state(UUID(claims["sub"]), tenant_id)
        if (
            state is None
            or not state.is_active
            or state.tenant_suspended
            or state.token_version != claims.get("tv", 0)
        ):
            raise InvalidRefreshToken()

        user = AuthUser(
            id=state.user_id,
            tenant_id=state.tenant_id,
            role=state.role,
            is_active=True,
            password_hash="",
            token_version=state.token_version,
        )
        ttl = max(0, int(claims["exp"]) - int(time.time()))
        remember_me = bool(claims.get("rm"))
        access_token = self.tokens.create_access_token(user, session_id)
        refresh_token = self.tokens.create_refresh_token(user, session_id, remember_me)
        result = await self.denylist.rotate(
            jti, session_id, ttl, self.refresh_token_ttl_seconds,
            access_token, refresh_token, self.reuse_grace_seconds,
        )
        expires_in = self.tokens.access_token_seconds
        if result.outcome == REFRESH_GRACE and result.access_token and result.refresh_token:
            # Repetição do refresh imediatamente anterior: devolve o par já emitido (o candidato
            # criado acima é descartado). O access guardado nasceu há alguns segundos: o
            # `expires_in` é o que lhe resta de verdade.
            access_token, refresh_token = result.access_token, result.refresh_token
            expires_in = self._remaining_seconds(access_token)
            _security_log.info(
                "Refresh token repetido dentro da tolerância de %ss; sessão %s recebeu o par já emitido.",
                self.reuse_grace_seconds, session_id,
            )
        elif result.outcome == REFRESH_REUSED:
            _security_log.warning(
                "Refresh token reutilizado; sessão %s revogada por completo.", session_id,
            )
            raise InvalidRefreshToken()
        elif result.outcome != REFRESH_CONSUMED:
            raise InvalidRefreshToken()
        return Tokens(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=expires_in,
            session_id=session_id,
            remember_me=remember_me,
            csrf_token=self.tokens.csrf_token(session_id),
        )

    def _remaining_seconds(self, access_token: str) -> int:
        try:
            return max(0, int(self.tokens.decode_token(access_token)["exp"]) - int(time.time()))
        except TokenError:
            return 0


class Logout:
    """Revoga a sessão: o refresh token e os access tokens do mesmo login deixam de valer."""

    def __init__(
        self,
        tokens: TokenRefresher,
        denylist: TokenRevocationStore,
        refresh_token_ttl_seconds: int = 604800,
    ):
        self.tokens = tokens
        self.denylist = denylist
        self.refresh_token_ttl_seconds = refresh_token_ttl_seconds

    async def execute(self, refresh_token: str) -> None:
        """Fluxo do app (refresh no corpo); idempotente."""
        try:
            claims = self.tokens.decode_token(refresh_token, expected_type="refresh")
        except TokenError:
            # Already invalid / expired — treat as already logged out (idempotent).
            return
        await self._revoke(claims)

    async def execute_browser(self, refresh_token: str | None, csrf_token: str | None) -> None:
        """Fluxo do painel; sem cookie válido não há o que revogar. Exige o token CSRF."""
        if not refresh_token:
            return
        try:
            claims = self.tokens.decode_token(refresh_token, expected_type="refresh")
        except TokenError:
            return
        _check_csrf(self.tokens, claims, csrf_token)
        await self._revoke(claims)

    async def _revoke(self, claims: dict) -> None:
        jti = claims.get("jti", "")
        if not jti:
            return
        ttl = max(0, int(claims["exp"]) - int(time.time()))
        if ttl > 0:
            await self.denylist.revoke_session(
                jti,
                claims.get("sid") or jti,
                ttl,
                self.refresh_token_ttl_seconds,
            )


class GetMe:
    """Return the authenticated user's profile, including tenant name."""

    def __init__(self, users: UserByIdRepository):
        self.users = users

    async def execute(self, user_id: UUID) -> MeResponse:
        user = await self.users.find_by_id(user_id)
        if user is None:
            raise UserNotFound()
        return MeResponse(
            id=user.id,
            name=user.name,
            email=user.email,
            role=str(user.role.value) if hasattr(user.role, "value") else str(user.role),
            tenant_id=user.tenant_id,
            tenant_name=user.tenant_name,
        )
