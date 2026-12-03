from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from inventory_management_service.models import Product
from inventory_management_service.schemas import CreateProduct, ProductQuery, ProductSort, SortDirection


class ProductNotFound(Exception):
    def __init__(self, product_id: UUID):
        self.product_id = product_id


class ProductsNotFound(Exception):
    """Products of a batch that do not exist or are already deleted, in request order."""

    def __init__(self, product_ids: list[UUID]):
        self.product_ids = product_ids


@dataclass(frozen=True)
class ProductSlice:
    items: list[Product]
    total: int


SORT_COLUMNS = {
    ProductSort.NAME: Product.name,
    ProductSort.SKU: Product.sku,
    ProductSort.CATEGORY: Product.category,
    ProductSort.PRICE: Product.price_amount,
    ProductSort.CREATED_AT: Product.created_at,
    ProductSort.UPDATED_AT: Product.updated_at,
}


@dataclass(slots=True)
class NewProduct:
    """A product as create stores it, with the attributes of the Product columns.

    Create writes rows with COPY and needs no ORM state. Building this record takes
    about 1 microsecond, an ORM instance about 40, which matters for large requests.
    The response serializer reads either.
    """

    id: UUID
    sku: str
    name: str
    description: str | None
    category: str
    price_amount: Decimal
    price_currency: str
    unit_of_measure: str
    attributes: dict[str, str]
    status: str
    created_at: datetime
    updated_at: datetime
    deleted_at: None = None
    version: int = 0            # every new product starts at version 0


def new_product(command: CreateProduct, timestamp: datetime) -> NewProduct:
    return NewProduct(
        id=uuid4(),
        sku=command.sku,
        name=command.name.strip(),
        description=(command.description or "").strip() or None,
        category=command.category.strip(),
        price_amount=command.price.amount,
        price_currency=command.price.currency,
        unit_of_measure=command.unit_of_measure.value,
        attributes=command.attributes,
        status="ACTIVE",
        created_at=timestamp,
        updated_at=timestamp,
    )


@dataclass(frozen=True)
class CreatedProducts:
    """The outcome of create: the products stored, and the SKUs that were not stored
    because stored products already use them (soft-deleted ones included). Both are
    in request order."""

    created: list[NewProduct]
    taken: list[str]


# Columns written by create, in COPY order. deleted_at stays NULL.
COPY_COLUMNS = (
    "id", "sku", "name", "description", "category", "price_amount", "price_currency",
    "unit_of_measure", "attributes", "status", "created_at", "updated_at", "version",
)
# PostgreSQL types of those columns, for binary COPY. It is about twice as fast as text
# COPY for large requests. The server still applies each column's length and precision.
COPY_TYPES = (
    "uuid", "varchar", "varchar", "varchar", "varchar", "numeric", "varchar",
    "varchar", "jsonb", "varchar", "timestamptz", "timestamptz", "int8",
)
COLUMN_LIST = ", ".join(COPY_COLUMNS)
# The staging table lives until the end of the transaction, and only this session sees it.
STAGE_PRODUCTS = "CREATE TEMPORARY TABLE new_products (LIKE products) ON COMMIT DROP"
COPY_PRODUCTS = f"COPY new_products ({COLUMN_LIST}) FROM STDIN (FORMAT BINARY)"
# Inserting in SKU order keeps concurrent requests with overlapping SKUs free of
# deadlocks: each waits for the other's uncommitted SKUs in the same order.
INSERT_PRODUCTS = (
    f"INSERT INTO products ({COLUMN_LIST}) SELECT {COLUMN_LIST} FROM new_products ORDER BY sku "
    "ON CONFLICT ON CONSTRAINT uk_products_sku DO NOTHING RETURNING sku"
)


