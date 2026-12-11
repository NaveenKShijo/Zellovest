"""Populate or reset the dedicated demo database with fictional procurement data.

This script deliberately refuses to run outside the named demo database and
database role. The database is dedicated to the demo and may be reset in full.
"""

from __future__ import annotations

import argparse
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session
from zellovest_shared.db.core import Department, Employee, Tenant, Vendor
from zellovest_shared.db.intelligence import (
    AlertStatus,
    ExceptionRule,
    ExceptionStatus,
    LicenseAssignment,
    MaverickAlert,
    ReconciliationException,
    SeatForecast,
    SyntheticProductForecast,
    UsageEvent,
)
from zellovest_shared.db.models import ExtractionArtifact, Upload, UploadStatus, User
from zellovest_shared.db.transact import (
    CardTransaction,
    Contract,
    ContractChangeType,
    ContractLine,
    ContractStatus,
    ContractTermsVersion,
    ContractVersion,
    DocStatus,
    DocType,
    Document,
    Invoice,
    InvoiceLineItem,
    InvoiceStatus,
)
from zellovest_shared.decision_packets import refresh_tenant_decision_packets_sync
from zellovest_shared.demo import (
    DEMO_DATABASE,
    DEMO_ROLE,
    DEMO_TENANT,
    DEMO_TENANT_NAME,
    demo_enabled,
)
from zellovest_shared.logging_conf import configure_logging, get_logger

TENANT_ID = DEMO_TENANT  # The V1 UI uses this deployment-level tenant ID.
logger = get_logger(__name__)


def _assert_demo_database(session: Session) -> None:
    """Fail closed before making changes to a non-demo database."""
    if not demo_enabled() or session.bind is None or session.bind.dialect.name != "postgresql":
        raise RuntimeError("Demo seeding requires demo mode and PostgreSQL")
    database, role = session.execute(text("SELECT current_database(), current_user")).one()
    if database != DEMO_DATABASE or role != DEMO_ROLE:
        raise RuntimeError("Refusing to seed: expected the dedicated demo database and role")


