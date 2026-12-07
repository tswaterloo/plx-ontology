"""The unit price of a purchase order line the definition states (``po_line_reads.unit_prices``),
under the name its callers (the autopilot payables match) already import: ``po_line_reads`` is
the one purchase-order-line reader, this is its price-only view."""

from __future__ import annotations

from operating.pg import po_line_reads
from operating.pg.po_line_reads import OBJECT_TYPE, _SQL  # noqa: F401  (the guard test reads _SQL)

stated = po_line_reads.unit_prices
