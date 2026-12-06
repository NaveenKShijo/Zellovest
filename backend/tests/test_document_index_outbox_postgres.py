"""PostgreSQL integration checks for the transactional document-index outbox.

Set ZELLOVEST_INDEX_TEST_DATABASE_URL to a disposable, migrated test database.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from zellovest_shared.db.core import Vendor
from zellovest_shared.db.models import (
    DocumentIndexRequest, ExtractionArtifact, Upload, UploadStatus,
)
from zellovest_shared.db.transact import DocStatus, DocType, Document


@pytest.mark.skipif(not os.getenv("ZELLOVEST_INDEX_TEST_DATABASE_URL"),
                    reason="requires a disposable PostgreSQL test database")
def test_outbox_tracks_changes_transactionally() -> None:
    """Index requests commit and roll back with document, artifact, and vendor edits."""
    engine = create_engine(os.environ["ZELLOVEST_INDEX_TEST_DATABASE_URL"])
    tenant = f"index-test-{uuid.uuid4()}"
    upload_id, document_id, vendor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with engine.connect() as connection:
        transaction = connection.begin()
        with Session(bind=connection) as session:
            vendor = Vendor(id=vendor_id, tenant_id=tenant, name="Original")
            upload = Upload(id=upload_id, tenant_id=tenant, filename="a.pdf",
                            gcs_key=str(upload_id), mime_type="application/pdf", size_expected=1,
                            document_type="contract", status=UploadStatus.COMPLETED)
            document = Document(id=document_id, tenant_id=tenant, upload_id=upload_id,
                                vendor_id=vendor_id, filename="a.pdf", gcs_key=str(upload_id),
                                mime_type="application/pdf", document_type=DocType.CONTRACT,
                                status=DocStatus.EXTRACTED)
            session.add_all([vendor, upload, document])
            session.flush()
            request = session.scalar(
                select(DocumentIndexRequest).where(DocumentIndexRequest.document_id == document_id)
                .execution_options(populate_existing=True)
            )
            assert request is not None and request.revision == 1
            session.add(ExtractionArtifact(
                tenant_id=tenant, upload_id=upload_id, source_gcs_key=str(upload_id),
                artifact_gcs_key="artifact",
            ))
            session.flush()
            session.refresh(request)
            assert request.revision == 2
            with session.begin_nested() as nested:
                document.vendor_id = None
                session.flush()
                session.refresh(request)
                assert request.revision == 3
                nested.rollback()
            session.refresh(request)
            assert request.revision == 2
            vendor.name = "Renamed"
            session.flush()
            session.refresh(request)
            assert request.revision == 3
            session.delete(document)
            session.flush()
            session.expire_all()
            assert session.get(DocumentIndexRequest, document_id) is None
        transaction.rollback()
    engine.dispose()
