"""Módulo de Analytics e Previsão de Gastos (Sprint 6 — S6-05, S6-06 e Preditivo)."""

from app.modules.analytics.service import (
    add_months,
    calculate_weighted_moving_average,
    compute_and_save_forecasts_for_tenant,
    compute_and_save_forecasts_sync,
    forecast_weighted_moving_average_series,
    get_manager_dashboard,
)
from app.modules.analytics.worker import (
    calculate_category_forecasts,
    configure_analytics_beat_schedule,
)

__all__ = [
    "add_months",
    "calculate_category_forecasts",
    "calculate_weighted_moving_average",
    "compute_and_save_forecasts_for_tenant",
    "compute_and_save_forecasts_sync",
    "configure_analytics_beat_schedule",
    "forecast_weighted_moving_average_series",
    "get_manager_dashboard",
]
