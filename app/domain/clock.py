"""Relógio do negócio: "que dia é hoje" para o usuário é o dia de São Paulo.

Os contêineres rodam em UTC. Às 22h de 09/12 em São Paulo já é 10/12 em UTC: o relógio sem fuso dá o dia
seguinte, e uma viagem encerrada à noite gravava o fim um dia no futuro, a validação de "data no
futuro" aceitava ou recusava pelo dia errado e a política vigente trocava de versão três horas antes.
Toda regra que decide a data de hoje para o usuário (encerrar viagem, data futura, política vigente,
previsão) usa estas funções. Instantes (`created_at`, expiração de token, retenção) seguem em UTC.
"""
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BUSINESS_TIMEZONE_NAME = "America/Sao_Paulo"


def business_timezone() -> tzinfo:
    try:
        return ZoneInfo(BUSINESS_TIMEZONE_NAME)
    except ZoneInfoNotFoundError:  # imagem sem tzdata; o Brasil não tem horário de verão desde 2019
        return timezone(timedelta(hours=-3))


def now_sao_paulo() -> datetime:
    return datetime.now(business_timezone())


def today_sao_paulo() -> date:
    """Data de hoje no fuso de São Paulo, que é a do colaborador na prática."""
    return now_sao_paulo().date()


def local_date(moment: datetime) -> date:
    """Dia de São Paulo de um instante (datas sem fuso são tratadas como UTC)."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(business_timezone()).date()
