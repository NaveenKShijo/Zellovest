"""Vendor management router for listing, creating, and updating vendors."""

import math
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from zellovest_ingestion.api.deps import get_db_session
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.security.auth import get_user_by_id
from zellovest_shared.security.jwt import decode_token

logger = get_logger(__name__)
router = APIRouter(prefix="/vendors", tags=["vendors"])
bearer_scheme = HTTPBearer(auto_error=False)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class PrimaryContact(BaseModel):
    """Primary contact details for a vendor."""

    name: str | None = None
    email: str | None = None
    phone: str | None = None


class VendorResponse(BaseModel):
    """Vendor information response with aggregated spend and counts."""

    id: str
    tenant_id: str | None = None
    name: str
    canonicalName: str
    domain: str | None = None
    primaryContact: PrimaryContact | None = None
    paymentTerms: str = "net_30"
    customPaymentTerms: str | None = None
    categories: list[str] = Field(default_factory=list)
    category: str | None = None
    annualSpend: float = 0.0
    currency: str = "USD"
    status: str = "compliant"
    contractCount: int = 0
    invoiceCount: int = 0
    transactionCount: int = 0
    metadata: dict[str, Any] | None = None
    createdAt: str
    updatedAt: str
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = ConfigDict(populate_by_name=True)


class VendorListResponse(BaseModel):
    """Paginated vendor list response matching frontend expectations."""

    vendors: list[VendorResponse]
    total: int
    page: int
    pageSize: int
    totalPages: int

    model_config = ConfigDict(populate_by_name=True)


class VendorCreate(BaseModel):
    """Request payload to create a new vendor."""

    tenant_id: str | None = None
    name: str | None = None
    canonicalName: str | None = None
    domain: str | None = None
    category: str | None = None
    categories: list[str] | None = None
    payment_terms: str | None = None
    paymentTerms: str | None = None
    customPaymentTerms: str | None = None
    status: str | None = "compliant"
    primaryContact: PrimaryContact | None = None
    metadata: dict[str, Any] | None = None


class VendorUpdate(BaseModel):
    """Request payload to update an existing vendor."""

    name: str | None = None
    canonicalName: str | None = None
    domain: str | None = None
    category: str | None = None
    categories: list[str] | None = None
    payment_terms: str | None = None
    paymentTerms: str | None = None
    customPaymentTerms: str | None = None
    status: str | None = None
    primaryContact: PrimaryContact | None = None
    metadata: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Auth Helper
# ---------------------------------------------------------------------------


