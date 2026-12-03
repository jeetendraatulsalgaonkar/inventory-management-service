"""Unit tests for the service layer. No database is used.

The services run against FakeSession (see conftest.py), which records every call.
Statements are inspected structurally with SQLAlchemy's ClauseElement.compare(),
which ignores SQL formatting and parameter naming. Only rules that must hold even
when PostgreSQL is unavailable are checked here. For creation: every product of a
request, however many, staged with one COPY and moved with one INSERT ... ON CONFLICT
DO NOTHING in one READ COMMITTED transaction; the products whose SKU is taken
reported in request order and not stored; one creation time; and distinct random UUIDv4
ids. For reads: the soft-delete filter, identical
criteria for the count and the page, the id tiebreaker, and the snapshot. For soft
deletion: all or nothing, the state each product is left in, its timestamps, and the
locking query. What the SQL actually returns (search, case-insensitive category,
price bounds, paging, and ordering) and how deletions behave under concurrency are
verified against PostgreSQL in test_postgres.py.
"""

import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.elements import BooleanClauseList

from inventory_management_service.models import Product
from inventory_management_service.schemas import CreateProduct, ProductQuery
from inventory_management_service.service import (
    CreatedProducts,
    ProductNotFound,
    ProductsNotFound,
    ProductSlice,
    COPY_COLUMNS,
    COPY_PRODUCTS,
    COPY_TYPES,
    INSERT_PRODUCTS,
    STAGE_PRODUCTS,
    create_products,
    get_product,
    list_products,
    soft_delete_products,
)

SORT_COLUMNS = {
    "name": "name", "sku": "sku", "category": "category", "price": "price_amount",
    "createdAt": "created_at", "updatedAt": "updated_at",
}


NOT_DELETED = Product.deleted_at.is_(None)


def criteria(statement):
    """The AND-ed WHERE criteria of a statement, in no particular order."""
    where = statement.whereclause
    return list(where.clauses) if isinstance(where, BooleanClauseList) else [where]


def has_criterion(statement, expected):
    # compare() is structural and includes bound values, so formatting is irrelevant.
    return any(criterion.compare(expected) for criterion in criteria(statement))


def order_keys(statement):
    """ORDER BY as [(column, direction)]. Select has no public accessor for it."""
    sql = str(statement.compile(dialect=postgresql.dialect()))
    clause = re.search(r"ORDER BY (.*?)(?: LIMIT| OFFSET| FOR UPDATE|$)", sql, re.S).group(1)
    return [tuple(key.split()) for key in clause.split(",")]


def query(**params) -> ProductQuery:
    return ProductQuery.model_validate(params)


# ---------------------------------------------------------------------------
# create_products
# ---------------------------------------------------------------------------

def commands(payload, *skus):
    """Validated create commands that differ only in their SKUs."""
    return [CreateProduct.model_validate(payload | {"sku": sku}) for sku in skus]


def many_commands(payload, count):
    """`count` commands with the canonical SKUs SKU-0, SKU-1, ...: one validated command,
    copied with a new SKU, which keeps tests of large requests fast."""
    command = CreateProduct.model_validate(payload)
    return [command.model_copy(update={"sku": f"SKU-{n}"}) for n in range(count)]


def copied(fake_session):
    """The stored rows, as dicts keyed by column."""
    return [dict(zip(COPY_COLUMNS, row)) for row in fake_session.copied]


CREATE_EVENTS = ["begin", "connection", "execute", "copy-types", "copy", "execute", "commit"]


def test_create_maps_the_command_to_a_new_product(fake_session, payload):
    command = CreateProduct.model_validate(payload)
    before = datetime.now(UTC)
    result = create_products(fake_session, [command])
    (product,) = result.created
    assert result.taken == []

    assert ("commit",) in fake_session.events
    assert product.id.version == 4
    assert product.sku == "LAP-DELL-1"
    assert product.name == "Dell XPS"                 # trimmed
    assert product.description is None                # blank becomes null
    assert product.category == "ELECTRONICS"          # trimmed
    assert product.price_amount == Decimal("999999999999999.9999")
    assert product.price_currency == "EUR"
    assert product.unit_of_measure == "PIECE"
    assert product.attributes == {"brand": "Dell"}
    assert product.status == "ACTIVE"
    assert product.deleted_at is None
    assert product.version == 0
    assert product.created_at == product.updated_at
    assert product.created_at.tzinfo is UTC
    assert before <= product.created_at <= datetime.now(UTC)
    # Stored: the row holds exactly the returned values.
    (row,) = copied(fake_session)
    attributes = row.pop("attributes")
    assert isinstance(attributes, Jsonb) and attributes.obj == {"brand": "Dell"}
    assert row == {column: getattr(product, column) for column in row}