def create_products(session: Session, commands: list[CreateProduct]) -> CreatedProducts:
    """Store every product whose SKU is free, in one transaction, and report the others.
    There is no limit on the number of products.

    The rows are streamed with binary COPY into a temporary staging table, then moved
    in SKU order with one INSERT ... ON CONFLICT DO NOTHING. PostgreSQL skips each row
    whose SKU is taken, including by a concurrent request that commits while this one
    waits for it, and RETURNING names the rows it stored. This is race-free, and the
    SKU order keeps concurrent requests with overlapping SKUs free of deadlocks. The
    README lists measured times.

    The stored products share one creation time and have random UUIDv4 ids.
    Their ids do not encode creation or request order. The SKUs must be distinct; the API rejects repeated SKUs first.
    """
    skus = [command.sku for command in commands]
    if len(set(skus)) != len(skus):
        # ON CONFLICT would store the first and report the others as taken by stored products.
        raise ValueError("The SKUs of one batch must be distinct")
    if not commands:
        return CreatedProducts([], [])
    timestamp = datetime.now(UTC)
    products = [new_product(command, timestamp) for command in commands]
    with session.begin():
        # READ COMMITTED whatever the database or role default. Under REPEATABLE READ or
        # SERIALIZABLE, a conflict with a row committed by a concurrent request after this
        # transaction's snapshot fails with a serialization error instead of being skipped.
        connection = session.connection(execution_options={"isolation_level": "READ COMMITTED"})
        cursor = connection.connection.cursor()
        cursor.execute(STAGE_PRODUCTS)
        with cursor.copy(COPY_PRODUCTS) as copy:
            copy.set_types(COPY_TYPES)
            for product in products:
                copy.write_row((
                    product.id, product.sku, product.name, product.description, product.category,
                    product.price_amount, product.price_currency, product.unit_of_measure,
                    Jsonb(product.attributes), product.status, product.created_at, product.updated_at,
                    product.version,
                ))
        cursor.execute(INSERT_PRODUCTS)
        stored = {sku for (sku,) in cursor.fetchall()}
    return CreatedProducts(
        created=[product for product in products if product.sku in stored],
        taken=[product.sku for product in products if product.sku not in stored],
    )


def get_product(session: Session, product_id: UUID) -> Product:
    with session.begin():
        product = session.scalar(
            select(Product).where(Product.id == product_id, Product.deleted_at.is_(None))
        )
    if product is None:
        # Soft-deleted products are indistinguishable from missing ones.
        raise ProductNotFound(product_id)
    return product


def list_products(session: Session, query: ProductQuery) -> ProductSlice:
    conditions = [Product.deleted_at.is_(None)]
    for term in (query.search or "").split():
        conditions.append(or_(
            Product.sku.icontains(term, autoescape=True),
            Product.name.icontains(term, autoescape=True),
            Product.description.icontains(term, autoescape=True),
        ))
    if query.category is not None:
        conditions.append(func.lower(Product.category) == func.lower(query.category))
    if query.min_price is not None:
        conditions.append(Product.price_amount >= query.min_price)
    if query.max_price is not None:
        conditions.append(Product.price_amount <= query.max_price)
    if query.currency is not None:
        conditions.append(Product.price_currency == query.currency)

    column = SORT_COLUMNS[query.sort]
    # id is unique, so the order is total and deterministic. Offsets are applied to the
    # data as it is at each request; changes between requests can shift later pages.
    if query.direction is SortDirection.DESC:
        order = (column.desc(), Product.id.desc())
    else:
        order = (column.asc(), Product.id.asc())
    offset = (query.page - 1) * query.size

    with session.begin():
        # One snapshot for the count and the page keeps this response's totals consistent.
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        total = session.scalar(select(func.count()).select_from(Product).where(*conditions))
        items = []
        if offset < total:
            items = list(session.scalars(
                select(Product).where(*conditions).order_by(*order).offset(offset).limit(query.size)
            ))
    return ProductSlice(items, total)


def soft_delete_products(session: Session, product_ids: list[UUID]) -> None:
    """Mark every listed product as deleted in one transaction: all of them or none.

    The rows stay stored. Each gets status DELETED and deleted_at, which
    ck_products_deleted_state requires together, so Get and List stop returning it
    while its SKU stays reserved. If any listed product does not exist or is already
    deleted, nothing changes and ProductsNotFound lists every such ID.
    """
    with session.begin():
        # READ COMMITTED whatever the database or role default: a request that waits
        # for a row that a concurrent request deletes then finds it deleted (404)
        # instead of failing with a serialization error.
        session.connection(execution_options={"isolation_level": "READ COMMITTED"})
        # Lock the rows in id order, so concurrent requests with overlapping IDs
        # cannot deadlock.
        products = list(session.scalars(
            select(Product)
            .where(Product.id.in_(product_ids), Product.deleted_at.is_(None))
            .order_by(Product.id)
            .with_for_update()
        ))
        found = {product.id for product in products}
        missing = [product_id for product_id in product_ids if product_id not in found]
        if missing:
            # Raising inside the transaction rolls it back and releases the locks.
            raise ProductsNotFound(missing)
        timestamp = datetime.now(UTC)
        for product in products:
            # Never move updated_at backwards, even if another server's clock was ahead
            # when it last wrote the row. This also keeps deleted_at >= created_at.
            deleted_at = max(timestamp, product.updated_at)
            product.status = "DELETED"
            product.deleted_at = deleted_at
            product.updated_at = deleted_at
        # The commit flushes one UPDATE per product, and the mapper increments version.
