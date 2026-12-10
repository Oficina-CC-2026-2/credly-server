"""Provisionamento da senha do papel da aplicação (`app/db/app_role.py`), sem banco.

O comportamento contra o PostgreSQL (login com a senha provisionada) está em
`test_rls_postgres_real.py`.
"""
import base64
import hashlib
import hmac
import logging

import pytest

from app.db.app_role import APP_ROLE, provision_app_role, scram_sha256_verifier


def test_scram_verifier_matches_the_rfc_7677_exchange():
    """Vetor da RFC 7677 §3 (senha "pencil"): o verificador gera a mesma prova e assinatura do exemplo."""
    verifier = scram_sha256_verifier("pencil", salt=base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ=="))
    prefix, rest = verifier.split("$", 1)
    salt_part, keys = rest.split("$", 1)
    stored_key, server_key = (base64.b64decode(part) for part in keys.split(":"))
    assert (prefix, salt_part) == ("SCRAM-SHA-256", "4096:W22ZaJ0SNY7soEsUEjb6gQ==")

    nonce = "rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0"
    auth_message = (f"n=user,r=rOprNGfwEbeRWgbNEkqO,r={nonce},s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096,"
                    f"c=biws,r={nonce}").encode()
    client_signature = hmac.new(stored_key, auth_message, hashlib.sha256).digest()
    client_key = hmac.new(hashlib.pbkdf2_hmac("sha256", b"pencil", base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ=="), 4096),
                          b"Client Key", hashlib.sha256).digest()
    proof = bytes(a ^ b for a, b in zip(client_key, client_signature))
    assert base64.b64encode(proof).decode() == "dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ="
    server_signature = hmac.new(server_key, auth_message, hashlib.sha256).digest()
    assert base64.b64encode(server_signature).decode() == "6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="


def test_scram_verifier_is_salted_and_never_contains_the_password():
    first, second = scram_sha256_verifier("segredo-de-teste"), scram_sha256_verifier("segredo-de-teste")
    assert first != second and "segredo-de-teste" not in first


class Result:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value


class FakeConnection:
    def __init__(self, current_user="credly"):
        self.current_user = current_user
        self.executed = []
        self.driver_sql = []

    def execute(self, statement):
        sql = str(statement)
        self.executed.append(sql)
        return Result(self.current_user)

    def exec_driver_sql(self, sql):
        self.driver_sql.append(sql)


def url(user, password):
    return f"postgresql+asyncpg://{user}:{password}@db:5432/credly"


def test_the_default_role_only_gets_its_password_as_a_scram_verifier():
    connection = FakeConnection()
    assert provision_app_role(connection, url(APP_ROLE, "senha-do-app")) == APP_ROLE
    (alter,) = connection.driver_sql
    assert alter.startswith(f"ALTER ROLE {APP_ROLE} WITH LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD 'SCRAM-SHA-256$4096:")
    assert "senha-do-app" not in alter
    assert not any("CREATE ROLE" in sql or "GRANT" in sql for sql in connection.executed)


def test_another_login_role_is_created_restricted_and_inherits_the_app_role():
    connection = FakeConnection()
    assert provision_app_role(connection, url("credly_app", "senha-do-app")) == "credly_app"
    assert any("CREATE ROLE credly_app LOGIN NOSUPERUSER NOBYPASSRLS" in sql for sql in connection.executed)
    assert f"GRANT {APP_ROLE} TO credly_app" in connection.executed
    assert connection.driver_sql[0].startswith("ALTER ROLE credly_app WITH LOGIN NOSUPERUSER NOBYPASSRLS")


def test_the_owner_credential_is_never_provisioned_as_the_app_role(caplog):
    connection = FakeConnection(current_user="credly")
    with caplog.at_level(logging.WARNING, logger="credly.db"):
        assert provision_app_role(connection, url("credly", "owner")) is None
    assert connection.driver_sql == [] and "usuário dono" in caplog.text


def test_nothing_is_provisioned_without_a_password_or_with_an_unsafe_role_name():
    connection = FakeConnection()
    assert provision_app_role(connection, "postgresql+asyncpg://api_user@db/credly") is None
    assert connection.driver_sql == []
    for role in ('api"user', "Api_User", "api user", "1api", "api;drop"):
        with pytest.raises(ValueError):
            provision_app_role(connection, url(role, "x"))
    assert connection.driver_sql == []


def test_a_non_ascii_password_is_sent_quoted_for_the_server_to_hash():
    connection = FakeConnection()
    provision_app_role(connection, url(APP_ROLE, "sénha'com-aspas"))
    assert connection.driver_sql[0].endswith("PASSWORD 'sénha''com-aspas'")