def test_create_stages_and_inserts_every_product_in_one_transaction(fake_session, payload):
    result = create_products(fake_session, commands(payload, "A-1", "B-2", "C-3"))
    assert [product.sku for product in result.created] == ["A-1", "B-2", "C-3"]    # request order
    assert [row["sku"] for row in copied(fake_session)] == ["A-1", "B-2", "C-3"]
    assert [event[0] for event in fake_session.events] == CREATE_EVENTS
    statements = [event[1] for event in fake_session.events if event[0] in ("execute", "copy")]
    assert statements == [STAGE_PRODUCTS, COPY_PRODUCTS, INSERT_PRODUCTS]


def test_create_runs_at_read_committed(fake_session, payload):
    # Under REPEATABLE READ or SERIALIZABLE, ON CONFLICT would fail on a SKU that a
    # concurrent request committed meanwhile, instead of skipping it.
    create_products(fake_session, commands(payload, "A-1"))
    assert fake_session.events[1] == ("connection", {"isolation_level": "READ COMMITTED"})


def test_create_statements():
    columns = (
        "id, sku, name, description, category, price_amount, price_currency, "
        "unit_of_measure, attributes, status, created_at, updated_at, version"
    )
    assert STAGE_PRODUCTS == "CREATE TEMPORARY TABLE new_products (LIKE products) ON COMMIT DROP"
    assert COPY_PRODUCTS == f"COPY new_products ({columns}) FROM STDIN (FORMAT BINARY)"
    assert INSERT_PRODUCTS == (
        f"INSERT INTO products ({columns}) SELECT {columns} FROM new_products ORDER BY sku "
        "ON CONFLICT ON CONSTRAINT uk_products_sku DO NOTHING RETURNING sku"
    )
    # Every mapped column except deleted_at, which stays NULL for a new product.
    assert set(COPY_COLUMNS) == {column.name for column in Product.__table__.columns} - {"deleted_at"}


def test_binary_copy_declares_the_type_of_every_column(fake_session, payload):
    create_products(fake_session, commands(payload, "A-1"))
    assert ("copy-types", COPY_TYPES) in fake_session.events
    # The declared types are the PostgreSQL types of the mapped columns, without modifiers.
    aliases = {"timestamp with time zone": "timestamptz", "bigint": "int8"}
    columns = Product.__table__.columns
    actual = [
        aliases.get(name, name) for name in (
            re.sub(r"\(.*\)", "", columns[column].type.compile(dialect=postgresql.dialect())).lower()
            for column in COPY_COLUMNS
        )
    ]
    assert list(COPY_TYPES) == actual


def test_create_reports_taken_skus_and_stores_the_others(fake_session, payload):
    fake_session.stored_skus |= {"B-2", "D-4", "UNRELATED"}
    result = create_products(fake_session, commands(payload, "A-1", "b-2", "C-3", "d-4"))
    assert [product.sku for product in result.created] == ["A-1", "C-3"]
    assert result.taken == ["B-2", "D-4"]              # canonical SKUs, in request order
    assert [row["sku"] for row in copied(fake_session)] == ["A-1", "C-3"]
    assert [event[0] for event in fake_session.events] == CREATE_EVENTS    # one transaction


def test_create_with_every_sku_taken_stores_nothing(fake_session, payload):
    fake_session.stored_skus |= {"A-1", "B-2"}
    result = create_products(fake_session, commands(payload, "A-1", "B-2"))
    assert result == CreatedProducts([], ["A-1", "B-2"])
    assert fake_session.copied == []


