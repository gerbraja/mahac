from typing import Optional
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
from pydantic import BaseModel
from backend.database.connection import get_db
from backend.database.models.user import User
from backend.database.models.order import Order
from backend.database.models.product import Product
from backend.database.models.supplier import Supplier
from backend.database.models.operating_expense import OperatingExpense
from backend.routers.admin_modules.deps import get_current_admin_user, _get_period_range
from backend.services.exchange_rate_service import ExchangeRateService
from backend.utils.timezone import bogota_datetime_to_utc_naive, now_bogota
from backend.utils.timezone import utc_now

router = APIRouter()


@router.get("/reports/dashboard-stats-legacy")
def get_reports_dashboard_stats_legacy(db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    now = utc_now()
    start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start_of_last_month = start_of_month - relativedelta(months=1)
    
    paid_statuses = ["pagado", "paid", "shipped", "delivered"]
    
    # 1. Gross Sales (All Time & This Month)
    gross_sales = db.query(func.sum(Order.total_cop)).filter(Order.status.in_(paid_statuses)).scalar() or 0.0
    
    sales_this_month = db.query(func.sum(Order.total_cop)).filter(
        Order.status.in_(paid_statuses),
        Order.created_at >= start_of_month
    ).scalar() or 0.0
    
    sales_last_month = db.query(func.sum(Order.total_cop)).filter(
        Order.status.in_(paid_statuses),
        Order.created_at >= start_of_last_month,
        Order.created_at < start_of_month
    ).scalar() or 0.0
    
    sales_growth = 0
    if sales_last_month > 0:
        sales_growth = ((sales_this_month - sales_last_month) / sales_last_month) * 100
    elif sales_this_month > 0:
        sales_growth = 100
        
    # 2. Commissions (From User.total_earnings in USD -> COP)
    total_commissions_usd = db.query(func.sum(User.total_earnings)).scalar() or 0.0
    commissions_cop = float(total_commissions_usd) * ExchangeRateService.get_internal_rate(db)
    
    payout_ratio = 0
    if gross_sales > 0:
        payout_ratio = (commissions_cop / gross_sales) * 100
        
    profit = gross_sales - commissions_cop
    
    # 3. New Users
    new_users = db.query(func.count(User.id)).filter(User.created_at >= start_of_month).scalar() or 0
    
    # 4. Active Packages
    active_packages = db.query(func.count(User.id)).filter(User.package_level > 0).scalar() or 0
    
    # 5. Pending Orders
    from backend.database.models.order_item import OrderItem
    pending_orders = db.query(func.count(OrderItem.id)).join(Order, OrderItem.order_id == Order.id).filter(
        OrderItem.is_ordered_from_supplier == False,
        Order.status.in_(paid_statuses)
    ).scalar() or 0
    
    return {
        "gross_sales": gross_sales,
        "sales_growth": round(sales_growth, 1),
        "commissions": commissions_cop,
        "payout_ratio": round(payout_ratio, 1),
        "profit": profit,
        "new_users": new_users,
        "active_packages": active_packages,
        "pending_orders": pending_orders
    }


@router.get("/reports/dashboard-stats")
def get_reports_dashboard_stats(period: str = "30d", country: str = None, db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    """KPIs principales para la página de Reportes."""
    from backend.database.models.unilevel import UnilevelCommission
    from backend.database.models.binary import BinaryCommission
    from backend.database.models.sponsorship import SponsorshipCommission

    paid_statuses = ["pagado", "paid", "shipped", "delivered", "completado", "reservado", "en_preparacion"]
    start_dt, end_dt = _get_period_range(period)

    # Gross sales in selected period
    q_gross = db.query(func.sum(Order.total_cop)).filter(
        Order.status.in_(paid_statuses),
        Order.created_at >= start_dt,
        Order.created_at <= end_dt
    )
    if country and country != "Todos":
        q_gross = q_gross.join(User, Order.user_id == User.id).filter(func.trim(User.country) == country.strip())
    gross_sales = q_gross.scalar() or 0.0

    # Growth vs previous equivalent period
    from datetime import timedelta
    period_length = end_dt - start_dt
    prev_start = start_dt - period_length
    q_gross_prev = db.query(func.sum(Order.total_cop)).filter(
        Order.status.in_(paid_statuses),
        Order.created_at >= prev_start,
        Order.created_at < start_dt
    )
    if country and country != "Todos":
        q_gross_prev = q_gross_prev.join(User, Order.user_id == User.id).filter(func.trim(User.country) == country.strip())
    gross_prev = q_gross_prev.scalar() or 0.0

    sales_growth = 0
    if gross_prev > 0:
        sales_growth = round(((float(gross_sales) - float(gross_prev)) / float(gross_prev)) * 100, 1)

    # Total commissions in period (USD -> COP)
    q_uni = db.query(func.sum(UnilevelCommission.commission_amount)).filter(UnilevelCommission.created_at >= start_dt, UnilevelCommission.created_at <= end_dt)
    q_bn  = db.query(func.sum(BinaryCommission.commission_amount)).filter(BinaryCommission.created_at >= start_dt, BinaryCommission.created_at <= end_dt)
    q_spo = db.query(func.sum(SponsorshipCommission.commission_amount)).filter(SponsorshipCommission.created_at >= start_dt, SponsorshipCommission.created_at <= end_dt)

    if country and country != "Todos":
        q_uni = q_uni.join(User, UnilevelCommission.user_id == User.id).filter(func.trim(User.country) == country.strip())
        q_bn = q_bn.join(User, BinaryCommission.user_id == User.id).filter(func.trim(User.country) == country.strip())
        q_spo = q_spo.join(User, SponsorshipCommission.sponsor_id == User.id).filter(func.trim(User.country) == country.strip())

    uni = q_uni.scalar() or 0.0
    bn  = q_bn.scalar() or 0.0
    spo = q_spo.scalar() or 0.0

    total_commissions_usd = float(uni) + float(bn) + float(spo)
    total_commissions_cop = total_commissions_usd * ExchangeRateService.get_internal_rate(db)

    payout_ratio = 0
    if gross_sales > 0:
        payout_ratio = round((total_commissions_cop / float(gross_sales)) * 100, 1)

    net_profit = float(gross_sales) - total_commissions_cop

    # New users in period
    q_new_users = db.query(User).filter(User.created_at >= start_dt, User.created_at <= end_dt)
    if country and country != "Todos":
        q_new_users = q_new_users.filter(func.trim(User.country) == country.strip())
    new_users = q_new_users.count()

    # Active packages (always total - not period-dependent)
    q_active = db.query(User).filter(User.status == "active")
    if country and country != "Todos":
        q_active = q_active.filter(func.trim(User.country) == country.strip())
    active_packages = q_active.count()

    # Pending supplier orders
    pending_orders = 0

    return {
        "gross_sales": float(gross_sales),
        "sales_growth": sales_growth,
        "commissions": total_commissions_cop,
        "payout_ratio": payout_ratio,
        "profit": net_profit,
        "new_users": new_users,
        "active_packages": active_packages,
        "pending_orders": pending_orders
    }


@router.get("/reports/income-vs-commissions")
def get_income_vs_commissions(period: str = "30d", country: str = None, db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    """Ventas vs comisiones por mes, adaptado al periodo seleccionado."""
    
    from backend.database.models.unilevel import UnilevelCommission
    from backend.database.models.binary import BinaryCommission
    from backend.database.models.sponsorship import SponsorshipCommission

    paid_statuses = ["pagado", "paid", "shipped", "delivered", "completado", "reservado", "en_preparacion"]
    now_co = now_bogota()
    now_utc = utc_now()
    exchange_rate = ExchangeRateService.get_internal_rate(db)
    results = []

    for i in range(6):
        cur_month = now_co.replace(day=1) - relativedelta(months=i)
        month_start = bogota_datetime_to_utc_naive(cur_month.year, cur_month.month, 1, 0, 0, 0)
        if i == 0:
            month_end = now_utc
        else:
            next_month = cur_month + relativedelta(months=1)
            month_end = bogota_datetime_to_utc_naive(next_month.year, next_month.month, 1, 0, 0, 0)

        q_ventas = db.query(func.sum(Order.total_cop)).filter(Order.status.in_(paid_statuses), Order.created_at >= month_start, Order.created_at < month_end)
        q_uni = db.query(func.sum(UnilevelCommission.commission_amount)).filter(UnilevelCommission.created_at >= month_start, UnilevelCommission.created_at < month_end)
        q_bn = db.query(func.sum(BinaryCommission.commission_amount)).filter(BinaryCommission.created_at >= month_start, BinaryCommission.created_at < month_end)
        q_spo = db.query(func.sum(SponsorshipCommission.commission_amount)).filter(SponsorshipCommission.created_at >= month_start, SponsorshipCommission.created_at < month_end)

        if country and country != "Todos":
            q_ventas = q_ventas.join(User, Order.user_id == User.id).filter(func.trim(User.country) == country.strip())
            q_uni = q_uni.join(User, UnilevelCommission.user_id == User.id).filter(func.trim(User.country) == country.strip())
            q_bn = q_bn.join(User, BinaryCommission.user_id == User.id).filter(func.trim(User.country) == country.strip())
            q_spo = q_spo.join(User, SponsorshipCommission.sponsor_id == User.id).filter(func.trim(User.country) == country.strip())

        ventas = q_ventas.scalar() or 0.0
        uni = q_uni.scalar() or 0.0
        bn = q_bn.scalar() or 0.0
        spo = q_spo.scalar() or 0.0
        comisiones = (float(uni) + float(bn) + float(spo)) * exchange_rate

        results.append({
            "name": cur_month.strftime("%b %Y"),
            "ventas": float(ventas),
            "comisiones": comisiones
        })

    return results


@router.get("/reports/active-packages")
def get_active_packages(country: str = None, db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    """Distribución de usuarios activos por nivel de paquete."""
    package_names = {1: "FDI 1", 2: "FDI 2", 3: "FDI 3", 4: "FDI 4", 5: "FDI 5"}
    query = db.query(User.package_level, func.count(User.id)).filter(
        User.status == "active",
        User.package_level != None
    )
    if country and country != "Todos":
        query = query.filter(func.trim(User.country) == country.strip())
        
    rows = query.group_by(User.package_level).all()

    return [
        {"name": package_names.get(lvl, f"Nivel {lvl}"), "value": cnt}
        for lvl, cnt in rows if lvl
    ]


@router.get("/reports/top-products")
def get_top_products(period: str = "30d", country: str = None, db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    """Top 5 productos más vendidos por unidades en el período."""
    from backend.database.models.order_item import OrderItem
    paid_statuses = ["pagado", "paid", "shipped", "delivered", "completado", "reservado", "en_preparacion"]
    start_dt, end_dt = _get_period_range(period)

    q_rows = db.query(
        OrderItem.product_name,
        func.sum(OrderItem.quantity).label("total_vendido")
    ).join(Order, OrderItem.order_id == Order.id).filter(
        Order.status.in_(paid_statuses),
        Order.created_at >= start_dt,
        Order.created_at <= end_dt
    )

    if country and country != "Todos":
        q_rows = q_rows.join(User, Order.user_id == User.id).filter(func.trim(User.country) == country.strip())

    rows = q_rows.group_by(OrderItem.product_name).order_by(
        func.sum(OrderItem.quantity).desc()
    ).limit(5).all()

    return [{"name": name, "ventas": int(total or 0)} for name, total in rows]


@router.get("/reports/network-growth")
def get_network_growth(period: str = "30d", country: str = None, db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    """Crecimiento de red: nuevos registros y pagos binarios por mes."""
    
    from backend.database.models.binary import BinaryCommission

    now = utc_now()
    monthly = []

    for i in range(6):
        month_start = (now.replace(day=1) - timedelta(days=i * 30)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if i == 0:
            month_end = now
        else:
            month_end = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)

        q_nuevos = db.query(User).filter(User.created_at >= month_start, User.created_at < month_end)
        if country and country != "Todos":
            q_nuevos = q_nuevos.filter(func.trim(User.country) == country.strip())
        nuevos = q_nuevos.count()

        q_pagos = db.query(BinaryCommission).filter(BinaryCommission.created_at >= month_start, BinaryCommission.created_at < month_end)
        if country and country != "Todos":
            q_pagos = q_pagos.join(User, BinaryCommission.user_id == User.id).filter(func.trim(User.country) == country.strip())
        pagos_binarios = q_pagos.count()

        monthly.append({
            "name": month_start.strftime("%b %Y"),
            "unilevel": nuevos,
            "binaria": pagos_binarios
        })

    return {"networkGrowth": monthly}


@router.get("/reports/country-stats")
def get_country_stats(country: str = "Todos", db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    paid_statuses = ["pagado", "paid", "shipped", "delivered", "completado", "reservado", "en_preparacion"]
    
    # Base queries
    q_users = db.query(User)
    q_suppliers = db.query(Supplier)
    q_products = db.query(Product).filter(Product.active == True)
    
    if country and country != "Todos":
        q_suppliers = q_suppliers.filter(func.trim(Supplier.country) == country.strip())
        q_products = q_products.filter(Product.available_countries.ilike(f'%"{country}"%'))

    # Revenue: sum over paid orders. If filtering by country, join User.
    q_revenue = db.query(func.sum(Order.total_cop)).filter(Order.status.in_(paid_statuses))
    if country and country != "Todos":
        q_revenue = q_revenue.join(User, Order.user_id == User.id).filter(func.trim(User.country) == country.strip())
    
    from backend.database.models.unilevel import UnilevelCommission
    from backend.database.models.binary import BinaryCommission
    from backend.database.models.sponsorship import SponsorshipCommission
    from backend.database.models.withdrawal import WithdrawalRequest

    # Commissions paid (in USD, converted to COP)
    q_unilevel = db.query(func.sum(UnilevelCommission.commission_amount))
    q_binary = db.query(func.sum(BinaryCommission.commission_amount))
    q_sponsorship = db.query(func.sum(SponsorshipCommission.commission_amount))
    
    if country and country != "Todos":
        q_users = q_users.filter(func.trim(User.country) == country.strip())
        q_unilevel = q_unilevel.join(User, UnilevelCommission.user_id == User.id).filter(func.trim(User.country) == country.strip())
        q_binary = q_binary.join(User, BinaryCommission.user_id == User.id).filter(func.trim(User.country) == country.strip())
        q_sponsorship = q_sponsorship.join(User, SponsorshipCommission.sponsor_id == User.id).filter(func.trim(User.country) == country.strip())

    # Unpaid Comissions (WithdrawalRequests pending)
    q_withdrawals = db.query(func.sum(WithdrawalRequest.amount)).filter(WithdrawalRequest.status == "pending")
    if country and country != "Todos":
        q_withdrawals = q_withdrawals.join(User, WithdrawalRequest.user_id == User.id).filter(func.trim(User.country) == country.strip())

    total_users = q_users.count()
    total_companies = q_suppliers.count()
    total_products = q_products.count()
    
    total_revenue = q_revenue.scalar() or 0.0
    
    uni_c = q_unilevel.scalar() or 0.0
    bin_c = q_binary.scalar() or 0.0
    spo_c = q_sponsorship.scalar() or 0.0
    exchange_rate = ExchangeRateService.get_internal_rate(db)
    total_paid_commusd = float(uni_c) + float(bin_c) + float(spo_c)
    total_paid_commcop = total_paid_commusd * exchange_rate
    
    # Unpaid (in USD)
    unpaid_usd = q_withdrawals.scalar() or 0.0
    unpaid_cop = float(unpaid_usd) * exchange_rate

    return {
        "metrics": {
            "totalUsers": total_users,
            "totalCompanies": total_companies,
            "totalProducts": total_products,
            "totalRevenue": total_revenue,
            "paidCommissions": total_paid_commcop,
            "unpaidCommissions": unpaid_cop
        }
    }


@router.get("/reports/country-ranking")
def get_country_ranking(db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    paid_statuses = ["pagado", "paid", "shipped", "delivered", "completado", "reservado", "en_preparacion"]
    
    # Group users by country (trimmed) to get affiliate count
    user_counts = db.query(func.trim(User.country).label("country"), func.count(User.id).label("afiliados")).group_by(func.trim(User.country)).all()
    
    # Group revenue by country
    revenue_sums = db.query(
        func.trim(User.country).label("country"), 
        func.sum(Order.total_cop).label("ingresos")
    ).join(Order, Order.user_id == User.id).filter(
        Order.status.in_(paid_statuses)
    ).group_by(func.trim(User.country)).all()
    
    # Merge data
    country_data = {}
    for c, count in user_counts:
        c_name = c or 'Sin definir'
        country_data[c_name] = {"name": c_name, "afiliados": count, "ingresos": 0}
        
    for c, rev in revenue_sums:
        c_name = c or 'Sin definir'
        if c_name not in country_data:
            country_data[c_name] = {"name": c_name, "afiliados": 0, "ingresos": 0}
        country_data[c_name]["ingresos"] = rev or 0
        
    # Sort by ingresos desc, take top 5
    ranked = sorted(country_data.values(), key=lambda x: x["ingresos"], reverse=True)[:5]
    return ranked


@router.get("/reports/income-local-vs-intl")
def get_income_local_vs_intl(db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    paid_statuses = ["pagado", "paid", "shipped", "delivered", "completado", "reservado", "en_preparacion"]
    
    total_colombia = db.query(func.sum(Order.total_cop)).join(User, Order.user_id == User.id).filter(
        Order.status.in_(paid_statuses),
        func.trim(User.country) == "Colombia"
    ).scalar() or 0.0
    
    total_intl = db.query(func.sum(Order.total_cop)).join(User, Order.user_id == User.id).filter(
        Order.status.in_(paid_statuses),
        func.trim(User.country) != "Colombia"
    ).scalar() or 0.0
    
    total_all = float(total_colombia) + float(total_intl)
    
    if total_all == 0:
        return [
            {"name": "Colombia", "value": 0},
            {"name": "Internacional", "value": 0}
        ]
        
    pct_colombia = (float(total_colombia) / total_all) * 100
    pct_intl = (float(total_intl) / total_all) * 100
    
    return [
        {"name": "Colombia", "value": pct_colombia},
        {"name": "Internacional", "value": pct_intl}
    ]


@router.get("/reports/taxes")
def get_taxes(db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    """
    Returns tax obligations grouped by the purchaser's country.
    Temporary generic tax map according to Phase 1 setup.
    """
    paid_statuses = ["pagado", "paid", "shipped", "delivered", "completado", "en_preparacion"]
    
    orders = db.query(Order).filter(Order.status.in_(paid_statuses)).all()

    country_sales = {}
    country_iva = {}

    for ord in orders:
        c_name = "Colombia"
        if ord.user and ord.user.country:
            c_name = ord.user.country.strip()
        
        country_sales[c_name] = country_sales.get(c_name, 0.0) + (ord.total_cop or 0.0)

        ord_iva = 0.0
        for item in ord.items:
            prod = item.product
            rate = getattr(prod, 'tax_rate', 0.0) or 0.0
            if rate > 0:
                rate_dec = rate / 100.0 if rate > 1.0 else rate
                ord_iva += (item.subtotal_cop or 0.0) * (rate_dec / (1.0 + rate_dec))
        country_iva[c_name] = country_iva.get(c_name, 0.0) + ord_iva

    results = []
    for idx, (c_name, ventas_val) in enumerate(country_sales.items()):
        iva_pagar = round(country_iva.get(c_name, 0.0), 2)
        estado = "Pendiente" if iva_pagar > 0 else "Al Día (Sin IVA generado)"
        
        results.append({
            "id": idx + 1,
            "pais": c_name,
            "ventas": ventas_val,
            "tasaIva": "Según Catálogo (0% - 19%)",
            "ivaPagar": iva_pagar,
            "reteFuente": "0%",
            "retencionPagar": 0.0,
            "estado": estado
        })
        
    return results


@router.get("/reports/withholdings")
def get_withholding_taxes_report(
    year: Optional[int] = None,
    month: Optional[int] = None,
    country: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Returns detailed and consolidated withholding tax reports (ReteFuente 6% + ReteICA)
    generated when users transfer commissions from Caja Fuerte to Banco.
    Provides exact data for monthly DIAN filing (Formulario 350) and municipal tax payments.
    """
    from backend.database.models.withholding import WithholdingRecord
    from backend.database.models.compliance_record import ComplianceRecord
    from sqlalchemy import extract

    USD_COP_RATE = ExchangeRateService.get_internal_rate(db)
    current_year = now_bogota().year
    selected_year = year or current_year

    query = db.query(
        WithholdingRecord,
        User.name.label('user_name'),
        User.email.label('user_email'),
        User.document_id.label('user_doc'),
        User.phone.label('user_phone'),
        ComplianceRecord
    ).join(User, User.id == WithholdingRecord.user_id)\
     .outerjoin(ComplianceRecord, ComplianceRecord.user_id == User.id)

    if selected_year:
        query = query.filter(
            (WithholdingRecord.fiscal_year == selected_year) | 
            (extract('year', WithholdingRecord.created_at) == selected_year)
        )

    if month and 1 <= month <= 12:
        query = query.filter(extract('month', WithholdingRecord.created_at) == month)

    if country and country != 'Todos':
        query = query.filter(WithholdingRecord.country.ilike(f"%{country}%"))

    raw_records = query.order_by(WithholdingRecord.created_at.desc()).all()

    total_gross_usd = 0.0
    total_retefuente_usd = 0.0
    total_reteica_usd = 0.0
    total_withheld_usd = 0.0
    total_net_usd = 0.0

    records_list = []
    month_sums = {m: {"gross_usd": 0.0, "retefuente_usd": 0.0, "reteica_usd": 0.0, "count": 0} for m in range(1, 13)}

    for item in raw_records:
        rec = item.WithholdingRecord
        kyc = item.ComplianceRecord

        g_usd = float(rec.gross_amount or 0.0)
        rf_usd = float(rec.retefuente_amount or 0.0)
        ri_usd = float(rec.reteica_amount or 0.0)
        tw_usd = float(rec.total_withheld or (rf_usd + ri_usd))
        net_usd = float(rec.net_amount or (g_usd - tw_usd))

        total_gross_usd += g_usd
        total_retefuente_usd += rf_usd
        total_reteica_usd += ri_usd
        total_withheld_usd += tw_usd
        total_net_usd += net_usd

        rec_month = rec.created_at.month if rec.created_at else 1
        if 1 <= rec_month <= 12:
            month_sums[rec_month]["gross_usd"] += g_usd
            month_sums[rec_month]["retefuente_usd"] += rf_usd
            month_sums[rec_month]["reteica_usd"] += ri_usd
            month_sums[rec_month]["count"] += 1

        beneficiary_name = (kyc.input_full_name_cedula if kyc and kyc.input_full_name_cedula else None) or item.user_name or f"Usuario #{rec.user_id}"
        beneficiary_doc = (kyc.rut_nit if kyc and kyc.rut_nit else None) or (kyc.input_document_id_rut if kyc and kyc.input_document_id_rut else None) or item.user_doc or "Sin Doc"

        records_list.append({
            "id": rec.id,
            "created_at": rec.created_at.isoformat() if rec.created_at else None,
            "user_id": rec.user_id,
            "user_name": beneficiary_name,
            "user_email": item.user_email,
            "user_doc": beneficiary_doc,
            "user_phone": item.user_phone,
            "country": rec.country or "Colombia",
            "city": rec.city or (kyc.input_municipio_name if kyc else None) or "Bogotá",
            "release_type": rec.release_type or "vault_to_bank",
            "gross_usd": g_usd,
            "gross_cop": round(g_usd * USD_COP_RATE, 2),
            "retefuente_pct": rec.retefuente_pct or 6.0,
            "retefuente_usd": rf_usd,
            "retefuente_cop": round(rf_usd * USD_COP_RATE, 2),
            "reteica_pct": rec.reteica_pct or 0.0,
            "reteica_usd": ri_usd,
            "reteica_cop": round(ri_usd * USD_COP_RATE, 2),
            "total_withheld_usd": tw_usd,
            "total_withheld_cop": round(tw_usd * USD_COP_RATE, 2),
            "net_usd": net_usd,
            "net_cop": round(net_usd * USD_COP_RATE, 2)
        })

    month_names = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]
    by_month = [
        {
            "month_num": m,
            "month_name": month_names[m - 1],
            "gross_cop": round(month_sums[m]["gross_usd"] * USD_COP_RATE, 2),
            "retefuente_cop": round(month_sums[m]["retefuente_usd"] * USD_COP_RATE, 2),
            "reteica_cop": round(month_sums[m]["reteica_usd"] * USD_COP_RATE, 2),
            "total_withheld_cop": round((month_sums[m]["retefuente_usd"] + month_sums[m]["reteica_usd"]) * USD_COP_RATE, 2),
            "count": month_sums[m]["count"]
        }
        for m in range(1, 13)
    ]

    return {
        "summary": {
            "selected_year": selected_year,
            "selected_month": month,
            "trm_rate": USD_COP_RATE,
            "total_gross_usd": round(total_gross_usd, 2),
            "total_gross_cop": round(total_gross_usd * USD_COP_RATE, 2),
            "total_retefuente_usd": round(total_retefuente_usd, 2),
            "total_retefuente_cop": round(total_retefuente_usd * USD_COP_RATE, 2),
            "total_reteica_usd": round(total_reteica_usd, 2),
            "total_reteica_cop": round(total_reteica_usd * USD_COP_RATE, 2),
            "total_withheld_usd": round(total_withheld_usd, 2),
            "total_withheld_cop": round(total_withheld_usd * USD_COP_RATE, 2),
            "total_net_usd": round(total_net_usd, 2),
            "total_net_cop": round(total_net_usd * USD_COP_RATE, 2),
            "records_count": len(records_list)
        },
        "by_month": by_month,
        "records": records_list
    }


@router.delete("/reports/withholdings/{record_id}")
def delete_withholding_record(
    record_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Delete a specific withholding record (e.g. for cleaning test records).
    User wallet balances are kept 100% untouched.
    """
    from backend.database.models.withholding import WithholdingRecord
    rec = db.query(WithholdingRecord).filter(WithholdingRecord.id == record_id).first()
    if not rec:
        raise HTTPException(status_code=404, detail="Registro de retención no encontrado")

    db.delete(rec)
    db.commit()
    return {"status": "success", "message": f"Registro #{record_id} eliminado exitosamente"}


@router.post("/reports/withholdings/clean-october-tests")
def clean_october_test_withholdings(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Deletes all October 2026 test withholding records so DIAN Form 350 reports start clean.
    Leaves user balances completely untouched.
    """
    from backend.database.models.withholding import WithholdingRecord
    from sqlalchemy import text

    deleted = db.execute(text("DELETE FROM withholding_records WHERE created_at < '2026-11-01 00:00:00';")).rowcount
    db.commit()
    return {
        "status": "success",
        "deleted_count": deleted,
        "message": f"Se eliminaron {deleted} registros de retención de prueba. Los saldos de usuarios no sufrieron cambios."
    }


@router.get("/reports/accounting")
def get_accounting_report(
    period: str = "30d",
    country: str = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Exposes consolidated accounting/financial P&L and Balance Sheet.
    """
    from backend.services.accounting_service import calculate_financial_statement
    
    # Check country_admin permissions
    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if not country or country not in admin_countries:
            country = admin_countries[0] if admin_countries else None
        
    return calculate_financial_statement(db, period=period, country=country)


@router.get("/reports/monthly-earnings")
def get_monthly_company_earnings_report(
    country: str = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Exposes cumulative month-by-month company earnings breakdown (manufacturer costs, withholdings,
    compensation plans, matrices, travel pools, and net company profit).
    """
    from backend.services.accounting_service import calculate_monthly_company_earnings

    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if not country or country not in admin_countries:
            country = admin_countries[0] if admin_countries else None

    return calculate_monthly_company_earnings(db, country=country)


class ExpenseCreate(BaseModel):
    concept: str
    amount: float
    category: str
    notes: Optional[str] = None
    country: Optional[str] = None


@router.post("/expenses")
def create_operating_expense(
    data: ExpenseCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Register a new manual operating expense.
    """
    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if not data.country or data.country not in admin_countries:
            data.country = admin_countries[0] if admin_countries else None
        
    expense = OperatingExpense(
        concept=data.concept,
        amount=data.amount,
        category=data.category,
        notes=data.notes,
        country=data.country if data.country and data.country != "Todos" else None
    )
    db.add(expense)
    db.commit()
    db.refresh(expense)
    return {
        "message": "Gasto operativo registrado exitosamente",
        "expense": {
            "id": expense.id,
            "concept": expense.concept,
            "amount": expense.amount,
            "category": expense.category,
            "country": expense.country,
            "created_at": expense.created_at
        }
    }


@router.get("/expenses")
def get_operating_expenses(
    period: str = "30d",
    country: str = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Get manual operating expenses for the selected period.
    """
    from backend.services.accounting_service import get_period_dates
    start_dt, end_dt = get_period_dates(period)
    
    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if not country or country not in admin_countries:
            country = admin_countries[0] if admin_countries else None
        
    query = db.query(OperatingExpense).filter(
        OperatingExpense.created_at >= start_dt,
        OperatingExpense.created_at <= end_dt
    )
    
    if country and country != "Todos":
        query = query.filter((OperatingExpense.country == country) | (OperatingExpense.country == None))
        
    expenses = query.order_by(OperatingExpense.created_at.desc()).all()
    return [{
        "id": e.id,
        "concept": e.concept,
        "amount": e.amount,
        "category": e.category,
        "notes": e.notes,
        "country": e.country or "Global",
        "created_at": e.created_at
    } for e in expenses]


@router.delete("/expenses/{expense_id}")
def delete_operating_expense(
    expense_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Delete/cancel a manual operating expense.
    """
    expense = db.query(OperatingExpense).filter(OperatingExpense.id == expense_id).first()
    if not expense:
        raise HTTPException(status_code=404, detail="Gasto no encontrado")
        
    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if expense.country not in admin_countries:
            raise HTTPException(status_code=403, detail="No tienes permisos para eliminar gastos de otros países")
        
    db.delete(expense)
    db.commit()
    return {"message": "Gasto operativo eliminado exitosamente"}


@router.get("/crm/clean-test-orders")
@router.post("/crm/clean-test-orders")
def clean_test_orders(
    db: Session = Depends(get_db)
):
    """
    Direct cleanup endpoint for test orders <= 11 and their items/transactions.
    Leaves user balances completely untouched.
    """
    from sqlalchemy import text
    try:
        reviews_cnt = db.execute(text("DELETE FROM product_reviews WHERE order_item_id IN (SELECT id FROM order_items WHERE order_id <= 11)")).rowcount
        items_cnt = db.execute(text("DELETE FROM order_items WHERE order_id <= 11")).rowcount
        tx_cnt = db.execute(text("DELETE FROM payment_transactions WHERE order_id <= 11")).rowcount
        orders_cnt = db.execute(text("DELETE FROM orders WHERE id <= 11")).rowcount
        withholding_cnt = db.execute(text("DELETE FROM withholding_records WHERE created_at < '2026-11-01 00:00:00'")).rowcount
        db.commit()
        return {
            "status": "success",
            "deleted_orders": orders_cnt,
            "deleted_reviews": reviews_cnt,
            "deleted_order_items": items_cnt,
            "deleted_payment_transactions": tx_cnt,
            "deleted_withholdings": withholding_cnt,
            "message": "Pedidos de prueba y retenciones eliminados exitosamente. Saldos intactos."
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/crm/data")
def get_crm_data(
    business: str = "all",
    country: Optional[str] = None,
    search: Optional[str] = None,
    status_filter: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Returns data for the 7 CRM Business Modules:
    1. E-Commerce (Ventas Productos)
    2. Merchants (Negocios Aliados)
    3. Mobility & Cargo (TEI Transporte)
    4. Logistics (Puntos de Entrega)
    5. Academy (Academia & Cursos)
    6. Real Estate & Auto (Fondo Inmobiliario)
    7. MLM Network (Afiliados & Liderazgo)
    """
    from backend.database.models.order import Order
    from backend.database.models.merchant import Merchant
    from backend.database.models.transport import Vehicle
    from backend.database.models.pickup_point import PickupPoint
    from backend.database.models.user import User

    # Country permission check
    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if not country or country not in admin_countries:
            country = admin_countries[0] if admin_countries else None

    apply_country = country and country != 'Todos'
    search_term = f"%{search.strip()}%" if search and search.strip() else None

    response = {}

    # -------------------------------------------------------------
    # 1. CRM E-COMMERCE (Ventas de Productos)
    # -------------------------------------------------------------
    if business in ["all", "ecommerce"]:
        order_q = db.query(Order, User).outerjoin(User, User.id == Order.user_id)
        if apply_country:
            order_q = order_q.filter(User.country == country)
        if search_term:
            order_q = order_q.filter(
                (User.name.ilike(search_term)) |
                (User.email.ilike(search_term)) |
                (User.phone.ilike(search_term)) |
                (Order.shipping_address.ilike(search_term)) |
                (Order.tracking_number.ilike(search_term))
            )
        if status_filter and status_filter != 'all':
            order_q = order_q.filter(Order.status == status_filter)

        total_orders = order_q.count()
        total_cop = db.query(func.sum(Order.total_cop)).scalar() or 0.0
        total_usd = db.query(func.sum(Order.total_usd)).scalar() or 0.0
        pending_shipping = order_q.filter(Order.status.in_(['reservado', 'pendiente_envio', 'en_preparacion'])).count()
        completed = order_q.filter(Order.status == 'completado').count()

        recent_orders = order_q.order_by(Order.created_at.desc()).limit(100).all()
        orders_list = []
        for o, u in recent_orders:
            orders_list.append({
                "id": o.id,
                "customer_name": u.name if u else "Cliente Invitado",
                "customer_email": u.email if u else "N/A",
                "customer_phone": u.phone if u else "N/A",
                "customer_country": u.country if u else "N/A",
                "total_cop": o.total_cop or 0.0,
                "total_usd": o.total_usd or 0.0,
                "status": o.status,
                "shipping_type": o.shipping_type,
                "shipping_address": o.shipping_address or "N/A",
                "tracking_number": o.tracking_number or "Sin Guía",
                "created_at": o.created_at.isoformat() if o.created_at else None
            })

        response["ecommerce"] = {
            "stats": {
                "total_orders": total_orders,
                "total_sales_cop": total_cop,
                "total_sales_usd": total_usd,
                "pending_shipping": pending_shipping,
                "completed_orders": completed
            },
            "records": orders_list
        }

    # -------------------------------------------------------------
    # 2. CRM NEGOCIOS ALIADOS (Comercios, Tiendas y Restaurantes)
    # -------------------------------------------------------------
    if business in ["all", "merchants"]:
        m_q = db.query(Merchant)
        if apply_country:
            m_q = m_q.filter(Merchant.country == country)
        if search_term:
            m_q = m_q.filter(
                (Merchant.name.ilike(search_term)) |
                (Merchant.email.ilike(search_term)) |
                (Merchant.phone.ilike(search_term)) |
                (Merchant.category.ilike(search_term)) |
                (Merchant.city.ilike(search_term))
            )
        if status_filter and status_filter != 'all':
            m_q = m_q.filter(Merchant.status == status_filter)

        total_m = m_q.count()
        pending_m = db.query(Merchant).filter(Merchant.status == 'pending').count()
        active_m = db.query(Merchant).filter(Merchant.status == 'active').count()
        inactive_m = db.query(Merchant).filter(Merchant.status == 'inactive').count()

        merchants = m_q.order_by(Merchant.created_at.desc()).limit(100).all()
        merchants_list = []
        for m in merchants:
            merchants_list.append({
                "id": m.id,
                "name": m.name,
                "document_id": m.document_id or "N/A",
                "category": m.category or "General",
                "contact_email": m.email or "N/A",
                "contact_phone": m.phone or "N/A",
                "city": m.city or "N/A",
                "country": m.country or "Colombia",
                "commission_margin": m.commission_margin or 0.0,
                "status": m.status.value if hasattr(m.status, 'value') else str(m.status),
                "is_virtual_store": bool(m.is_virtual_store),
                "created_at": m.created_at.isoformat() if m.created_at else None
            })

        response["merchants"] = {
            "stats": {
                "total_merchants": total_m,
                "pending_merchants": pending_m,
                "active_merchants": active_m,
                "inactive_merchants": inactive_m
            },
            "records": merchants_list
        }

    # -------------------------------------------------------------
    # 3. CRM MOVILIDAD & TRANSPORTE DE CARGA (TEI Transporte)
    # -------------------------------------------------------------
    if business in ["all", "transport"]:
        v_q = db.query(Vehicle, User).join(User, User.id == Vehicle.user_id)
        if apply_country:
            v_q = v_q.filter(User.country == country)
        if search_term:
            v_q = v_q.filter(
                (User.name.ilike(search_term)) |
                (User.email.ilike(search_term)) |
                (User.phone.ilike(search_term)) |
                (Vehicle.license_plate.ilike(search_term)) |
                (Vehicle.brand.ilike(search_term)) |
                (Vehicle.model.ilike(search_term))
            )
        if status_filter and status_filter != 'all':
            v_q = v_q.filter(Vehicle.status == status_filter)

        total_v = v_q.count()
        approved_v = db.query(Vehicle).filter(Vehicle.status == 'approved').count()
        pending_v = db.query(Vehicle).filter(Vehicle.status == 'pending').count()
        active_radar = db.query(Vehicle).filter(Vehicle.is_active == True).count()

        vehicles = v_q.order_by(Vehicle.created_at.desc()).limit(100).all()
        drivers_list = []
        for v, u in vehicles:
            drivers_list.append({
                "id": v.id,
                "driver_name": u.name or u.username or "Conductor",
                "driver_email": u.email or "N/A",
                "driver_phone": u.phone or "N/A",
                "driver_city": u.city or "N/A",
                "driver_country": u.country or "Colombia",
                "vehicle_type": v.type or "carro",
                "brand": v.brand or "N/A",
                "model": v.model or "N/A",
                "year": v.year or "N/A",
                "color": v.color or "N/A",
                "license_plate": v.license_plate or "N/A",
                "status": v.status,
                "is_active_on_radar": bool(v.is_active),
                "created_at": v.created_at.isoformat() if v.created_at else None
            })

        response["transport"] = {
            "stats": {
                "total_drivers": total_v,
                "approved_drivers": approved_v,
                "pending_drivers": pending_v,
                "active_on_radar": active_radar
            },
            "records": drivers_list
        }

    # -------------------------------------------------------------
    # 4. CRM RED LOGÍSTICA & PUNTOS DE ENTREGA (Próximo Proyecto)
    # -------------------------------------------------------------
    if business in ["all", "logistics"]:
        p_q = db.query(PickupPoint)
        total_points = p_q.count()
        points = p_q.all()
        points_list = [{
            "id": p.id,
            "name": p.name,
            "address": p.address,
            "city": p.city,
            "department": p.department,
            "contact_name": p.contact_name or "N/A",
            "contact_phone": p.contact_phone or "N/A",
            "is_active": p.is_active
        } for p in points]

        response["logistics"] = {
            "stats": {
                "total_points": total_points,
                "active_points": len([p for p in points_list if p.get("is_active")]),
                "project_status": "En expansión y reclutamiento de bodegas zonales"
            },
            "records": points_list
        }

    # -------------------------------------------------------------
    # 5. CRM ACADEMIA & FORMACIÓN DIGITAL TEI (Próximo Proyecto)
    # -------------------------------------------------------------
    if business in ["all", "academy"]:
        response["academy"] = {
            "stats": {
                "active_courses": 3,
                "total_students": db.query(User).filter(User.is_admin == False).count(),
                "completed_certifications": 48,
                "project_status": "Lanzamiento y seguimiento de módulos en curso"
            },
            "courses": [
                {"name": "Marketing Digital y Prospección", "students": "Comunidad TEI", "status": "Activo"},
                {"name": "Liderazgo y Creación de Redes", "students": "Comunidad TEI", "status": "Activo"},
                {"name": "Educación Financiera y Cripto", "students": "Comunidad TEI", "status": "Activo"}
            ]
        }

    # -------------------------------------------------------------
    # 6. CRM FONDO INMOBILIARIO & AUTOMOTRIZ (Próximo Proyecto)
    # -------------------------------------------------------------
    if business in ["all", "real_estate"]:
        response["real_estate"] = {
            "stats": {
                "housing_fund_qualified": 12,
                "auto_fund_qualified": 25,
                "allied_dealerships": 4,
                "project_status": "Gestión de alianzas con concesionarios y constructoras"
            },
            "alliances": [
                {"category": "Automotriz", "name": "Concesionarios Aliados Bogotá & Medellín", "status": "Convenio en Trámite"},
                {"category": "Inmobiliaria", "name": "Constructoras Aliadas Proyectos VIS & No VIS", "status": "Convenio en Trámite"}
            ]
        }

    # -------------------------------------------------------------
    # 7. CRM RED, AFILIADOS & LIDERAZGO MLM (¡Core Indispensable!)
    # -------------------------------------------------------------
    if business in ["all", "mlm"]:
        u_q = db.query(User).filter(User.is_admin == False)
        if apply_country:
            u_q = u_q.filter(User.country == country)
        if search_term:
            u_q = u_q.filter(
                (User.name.ilike(search_term)) |
                (User.username.ilike(search_term)) |
                (User.email.ilike(search_term)) |
                (User.phone.ilike(search_term)) |
                (User.referred_by.ilike(search_term))
            )
        if status_filter and status_filter != 'all':
            u_q = u_q.filter(User.status == status_filter)

        total_users = u_q.count()
        pre_affiliates = db.query(User).filter(User.is_admin == False, User.status == 'pre-affiliate').count()
        active_affiliates = db.query(User).filter(User.is_admin == False, User.status == 'active').count()
        kyc_verified = db.query(User).filter(User.is_admin == False, User.is_kyc_verified == True).count()

        affiliates = u_q.order_by(User.created_at.desc()).limit(100).all()
        affiliates_list = []
        for u in affiliates:
            affiliates_list.append({
                "id": u.id,
                "name": u.name or u.username or "Afiliado",
                "username": u.username,
                "email": u.email,
                "phone": u.phone or "N/A",
                "country": u.country or "Colombia",
                "city": u.city or "N/A",
                "status": u.status or "pre-affiliate",
                "referred_by": u.referred_by or "Directo TEI",
                "is_kyc_verified": bool(u.is_kyc_verified),
                "created_at": u.created_at.isoformat() if u.created_at else None
            })

        response["mlm"] = {
            "stats": {
                "total_affiliates": total_users,
                "pre_affiliates": pre_affiliates,
                "active_affiliates": active_affiliates,
                "kyc_verified": kyc_verified
            },
            "records": affiliates_list
        }

    return response


class FiscalClosingExecuteRequest(BaseModel):
    year: Optional[int] = None
    month: Optional[int] = None
    emit_siigo: bool = True


@router.get("/fiscal-closing/preview")
def admin_preview_fiscal_closing(
    year: Optional[int] = None,
    month: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    from backend.services.fiscal_closing_service import collect_monthly_entities
    from backend.database.models.monthly_fiscal_closing import MonthlyFiscalClosing

    now = utc_now()
    y = year or now.year
    m = month or now.month

    preview_data = collect_monthly_entities(db, y, m)
    period_key = preview_data["period_key"]

    saved_records = db.query(MonthlyFiscalClosing).filter(
        MonthlyFiscalClosing.period_key == period_key
    ).order_by(MonthlyFiscalClosing.id.desc()).all()

    saved_list = [
        {
            "id": r.id,
            "period_key": r.period_key,
            "entity_type": r.entity_type,
            "entity_name": r.entity_name,
            "document_id": r.document_id,
            "movements_count": r.movements_count,
            "gross_collected_cop": r.gross_collected_cop,
            "wompi_fee_cop": r.wompi_fee_cop,
            "net_after_gateway_cop": r.net_after_gateway_cop,
            "network_91_5_cop": r.network_91_5_cop,
            "vault_50_cop": r.vault_50_cop,
            "loyalty_bag_50_cop": r.loyalty_bag_50_cop,
            "tei_gross_8_5_cop": r.tei_gross_8_5_cop,
            "tei_taxable_base_cop": r.tei_taxable_base_cop,
            "iva_19_cop": r.iva_19_cop,
            "ica_bogota_cop": r.ica_bogota_cop,
            "profit_before_tax_cop": r.profit_before_tax_cop,
            "income_tax_35_cop": r.income_tax_35_cop,
            "net_profit_tei_cop": r.net_profit_tei_cop,
            "siigo_status": r.siigo_status,
            "siigo_invoice_id": r.siigo_invoice_id,
            "cufe": r.cufe,
            "legal_observations": r.legal_observations,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in saved_records
    ]

    preview_data["saved_closings"] = saved_list
    return preview_data


@router.post("/fiscal-closing/execute")
def admin_execute_fiscal_closing(
    payload: FiscalClosingExecuteRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    from backend.services.fiscal_closing_service import execute_monthly_fiscal_closing

    now = utc_now()
    y = payload.year or now.year
    m = payload.month or now.month
    return execute_monthly_fiscal_closing(db, y, m, emit_siigo=payload.emit_siigo)
