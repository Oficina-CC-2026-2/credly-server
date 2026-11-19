"""S6-05 · Dados de demonstração para homologação, demo e dashboard.

Cria 2 tenants fictícios, cada um com usuários, categorias, a política padrão e
6 meses de viagens encerradas com despesas, notas e avaliação real da política.

Uso (na raiz do credly-server):

    uv run --no-sync python -m app.db.seed_demo            # aplica (idempotente)
    uv run --no-sync python -m app.db.seed_demo --dry-run  # só mostra o resumo
    uv run --no-sync python -m app.db.seed_demo --reset    # apaga os 2 tenants DEMO e recria

    # dentro do Docker Compose:
    docker compose exec api uv run --no-sync python -m app.db.seed_demo

Garantias:
- Idempotente: todo ID é um uuid5 de uma chave estável (tenant + índice) e a
  semente aleatória é fixa. Rodar de novo atualiza as mesmas linhas, sem duplicar.
- Sem dados pessoais reais: nomes são combinações aleatórias, e-mails usam o
  domínio reservado example.com (RFC 2606) e CPF/CNPJ são gerados (DV válido,
  sem titular).
- As datas acompanham o mês de execução: os 6 meses sempre terminam no mês
  anterior. Os IDs não mudam com a data, então rodar em outro mês também não duplica.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import random
import unicodedata
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.core.security import hash_password
from app.db.postgres.models import (
    Expense,
    ExpenseCategory,
    PolicyRule,
    Receipt,
    ReceiptOcrStatus,
    ReimbursementPolicy,
    Tenant,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.modules.policies.default_policy import (
    DEFAULT_RULES_SPEC,
    STANDARD_CATEGORIES,
    get_default_category_id,
    seed_default_categories,
    seed_default_policy,
)
from app.modules.policies.engine import (
    EvaluationStatus,
    ExpenseInput,
    PolicyInput,
    RuleInput,
    RuleType,
    evaluate,
)

# ============================================================== parâmetros
SEMENTE = 20261118
MESES = 6
# peso de cada mês, do mais antigo ao mais recente: leve tendência de alta,
# para a previsão por média móvel ponderada (S6-13) ter algo a mostrar.
PESOS_MES = (0.13, 0.15, 0.16, 0.17, 0.19, 0.20)
SENHA_PADRAO = os.getenv("CREDLY_SEED_DEMO_PASSWORD", "Credly@Demo2026")
NAMESPACE = UUID("6f1c2b8e-5d4a-4c1e-9a7b-3e2f1d0c9b8a")
CATEGORIA_AEREA = "Passagem aérea"  # categoria extra, sem regra na política padrão

# Aprovação (S5-07/S5-08 + S6-06): quando Trip tiver submitted_at/decided_at, as
# viagens mais recentes de cada tenant ficam aguardando aprovação e as demais são
# decididas. A rejeição sai do id da viagem para não alterar a sequência do random.
PENDENTES_POR_TENANT = 4
REJEITADA_A_CADA = 10


@dataclass(frozen=True)
class DemoTenant:
    chave: str
    id: UUID
    nome: str
    dominio: str
    origem: str
    financeiros: int
    colaboradores: int
    viagens: int


TENANTS = (
    DemoTenant("aurora", UUID("de000000-0000-4000-8000-00000000a001"), "Aurora Engenharia (DEMO)",
               "aurora.example.com", "São Paulo", financeiros=2, colaboradores=8, viagens=60),
    DemoTenant("boreal", UUID("de000000-0000-4000-8000-00000000b001"), "Boreal Consultoria (DEMO)",
               "boreal.example.com", "Brasília", financeiros=1, colaboradores=6, viagens=42),
)

NOMES = ("Ana", "Bruno", "Carla", "Diego", "Eduarda", "Felipe", "Gabriela", "Henrique", "Isabela",
         "João", "Larissa", "Marcelo", "Natália", "Otávio", "Patrícia", "Rafael", "Sabrina", "Thiago",
         "Vanessa", "Wagner", "Yasmin", "Leonardo", "Juliana", "Gustavo", "Camila", "Rodrigo")
SOBRENOMES = ("Almeida", "Barbosa", "Cardoso", "Dias", "Esteves", "Ferraz", "Gomes", "Holanda",
              "Junqueira", "Lacerda", "Moraes", "Nogueira", "Queiroz", "Rezende", "Sampaio",
              "Teixeira", "Vasconcelos", "Prado", "Siqueira")
DEPARTAMENTOS = ("Engenharia", "Comercial", "Implantação", "Suporte", "Projetos")
# destino -> vai de avião?  (Trip só guarda origin_city; o destino define o tipo de gasto)
DESTINOS = (("Rio de Janeiro", True), ("Belo Horizonte", True), ("Porto Alegre", True),
            ("Recife", True), ("Salvador", True), ("Curitiba", True), ("Manaus", True),
            ("Goiânia", False), ("Campinas", False), ("Santos", False), ("Anápolis", False),
            ("Sorocaba", False))


# ============================================================== utilitários
def sid(*partes: Any) -> UUID:
    return uuid.uuid5(NAMESPACE, "credly-seed-demo:" + ":".join(map(str, partes)))


def _sem_acento(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c))


def _dv(digitos: list[int], pesos: list[int]) -> int:
    resto = sum(d * p for d, p in zip(digitos, pesos)) % 11
    return 0 if resto < 2 else 11 - resto


def gerar_cpf(rng: random.Random) -> str:
    while True:
        base = [rng.randint(0, 9) for _ in range(9)]
        if len(set(base)) > 1:
            break
    d1 = _dv(base, list(range(10, 1, -1)))
    d2 = _dv(base + [d1], list(range(11, 1, -1)))
    return "".join(map(str, base + [d1, d2]))


def cpf_valido(cpf: str) -> bool:
    if len(cpf) != 11 or not cpf.isdigit() or len(set(cpf)) == 1:
        return False
    d = [int(c) for c in cpf]
    return d[9] == _dv(d[:9], list(range(10, 1, -1))) and d[10] == _dv(d[:10], list(range(11, 1, -1)))


def gerar_cnpj(rng: random.Random) -> str:
    base = [rng.randint(0, 9) for _ in range(8)] + [0, 0, 0, 1]
    pesos = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    d1 = _dv(base, pesos)
    d2 = _dv(base + [d1], [6] + pesos)
    return "".join(map(str, base + [d1, d2]))


def _dinheiro(v: float) -> Decimal:
    return Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _add_meses(d: date, n: int) -> date:
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def _dt(d: date, hora: int, minuto: int = 0) -> datetime:
    """Horário de Brasília convertido para UTC."""
    return datetime.combine(d, time(hora, minuto), tzinfo=timezone(timedelta(hours=-3))).astimezone(timezone.utc)


def _distribuir(total: int, pesos: tuple[float, ...]) -> list[int]:
    brutos = [total * p / sum(pesos) for p in pesos]
    base = [int(b) for b in brutos]
    for i in sorted(range(len(pesos)), key=lambda i: brutos[i] - base[i], reverse=True)[: total - sum(base)]:
        base[i] += 1
    return base


def categoria_ids(tenant_id: UUID) -> dict[str, UUID]:
    nomes = (*STANDARD_CATEGORIES, CATEGORIA_AEREA)
    return {n: get_default_category_id(tenant_id, n) for n in nomes}


def regras_padrao(tenant_id: UUID) -> PolicyInput:
    """Mesmas regras de DEFAULT_RULES_SPEC, para o --dry-run (sem banco)."""
    cats = categoria_ids(tenant_id)
    return PolicyInput(tuple(RuleInput(cats[c], RuleType(t.value), v) for c, t, v in DEFAULT_RULES_SPEC))


# ============================================================== geração (pura)
def gerar(referencia: date, politicas: dict[UUID, PolicyInput], agora: datetime) -> dict[str, list[dict]]:
    """Monta todos os registros como dicts. Não toca no banco."""
    referencia = referencia.replace(day=1)
    inicio = _add_meses(referencia, -MESES)
    criado_base = _dt(_add_meses(referencia, -(MESES + 1)), 9)
    dados: dict[str, list[dict]] = defaultdict(list)

    for t in TENANTS:
        rng = random.Random(f"{SEMENTE}:{t.chave}")
        cats = categoria_ids(t.id)
        dados["tenants"].append(dict(id=t.id, name=t.nome, cnpj=gerar_cnpj(rng), status="ativo",
                                     onboarding_completed=True, created_at=criado_base))

        combos = [(n, s) for n in NOMES for s in SOBRENOMES]
        rng.shuffle(combos)
        pessoas = iter(combos)

        def usuario(papel: UserRole, idx: int, local: str | None = None, gestor: UUID | None = None) -> dict:
            nome, sobrenome = next(pessoas)
            local = local or f"{_sem_acento(nome)}.{_sem_acento(sobrenome)}".lower()
            u = dict(id=sid("user", t.chave, papel.value, idx), tenant_id=t.id, name=f"{nome} {sobrenome}",
                     email=f"{local}@{t.dominio}", role=papel, cpf=gerar_cpf(rng),
                     department=rng.choice(DEPARTAMENTOS), manager_id=gestor, is_active=True,
                     created_at=criado_base)
            dados["users"].append(u)
            return u

        usuario(UserRole.admin, 0, "admin")
        financeiros = [usuario(UserRole.financeiro, i, f"financeiro{i + 1}") for i in range(t.financeiros)]
        colaboradores = [
            usuario(UserRole.colaborador, i, "colaborador" if i == 0 else None,
                    gestor=financeiros[i % len(financeiros)]["id"])
            for i in range(t.colaboradores)
        ]

        politica = politicas[t.id]
        n = 0
        for mes_idx, qtd in enumerate(_distribuir(t.viagens, PESOS_MES)):
            mes = _add_meses(inicio, mes_idx)
            for _ in range(qtd):
                n += 1
                colab = colaboradores[rng.randrange(len(colaboradores))]
                destino, aereo = DESTINOS[rng.randrange(len(DESTINOS))]
                duracao = rng.randint(1, 5)
                ini = mes + timedelta(days=rng.randint(0, 21))
                fim = ini + timedelta(days=duracao - 1)
                encerrada = _dt(fim + timedelta(days=rng.randint(1, 3)), rng.randint(9, 18), rng.choice((0, 15, 30, 45)))
                aprovada = min(encerrada + timedelta(hours=rng.randint(3, 96)), agora - timedelta(hours=1))
                trip_id = sid("trip", t.chave, n)
                dados["trips"].append(dict(
                    id=trip_id, tenant_id=t.id, user_id=colab["id"], origin_city=t.origem,
                    start_date=ini, end_date=fim, status=TripStatus.encerrada,
                    created_at=_dt(ini - timedelta(days=rng.randint(3, 10)), 10),
                    _destino=destino, _aprovador=colab["manager_id"], _aprovada_em=aprovada,
                    _encerrada_em=encerrada,
                ))

                anteriores: list[ExpenseInput] = []
                for i, (cat, dia, valor) in enumerate(_itens(rng, ini, duracao, aereo)):
                    exp_id = sid("expense", t.chave, n, i)
                    entrada = ExpenseInput(cats[cat], cat, valor, dia, has_receipt=True)
                    resultado = evaluate(entrada, anteriores, politica)
                    anteriores.append(entrada)
                    dados["expenses"].append(dict(
                        id=exp_id, tenant_id=t.id, trip_id=trip_id, category_id=cats[cat], amount=valor,
                        expense_date=dia, status="registrada", has_receipt=True,
                        policy_status=resultado.status.value, policy_reasons=list(resultado.reasons),
                        idempotency_key=sid("idem", t.chave, n, i),
                    ))
                    dados["receipts"].append(dict(
                        id=sid("receipt", t.chave, n, i), tenant_id=t.id, expense_id=exp_id,
                        object_key=f"{t.id}/receipts/{exp_id}.jpg", ocr_status=ReceiptOcrStatus.concluido,
                        created_at=_dt(dia, rng.randint(8, 21), rng.randint(0, 59)),
                    ))
    return dados


def _itens(rng: random.Random, ini: date, duracao: int, aereo: bool) -> list[tuple[str, date, Decimal]]:
    """Despesas de uma viagem. A política padrão é: Alimentação até R$ 100/dia,
    Hospedagem até R$ 350/nota, Transporte até R$ 150/nota. Cerca de 6% dos itens
    passam um pouco do limite, o que gera 'alerta' (bom para a tela de Detalhe, S5-10)."""
    def estoura() -> bool:
        return rng.random() < 0.06

    itens: list[tuple[str, date, Decimal]] = []
    if aereo:
        itens.append((CATEGORIA_AEREA, ini, _dinheiro(rng.uniform(480, 1650))))
        for _ in range(rng.randint(1, 3)):  # táxi / app
            dia = ini + timedelta(days=rng.randrange(duracao))
            itens.append(("Transporte", dia, _dinheiro(rng.uniform(160, 210) if estoura() else rng.uniform(22, 85))))
    else:
        for _ in range(rng.randint(1, 2)):
            itens.append(("Combustível", ini, _dinheiro(rng.uniform(120, 290))))
        itens.append(("Transporte", ini, _dinheiro(rng.uniform(18, 65))))  # pedágio
    for noite in range(duracao - 1):
        itens.append(("Hospedagem", ini + timedelta(days=noite),
                      _dinheiro(rng.uniform(360, 420) if estoura() else rng.uniform(180, 340))))
    for d in range(duracao):
        dia = ini + timedelta(days=d)
        if estoura():
            itens.append(("Alimentação", dia, _dinheiro(rng.uniform(105, 140))))
        else:
            refeicoes = rng.randint(1, 2)
            for _ in range(refeicoes):
                itens.append(("Alimentação", dia, _dinheiro(rng.uniform(25, 95 / refeicoes))))
    if rng.random() < 0.2:
        itens.append(("Outros", ini + timedelta(days=rng.randrange(duracao)), _dinheiro(rng.uniform(15, 60))))
    return itens


# ============================================================== gravação
async def _upsert(session: AsyncSession, modelo: type, linhas: list[dict]) -> None:
    for linha in linhas:
        await session.merge(modelo(**{k: v for k, v in linha.items() if not k.startswith("_")}))
    await session.flush()


def _aplicar_aprovacao(trips: list[dict]) -> bool:
    """Preenche status, envio e decisão quando Trip já tem esses campos. Devolve True se preencheu."""
    if not hasattr(Trip, "decided_at"):
        return False
    pendentes = set()
    for tenant_id in {v["tenant_id"] for v in trips}:
        do_tenant = sorted((v for v in trips if v["tenant_id"] == tenant_id), key=lambda v: v["_encerrada_em"])
        pendentes.update(v["id"] for v in do_tenant[-PENDENTES_POR_TENANT:])
    for v in trips:
        v["submitted_at"] = v["_encerrada_em"]
        if v["id"] in pendentes:
            v["status"], v["decided_at"] = TripStatus("aguardando_aprovacao"), None
        else:
            rejeitada = v["id"].int % REJEITADA_A_CADA == 0
            v["status"] = TripStatus("rejeitada" if rejeitada else "aprovada")
            v["decided_at"] = max(v["_aprovada_em"], v["_encerrada_em"])
    return True


async def _resetar(session: AsyncSession) -> None:
    ids = [t.id for t in TENANTS]
    for modelo in (Receipt, Expense, Trip):
        await session.execute(delete(modelo).where(modelo.tenant_id.in_(ids)))
    politicas = select(ReimbursementPolicy.id).where(ReimbursementPolicy.tenant_id.in_(ids))
    await session.execute(delete(PolicyRule).where(PolicyRule.policy_id.in_(politicas)))
    await session.execute(delete(ReimbursementPolicy).where(ReimbursementPolicy.tenant_id.in_(ids)))
    await session.execute(delete(ExpenseCategory).where(ExpenseCategory.tenant_id.in_(ids)))
    await session.execute(User.__table__.update().where(User.tenant_id.in_(ids)).values(manager_id=None))
    await session.execute(delete(User).where(User.tenant_id.in_(ids)))
    await session.execute(delete(Tenant).where(Tenant.id.in_(ids)))
    await session.flush()


async def _politica_do_banco(session: AsyncSession, policy_id: UUID) -> PolicyInput:
    regras = (await session.scalars(select(PolicyRule).where(PolicyRule.policy_id == policy_id))).all()
    return PolicyInput(tuple(RuleInput(r.category_id, RuleType(r.tipo.value), r.valor) for r in regras))


async def aplicar(engine: AsyncEngine, *, referencia: date | None = None, resetar: bool = False,
                  senha: str = SENHA_PADRAO, agora: datetime | None = None) -> dict[str, list[dict]]:
    referencia = referencia or date.today()
    agora = agora or datetime.now(timezone.utc)
    inicio = _add_meses(referencia.replace(day=1), -MESES)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        if resetar:
            await _resetar(session)

        # 1) tenants (precisam existir antes de categorias e política)
        rascunho = gerar(referencia, {t.id: regras_padrao(t.id) for t in TENANTS}, agora)
        await _upsert(session, Tenant, rascunho["tenants"])

        # 2) categorias padrão + "Passagem aérea" e a política padrão do projeto
        politicas: dict[UUID, PolicyInput] = {}
        for t in TENANTS:
            cats = await seed_default_categories(session, t.id)
            aerea = get_default_category_id(t.id, CATEGORIA_AEREA)
            await session.merge(ExpenseCategory(id=aerea, tenant_id=t.id, name=CATEGORIA_AEREA, active=True))
            policy = await seed_default_policy(session, t.id, tenant_name=t.nome,
                                               category_ids=cats, vigente_desde=inicio)
            politicas[t.id] = await _politica_do_banco(session, policy.id)

        # 3) dados finais, avaliados contra a política que está de fato no banco
        dados = gerar(referencia, politicas, agora)
        hash_ = hash_password(senha)
        for u in dados["users"]:
            u["hashed_password"] = hash_
        # financeiros/admin antes dos colaboradores (manager_id é auto-referência)
        dados["users"].sort(key=lambda u: u["manager_id"] is not None)
        dados["_aprovacao_preenchida"] = [_aplicar_aprovacao(dados["trips"])]

        await _upsert(session, User, dados["users"])
        await _upsert(session, Trip, dados["trips"])
        await _upsert(session, Expense, dados["expenses"])
        await _upsert(session, Receipt, dados["receipts"])
        await session.commit()
    return dados


# ============================================================== CLI
def _resumo(dados: dict[str, list[dict]]) -> str:
    linhas = []
    for t in TENANTS:
        viagens = [v for v in dados["trips"] if v["tenant_id"] == t.id]
        despesas = [d for d in dados["expenses"] if d["tenant_id"] == t.id]
        usuarios = [u for u in dados["users"] if u["tenant_id"] == t.id]
        mes_da_viagem = {v["id"]: v["start_date"].strftime("%Y-%m") for v in viagens}
        por_mes: dict[str, Decimal] = defaultdict(Decimal)
        for d in despesas:
            por_mes[mes_da_viagem[d["trip_id"]]] += d["amount"]
        alertas = sum(d["policy_status"] != EvaluationStatus.conforme.value for d in despesas)
        linhas.append(f"\n{t.nome}: {len(usuarios)} usuários, {len(viagens)} viagens, "
                      f"{len(despesas)} despesas ({alertas} com alerta de política)")
        for mes in sorted(por_mes):
            valor = f"{por_mes[mes]:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
            linhas.append(f"   {mes}  R$ {valor:>10}")
    return "\n".join(linhas)


async def _main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m app.db.seed_demo", description="S6-05 · dados de demonstração")
    p.add_argument("--dry-run", action="store_true", help="só gera e mostra o resumo, sem gravar")
    p.add_argument("--reset", action="store_true", help="apaga os 2 tenants DEMO antes de recriar")
    p.add_argument("--referencia", type=date.fromisoformat,
                   help="data de referência AAAA-MM-DD (padrão: hoje); gera os 6 meses anteriores")
    a = p.parse_args(argv)
    referencia = a.referencia or date.today()

    if a.dry_run:
        dados = gerar(referencia, {t.id: regras_padrao(t.id) for t in TENANTS}, datetime.now(timezone.utc))
        print(_resumo(dados))
        return

    from app.infrastructure.settings import get_settings

    engine = create_async_engine(get_settings().async_database_url, hide_parameters=True)
    try:
        dados = await aplicar(engine, referencia=referencia, resetar=a.reset)
    finally:
        await engine.dispose()

    print("Seed de demonstração aplicado (pode rodar de novo, não duplica).")
    print(_resumo(dados))
    if not dados["_aprovacao_preenchida"][0]:
        print("\n[aviso] Trip ainda não tem submitted_at/decided_at (S5-07/S5-08 + S6-06): as "
              "viagens ficaram 'encerrada'. Rode de novo depois dessas migrations.")
    print(f"\nLogins (senha de todos: {SENHA_PADRAO!r} ou CREDLY_SEED_DEMO_PASSWORD):")
    for t in TENANTS:
        print(f"   admin@{t.dominio}   financeiro1@{t.dominio}   colaborador@{t.dominio}")


if __name__ == "__main__":
    asyncio.run(_main())
