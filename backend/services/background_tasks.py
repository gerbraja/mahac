import asyncio
import calendar
from datetime import datetime, timedelta
import os
from typing import Any, Dict, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.mlm.services.closing_service import ClosingAlreadyExecutedError
from backend.services.exchange_rate_service import ExchangeRateService, MARKET_TRM_KEY
from backend.utils.timezone import now_bogota


async def run_sync_trm_job(
    db: Session,
    *,
    force: bool = False,
    custom_trm: Optional[float] = None,
    updated_by_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Synchronize market TRM and recalculate Product.price_usd from price_local."""
    import httpx
    from sqlalchemy import Numeric, cast, func
    from backend.database.models.product import Product as ProductModel

    trm_value: Optional[float] = None
    source = "auto_sync"

    if custom_trm is not None:
        if float(custom_trm) <= 0:
            raise ValueError("La TRM debe ser mayor a 0")
        trm_value = float(custom_trm)
        source = "manual"
    else:
        if not force:
            last_updated_product = (
                db.query(ProductModel).order_by(ProductModel.updated_at.desc()).first()
            )
            if last_updated_product and last_updated_product.updated_at:
                threshold = datetime.utcnow() - timedelta(hours=47)
                if last_updated_product.updated_at > threshold:
                    return {
                        "status": "skipped",
                        "reason": "updated_recently",
                        "last_updated_at": last_updated_product.updated_at.isoformat(),
                    }

        async with httpx.AsyncClient() as client:
            resp = await client.get("https://open.er-api.com/v6/latest/USD", timeout=10)
            if resp.status_code == 200:
                rates = resp.json().get("rates", {})
                cop_rate = rates.get("COP")
                if cop_rate:
                    trm_value = float(cop_rate)

        if trm_value is None:
            return {"status": "error", "reason": "trm_api_unavailable"}

    updated_count = (
        db.query(ProductModel)
        .filter(ProductModel.price_local > 0)
        .update(
            {
                ProductModel.price_usd: func.round(
                    cast(ProductModel.price_local / trm_value, Numeric), 2
                ),
                ProductModel.updated_at: datetime.utcnow(),
            },
            synchronize_session=False,
        )
    )
    ExchangeRateService.set_rate(
        db,
        MARKET_TRM_KEY,
        trm_value,
        source=source,
        updated_by_user_id=updated_by_user_id,
        commit=False,
    )
    db.commit()
    return {
        "status": "completed",
        "trm": trm_value,
        "source": source,
        "updated_products": updated_count,
    }


def run_sync_allied_commerces_job(db: Session) -> Dict[str, Any]:
    """Synchronize active merchants into allied_commerces for Google Maps radar."""
    from backend.routers.allied_commerce import sync_merchants_to_allied_commerces

    res = sync_merchants_to_allied_commerces(db)
    return {"status": "completed", **(res or {})}


def run_monthly_fiscal_closing_job(
    db: Session,
    *,
    year: Optional[int] = None,
    month: Optional[int] = None,
    emit_siigo: bool = True,
    force: bool = False,
) -> Dict[str, Any]:
    """Execute monthly fiscal closing idempotently via MonthlyClosingRun."""
    from backend.database.models.monthly_closing_run import MonthlyClosingRun
    from backend.services.fiscal_closing_service import execute_monthly_fiscal_closing

    now_co = now_bogota()
    if year is None and month is None:
        target_year, target_month = now_co.year, now_co.month
        if not force:
            last_day_of_month = calendar.monthrange(target_year, target_month)[1]
            if now_co.day != last_day_of_month:
                return {
                    "status": "skipped",
                    "reason": "not_last_day_of_month",
                    "bogota_date": now_co.strftime("%Y-%m-%d"),
                }
    else:
        target_year = year if year is not None else now_co.year
        target_month = month if month is not None else now_co.month
        if not (1 <= target_month <= 12):
            raise ValueError(f"Mes inválido '{target_month}'. Debe estar entre 1 y 12.")

    period_str = f"{target_year:04d}-{target_month:02d}"
    closing_type = "fiscal_monthly_closing"

    existing = (
        db.query(MonthlyClosingRun)
        .filter(
            MonthlyClosingRun.closing_type == closing_type,
            MonthlyClosingRun.period == period_str,
        )
        .first()
    )
    if existing and not force:
        raise ClosingAlreadyExecutedError(
            f"El cierre fiscal mensual del periodo {period_str} ya fue ejecutado."
        )

    if existing and force:
        closing_run = existing
        closing_run.status = "running"
    else:
        closing_run = MonthlyClosingRun(
            closing_type=closing_type,
            period=period_str,
            status="running",
            processed_count=0,
            total_distributed_usd=0.0,
            executed_at=datetime.utcnow(),
        )
        db.add(closing_run)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise ClosingAlreadyExecutedError(
                f"El cierre fiscal mensual del periodo {period_str} ya fue ejecutado."
            )

    res = execute_monthly_fiscal_closing(db, target_year, target_month, emit_siigo=emit_siigo)
    closing_run.status = "completed"
    closing_run.processed_count = len(res.get("records", []))
    closing_run.executed_at = datetime.utcnow()
    db.commit()

    return {
        "status": "completed",
        "period": period_str,
        **res,
    }


async def auto_sync_trm_task():
    await asyncio.sleep(5)
    from backend.database.connection import SessionLocal

    print("[TRM-AUTO-SYNC] Ejecutando verificación de TRM en inicio...", flush=True)
    db = SessionLocal()
    try:
        res = await run_sync_trm_job(db)
        print(f"[TRM-AUTO-SYNC] Resultado: {res}", flush=True)
    except Exception as e:
        db.rollback()
        print(f"[TRM-AUTO-SYNC] Error durante la sincronización: {e}", flush=True)
    finally:
        db.close()


def _run_sync_allied_commerces():
    from backend.database.connection import SessionLocal

    db = SessionLocal()
    try:
        return run_sync_allied_commerces_job(db)
    finally:
        db.close()


async def auto_sync_allied_commerces_task():
    """Optional legacy loop (disabled by default when Cloud Scheduler is used)."""
    await asyncio.sleep(10)

    while True:
        try:
            print(
                "[MAP-AUTO-SYNC] Ejecutando sincronización de Comercios Aliados para el Mapa...",
                flush=True,
            )
            res = await asyncio.to_thread(_run_sync_allied_commerces)
            print(
                f"[MAP-AUTO-SYNC] Sincronización exitosa: {res.get('synced', 0)} comercios procesados.",
                flush=True,
            )
        except Exception as e:
            print(f"[MAP-AUTO-SYNC] Error durante la sincronización: {e}", flush=True)

        await asyncio.sleep(6 * 3600)


def _run_monthly_fiscal_closing(year: int, month: int):
    from backend.database.connection import SessionLocal

    db = SessionLocal()
    try:
        return run_monthly_fiscal_closing_job(db, year=year, month=month, emit_siigo=True)
    finally:
        db.close()


async def auto_monthly_fiscal_closing_task():
    """Optional legacy loop (disabled by default when Cloud Scheduler is used)."""
    await asyncio.sleep(15)
    while True:
        try:
            now_co = now_bogota()
            last_day_of_month = calendar.monthrange(now_co.year, now_co.month)[1]
            if now_co.day == last_day_of_month and now_co.hour >= 23:
                print(
                    f"[FISCAL-CLOSING-CRON] Ejecutando Cierre Fiscal Mensual automático {now_co.year}-{now_co.month:02d} (23:00h CO)...",
                    flush=True,
                )
                try:
                    res = await asyncio.to_thread(
                        _run_monthly_fiscal_closing, now_co.year, now_co.month
                    )
                    print(
                        f"[FISCAL-CLOSING-CRON] Completado: {res.get('message')}",
                        flush=True,
                    )
                except ClosingAlreadyExecutedError:
                    pass
                except Exception as inner_e:
                    print(f"[FISCAL-CLOSING-CRON] Error: {inner_e}", flush=True)
        except Exception as e:
            print(f"[FISCAL-CLOSING-CRON] Error en ciclo: {e}", flush=True)

        await asyncio.sleep(20 * 60)


def start_background_tasks() -> list[asyncio.Task]:
    """Start in-memory cron tasks only when ENABLE_IN_MEMORY_CRONS=true (Cloud Scheduler is default)."""
    if os.getenv("ENABLE_IN_MEMORY_CRONS", "false").strip().lower() != "true":
        return []
    return [
        asyncio.create_task(auto_sync_trm_task()),
        asyncio.create_task(auto_sync_allied_commerces_task()),
        asyncio.create_task(auto_monthly_fiscal_closing_task()),
    ]


async def stop_background_tasks(tasks: list[asyncio.Task]) -> None:
    """Cancel background tasks cleanly on FastAPI lifespan shutdown."""
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