def test_create_returns_only_the_products_the_database_stored(fake_session, payload):
    # The RETURNING rows decide: whatever the database skipped is reported as taken.
    products = commands(payload, "A-1", "B-2")
    fake_session.stored_skus.add("B-2")
    result = create_products(fake_session, products)
    assert {product.sku for product in result.created} | set(result.taken) == {"A-1", "B-2"}
    assert not {product.sku for product in result.created} & set(result.taken)


@pytest.mark.parametrize("count", [1, 100, 101, 10_000])
def test_create_has_no_batch_limit(fake_session, payload, count):
    result = create_products(fake_session, many_commands(payload, count))
    assert len(result.created) == len(fake_session.copied) == count
    # However many products, one COPY and one INSERT in one transaction.
    assert [event[0] for event in fake_session.events] == CREATE_EVENTS


def test_create_gives_a_request_one_time_and_distinct_uuid4_ids(fake_session, payload):
    products = create_products(fake_session, many_commands(payload, 5000)).created
    # One creation time for the request; random UUIDv4 ids are distinct.
    # Ordering within a timestamp is determined by the id tiebreaker.
    assert len({(product.created_at, product.updated_at) for product in products}) == 1
    ids = [product.id for product in products]
    assert len(set(ids)) == 5000
    assert all(product_id.version == 4 for product_id in ids)


def test_create_gives_products_of_separate_requests_distinct_ids(fake_session, payload):
    ids = [create_products(fake_session, commands(payload, f"A-{n}")).created[0].id for n in range(50)]
    assert len(set(ids)) == 50
    assert all(product_id.version == 4 for product_id in ids)


def test_create_trims_the_description(fake_session, payload):
    command = CreateProduct.model_validate(payload | {"description": "  15-inch laptop  "})
    assert create_products(fake_session, [command]).created[0].description == "15-inch laptop"


def test_create_keeps_a_missing_description_null(fake_session, payload):
    del payload["description"]
    assert create_products(fake_session, [CreateProduct.model_validate(payload)]).created[0].description is None


def test_create_maps_each_command_separately(fake_session, payload):
    first = CreateProduct.model_validate(payload)
    second = CreateProduct.model_validate(payload | {
        "sku": "box-1", "name": "Box", "description": " Cardboard ", "category": "PACKAGING",
        "price": {"amount": "0.5", "currency": "USD"}, "unitOfMeasure": "BOX", "attributes": {},
    })
    a, b = create_products(fake_session, [first, second]).created
    assert (a.sku, a.name, a.description, a.unit_of_measure) == ("LAP-DELL-1", "Dell XPS", None, "PIECE")
    assert (b.sku, b.name, b.description, b.category) == ("BOX-1", "Box", "Cardboard", "PACKAGING")
    assert (b.price_amount, b.price_currency, b.unit_of_measure, b.attributes) == (Decimal("0.5"), "USD", "BOX", {})
    assert [row["attributes"].obj for row in copied(fake_session)] == [{"brand": "Dell"}, {}]


def test_create_of_no_products_touches_nothing(fake_session):
    assert create_products(fake_session, []) == CreatedProducts([], [])
    assert fake_session.events == []


def test_create_refuses_repeated_skus_without_touching_the_database(fake_session, payload):
    # The API rejects these. Called directly, the service must not report its own
    # repeat as a product taken by stored data.
    with pytest.raises(ValueError, match="distinct"):
        create_products(fake_session, commands(payload, "A-1", "B-2", " a-1 "))
    assert fake_session.events == []


@pytest.mark.parametrize("error", [
    psycopg.errors.CheckViolation("violates check constraint"),       # not a SKU conflict
    psycopg.errors.UniqueViolation("violates pk_products"),           # ON CONFLICT covers only the SKU
    psycopg.OperationalError("server closed the connection"),
    OperationalError("COMMIT", {}, Exception("server closed the connection")),
], ids=["check-violation", "other-unique-violation", "driver", "sqlalchemy"])
def test_create_propagates_database_failures_and_stores_nothing(fake_session, payload, error):
    fake_session.commit_error = error
    with pytest.raises(type(error)):
        create_products(fake_session, commands(payload, "A-1", "B-2"))
    assert fake_session.copied == []
    assert ("commit",) not in fake_session.events