async def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Optionally resolve bearer token to active user without raising 401."""
    if credentials is None or not credentials.credentials:
        return None
    try:
        payload = decode_token(credentials.credentials)
        user_id = (payload.user_id or payload.sub) if payload else None
        if payload is None or not user_id or payload.token_type == "refresh":
            return None
        return await get_user_by_id(session, user_id)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Mapping Helper
# ---------------------------------------------------------------------------


def _map_vendor_row(row: dict[str, Any]) -> VendorResponse:
    """Map a database row with aggregation metrics into a VendorResponse."""
    raw_status = (row.get("status") or "active").lower()
    if raw_status == "active":
        mapped_status = "compliant"
    elif raw_status in {"compliant", "variance_flagged", "up_for_renewal", "maverick_detected", "inactive"}:
        mapped_status = raw_status
    else:
        mapped_status = "compliant"

    # Category handling
    db_category = row.get("category")
    meta = row.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}

    categories: list[str] = []
    if isinstance(meta.get("categories"), list):
        categories = [str(c) for c in meta["categories"] if c]
    elif db_category:
        categories = [db_category]
    else:
        categories = ["Other"]

    # Primary contact handling
    contact_data = meta.get("primaryContact") or meta.get("primary_contact")
    primary_contact: PrimaryContact | None = None
    if isinstance(contact_data, dict):
        primary_contact = PrimaryContact(
            name=contact_data.get("name"),
            email=contact_data.get("email"),
            phone=contact_data.get("phone"),
        )

    # Payment terms
    db_terms = row.get("payment_terms") or "net_30"
    std_terms = {"net_30", "net_45", "net_60", "custom"}
    payment_terms = db_terms if db_terms in std_terms else "custom"
    custom_payment_terms = db_terms if payment_terms == "custom" else None

    # Timestamps
    created_dt = row.get("created_at")
    updated_dt = row.get("updated_at")
    created_str = created_dt.isoformat() if hasattr(created_dt, "isoformat") else str(created_dt or "")
    updated_str = updated_dt.isoformat() if hasattr(updated_dt, "isoformat") else str(updated_dt or "")

    vendor_name = row.get("name") or "Unnamed Vendor"

    return VendorResponse(
        id=str(row["id"]),
        tenant_id=row.get("tenant_id"),
        name=vendor_name,
        canonicalName=vendor_name,
        domain=row.get("domain"),
        primaryContact=primary_contact,
        paymentTerms=payment_terms,
        customPaymentTerms=custom_payment_terms,
        categories=categories,
        category=db_category or (categories[0] if categories else None),
        annualSpend=float(row.get("annual_spend") or 0.0),
        currency=row.get("currency") or "USD",
        status=mapped_status,
        contractCount=int(row.get("contract_count") or 0),
        invoiceCount=int(row.get("invoice_count") or 0),
        transactionCount=int(row.get("transaction_count") or 0),
        metadata=meta,
        createdAt=created_str,
        updatedAt=updated_str,
        created_at=created_dt if isinstance(created_dt, datetime) else None,
        updated_at=updated_dt if isinstance(updated_dt, datetime) else None,
    )


# ---------------------------------------------------------------------------
# Router Endpoints
# ---------------------------------------------------------------------------


@router.get("", response_model=VendorListResponse)
async def list_vendors(
    search: str | None = Query(None),
    categories: list[str] | None = Query(None),
    statuses: list[str] | None = Query(None),
    min_spend: float | None = Query(None, alias="min_spend"),
    min_spend_camel: float | None = Query(None, alias="minSpend"),
    max_spend: float | None = Query(None, alias="max_spend"),
    max_spend_camel: float | None = Query(None, alias="maxSpend"),
    sort_by: str | None = Query(None, alias="sort_by"),
    sort_by_camel: str | None = Query(None, alias="sortBy"),
    sort_order: str | None = Query(None, alias="sort_order"),
    sort_order_camel: str | None = Query(None, alias="sortOrder"),
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, alias="page_size"),
    page_size_camel: int | None = Query(None, alias="pageSize"),
    tenant_id: str | None = Query(None),
    user: Any = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> VendorListResponse:
    """List vendors for a tenant with filters, sorting, spend aggregation and pagination."""
    eff_tenant = (
        (user.tenant_id if user and hasattr(user, "tenant_id") and user.tenant_id else None)
        or tenant_id
        or "default-org"
    )
    limit = page_size_camel or page_size or 10
    limit = max(1, min(limit, 100))
    offset = (page - 1) * limit

    eff_min_spend = min_spend_camel if min_spend_camel is not None else min_spend
    eff_max_spend = max_spend_camel if max_spend_camel is not None else max_spend
    eff_sort_by = sort_by_camel or sort_by or "annualSpend"
    eff_sort_order = (sort_order_camel or sort_order or "desc").lower()
    if eff_sort_order not in {"asc", "desc"}:
        eff_sort_order = "desc"

    # Base conditions
    where_clauses = ["v.tenant_id = :tenant_id"]
    params: dict[str, Any] = {
        "tenant_id": eff_tenant,
        "limit": limit,
        "offset": offset,
    }

    # Search filter
    if search and search.strip():
        search_token = f"%{search.strip().lower()}%"
        where_clauses.append(
            "(LOWER(v.name) LIKE :search OR LOWER(COALESCE(v.domain, '')) LIKE :search OR LOWER(CAST(COALESCE(v.metadata, '{}') AS TEXT)) LIKE :search)"
        )
        params["search"] = search_token

    # Categories filter
    parsed_cats: list[str] = []
    if categories:
        for c in categories:
            parsed_cats.extend([item.strip() for item in c.split(",") if item.strip()])

    if parsed_cats:
        cat_conditions = []
        regular_cats = [c for c in parsed_cats if c != "Other"]
        if regular_cats:
            cat_conditions.append("v.category = ANY(:regular_cats)")
            params["regular_cats"] = regular_cats
        if "Other" in parsed_cats:
            cat_conditions.append("(v.category IS NULL OR v.category = '' OR v.category = 'Other')")
        if cat_conditions:
            where_clauses.append(f"({' OR '.join(cat_conditions)})")

    # Statuses filter
    parsed_stats: list[str] = []
    if statuses:
        for s in statuses:
            parsed_stats.extend([item.strip().lower() for item in s.split(",") if item.strip()])

    if parsed_stats:
        status_conditions = []
        direct_stats = [s for s in parsed_stats if s not in {"compliant", "active"}]
        if "compliant" in parsed_stats or "active" in parsed_stats:
            status_conditions.append("LOWER(v.status) IN ('compliant', 'active')")
        if direct_stats:
            status_conditions.append("LOWER(v.status) = ANY(:direct_stats)")
            params["direct_stats"] = direct_stats
        if status_conditions:
            where_clauses.append(f"({' OR '.join(status_conditions)})")

    # Spend filters inside CTE outer query
    outer_where: list[str] = []
    if eff_min_spend is not None:
        outer_where.append("annual_spend >= :min_spend")
        params["min_spend"] = float(eff_min_spend)
    if eff_max_spend is not None:
        outer_where.append("annual_spend <= :max_spend")
        params["max_spend"] = float(eff_max_spend)

    outer_clause = f" WHERE {' AND '.join(outer_where)}" if outer_where else ""

    # Sort mapping
    order_clause = "annual_spend DESC, name ASC"
    if eff_sort_by in {"canonicalName", "name"}:
        order_clause = f"name {eff_sort_order.upper()}"
    elif eff_sort_by == "annualSpend":
        order_clause = f"annual_spend {eff_sort_order.upper()}, name ASC"
    elif eff_sort_by == "createdAt":
        order_clause = f"created_at {eff_sort_order.upper()}"
    elif eff_sort_by == "updatedAt":
        order_clause = f"updated_at {eff_sort_order.upper()}"
    elif eff_sort_by == "status":
        order_clause = f"status {eff_sort_order.upper()}, name ASC"

    sql = f"""
        WITH vendor_agg AS (
            SELECT
                v.id,
                v.tenant_id,
                v.name,
                v.domain,
                v.category,
                v.payment_terms,
                v.status,
                v.metadata,
                v.created_at,
                v.updated_at,
                COALESCE(c.contract_count, 0) AS contract_count,
                COALESCE(i.invoice_count, 0) AS invoice_count,
                COALESCE(t.transaction_count, 0) AS transaction_count,
                CAST((COALESCE(i.invoice_spend, 0) + COALESCE(t.transaction_spend, 0)) AS FLOAT) AS annual_spend
            FROM vendors v
            LEFT JOIN (
                SELECT vendor_id, COUNT(*) AS contract_count
                FROM contracts
                WHERE tenant_id = :tenant_id
                GROUP BY vendor_id
            ) c ON c.vendor_id = v.id
            LEFT JOIN (
                SELECT vendor_id, COUNT(*) AS invoice_count, SUM(total_amount) AS invoice_spend
                FROM invoices
                WHERE tenant_id = :tenant_id
                GROUP BY vendor_id
            ) i ON i.vendor_id = v.id
            LEFT JOIN (
                SELECT vendor_id, COUNT(*) AS transaction_count, SUM(amount) AS transaction_spend
                FROM card_transactions
                WHERE tenant_id = :tenant_id
                GROUP BY vendor_id
            ) t ON t.vendor_id = v.id
            WHERE {' AND '.join(where_clauses)}
        )
        SELECT *, COUNT(*) OVER() AS total_count
        FROM vendor_agg
        {outer_clause}
        ORDER BY {order_clause}
        LIMIT :limit OFFSET :offset
    """

    try:
        result = await session.execute(text(sql), params)
        raw_rows = [dict(r) for r in result.mappings().all()]
    except Exception as exc:
        logger.error("vendors_list_query_failed", tenant_id=eff_tenant, error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve vendors from database.",
        ) from exc

    if raw_rows:
        total = int(raw_rows[0].get("total_count") or 0)
    else:
        # If beyond offset, check total count
        count_sql = f"""
            WITH vendor_agg AS (
                SELECT
                    v.id,
                    CAST((COALESCE(i.invoice_spend, 0) + COALESCE(t.transaction_spend, 0)) AS FLOAT) AS annual_spend
                FROM vendors v
                LEFT JOIN (
                    SELECT vendor_id, SUM(total_amount) AS invoice_spend
                    FROM invoices
                    WHERE tenant_id = :tenant_id
                    GROUP BY vendor_id
                ) i ON i.vendor_id = v.id
                LEFT JOIN (
                    SELECT vendor_id, SUM(amount) AS transaction_spend
                    FROM card_transactions
                    WHERE tenant_id = :tenant_id
                    GROUP BY vendor_id
                ) t ON t.vendor_id = v.id
                WHERE {' AND '.join(where_clauses)}
            )
            SELECT COUNT(*) FROM vendor_agg {outer_clause}
        """
        count_res = await session.execute(text(count_sql), params)
        total = int(count_res.scalar() or 0)

    total_pages = math.ceil(total / limit) if total > 0 else 1
    vendors = [_map_vendor_row(r) for r in raw_rows]

    logger.info("vendors_listed", tenant_id=eff_tenant, count=len(vendors), total=total, page=page)
    return VendorListResponse(
        vendors=vendors,
        total=total,
        page=page,
        pageSize=limit,
        totalPages=total_pages,
    )


@router.get("/{vendor_id}", response_model=VendorResponse)
async def get_vendor(
    vendor_id: str,
    tenant_id: str | None = Query(None),
    user: Any = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> VendorResponse:
    """Retrieve details for a single vendor with contract, invoice, and spend metrics."""
    eff_tenant = (
        (user.tenant_id if user and hasattr(user, "tenant_id") and user.tenant_id else None)
        or tenant_id
        or "default-org"
    )

    try:
        v_uuid = uuid.UUID(vendor_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid vendor ID format")

    sql = text("""
        SELECT
            v.id,
            v.tenant_id,
            v.name,
            v.domain,
            v.category,
            v.payment_terms,
            v.status,
            v.metadata,
            v.created_at,
            v.updated_at,
            COALESCE(c.contract_count, 0) AS contract_count,
            COALESCE(i.invoice_count, 0) AS invoice_count,
            COALESCE(t.transaction_count, 0) AS transaction_count,
            CAST((COALESCE(i.invoice_spend, 0) + COALESCE(t.transaction_spend, 0)) AS FLOAT) AS annual_spend
        FROM vendors v
        LEFT JOIN (
            SELECT vendor_id, COUNT(*) AS contract_count
            FROM contracts
            WHERE tenant_id = :tenant_id
            GROUP BY vendor_id
        ) c ON c.vendor_id = v.id
        LEFT JOIN (
            SELECT vendor_id, COUNT(*) AS invoice_count, SUM(total_amount) AS invoice_spend
            FROM invoices
            WHERE tenant_id = :tenant_id
            GROUP BY vendor_id
        ) i ON i.vendor_id = v.id
        LEFT JOIN (
            SELECT vendor_id, COUNT(*) AS transaction_count, SUM(amount) AS transaction_spend
            FROM card_transactions
            WHERE tenant_id = :tenant_id
            GROUP BY vendor_id
        ) t ON t.vendor_id = v.id
        WHERE v.id = :vendor_id AND v.tenant_id = :tenant_id
    """)

    result = await session.execute(sql, {"vendor_id": v_uuid, "tenant_id": eff_tenant})
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Vendor {vendor_id} not found")

    return _map_vendor_row(dict(row))


@router.post("", response_model=VendorResponse, status_code=status.HTTP_201_CREATED)
async def create_vendor(
    body: VendorCreate,
    tenant_id: str | None = Query(None),
    user: Any = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> VendorResponse:
    """Create a new vendor in the PostgreSQL database."""
    eff_tenant = (
        body.tenant_id
        or (user.tenant_id if user and hasattr(user, "tenant_id") and user.tenant_id else None)
        or tenant_id
        or "default-org"
    )
    name = (body.name or body.canonicalName or "").strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Vendor name is required")

    category = body.category or (body.categories[0] if body.categories else None)
    payment_terms = body.payment_terms or body.paymentTerms or body.customPaymentTerms or "net_30"
    status_val = body.status or "active"

    meta: dict[str, Any] = body.metadata or {}
    if body.primaryContact:
        meta["primaryContact"] = body.primaryContact.model_dump()
    if body.categories:
        meta["categories"] = body.categories

    new_id = uuid.uuid4()
    now = datetime.now(UTC)

    insert_sql = text("""
        INSERT INTO vendors (id, tenant_id, name, domain, category, payment_terms, status, metadata, is_active, created_at, updated_at)
        VALUES (:id, :tenant_id, :name, :domain, :category, :payment_terms, :status, CAST(:meta AS json), true, :created_at, :updated_at)
        RETURNING id, tenant_id, name, domain, category, payment_terms, status, metadata, created_at, updated_at
    """)

    import json
    try:
        res = await session.execute(
            insert_sql,
            {
                "id": new_id,
                "tenant_id": eff_tenant,
                "name": name,
                "domain": body.domain,
                "category": category,
                "payment_terms": payment_terms,
                "status": status_val,
                "meta": json.dumps(meta),
                "created_at": now,
                "updated_at": now,
            },
        )
        await session.commit()
        created_row = dict(res.mappings().first() or {})
        created_row["contract_count"] = 0
        created_row["invoice_count"] = 0
        created_row["transaction_count"] = 0
        created_row["annual_spend"] = 0.0
        logger.info("vendor_created", vendor_id=str(new_id), name=name, tenant_id=eff_tenant)
        return _map_vendor_row(created_row)
    except Exception as exc:
        await session.rollback()
        logger.error("vendor_create_failed", error=str(exc))
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Failed to create vendor: {exc}")


@router.patch("/{vendor_id}", response_model=VendorResponse)
async def update_vendor(
    vendor_id: str,
    body: VendorUpdate,
    tenant_id: str | None = Query(None),
    user: Any = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> VendorResponse:
    """Update vendor information in the PostgreSQL database."""
    eff_tenant = (
        (user.tenant_id if user and hasattr(user, "tenant_id") and user.tenant_id else None)
        or tenant_id
        or "default-org"
    )

    try:
        v_uuid = uuid.UUID(vendor_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid vendor ID format")

    # Load existing vendor
    fetch_sql = text("SELECT * FROM vendors WHERE id = :id AND tenant_id = :tenant_id")
    res = await session.execute(fetch_sql, {"id": v_uuid, "tenant_id": eff_tenant})
    existing = res.mappings().first()
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Vendor {vendor_id} not found")

    existing_dict = dict(existing)
    provided = body.model_fields_set
    requested_name = body.name if body.name is not None else body.canonicalName
    name = requested_name.strip() if requested_name is not None else existing_dict["name"]
    if not name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Vendor name cannot be empty",
        )

    if "domain" in provided:
        domain = body.domain.strip() if body.domain and body.domain.strip() else None
    else:
        domain = existing_dict.get("domain")

    meta = existing_dict.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    if body.metadata is not None:
        meta.update(body.metadata)
    if "primaryContact" in provided:
        contact = body.primaryContact.model_dump(exclude_none=True) if body.primaryContact else {}
        if any(str(value).strip() for value in contact.values() if value is not None):
            meta["primaryContact"] = contact
        else:
            meta.pop("primaryContact", None)
            meta.pop("primary_contact", None)
    if "categories" in provided and body.categories is not None:
        meta["categories"] = body.categories

    if "category" in provided:
        category = body.category
    elif "categories" in provided and body.categories is not None:
        category = body.categories[0] if body.categories else None
    else:
        category = existing_dict.get("category")

    requested_terms = (
        body.payment_terms if body.payment_terms is not None else body.paymentTerms
    )
    if requested_terms == "custom":
        payment_terms = (
            body.customPaymentTerms
            if body.customPaymentTerms is not None
            else existing_dict.get("payment_terms")
        )
    elif requested_terms is not None:
        payment_terms = requested_terms
    elif "customPaymentTerms" in provided and body.customPaymentTerms is not None:
        payment_terms = body.customPaymentTerms
    else:
        payment_terms = existing_dict.get("payment_terms")
    status_val = body.status if body.status is not None else existing_dict.get("status")

    import json
    now = datetime.now(UTC)
    update_sql = text("""
        UPDATE vendors
        SET name = :name,
            domain = :domain,
            category = :category,
            payment_terms = :payment_terms,
            status = :status,
            metadata = CAST(:meta AS json),
            updated_at = :updated_at
        WHERE id = :id AND tenant_id = :tenant_id
    """)

    await session.execute(
        update_sql,
        {
            "id": v_uuid,
            "tenant_id": eff_tenant,
            "name": name,
            "domain": domain,
            "category": category,
            "payment_terms": payment_terms,
            "status": status_val,
            "meta": json.dumps(meta),
            "updated_at": now,
        },
    )
    await session.commit()
    logger.info(
        "vendor_updated",
        tenant_id=eff_tenant,
        vendor_id=vendor_id,
        updated_fields=sorted(provided),
    )
    return await get_vendor(vendor_id, tenant_id=eff_tenant, user=user, session=session)


@router.delete("/{vendor_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_vendor(
    vendor_id: str,
    tenant_id: str | None = Query(None),
    user: Any = Depends(get_optional_user),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    """Soft delete or remove a vendor."""
    eff_tenant = (
        (user.tenant_id if user and hasattr(user, "tenant_id") and user.tenant_id else None)
        or tenant_id
        or "default-org"
    )
    try:
        v_uuid = uuid.UUID(vendor_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid vendor ID format")

    delete_sql = text("DELETE FROM vendors WHERE id = :id AND tenant_id = :tenant_id")
    res = await session.execute(delete_sql, {"id": v_uuid, "tenant_id": eff_tenant})
    if res.rowcount == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Vendor {vendor_id} not found")
    await session.commit()
    logger.info("vendor_deleted", vendor_id=vendor_id, tenant_id=eff_tenant)
