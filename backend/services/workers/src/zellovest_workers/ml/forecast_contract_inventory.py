"""Export current contract lines for planning isolated synthetic forecasts.

This read-only inventory does not create forecasts or synthetic assignments.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from zellovest_shared.db.core import Vendor
from zellovest_shared.db.session import get_session_factory
from zellovest_shared.db.transact import Contract, ContractStatus, ContractTermsVersion
from zellovest_shared.logging_conf import get_logger

logger = get_logger(__name__)


def list_contract_lines(
    session: Session, tenant_id: str, as_of: date,
) -> list[dict[str, Any]]:
    """Return current tenant-owned terms for active, upcoming contracts."""
    if not tenant_id.strip():
        raise ValueError("tenant_id is required")
    renewal = func.coalesce(Contract.renewal_date, Contract.end_date)
    statement = (
        select(Contract, Vendor, ContractTermsVersion)
        .join(
            Vendor,
            (Vendor.id == Contract.vendor_id) & (Vendor.tenant_id == Contract.tenant_id),
        )
        .join(
            ContractTermsVersion,
            (ContractTermsVersion.contract_id == Contract.id)
            & (ContractTermsVersion.tenant_id == Contract.tenant_id),
        )
        .where(
            Contract.tenant_id == tenant_id,
            Contract.status == ContractStatus.ACTIVE,
            Contract.start_date <= as_of,
            renewal >= as_of,
            ContractTermsVersion.effective_from <= as_of,
            or_(
                ContractTermsVersion.effective_to.is_(None),
                ContractTermsVersion.effective_to >= as_of,
            ),
        )
        .order_by(renewal, Vendor.name, ContractTermsVersion.line_no)
    )
    lines = []
    for contract, vendor, term in session.execute(statement):
        renewal_date = contract.renewal_date or contract.end_date
        lines.append({
            "tenant_id": tenant_id,
            "vendor_id": str(vendor.id),
            "vendor_name": vendor.name,
            "contract_id": str(contract.id),
            "contract_number": contract.contract_number,
            "contract_line_id": str(term.contract_line_id),
            "contract_term_id": str(term.id),
            "product_code": term.product_code,
            "description": term.description,
            "unit_of_measure": term.uom,
            "unit_price": str(term.unit_price) if term.unit_price is not None else None,
            "currency": term.currency,
            "minimum_quantity": str(term.qty_min) if term.qty_min is not None else None,
            "renewal_date": renewal_date.isoformat(),
            "days_until_renewal": (renewal_date - as_of).days,
        })
    logger.info("forecast_contract_inventory_created", tenant_id=tenant_id, count=len(lines))
    return lines


def main() -> None:
    """Print a JSON inventory without modifying the application database."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(UTC).date())
    args = parser.parse_args()
    session = get_session_factory()()
    try:
        lines = list_contract_lines(session, args.tenant_id, args.as_of)
        print(json.dumps({"as_of": args.as_of.isoformat(), "lines": lines}, indent=2))
    except Exception:
        logger.exception("forecast_contract_inventory_failed", tenant_id=args.tenant_id)
        raise
    finally:
        session.close()


if __name__ == "__main__":
    main()