def _clear_demo_data(session: Session) -> None:
    """Reset demo tables while retaining migration history."""
    assert session.bind is not None
    names = inspect(session.bind).get_table_names()
    names = [name for name in names if name != "alembic_version"]
    if names:
        quote = session.bind.dialect.identifier_preparer.quote
        tables = ", ".join(quote(name) for name in names)
        session.execute(text(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE"))


def _assert_demo_users(session: Session) -> None:
    """Refuse to reset a database containing any non-demo users."""
    if session.scalar(select(User.id).where(User.is_demo.is_(False)).limit(1)) is not None:
        raise RuntimeError("Demo database contains a non-demo user")


def _document(session: Session, vendor: Vendor, kind: str) -> Document:
    """Create the upload and ledger metadata for a bundled demo PDF."""
    upload_id = uuid.uuid4()
    key = f"demo/northstar-{kind}.pdf"
    upload = Upload(
        id=upload_id,
        tenant_id=TENANT_ID,
        vendor_id=str(vendor.id),
        filename=f"northstar-{kind}.pdf",
        gcs_key=key,
        mime_type="application/pdf",
        size_expected=1200,
        document_type=kind,
        status=UploadStatus.COMPLETED,
        document_type_confidence=Decimal("0.98"),
        classification_method="demo",
    )
    session.add(upload)
    session.flush()
    session.add(
        ExtractionArtifact(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            upload_id=upload_id,
            source_gcs_key=key,
            extraction_method="demo",
            extraction_confidence=Decimal("0.98"),
            text_snippet="Fictional sample document for the Zellovest demo.",
            text_chars=50,
            review_status="committed",
        )
    )
    document = Document(
        id=uuid.uuid4(),
        tenant_id=TENANT_ID,
        vendor_id=vendor.id,
        upload_id=upload_id,
        gcs_key=key,
        filename=upload.filename,
        document_type=DocType(kind),
        mime_type="application/pdf",
        status=DocStatus.EXTRACTED,
        page_count=1,
    )
    session.add(document)
    session.flush()
    return document


def _populate(session: Session) -> None:
    """Create related contracts, invoices, alerts, and license activity."""
    now = datetime.now(UTC)
    today = now.date()
    session.add(Tenant(tenant_id=TENANT_ID, name=DEMO_TENANT_NAME))
    departments = [
        Department(id=uuid.uuid4(), tenant_id=TENANT_ID, name=name)
        for name in ("Engineering", "Design", "Sales")
    ]
    session.add_all(departments)
    session.flush()
    employees = []
    for index in range(30):
        employee = Employee(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            department_id=departments[index % 3].id,
            first_name=f"Demo{index + 1}",
            last_name="Teammate",
            email=f"teammate{index + 1}@linden.example",
        )
        employees.append(employee)
    session.add_all(employees)
    session.flush()

    scenarios = [
        (
            "Northstar Cloud",
            "northstar.example",
            "Collaboration",
            "Workspace Enterprise",
            100,
            100,
            45,
        ),
        ("Harbor Metrics", "harbor.example", "Analytics", "Analytics Pro", 60, 80, 75),
        ("Mosaic Design", "mosaic.example", "Design", "Design Studio", 40, 60, 110),
        ("Orbit Meetings", "orbit.example", "Communication", "Meetings Business", 80, 25, 145),
    ]
    records = []
    for index, scenario in enumerate(scenarios):
        name, domain, category, product, seats, price, renewal_days = scenario
        vendor = Vendor(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            name=name,
            domain=domain,
            category=category,
            payment_terms="Net 30",
            status="active",
            is_active=True,
        )
        session.add(vendor)
        session.flush()
        contract_doc = _document(session, vendor, "contract") if index == 0 else None
        invoice_doc = _document(session, vendor, "invoice") if index == 0 else None
        start = today - timedelta(days=300)
        renewal = today + timedelta(days=renewal_days)
        contract = Contract(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            vendor_id=vendor.id,
            document_id=contract_doc.id if contract_doc else None,
            contract_number=f"DEMO-CTR-{index + 1:03d}",
            title=f"{name} {product}",
            status=ContractStatus.ACTIVE,
            start_date=start,
            end_date=renewal,
            renewal_date=renewal,
            notice_period_days=30,
            auto_renew=True,
            termination_clause="Renews annually unless notice is given 30 days before renewal.",
        )
        session.add(contract)
        session.flush()
        version = ContractVersion(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            contract_id=contract.id,
            version_no=1,
            source_document_id=contract_doc.id if contract_doc else None,
            change_type=ContractChangeType.ORIGINAL,
            effective_from=start,
            effective_to=renewal,
            title=contract.title,
            renewal_date=renewal,
            notice_period_days=30,
            auto_renew=True,
        )
        line = ContractLine(id=uuid.uuid4(), tenant_id=TENANT_ID, contract_id=contract.id)
        session.add_all([version, line])
        session.flush()
        term = ContractTermsVersion(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            contract_id=contract.id,
            contract_version_id=version.id,
            contract_line_id=line.id,
            version_no=1,
            line_no=1,
            product_code=f"DEMO-SKU-{index + 1:03d}",
            description=product,
            unit_price=Decimal(price),
            currency="USD",
            qty_min=Decimal(seats),
            qty_max=Decimal(seats),
            effective_from=start,
            effective_to=renewal,
        )
        session.add(term)
        session.flush()
        billed_price = price + 20 if index == 0 else price
        amount = Decimal(seats * billed_price)
        invoice = Invoice(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            vendor_id=vendor.id,
            contract_id=contract.id,
            document_id=invoice_doc.id if invoice_doc else None,
            invoice_number="INV-NS-1001" if index == 0 else f"DEMO-INV-{index + 1:03d}",
            invoice_date=now - timedelta(days=12),
            due_date=now + timedelta(days=18),
            subtotal=amount,
            tax_amount=Decimal(0),
            total_amount=amount,
            currency="USD",
            status=InvoiceStatus.FLAGGED if index == 0 else InvoiceStatus.APPROVED,
            reconciliation_status="completed",
        )
        session.add(invoice)
        session.flush()
        invoice_line = InvoiceLineItem(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            invoice_id=invoice.id,
            line_no=1,
            product_code=term.product_code,
            description=product,
            quantity=Decimal(seats),
            unit_price=Decimal(billed_price),
            total=amount,
        )
        session.add(invoice_line)
        session.flush()
        if index == 0:
            session.add(
                ReconciliationException(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_ID,
                    invoice_id=invoice.id,
                    invoice_line_id=invoice_line.id,
                    contract_id=contract.id,
                    contract_version_id=version.id,
                    contract_term_id=term.id,
                    rule_type=ExceptionRule.PRICE,
                    expected_value=Decimal(price),
                    billed_value=Decimal(billed_price),
                    variance_amount=Decimal("2000.00"),
                    variance_pct=Decimal("20.00"),
                    severity="high",
                    status=ExceptionStatus.OPEN,
                )
            )
        for employee_index, employee in enumerate(employees[:12]):
            session.add(
                LicenseAssignment(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_ID,
                    employee_id=employee.id,
                    vendor_id=vendor.id,
                    seats=1,
                    status="active",
                )
            )
            if employee_index < 8:
                session.add(
                    UsageEvent(
                        id=uuid.uuid4(),
                        tenant_id=TENANT_ID,
                        employee_id=employee.id,
                        vendor_id=vendor.id,
                        event_type="user.authentication.sso",
                        occurred_at=now - timedelta(days=employee_index + 1),
                        okta_event_id=f"demo-{index}-{employee_index}",
                    )
                )
        session.add(
            SeatForecast(
                id=uuid.uuid4(),
                tenant_id=TENANT_ID,
                vendor_id=vendor.id,
                forecast_date=today,
                horizon_days=90,
                renewal_date=renewal,
                current_seats=seats,
                recommended_seats=int(seats * 0.8),
                confidence=Decimal("0.85"),
                shelfware_amount=Decimal(seats * price * 2),
                trueup_risk_amount=Decimal(0),
                savings_estimate=Decimal(seats * price * 2),
                model_version="demo-simulated",
                data_quality="simulated",
                method="demo",
            )
        )
        session.add(
            SyntheticProductForecast(
                id=uuid.uuid4(),
                tenant_id=TENANT_ID,
                contract_id=contract.id,
                contract_line_id=line.id,
                contract_term_id=term.id,
                renewal_date=renewal,
                forecast_date=today,
                horizon_days=90,
                current_seats=seats,
                recommended_seats=int(seats * 0.8),
                model_version="demo-simulated",
                scenario_seed=index,
            )
        )
        records.append((vendor, contract, term))

    session.flush()
    for index, (merchant, amount) in enumerate(
        [("TeamBoard", 210), ("SketchNest", 165), ("MeetSpace", 120), ("Reportly", 95)]
    ):
        employee = employees[index]
        _, contract, term = records[index]
        transaction = CardTransaction(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            employee_id=employee.id,
            department_id=employee.department_id,
            merchant_name=merchant,
            amount=Decimal(amount),
            currency="USD",
            txn_date=now - timedelta(days=index + 1),
            state="CLEARED",
            card_last4=f"{1100 + index}",
            is_recurring=True,
            recurrence_interval_days=30,
            external_id=f"demo-card-{index}",
        )
        session.add(transaction)
        session.flush()
        session.add(
            MaverickAlert(
                id=uuid.uuid4(),
                tenant_id=TENANT_ID,
                transaction_id=transaction.id,
                employee_id=employee.id,
                merchant_name=merchant,
                jev_is_saas_score=Decimal("0.94"),
                jev_review_score=Decimal("0.91"),
                status=AlertStatus.OPEN,
                overlap_contract_id=contract.id,
                overlap_contract_term_id=term.id,
                overlap_score=Decimal("0.86"),
                recommended_action=f"Review consolidation with {term.description}.",
                decision_evidence={
                    "features": {"cadence_days": 30, "product_name": merchant},
                    "matched_contract_product": {"name": term.description},
                },
            )
        )
    session.flush()


def main() -> None:
    """Seed once, reset on demand, or reset a demo older than one day."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reset", action="store_true", help="Reset the dedicated demo database")
    mode.add_argument(
        "--reset-if-due", action="store_true", help="Reset when data is at least 24 hours old"
    )
    args = parser.parse_args()
    configure_logging()
    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")
    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        with Session(engine) as session:
            _assert_demo_database(session)
            session.execute(text("SELECT pg_advisory_xact_lock(84170799)"))
            _assert_demo_users(session)
            tenant = session.get(Tenant, TENANT_ID)
            due = bool(
                args.reset_if_due
                and tenant is not None
                and tenant.created_at <= datetime.now(UTC) - timedelta(hours=24)
            )
            reset = args.reset or due
            if not reset and tenant is not None:
                logger.info("demo_seed_skipped", reason="already_initialized")
                return
            if reset:
                _clear_demo_data(session)
                if tenant is not None:
                    session.expunge(tenant)
            _populate(session)
            counts = refresh_tenant_decision_packets_sync(session, TENANT_ID)
            logger.info("demo_seed_complete", reset=reset, **counts)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
