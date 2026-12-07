"""
Models package for backend.database.models

Import the modules here so that `Base.metadata.create_all()` picks them up when
the application starts. Keep imports minimal to avoid side effects.
"""

from . import user, product, cart, supplier, order, order_item, payment_transaction, category, withdrawal, product_review, shipment_batch, pickup_point, compliance_record, merchant, allied_commerce
try:
	# optional model, may be added later
	from . import unilevel
except Exception:
	# if import fails during migration or incomplete state, ignore to avoid startup crash
	pass
try:
    from . import binary
except Exception:
    pass

try:
    from . import activation
except Exception:
    pass

try:
    from . import sponsorship
except Exception:
    pass

try:
    from . import frozen_crypto
except Exception:
    pass

try:
    from . import siigo_log
except Exception:
    pass

try:
    from . import operating_expense
except Exception:
    pass

try:
    from . import physical_transaction
except Exception:
    pass

try:
    from . import transport
except Exception:
    pass
try:
    from . import wallet_transfer
except Exception:
    pass
try:
    from . import payment_request
except Exception:
    pass
try:
    from . import monthly_fiscal_closing
except Exception:
    pass
try:
    from . import exchange_rate
except Exception:
    pass
try:
    from . import wallet_ledger
except Exception:
    pass
try:
    from . import refresh_token
except Exception:
    pass