# ---------------------------------------------------------------------------
# get_product
# ---------------------------------------------------------------------------

def test_get_returns_the_product(fake_session):
    product = Product(id=uuid4())
    fake_session.results.append(product)
    assert get_product(fake_session, product.id) is product


def test_get_looks_up_the_requested_id_and_excludes_deleted_products(fake_session):
    product_id = uuid4()
    fake_session.results.append(Product(id=product_id))
    get_product(fake_session, product_id)
    (statement,) = fake_session.statements
    assert has_criterion(statement, Product.id == product_id)
    assert not has_criterion(statement, Product.id == uuid4())
    assert has_criterion(statement, NOT_DELETED)


def test_get_raises_not_found_for_missing_or_deleted_products(fake_session):
    # The query excludes deleted rows, so both cases arrive as "no row".
    product_id = uuid4()
    fake_session.results.append(None)
    with pytest.raises(ProductNotFound) as raised:
        get_product(fake_session, product_id)
    assert raised.value.product_id == product_id


# ---------------------------------------------------------------------------
# list_products
# ---------------------------------------------------------------------------

def run_list(fake_session, total, rows=(), **params):
    fake_session.results += [total, list(rows)]
    return list_products(fake_session, query(**params))


def test_list_reads_count_and_page_from_one_snapshot(fake_session):
    run_list(fake_session, total=1, rows=[Product(id=uuid4())])
    kinds = [event[0] for event in fake_session.events]
    # One transaction holds both queries (FakeSession rejects queries outside one) ...
    assert kinds.count("begin") == 1
    assert kinds.count("scalar") + kinds.count("scalars") == 2
    # ... and REPEATABLE READ is chosen before its first query, when it can still apply.
    first_query = min(kinds.index("scalar"), kinds.index("scalars"))
    assert ("connection", {"isolation_level": "REPEATABLE READ"}) in fake_session.events[:first_query]


def test_list_returns_the_page_and_total(fake_session):
    rows = [Product(id=uuid4()), Product(id=uuid4())]
    assert run_list(fake_session, total=41, rows=rows) == ProductSlice(rows, 41)


@pytest.mark.parametrize("params", [
    {},
    {"search": "   ", "category": ""},
    {"search": "ring binder", "category": "Office_Supplies", "minPrice": "10", "maxPrice": "50.5", "currency": "EUR"},
])
def test_list_count_and_page_use_identical_criteria(fake_session, params):
    # totalItems must describe the same rows that are paged through.
    run_list(fake_session, total=1, **params)
    count, page = fake_session.statements
    assert has_criterion(count, NOT_DELETED)
    assert count.whereclause.compare(page.whereclause)


def test_list_without_filters_only_excludes_deleted_products(fake_session):
    run_list(fake_session, total=0, search="   ", category="")
    count = fake_session.statements[0]
    assert count.whereclause.compare(NOT_DELETED)


@pytest.mark.parametrize("direction", ["asc", "desc"])
@pytest.mark.parametrize("sort", list(SORT_COLUMNS))
def test_list_breaks_ties_by_id_in_the_sort_direction(fake_session, sort, direction):
    run_list(fake_session, total=1, sort=sort, direction=direction)
    keyword = direction.upper()
    assert order_keys(fake_session.statements[1]) == [
        (f"products.{SORT_COLUMNS[sort]}", keyword), ("products.id", keyword),
    ]


# ---------------------------------------------------------------------------
# soft_delete_products
# ---------------------------------------------------------------------------

CREATED = datetime(2025, 3, 1, 12, 0, tzinfo=UTC)


def active_product(**changes) -> Product:
    """A stored product that is not deleted, as the locking query returns it."""
    values = dict(
        id=uuid4(), sku="LAP-DELL-1", status="ACTIVE", created_at=CREATED,
        updated_at=CREATED + timedelta(days=1), deleted_at=None, version=3,
    )
    return Product(**values | changes)


def run_delete(fake_session, requested, found):
    """Soft-delete the `requested` IDs while the locking query returns the `found` rows."""
    fake_session.results.append(found)
    return soft_delete_products(fake_session, requested)


