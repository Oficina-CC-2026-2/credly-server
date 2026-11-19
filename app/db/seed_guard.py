"""Guarda compartilhada dos seeds: produção não recebe dados de demonstração nem senha fraca."""
from app.infrastructure.settings import Settings, get_settings

MIN_PASSWORD_LENGTH = 12
# Senhas públicas (README, compose, seed de demonstração): nunca valem em produção.
PUBLIC_DEFAULT_PASSWORDS = frozenset({"123456", "credly@demo2026"})


def is_weak_password(password: str) -> bool:
    return (
        len(password) < MIN_PASSWORD_LENGTH
        or password.lower() in PUBLIC_DEFAULT_PASSWORDS
        or password.isdigit()
        or len(set(password)) < 6
    )


def ensure_strong_seed_password(
    settings: Settings, password: str | None = None, variable: str = "CREDLY_SEED_PASSWORD",
) -> None:
    """Em produção a senha dos usuários semeados vem do ambiente e precisa ser forte."""
    if settings.environment != "production":
        return
    if password is None:
        if "seed_password" not in settings.model_fields_set:
            raise SystemExit(f"Configure {variable} (forte) para semear em produção.")
        password = settings.seed_password.get_secret_value()
    if is_weak_password(password):
        raise SystemExit(
            f"Configure {variable} com {MIN_PASSWORD_LENGTH}+ caracteres, fora das senhas "
            "públicas de demonstração, para semear em produção."
        )


def assert_demo_seed_allowed(settings: Settings | None = None, password: str | None = None) -> None:
    """Recusa semear dados de demonstração em produção, salvo homologação explícita.

    ``CREDLY_ALLOW_DEMO_SEED=1`` libera o seed de demonstração num ambiente marcado como
    produção (a homologação). Quem cria usuários passa ``password`` e, nesse caso, ela
    precisa ser forte e vir do ambiente.
    """
    current = settings or get_settings()
    if current.environment != "production":
        return
    if not current.allow_demo_seed:
        raise SystemExit(
            "Seed de demonstração recusado com CREDLY_ENVIRONMENT=production. "
            "Em homologação, defina CREDLY_ALLOW_DEMO_SEED=1."
        )
    if password is not None:
        ensure_strong_seed_password(current, password, "CREDLY_SEED_DEMO_PASSWORD")
