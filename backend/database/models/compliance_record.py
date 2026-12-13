
from sqlalchemy import Column, Integer, String, Boolean, Text, ForeignKey, DateTime, Float, LargeBinary
from sqlalchemy.orm import relationship, deferred
from ..connection import Base
from datetime import datetime
from backend.utils.timezone import utc_now

class ComplianceRecord(Base):
    __tablename__ = "compliance_records"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, index=True)
    
    country = Column(String(100), nullable=False)
    
    # 1. Tax Information
    is_facturador_electronico = Column(Boolean, default=False)
    is_declarante_renta = Column(Boolean, default=False)
    
    # 2. PEP (Politically Exposed Person)
    is_pep = Column(Boolean, default=False)
    pep_position = Column(String(255), nullable=True) # Cargo ocupado
    pep_dates = Column(String(255), nullable=True) # Fecha vinculacion/desvinculacion
    
    has_foreign_accounts = Column(Boolean, default=False)
    has_signature_power_foreign = Column(Boolean, default=False) # Poder de firma
    
    # 2.1 PEP Family/Associates
    is_pep_associate = Column(Boolean, default=False)
    pep_associate_details = Column(Text, nullable=True) # Nombre, cargo, entidad del familiar
    
    # 3. Conflicts of Interest
    has_conflict_interest = Column(Boolean, default=False)
    conflict_details = Column(Text, nullable=True) # Nombre empleado y parentesco
    
    # 4. Virtual Assets
    uses_crypto = Column(Boolean, default=False)
    
    # Legal Agreements
    accepted_data_policy = Column(Boolean, default=False)
    accepted_commercial_contract = Column(Boolean, default=False)
    accepted_sagrilaft = Column(Boolean, default=False)
    
    # Document URLs (stored after upload)
    rut_url = Column(String(500), nullable=True)
    cedula_url = Column(String(500), nullable=True)
    bank_certificate_url = Column(String(500), nullable=True)
    profile_photo_url = Column(String(500), nullable=True)
    
    # AI Extracted & Verified Information
    bank_name = Column(String(150), nullable=True)
    bank_ach_code = Column(String(10), nullable=True)
    bank_account_number = Column(String(100), nullable=True)
    bank_account_type = Column(String(50), nullable=True)
    rut_nit = Column(String(100), nullable=True)
    rut_city = Column(String(100), nullable=True)
    extracted_metadata = Column(Text, nullable=True)
    
    # User Inputted Details (for verification cross-check)
    input_full_name_cedula = Column(String(255), nullable=True)
    input_document_id_rut = Column(String(100), nullable=True)
    input_address = Column(String(255), nullable=True)
    input_department = Column(String(100), nullable=True)
    input_city = Column(String(100), nullable=True)
    input_bank_name = Column(String(150), nullable=True)
    input_bank_ach_code = Column(String(10), nullable=True)
    bank_ach_code = Column(String(10), nullable=True)
    input_bank_account_type = Column(String(50), nullable=True)
    input_bank_account_number = Column(String(100), nullable=True)
    
    # Validation Status & Manual Reviews
    status = Column(String(50), default="pending")  # pending, approved, rejected
    ai_validation_status = Column(String(50), default="passed")  # passed, mismatched
    rejection_reason = Column(Text, nullable=True)
    
    # Custom Tax settings configured by Admin
    apply_retefuente = Column(Boolean, default=True)
    retefuente_rate = Column(Float, default=6.0)
    apply_reteica = Column(Boolean, default=True)
    reteica_rate = Column(Float, default=0.0)
    tax_regime = Column(String(100), nullable=True) # e.g. "Régimen Simple (RST)" o "Régimen Común"
    
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)

    # Binary Storage for uploaded documents
    rut_file_bytes = deferred(Column(LargeBinary, nullable=True))
    cedula_file_bytes = deferred(Column(LargeBinary, nullable=True))
    bank_file_bytes = deferred(Column(LargeBinary, nullable=True))
    profile_photo_file_bytes = deferred(Column(LargeBinary, nullable=True))
    rut_gcs_path = Column(String(500), nullable=True)
    cedula_gcs_path = Column(String(500), nullable=True)
    bank_gcs_path = Column(String(500), nullable=True)
    profile_photo_gcs_path = Column(String(500), nullable=True)
    
    # Original Filenames and MIME Types
    rut_filename = Column(String(255), nullable=True)
    cedula_filename = Column(String(255), nullable=True)
    bank_filename = Column(String(255), nullable=True)
    profile_photo_filename = Column(String(255), nullable=True)
    
    rut_mime_type = Column(String(100), nullable=True)
    cedula_mime_type = Column(String(100), nullable=True)
    bank_mime_type = Column(String(100), nullable=True)
    profile_photo_mime_type = Column(String(100), nullable=True)
 
    # Relationship
    user = relationship("User", backref="compliance_record")

