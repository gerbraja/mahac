import asyncio
import calendar
from datetime import datetime, timedelta

from backend.services.exchange_rate_service import ExchangeRateService, MARKET_TRM_KEY
from backend.utils.timezone import now_bogota


async def auto_sync_trm_task():
    # Wait 5 seconds so app startup completes cleanly first
    await asyncio.sleep(5)

    from sqlalchemy import Numeric, cast, func
    import httpx
    from backend.database.connection import SessionLocal
    from backend.database.models.product import Product as ProductModel

    print("[TRM-AUTO-SYNC] Ejecutando verificación de TRM en inicio...", flush=True)
    db = SessionLocal()
    try:
        last_updated_product = (
            db.query(ProductModel).order_by(ProductModel.updated_at.desc()).first()
        )
        if last_updated_product and last_updated_product.updated_at:
            threshold = datetime.utcnow() - timedelta(hours=47)
            if last_updated_product.updated_at > threshold:
                print(
                    f"[TRM-AUTO-SYNC] Omitido. Precios actualizados hace menos de 48 horas ({last_updated_product.updated_at})",
                    flush=True,
                )
                return

        print(
            "[TRM-AUTO-SYNC] Más de 48 horas desde la última sincronización. Obteniendo TRM...",
            flush=True,
        )

        trm_value = None
        async with httpx.AsyncClient() as client:
            resp = await client.get("https://open.er-api.com/v6/latest/USD", timeout=10)
            if resp.status_code == 200:
                rates = resp.json().get("rates", {})
                cop_rate = rates.get("COP")
                if cop_rate:
                    trm_value = float(cop_rate)

        if trm_value:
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
                source="auto_sync",
                commit=False,
            )
            db.commit()
            print(
                f"[TRM-AUTO-SYNC] Éxito. {updated_count} productos actualizados con TRM {trm_value}",
                flush=True,
            )
        else:
            print("[TRM-AUTO-SYNC] No se pudo obtener la TRM de la API pública", flush=True)
    except Exception as e:
        db.rollback()
        print(f"[TRM-AUTO-SYNC] Error durante la sincronización: {e}", flush=True)
    finally:
        db.close()


def _run_sync_allied_commerces():
    from backend.database.connection import SessionLocal
    from backend.routers.allied_commerce import sync_merchants_to_allied_commerces

    db = SessionLocal()
    try:
        return sync_merchants_to_allied_commerces(db)
    finally:
        db.close()


async def auto_sync_allied_commerces_task():
    """
    Background worker that runs every 6 hours to synchronize active merchants
    into allied_commerces so they appear on Google Maps.
    """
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
    from backend.services.fiscal_closing_service import execute_monthly_fiscal_closing

    db = SessionLocal()
    try:
        return execute_monthly_fiscal_closing(db, year, month, emit_siigo=True)
    finally:
        db.close()


async def auto_monthly_fiscal_closing_task():
    """
    Ejecuta automáticamente el Cierre Fiscal Mensual el último día de cada mes
    a las 23:00 horas (Hora Colombia UTC-5).
    """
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
                except Exception as inner_e:
                    print(f"[FISCAL-CLOSING-CRON] Error: {inner_e}", flush=True)
        except Exception as e:
            print(f"[FISCAL-CLOSING-CRON] Error en ciclo: {e}", flush=True)

        await asyncio.sleep(20 * 60)


def start_background_tasks() -> list[asyncio.Task]:
    """Start application background workers on FastAPI lifespan startup."""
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
