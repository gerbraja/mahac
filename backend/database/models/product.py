from sqlalchemy import Column, Integer, String, Float, Boolean, DateTime, ForeignKey
from sqlalchemy.orm import relationship
from datetime import datetime
from ..connection import Base
from backend.utils.timezone import utc_now


class Product(Base):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    category = Column(String, nullable=False)
    price_usd = Column(Float, nullable=False)
    price_eur = Column(Float, nullable=True)
    price_local = Column(Float, nullable=True)
    pv = Column(Float, default=0) # Points Volume for MLM commissions
    direct_bonus_pv = Column(Float, default=0) # Direct Commission (1 PV = $1 USD) to Sponsor
    stock = Column(Integer, default=0)
    weight_grams = Column(Integer, default=500)  # Weight in grams for shipping calculation
    is_activation = Column(Boolean, default=False)  # If True, purchasing this activates the user
    is_upgrade = Column(Boolean, default=False) # If True, it is an upgrade package for active users
    image_url = Column(String, nullable=True)  # URL of product image
    package_level = Column(Integer, default=0) # 1=Franchise 1, 2=Franchise 2/Others, 3=Franchise 3
    active = Column(Boolean, default=True)
    
    # Política de Envíos
    shipping_class = Column(String(50), default="normal") # normal, subsidized, free
    
    # Costos de Fabricante, Impuestos y Distribución de Ganancia TEI
    cost_price = Column(Float, nullable=True, default=0.0) # Precio Producto / Fabricante base (COP)
    shipping_cost_cop = Column(Float, default=0.0) # Costo de envío / flete asumido en el producto (COP)
    supplier_has_iva = Column(Boolean, default=False) # ¿El fabricante cobra IVA?
    supplier_iva_rate = Column(Float, default=0.0) # % IVA del fabricante (ej: 0.19)
    supplier_withholding_rate = Column(Float, default=0.0) # % Retención practicada al fabricante si no cobra IVA (ej: 0.025, 0.035)
    compensation_budget_cop = Column(Float, default=0.0) # Dinero destinado a Planes de Compensación (Productos)
    matrix_reserve_cop = Column(Float, default=0.0) # Dinero destinado para activar Matrices (Paquetes)
    travel_pool_cop = Column(Float, default=0.0) # Dinero dispuesto para Premios en Viajes / Bóvedas (Paquetes)
    company_profit_cop = Column(Float, default=0.0) # Ganancia Neta estimada por unidad para la Empresa TEI
    tei_pv = Column(Integer, default=0) # P.V TEI
    tax_rate = Column(Float, default=0.0) # IVA % Venta al Público
    public_price = Column(Float, nullable=True) # Precio Publico
    sku = Column(String, nullable=True) # Referencia
    
    # Facturación Electrónica DIAN / Siigo
    dian_code = Column(String, nullable=True)          # Código estándar/barras DIAN
    tax_type = Column(String, default="IVA")            # Tipo de impuesto (IVA, INC, Exento)
    unit_measurement = Column(String(50), default="Unidad")  # Unidad de medida Siigo (Unidad, Kg, etc.)
    siigo_product_code = Column(String(100), nullable=True)  # Código único del producto en Siigo Nube
    
    # Opciones/Variantes de Producto (Ej: {"Talla": ["S", "M", "L"]})
    options = Column(String, nullable=True)
    
    # Stock individual por cada variante (Ej: {"S": 10, "M": 3, "L": 0})
    variant_stock = Column(String, nullable=True)
    
    # Países donde el producto está disponible (JSON Array string, ej: '["Colombia", "Panamá"]')
    available_countries = Column(String, default='["Colombia"]')
    
    # Rating/Reviews
    average_rating = Column(Float, default=0.0)
    rating_count = Column(Integer, default=0)
    
    # Relationship with Supplier
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True)
    supplier = relationship("Supplier", back_populates="products")

    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)

    def __repr__(self):
        return f"<Product(id={self.id}, name={self.name}, price_usd={self.price_usd})>"
