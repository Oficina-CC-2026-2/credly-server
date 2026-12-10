"""S6-05 · Dados de demonstração para homologação, demo e dashboard.

Cria 2 tenants fictícios, cada um com usuários, categorias, a política padrão e
6 meses de viagens com despesas, notas e avaliação real da política. As viagens
usam o fluxo real de aprovação (`Trip.status` + `submitted_at`/`decided_at`/
`decided_by_user_id`/`rejection_reason`): aguardando_aprovacao, aprovada, rejeitada
e aberta, com as despesas no estado que o fluxo deixaria.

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
- Cada nota (`Receipt`) tem um JPEG de verdade no armazenamento de objetos (MinIO), no mesmo
  `object_key` do banco, com estabelecimento, data e valor da despesa. Sem isso, abrir uma
  despesa semeada devolveria 404 em `POST /uploads/receipts/read`. O envio sobrescreve o objeto
  (rodar de novo não duplica) e, se o armazenamento estiver fora, só avisa: o seed do banco
  não falha por causa do MinIO.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import logging
import os
import random
import unicodedata
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.core.object_storage import ReceiptStorageError, S3ReceiptStorage
from app.core.security import hash_password
from app.domain.clock import today_sao_paulo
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

# Aprovação (S5-07/S5-08/S5-14): as viagens enviadas mais recentemente de cada tenant ficam
# em `aguardando_aprovacao` (fila do gestor) e as demais são decididas pelo admin do tenant.
# A rejeição sai do id da viagem para não alterar a sequência do random.
PENDENTES_POR_TENANT = 4
REJEITADA_A_CADA = 10
# Viagens `aberta` (colaborador ainda registrando despesas), geradas depois das demais
# para não mexer na sequência do random das viagens enviadas.
ABERTAS_POR_TENANT = 2
MOTIVOS_REJEICAO = (
    "Despesa acima do limite da política sem justificativa. Ajuste e envie de novo.",
    "Comprovante ilegível. Anexe uma nova foto da nota e reenvie a viagem.",
    "Valor da nota não confere com o lançado. Corrija a despesa e reenvie.",
)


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

# Estabelecimentos fictícios que aparecem nas imagens das notas (nenhum nome real).
ESTABELECIMENTOS = {
    "Alimentação": ("Restaurante Sabor da Terra", "Cantina Bella Massa", "Padaria Pão Quente",
                    "Lanchonete Ponto Certo", "Café Grão Nobre"),
    "Hospedagem": ("Hotel Rota Central", "Pousada Vale Verde", "Hotel Praça Maior",
                   "Hotel Aeroporto Plaza"),
    "Transporte": ("Táxi Cidade 24h", "Pedágio Rodovia Sul", "Cooperativa de Táxi Central",
                   "Transporte Executivo Veloz"),
    "Combustível": ("Posto Estrela do Caminho", "Auto Posto Via Norte", "Posto Rota 116"),
    CATEGORIA_AEREA: ("Linhas Aéreas Horizonte", "Voe Brasil Transportes Aéreos"),
    "Outros": ("Papelaria Central", "Farmácia Saúde Viva", "Copiadora Express"),
}
WORKERS_ENVIO = 8  # PUTs simultâneos no MinIO (são ~1000 objetos pequenos)

log = logging.getLogger("credly.seed_demo")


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


def _numero_br(v: Decimal) -> str:
    """1234.5 -> '1.234,50'."""
    return f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def chave_da_nota(tenant_id: UUID, expense_id: UUID) -> str:
    """Chave do objeto da nota no armazenamento: `{tenant}/receipts/{uuid v4}.jpg`.

    A API só entrega URL de leitura para chaves no formato que ela mesma gera nos envios
    (UUID v4), e o ID da despesa do seed é um uuid5. Então o seed força os bits de versão 4
    no mesmo valor: a chave continua determinística (idempotente) e passa na validação.
    """
    return f"{tenant_id}/receipts/{uuid.UUID(int=expense_id.int, version=4)}.jpg"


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
    hoje = referencia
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

        admin = usuario(UserRole.admin, 0, "admin")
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
                # `status` e os campos de aprovação entram em `_aplicar_aprovacao`.
                dados["trips"].append(dict(
                    id=trip_id, tenant_id=t.id, user_id=colab["id"], origin_city=t.origem,
                    start_date=ini, end_date=fim,
                    created_at=_dt(ini - timedelta(days=rng.randint(3, 10)), 10),
                    _destino=destino, _decisor=admin["id"], _aprovada_em=aprovada,
                    _encerrada_em=encerrada,
                ))
                _gerar_despesas(dados, rng, t, cats, politica, trip_id, n, _itens(rng, ini, duracao, aereo))

        # Viagens abertas: só as primeiras despesas, sem fim nem envio. Geradas depois das
        # demais para não alterar o que o random já produziu para as viagens enviadas.
        for k in range(ABERTAS_POR_TENANT):
            colab = colaboradores[k % len(colaboradores)]
            destino, aereo = DESTINOS[rng.randrange(len(DESTINOS))]
            ini = hoje - timedelta(days=3 + 2 * k)
            trip_id = sid("trip", t.chave, f"aberta-{k}")
            dados["trips"].append(dict(
                id=trip_id, tenant_id=t.id, user_id=colab["id"], origin_city=t.origem,
                start_date=ini, end_date=None, created_at=_dt(ini, 10), _destino=destino,
                **_campos_aprovacao(TripStatus.aberta),
            ))
            _gerar_despesas(dados, rng, t, cats, politica, trip_id, f"aberta-{k}",
                            _itens(rng, ini, 2, aereo)[:3])

    _aplicar_aprovacao(dados)
    return dados


def _gerar_despesas(dados: dict[str, list[dict]], rng: random.Random, t: DemoTenant,
                    cats: dict[str, UUID], politica: PolicyInput, trip_id: UUID, chave: Any,
                    itens: list[tuple[str, date, Decimal]]) -> None:
    """Despesas (com nota e avaliação da política) de uma viagem; todas `registrada`."""
    anteriores: list[ExpenseInput] = []
    for i, (cat, dia, valor) in enumerate(itens):
        exp_id = sid("expense", t.chave, chave, i)
        entrada = ExpenseInput(cats[cat], cat, valor, dia, has_receipt=True)
        resultado = evaluate(entrada, anteriores, politica)
        anteriores.append(entrada)
        dados["expenses"].append(dict(
            id=exp_id, tenant_id=t.id, trip_id=trip_id, category_id=cats[cat], amount=valor,
            expense_date=dia, status="registrada", has_receipt=True,
            policy_status=resultado.status.value, policy_reasons=list(resultado.reasons),
            idempotency_key=sid("idem", t.chave, chave, i),
        ))
        dados["receipts"].append(dict(
            id=sid("receipt", t.chave, chave, i), tenant_id=t.id, expense_id=exp_id,
            object_key=chave_da_nota(t.id, exp_id), ocr_status=ReceiptOcrStatus.concluido,
            created_at=_dt(dia, rng.randint(8, 21), rng.randint(0, 59)),
        ))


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


def _campos_aprovacao(status: TripStatus, enviada: datetime | None = None,
                      decidida: datetime | None = None, decisor: UUID | None = None,
                      motivo: str | None = None) -> dict[str, Any]:
    """Campos de aprovação da viagem no modelo real (S5-07/S5-08/S5-14).

    `status` + `submitted_at`/`decided_at`/`decided_by_user_id`/`rejection_reason` são a fonte
    da verdade. As colunas legadas `approval_status`/`closed_at`/`approved_at` seguem o
    espelho que o próprio fluxo grava (close_trip e _apply_trip_decision).
    """
    legado = {TripStatus.aberta: "pendente", TripStatus.aguardando_aprovacao: "aguardando_aprovacao",
              TripStatus.aprovada: "aprovada", TripStatus.rejeitada: "rejeitada"}
    return dict(
        status=status, submitted_at=enviada, decided_at=decidida, decided_by_user_id=decisor,
        rejection_reason=motivo, approval_status=legado[status], closed_at=enviada,
        approved_at=decidida if status == TripStatus.aprovada else None,
    )


def _aplicar_aprovacao(dados: dict[str, list[dict]]) -> None:
    """Define o desfecho de cada viagem enviada e deixa as despesas coerentes com ele.

    - as `PENDENTES_POR_TENANT` enviadas mais recentemente: `aguardando_aprovacao`, despesas
      `registrada`;
    - cerca de 1 em cada `REJEITADA_A_CADA` das demais: `rejeitada` pelo admin do tenant, com
      motivo, a maior despesa `rejeitada` e as outras `aprovada`;
    - o resto: `aprovada` pelo admin, com todas as despesas `aprovada`.
    As viagens `aberta` já vêm prontas e ficam como estão.
    """
    enviadas = [v for v in dados["trips"] if "_encerrada_em" in v]
    pendentes: set[UUID] = set()
    for tenant_id in {v["tenant_id"] for v in enviadas}:
        do_tenant = sorted((v for v in enviadas if v["tenant_id"] == tenant_id),
                           key=lambda v: v["_encerrada_em"])
        pendentes.update(v["id"] for v in do_tenant[-PENDENTES_POR_TENANT:])

    despesas: dict[UUID, list[dict]] = defaultdict(list)
    for d in dados["expenses"]:
        despesas[d["trip_id"]].append(d)

    for v in enviadas:
        enviada = v["_encerrada_em"]
        if v["id"] in pendentes:
            v.update(_campos_aprovacao(TripStatus.aguardando_aprovacao, enviada))
            continue
        decidida = max(v["_aprovada_em"], enviada)
        if v["id"].int % REJEITADA_A_CADA == 0:
            v.update(_campos_aprovacao(
                TripStatus.rejeitada, enviada, decidida, v["_decisor"],
                MOTIVOS_REJEICAO[v["id"].int % len(MOTIVOS_REJEICAO)],
            ))
            recusada = max(despesas[v["id"]], key=lambda d: (d["amount"], str(d["id"])))
            for d in despesas[v["id"]]:
                d["status"] = "rejeitada" if d is recusada else "aprovada"
        else:
            v.update(_campos_aprovacao(TripStatus.aprovada, enviada, decidida, v["_decisor"]))
            for d in despesas[v["id"]]:
                d["status"] = "aprovada"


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
    referencia = referencia or today_sao_paulo()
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

        await _upsert(session, User, dados["users"])
        await _upsert(session, Trip, dados["trips"])
        await _upsert(session, Expense, dados["expenses"])
        await _upsert(session, Receipt, dados["receipts"])
        await session.commit()
    return dados


# ============================================================== imagens das notas
class ArmazenamentoDeNotas(Protocol):
    """O pedaço de `S3ReceiptStorage` que o seed usa (os testes passam um fake)."""

    def upload_receipt(self, tenant_id: UUID, object_key: str, data: bytes, *,
                       content_type: str = ..., timeout: float = ...) -> None: ...


@dataclass(frozen=True)
class NotaDemo:
    tenant_id: UUID
    object_key: str
    estabelecimento: str
    cnpj: str
    cliente: str
    categoria: str
    valor: Decimal
    data: date


def notas_a_enviar(dados: dict[str, list[dict]]) -> list[NotaDemo]:
    """Uma `NotaDemo` por `Receipt` gerado, com os dados da despesa a que ela pertence."""
    empresas = {t.id: t.nome for t in TENANTS}
    categorias = {t.id: {cid: nome for nome, cid in categoria_ids(t.id).items()} for t in TENANTS}
    despesas = {d["id"]: d for d in dados["expenses"]}
    notas = []
    for r in dados["receipts"]:
        d = despesas[r["expense_id"]]
        categoria = categorias[r["tenant_id"]][d["category_id"]]
        opcoes = ESTABELECIMENTOS.get(categoria, ESTABELECIMENTOS["Outros"])
        c = gerar_cnpj(random.Random(str(r["expense_id"])))
        notas.append(NotaDemo(
            tenant_id=r["tenant_id"], object_key=r["object_key"],
            estabelecimento=opcoes[r["expense_id"].int % len(opcoes)],
            cnpj=f"{c[:2]}.{c[2:5]}.{c[5:8]}/{c[8:12]}-{c[12:]}", cliente=empresas[r["tenant_id"]],
            categoria=categoria, valor=d["amount"], data=d["expense_date"],
        ))
    return notas


def renderizar_nota(nota: NotaDemo) -> bytes:
    """JPEG branco e legível de um cupom fiscal fictício: estabelecimento, CNPJ, data, cliente,
    categoria e total. Os mesmos dados da despesa, então uma releitura por OCR bate com o banco."""
    from PIL import Image, ImageDraw, ImageFont

    titulo, corpo, total = (ImageFont.load_default(size=s) for s in (28, 21, 32))
    separador = "-" * 38
    linhas = [
        (nota.estabelecimento, titulo), (f"CNPJ {nota.cnpj}", corpo),
        ("CUPOM FISCAL (DEMONSTRAÇÃO)", corpo), (separador, corpo),
        (f"Data: {nota.data:%d/%m/%Y}", corpo), (f"Cliente: {nota.cliente}", corpo),
        (f"Despesa: {nota.categoria}", corpo), (separador, corpo),
        (f"TOTAL  R$ {_numero_br(nota.valor)}", total), (separador, corpo),
        ("Documento fictício do seed do Credly", corpo),
    ]
    margem, espaco = 32, 16
    largura = 600
    altura = 2 * margem + sum(f.size + espaco for _, f in linhas)
    imagem = Image.new("RGB", (largura, altura), "white")
    desenho = ImageDraw.Draw(imagem)
    desenho.rectangle((8, 8, largura - 9, altura - 9), outline=(200, 200, 200), width=2)
    y = margem
    for texto, fonte in linhas:
        # A fonte embutida do Pillow não tem acentos (viram quadradinhos); cupom sem acento é comum.
        desenho.text((margem, y), _sem_acento(texto), font=fonte, fill=(20, 20, 20))
        y += fonte.size + espaco
    saida = io.BytesIO()
    imagem.save(saida, format="JPEG", quality=85, optimize=True)
    return saida.getvalue()


def _motivo(exc: BaseException) -> str:
    # ReceiptStorageError nunca carrega URL nem chave; as demais só entram pelo tipo.
    return str(exc) if isinstance(exc, ReceiptStorageError) else type(exc).__name__


def enviar_notas(dados: dict[str, list[dict]], armazenamento: ArmazenamentoDeNotas | None, *,
                 workers: int = WORKERS_ENVIO) -> tuple[int, int]:
    """Grava no armazenamento a imagem de cada nota semeada. Devolve (enviadas, falhas).

    Nunca levanta: o seed não pode falhar por causa do MinIO. A primeira nota é enviada
    sozinha, como sonda; se ela falha (storage fora, credencial errada), as outras nem são
    tentadas, para não esperar ~1000 timeouts. Depois, os PUTs vão em paralelo. Sobrescreve o
    que já existe, então rodar de novo mantém a imagem igual à despesa atual.
    """
    notas = notas_a_enviar(dados)
    if not notas:
        return 0, 0
    if armazenamento is None:
        log.warning("Armazenamento de notas não configurado: as %d notas ficam sem imagem.", len(notas))
        return 0, len(notas)

    def enviar(nota: NotaDemo) -> None:
        armazenamento.upload_receipt(nota.tenant_id, nota.object_key, renderizar_nota(nota))

    try:
        enviar(notas[0])
    except Exception as exc:  # noqa: BLE001 - qualquer falha aqui vira aviso, nunca aborta o seed
        log.warning("Armazenamento de notas indisponível (%s): as %d notas ficam sem imagem.",
                    _motivo(exc), len(notas))
        return 0, len(notas)

    falhas, ultimo = 0, None
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for futuro in [pool.submit(enviar, n) for n in notas[1:]]:
            if (exc := futuro.exception()) is not None:
                falhas, ultimo = falhas + 1, exc
    if falhas:
        log.warning("%d de %d notas não foram enviadas ao armazenamento (último erro: %s).",
                    falhas, len(notas), _motivo(ultimo))
    return len(notas) - falhas, falhas


def _armazenamento_do_ambiente() -> S3ReceiptStorage | None:
    """`S3ReceiptStorage` das variáveis CREDLY_OBJECT_STORAGE_*; None se a configuração é inválida.

    Dentro do compose o PUT vai ao endpoint interno (`http://minio:9000`); fora dele, ao endpoint
    público (`http://localhost:9000`).
    """
    from app.infrastructure.settings import get_settings

    s = get_settings()
    try:
        return S3ReceiptStorage(
            endpoint=s.object_storage_endpoint, internal_endpoint=s.object_storage_internal_endpoint,
            access_key=s.object_storage_access_key, secret_key=s.object_storage_secret_key.get_secret_value(),
            bucket=s.object_storage_bucket, region=s.object_storage_region,
        )
    except ValueError:
        log.warning("Configuração de CREDLY_OBJECT_STORAGE_* inválida.")
        return None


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
        por_status = {s: sum(v["status"].value == s for v in viagens) for s in
                      ("aberta", "aguardando_aprovacao", "aprovada", "rejeitada")}
        linhas.append(f"\n{t.nome}: {len(usuarios)} usuários, {len(viagens)} viagens, "
                      f"{len(despesas)} despesas ({alertas} com alerta de política)")
        linhas.append("   viagens: " + ", ".join(f"{n} {s}" for s, n in por_status.items()))
        for mes in sorted(por_mes):
            linhas.append(f"   {mes}  R$ {_numero_br(por_mes[mes]):>10}")
    return "\n".join(linhas)


async def _main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m app.db.seed_demo", description="S6-05 · dados de demonstração")
    p.add_argument("--dry-run", action="store_true", help="só gera e mostra o resumo, sem gravar")
    p.add_argument("--reset", action="store_true", help="apaga os 2 tenants DEMO antes de recriar")
    p.add_argument("--referencia", type=date.fromisoformat,
                   help="data de referência AAAA-MM-DD (padrão: hoje); gera os 6 meses anteriores")
    a = p.parse_args(argv)
    referencia = a.referencia or today_sao_paulo()

    if a.dry_run:
        dados = gerar(referencia, {t.id: regras_padrao(t.id) for t in TENANTS}, datetime.now(timezone.utc))
        print(_resumo(dados))
        return

    from app.db.seed_guard import assert_demo_seed_allowed
    from app.infrastructure.settings import get_settings

    # Produção recusa o seed de demonstração; a homologação (CREDLY_ALLOW_DEMO_SEED=1) só
    # semeia com CREDLY_SEED_DEMO_PASSWORD forte, nunca com a senha padrão pública.
    assert_demo_seed_allowed(password=os.getenv("CREDLY_SEED_DEMO_PASSWORD", ""))
    engine = create_async_engine(get_settings().async_database_url, hide_parameters=True)
    try:
        dados = await aplicar(engine, referencia=referencia, resetar=a.reset)
    finally:
        await engine.dispose()

    print("Seed de demonstração aplicado (pode rodar de novo, não duplica).")
    print(_resumo(dados))
    # Depois do commit: o banco já está pronto, e uma falha do MinIO só gera aviso.
    enviadas, falhas = enviar_notas(dados, _armazenamento_do_ambiente())
    print(f"\nImagens das notas no armazenamento: {enviadas} enviadas, {falhas} sem imagem.")
    print("\nLogins (senha de todos: a de CREDLY_SEED_DEMO_PASSWORD; sem ela, a de demonstração do README):")
    for t in TENANTS:
        print(f"   admin@{t.dominio}   financeiro1@{t.dominio}   colaborador@{t.dominio}")


if __name__ == "__main__":
    asyncio.run(_main())