def test_delete_marks_every_product_deleted_in_one_transaction(fake_session):
    products = [active_product(), active_product(status="INACTIVE"), active_product(status="DISCONTINUED")]
    before = datetime.now(UTC)
    run_delete(fake_session, [product.id for product in products], products)
    after = datetime.now(UTC)

    kinds = [event[0] for event in fake_session.events]
    assert kinds.count("begin") == 1
    assert kinds[-1] == "commit"
    # Only the status and the timestamps change: rows are kept, not removed.
    for product in products:
        assert product.status == "DELETED"
        assert before <= product.deleted_at <= after
        assert product.updated_at == product.deleted_at
        assert product.created_at == CREATED
        assert product.version == 3                     # left to the mapper, which increments it on flush
    # One deletion time for the whole batch.
    assert len({product.deleted_at for product in products}) == 1


def test_delete_locks_the_requested_products_that_are_not_deleted(fake_session):
    ids = [uuid4(), uuid4()]
    run_delete(fake_session, ids, [active_product(id=product_id) for product_id in ids])
    (statement,) = fake_session.statements
    assert has_criterion(statement, Product.id.in_(ids))
    assert not has_criterion(statement, Product.id.in_(ids[:1]))
    assert has_criterion(statement, NOT_DELETED)
    # Locking in id order keeps concurrent requests with overlapping IDs free of deadlocks.
    assert order_keys(statement) == [("products.id",)]
    assert str(statement.compile(dialect=postgresql.dialect())).endswith(" FOR UPDATE")


def test_delete_runs_at_read_committed(fake_session):
    product = active_product()
    run_delete(fake_session, [product.id], [product])
    kinds = [event[0] for event in fake_session.events]
    # Chosen before the first query, when it can still apply to the transaction.
    assert ("connection", {"isolation_level": "READ COMMITTED"}) in fake_session.events[:kinds.index("scalars")]


@pytest.mark.parametrize("found", [[], [1], [0, 2]], ids=["none-found", "one-found", "two-found"])
def test_delete_with_missing_products_changes_nothing(fake_session, found):
    # The query skips deleted rows, so missing and already deleted products look alike.
    products = [active_product() for _ in range(3)]
    with pytest.raises(ProductsNotFound) as raised:
        run_delete(fake_session, [product.id for product in products], [products[index] for index in found])
    # Every missing ID is reported, in request order.
    assert raised.value.product_ids == [product.id for index, product in enumerate(products) if index not in found]
    assert ("commit",) not in fake_session.events
    for product in products:
        assert (product.status, product.deleted_at, product.updated_at) == ("ACTIVE", None, CREATED + timedelta(days=1))


def test_delete_reports_missing_ids_in_request_order(fake_session):
    first, second, third = uuid4(), uuid4(), uuid4()
    with pytest.raises(ProductsNotFound) as raised:
        run_delete(fake_session, [third, first, second], [active_product(id=first)])
    assert raised.value.product_ids == [third, second]


def test_delete_never_moves_updated_at_backwards(fake_session):
    # Another server whose clock runs ahead last wrote this row "in the future".
    future = datetime.now(UTC) + timedelta(hours=1)
    ahead, current = active_product(updated_at=future), active_product()
    before = datetime.now(UTC)
    run_delete(fake_session, [ahead.id, current.id], [ahead, current])
    assert ahead.deleted_at == ahead.updated_at == future
    assert before <= current.deleted_at == current.updated_at <= datetime.now(UTC)


def test_delete_time_is_taken_after_the_rows_are_locked(fake_session):
    product = active_product()
    locked = []

    def rows():
        # The lock can wait for concurrent transactions; the deletion time must follow it.
        time.sleep(0.002)
        locked.append(datetime.now(UTC))
        yield product

    run_delete(fake_session, [product.id], rows())
    assert product.deleted_at >= locked[0]


def test_delete_propagates_database_failures(fake_session):
    product = active_product()
    fake_session.commit_error = OperationalError("UPDATE", {}, Exception("server closed the connection"))
    with pytest.raises(OperationalError):
        run_delete(fake_session, [product.id], [product])
