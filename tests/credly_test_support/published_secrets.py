"""Segredos que já foram versionados e hoje são públicos (trate como comprometidos).

O código de produção guarda só o SHA-256 deles (`PUBLISHED_JWT_SECRET_SHA256`). O valor
fica aqui apenas para os testes provarem que a API continua recusando-o fora de
development. Nunca o use em nenhum ambiente real.
"""

PUBLISHED_JWT_SECRETS = (
    "SROmwJq3F7RJQVumWCF3lDoxUUtXjqRLsQzwvSVhPXa3tfQo5eTnK5zYrWBOV37w",
)
