"""Verify that the demo data supports the core procurement workflows."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from zellovest_shared.db.base import Base
from zellovest_shared.db.core import Vendor
from zellovest_shared.db.intelligence import DecisionPacket, MaverickAlert
from zellovest_shared.db.transact import Contract, ContractTermsVersion, Invoice
from zellovest_shared.decision_packets import refresh_tenant_decision_packets_sync

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "seed_demo.py"
_SPEC = importlib.util.spec_from_file_location("demo_seed", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
demo_seed = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(demo_seed)


def test_sample_records_produce_connected_decision_packets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fictional invoices, contracts, and card alerts feed the real packet builders."""
    monkeypatch.setenv("ZELLOVEST_DEMO_MODE", "true")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        demo_seed._populate(session)
        counts = refresh_tenant_decision_packets_sync(session, demo_seed.TENANT_ID)

        assert session.scalar(select(func.count()).select_from(Vendor)) == 4
        assert session.scalar(select(func.count()).select_from(Contract)) == 4
        assert session.scalar(select(func.count()).select_from(MaverickAlert)) == 4
        assert session.scalar(select(func.count()).select_from(DecisionPacket)) == 8
        assert counts == {"ap_investigation": 1, "renewal_dossier": 3, "maverick_review": 4}
        invoice = session.scalar(select(Invoice).where(Invoice.invoice_number == "INV-NS-1001"))
        assert invoice is not None and float(invoice.total_amount) == 12000.0
        term = session.scalar(
            select(ContractTermsVersion).where(
                ContractTermsVersion.contract_id == invoice.contract_id
            )
        )
        assert term is not None and float(term.unit_price) == 100.0
    engine.dispose()


def test_reset_rejects_other_databases(monkeypatch: pytest.MonkeyPatch) -> None:
    """An enabled demo flag alone cannot authorize resetting a developer DB."""
    monkeypatch.setenv("ZELLOVEST_DEMO_MODE", "true")

    class SessionStub:
        """Present a PostgreSQL connection to the wrong database."""

        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, _statement):
            """Return a non-demo database and role."""
            return SimpleNamespace(one=lambda: ("zellovest", "developer"))

    with pytest.raises(RuntimeError, match="dedicated demo database"):
        demo_seed._assert_demo_database(SessionStub())
