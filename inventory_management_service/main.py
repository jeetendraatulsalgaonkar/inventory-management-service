import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from inventory_management_service.db import get_session
from inventory_management_service.migration import run_migrations
from inventory_management_service.models import Product
from inventory_management_service.schemas import (
    SKU,
    CreateProduct,
    CreateProducts,
    CreateProductsResult,
    DeleteProducts,
    ProductPage,
    ProductQuery,
    ProductResponse,
)
from inventory_management_service.service import (
    NewProduct,
    ProductNotFound,
    ProductsNotFound,
    create_products,
    get_product,
    list_products,
    soft_delete_products,
)

@asynccontextmanager
async def lifespan(app):
    await run_in_threadpool(run_migrations)
    yield


app = FastAPI(title="Inventra Inventory Management", version="0.1.0", lifespan=lifespan)
PRODUCTS = "/api/v1/products"
PROBLEM_MEDIA = "application/problem+json"
logger = logging.getLogger(__name__)


def problem(request, status, detail, *, kind=None, title=None, headers=None, **extensions):
    return JSONResponse(
        {
            "type": f"urn:inventra:problem:{kind}" if kind else "about:blank",
            "title": title or HTTPStatus(status).phrase,
            "status": status,
            "detail": detail,
            "instance": request.url.path,
            **extensions,
        },
        status_code=status,
        media_type=PROBLEM_MEDIA,
        headers=headers,
    )


class InvalidBody(Exception):
    """A 400 for the request body. ``malformed`` selects the problem type; ``detail``
    replaces the default detail of that type."""

    def __init__(self, errors=None, malformed=True, detail=None):
        self.errors = errors or []
        self.malformed = malformed
        self.detail = detail


@app.exception_handler(InvalidBody)
async def invalid_body(request, error):
    extensions = {"errors": error.errors} if error.errors else {}
    if error.malformed:
        return problem(
            request, 400, error.detail or "The request body is missing or has invalid JSON fields or types.",
            kind="malformed-request", title="Malformed request body", **extensions,
        )
    return problem(
        request, 400, error.detail or f"The request contains {len(error.errors)} invalid field(s).",
        kind="validation-error", title="Validation failed", **extensions,
    )


@app.exception_handler(ProductNotFound)
async def not_found(request, error):
    return problem(
        request, 404, f"No product with ID '{error.product_id}' exists.",
        kind="product-not-found", title="Product not found", productId=str(error.product_id),
    )


@app.exception_handler(ProductsNotFound)
async def products_not_found(request, error):
    # Like Get, this does not distinguish deleted products from ones that never existed.
    return problem(
        request, 404,
        f"{len(error.product_ids)} requested product(s) do not exist or are already deleted. "
        "No product was deleted.",
        kind="products-not-found", title="Products not found",
        productIds=[str(product_id) for product_id in error.product_ids],
    )


@app.exception_handler(RequestValidationError)
async def invalid_parameters(request, error):
    # Only path and query parameters reach FastAPI validation; parse_body validates
    # request bodies itself. Report them like invalid body fields.
    violations = sorted(
        (
            {
                "field": ".".join(str(part) for part in item["loc"][1:]) or str(item["loc"][0]),
                "message": item["msg"].removeprefix("Value error, "),
            }
            for item in error.errors()
        ),
        key=lambda item: (item["field"], item["message"]),
    )
    return problem(
        request, 400, f"The request contains {len(violations)} invalid parameter(s).",
        kind="validation-error", title="Validation failed", errors=violations,
    )


@app.exception_handler(HTTPException)
async def http_error(request, error):
    return problem(request, error.status_code, error.detail, headers=error.headers)


@app.exception_handler(Exception)
async def unexpected(request, error):
    logger.error("Request failed: %s %s", request.method, request.url.path, exc_info=error)
    return problem(request, 500, "An unexpected error occurred.")


def reject_constant(token):
    raise ValueError("Non-finite JSON number")


MISSING = object()


async def read_body(request: Request, content: str) -> bytes:
    """Return the raw body, rejecting a body without a JSON media type (415).
    ``content`` names what the client sends, for the 415 detail."""
    body = await request.body()
    media = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if body and media != "application/json" and not (
        media.startswith("application/") and media.endswith("+json")
    ):
        raise HTTPException(415, f"Send the {content} as JSON.")
    return body


def parse_json(body: bytes, invalid_detail: str | None = None):
    """Return the parsed JSON body, or MISSING if it is empty or only whitespace."""
    if not body.strip():
        return MISSING
    try:
        return json.loads(body, parse_float=Decimal, parse_constant=reject_constant)
    except (ValueError, RecursionError, InvalidOperation) as error:
        raise InvalidBody(detail=invalid_detail) from error


def location_key(loc):
    """Sort key for error locations: list indexes numerically, so 2 precedes 10."""
    return tuple((0, part, "") if isinstance(part, int) else (1, 0, str(part)) for part in loc)


def text_for_json(value: str) -> str:
    # Invalid input can contain lone UTF-16 surrogates, which cannot be encoded as UTF-8.
    return value.encode("utf-8", "replace").decode("utf-8")


def field_errors(error: ValidationError) -> list[dict]:
    """Every invalid field of a Pydantic error, sorted by location, then message."""
    errors = error.errors(include_input=False, include_context=False, include_url=False)
    errors.sort(key=lambda item: (location_key(item["loc"]), item["msg"]))
    return [
        {"field": text_for_json(".".join(str(part) for part in item["loc"])), "message": item["msg"].removeprefix("Value error, ")}
        for item in errors
    ]


def validation_failure(error: ValidationError) -> InvalidBody:
    """Translate a Pydantic error into a 400 listing every invalid field."""
    malformed = any(
        item["type"] == "extra_forbidden" or item["type"].endswith("_type")
        for item in error.errors(include_input=False, include_context=False, include_url=False)
    )
    return InvalidBody(field_errors(error), malformed)


async def parse_body[Model: BaseModel](request: Request, model: type[Model], content: str) -> Model:
    """Validate a JSON object body. A missing body, JSON null, or any other non-object
    is malformed. ``content`` names what the client sends, for the 415 detail."""
    payload = parse_json(await read_body(request, content))
    if not isinstance(payload, dict):
        raise InvalidBody()
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        raise validation_failure(error) from error


def json_type(value) -> str:
    """The JSON type of a scalar body; null, arrays, and objects are handled before."""
    if isinstance(value, str):
        return "string"
    if isinstance(value, bool):
        return "boolean"
    return "number"


def reported_sku(item) -> str | None:
    """The SKU of a rejected product as the response reports it: canonical when it is
    valid, as sent when it is an invalid string, and None otherwise."""
    sku = item.get("sku") if isinstance(item, dict) else None
    if not isinstance(sku, str):
        return None
    stripped = sku.strip()
    if len(sku) <= 64 and SKU.fullmatch(stripped):
        return stripped.upper()
    return text_for_json(sku)


# The clock for processing times; tests replace it to simulate long requests.
clock = time.perf_counter


def processing_time(seconds: float) -> str:
    """A duration for people: "12.47 seconds" under a minute, "2 minutes, 5 seconds" from
    a minute on. It is rounded before the unit is chosen, so 59.996 seconds is "1 minute,
    0 seconds", never "60.00 seconds"."""
    if round(seconds, 2) < 60:
        return f"{seconds:.2f} seconds"
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes} minute{'' if minutes == 1 else 's'}, {rest} second{'' if rest == 1 else 's'}"


# Why a product was rejected. The response lists only the SKUs of rejected products;
# the reasons decide between 409 and 400 when nothing was created, and are counted in
# its detail.
INVALID = "invalid"                 # breaks the validation rules, or is not a JSON object
DUPLICATE_SKU = "duplicate-sku"     # a stored product, possibly soft-deleted, uses the SKU
REPEATED_SKU = "repeated-sku"       # an earlier valid product of the request uses the SKU


@dataclass
class Submission:
    """A create request after validation. Every product is either accepted, to be
    stored if its SKU is free, or already rejected as (index, sku, reason). Both lists
    are in request order. ``started`` is when the complete body had been received."""

    accepted: list[tuple[int, CreateProduct]]
    rejected: list[tuple[int, str | None, str]]
    started: float = 0.0                # set by parse_products once the body is received


EXPECTED_PRODUCTS = "Send a JSON array of at least 1 product."


def validate_products(body: bytes) -> Submission:
    """Parse and validate the body of a create request: a non-empty JSON array of products.

    A body that is not such an array is rejected as a whole (400). Otherwise each product
    is validated on its own: an invalid product, or one that repeats the SKU of an earlier
    valid product of the request, is rejected, and the others are accepted.

    This is CPU-bound work proportional to the number of products, so it runs in a
    worker thread instead of the event loop, which keeps serving other requests.
    """
    payload = parse_json(body, f"The request body is not valid JSON. {EXPECTED_PRODUCTS}")
    if payload is MISSING:
        raise InvalidBody(detail=f"The request body is missing. {EXPECTED_PRODUCTS}")
    if payload is None:
        raise InvalidBody(detail=f"The request body is null. {EXPECTED_PRODUCTS}")
    if isinstance(payload, dict):
        raise InvalidBody(detail=(
            "The request body must be a JSON array of products, not a single product object. "
            "To create one product, send an array that contains it."
        ))
    if not isinstance(payload, list):
        raise InvalidBody(detail=f"The request body must be a JSON array of products, not a JSON {json_type(payload)}.")
    if not payload:
        raise InvalidBody(malformed=False, detail=f"The product list is empty. {EXPECTED_PRODUCTS}")
    accepted, rejected, first_with_sku = [], [], {}
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            rejected.append((index, None, INVALID))
            continue
        try:
            command = CreateProduct.model_validate(item)
        except ValidationError:
            rejected.append((index, reported_sku(item), INVALID))
            continue
        if first_with_sku.setdefault(command.sku, index) != index:
            rejected.append((index, command.sku, REPEATED_SKU))
            continue
        accepted.append((index, command))
    return Submission(accepted, rejected)


async def parse_products(request: Request) -> Submission:
    body = await read_body(request, "products")
    started = clock()                   # processing time excludes receiving the body
    submission = await run_in_threadpool(validate_products, body)
    submission.started = started
    return submission


async def parse_product_ids(request: Request) -> DeleteProducts:
    return await parse_body(request, DeleteProducts, "product IDs")


def problem_docs(descriptions, **extensions):
    return {
        code: {
            "description": description,
            "content": {
                PROBLEM_MEDIA: {
                    "schema": {
                        "type": "object",
                        "required": ["type", "title", "status", "detail", "instance"],
                        "properties": {
                            "type": {"type": "string"},
                            "title": {"type": "string"},
                            "status": {"type": "integer"},
                            "detail": {"type": "string"},
                            "instance": {"type": "string"},
                            **extensions,
                            "errors": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "field": {"type": "string"},
                                        "message": {"type": "string"},
                                    },
                                },
                            },
                        },
                    }
                }
            },
        }
        for code, description in descriptions.items()
    }


# The 400 and 409 responses of create carry the outcome members of its 201 response.
OUTCOME_DOCS = {
    "createdCount": {"type": "integer"},
    "rejectedCount": {"type": "integer"},
    "createdProducts": {"type": "array", "maxItems": 0},
    "rejectedProducts": {"type": "array", "items": {"type": ["string", "null"]}},
    "processingTime": {"type": "string", "examples": ["0.94 seconds", "2 minutes, 5 seconds"]},
}

# Parsing the body ourselves preserves every digit before validation. Move the
# generated request schema definitions into OpenAPI's shared component registry.
request_schema = CreateProducts.model_json_schema(ref_template="#/components/schemas/{model}")
request_definitions = request_schema.pop("$defs", {})


@app.post(
    PRODUCTS,
    status_code=201,
    response_model=CreateProductsResult,
    responses={
        201: {"description": (
            "At least one product was created. The SKUs of the created products are in "
            "createdProducts; those of products that are invalid or whose SKU is taken are in "
            "rejectedProducts."
        )},
        **problem_docs({400: (
            "Missing, null, or empty body, a body that is not an array, or invalid JSON; or every "
            "product is invalid, with the outcome members of the 201 response. Nothing was created."
        )}, **OUTCOME_DOCS),
        **problem_docs({409: (
            "No product was created, and at least one was rejected because its SKU is already used, "
            "also by a soft-deleted product. The outcome members of the 201 response list every rejection."
        )}, **OUTCOME_DOCS),
        **problem_docs({415: "Unsupported media type", 500: "Unexpected server error"}),
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": request_schema}},
        }
    },
    tags=["Products"],
    summary="Create products",
    description=(
        "Creates any number of products (at least one), sent as a JSON array. Each product is "
        "created or rejected on its own: a product is rejected when it is invalid, when a stored "
        "product (also a soft-deleted one) uses its SKU, or when an earlier product of the request "
        "uses its SKU. All created products are stored in one transaction. The response counts the "
        "created and rejected products, lists their SKUs, and reports the server's processing time. "
        "It is 201 if at least one product was created. If none was created, it is 409 when a SKU "
        "was taken, and 400 when every product is invalid."
    ),
)
def post_products(
    submission: Annotated[Submission, Depends(parse_products)],
    session: Annotated[Session, Depends(get_session)],
    request: Request,
):
    result = create_products(session, [command for _, command in submission.accepted])
    taken = set(result.taken)
    duplicates = [(index, command.sku, DUPLICATE_SKU) for index, command in submission.accepted if command.sku in taken]
    rejected = sorted(submission.rejected + duplicates, key=lambda rejection: rejection[0])
    return outcome_response(request, result.created, rejected, submission.started)


def outcome_response(request: Request, created: list[NewProduct], rejected: list[tuple], started: float) -> Response:
    """201 if any product was created; otherwise 409 if a SKU was taken, else 400.
    All three carry the same outcome members."""
    outcome = {
        "createdCount": len(created),
        "rejectedCount": len(rejected),
        "createdProducts": [product.sku for product in created],
        "rejectedProducts": [sku for _, sku, _ in rejected],
        "processingTime": processing_time(clock() - started),
    }
    if created:
        # Several resources can be created, so there is no single Location.
        return json_response(encode(outcome), status_code=201)
    invalid = sum(reason == INVALID for _, _, reason in rejected)
    conflicts = len(rejected) - invalid
    if conflicts:
        also_invalid = f" and {invalid} product(s) are invalid" if invalid else ""
        return problem(
            request, 409,
            f"No product was created: {conflicts} product(s) have a SKU that is already used{also_invalid}.",
            kind="duplicate-sku", title="Duplicate SKU", **outcome,
        )
    return problem(
        request, 400, f"No product was created: all {invalid} product(s) are invalid.",
        kind="validation-error", title="Validation failed", **outcome,
    )


# The standard library's C encoder, with the same output as json.dumps defaults.
encode = json.JSONEncoder().encode


def exact_amount(amount: Decimal) -> str:
    """The amount as an exact JSON number literal, without insignificant zeros
    (249.0000 -> 249), never in exponent notation, and without losing any digit."""
    return format(amount.normalize(), "f")


@lru_cache(maxsize=4096)
def timestamp_json(value: datetime) -> str:
    # The driver returns timestamptz in the session time zone; the API emits UTC.
    # Cached: the products of one create request, for example, share one timestamp.
    return encode(value.astimezone(UTC).isoformat().replace("+00:00", "Z"))


def product_json(product: Product) -> str:
    """Serialize a product for every response: create, get by ID, and list items.

    Sharing one serializer keeps the representations identical. The id comes first
    so that clients and Swagger UI show the identifier before the product details.
    The JSON is assembled from values encoded by the standard library's C encoder,
    which keeps large responses fast. The price amount is written as an exact JSON
    number literal, which no standard encoder can do for a Decimal.
    """
    return (
        f'{{"id": "{product.id}", "sku": {encode(product.sku)}, '
        f'"name": {encode(product.name)}, "description": {encode(product.description)}, '
        f'"category": {encode(product.category)}, '
        f'"price": {{"amount": {exact_amount(product.price_amount)}, "currency": {encode(product.price_currency)}}}, '
        f'"unitOfMeasure": {encode(product.unit_of_measure)}, "attributes": {encode(product.attributes)}, '
        f'"status": {encode(product.status)}, "createdAt": {timestamp_json(product.created_at)}, '
        f'"updatedAt": {timestamp_json(product.updated_at)}, "version": {int(product.version)}}}'
    )


def products_json(products) -> str:
    return "[" + ", ".join(map(product_json, products)) + "]"


def json_response(content: str, status_code=200, headers=None) -> Response:
    return Response(content, status_code=status_code, media_type="application/json", headers=headers)


def product_query(query: Annotated[ProductQuery, Query()]) -> ProductQuery:
    if query.min_price is not None and query.max_price is not None and query.min_price > query.max_price:
        raise RequestValidationError([{
            "type": "value_error",
            "loc": ("query", "minPrice"),
            "msg": "must not be greater than maxPrice",
            "input": str(query.min_price),
        }])
    return query


read_problem_responses = problem_docs({
    400: "Invalid path or query parameter",
    500: "Unexpected server error",
})


@app.get(
    PRODUCTS,
    response_model=ProductPage,
    responses=read_problem_responses,
    tags=["Products"],
    summary="List products",
    description=(
        "Returns one page of products that are not soft-deleted. Filters combine with AND. "
        "Ties in the sort order are broken by id, so the order is deterministic: while the "
        "data does not change, consecutive pages neither repeat nor omit products. Each page "
        "is computed when it is requested, so products created, updated, or soft-deleted "
        "between requests can make later pages repeat or omit products."
    ),
)
def get_products(
    query: Annotated[ProductQuery, Depends(product_query)],
    session: Annotated[Session, Depends(get_session)],
):
    result = list_products(session, query)
    return json_response(
        f'{{"items": {products_json(result.items)}, "page": {query.page}, "size": {query.size}, '
        f'"totalItems": {result.total}, "totalPages": {-(-result.total // query.size)}}}'
    )


@app.get(
    PRODUCTS + "/{productId}",
    response_model=ProductResponse,
    responses=problem_docs({
        400: "Malformed product ID",
        404: "Product does not exist or is deleted",
        500: "Unexpected server error",
    }, productId={"type": "string", "format": "uuid"}),
    tags=["Products"],
    summary="Get a product by ID",
)
def get_product_by_id(
    product_id: Annotated[UUID, Path(alias="productId", description="Product UUID.")],
    session: Annotated[Session, Depends(get_session)],
):
    return json_response(product_json(get_product(session, product_id)))


delete_request_schema = DeleteProducts.model_json_schema(ref_template="#/components/schemas/{model}")


@app.delete(
    PRODUCTS,
    status_code=204,
    responses={
        204: {"description": "Every listed product was marked as deleted"},
        **problem_docs({400: "Missing or null body, no product IDs, or another invalid request"}),
        **problem_docs(
            {404: "A listed product does not exist or is already deleted. Nothing was deleted."},
            productIds={"type": "array", "items": {"type": "string", "format": "uuid"}},
        ),
        **problem_docs({415: "Unsupported media type", 500: "Unexpected server error"}),
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": delete_request_schema}},
        }
    },
    tags=["Products"],
    summary="Soft-delete products",
    description=(
        "Marks every listed product as deleted: its status becomes DELETED. The products stay "
        "stored, but Get and List no longer return them, and their SKUs stay reserved. The "
        "request is atomic: if any listed product does not exist or is already deleted, "
        "nothing is deleted and the 404 response lists those IDs in productIds."
    ),
)
def delete_products(
    command: Annotated[DeleteProducts, Depends(parse_product_ids)],
    session: Annotated[Session, Depends(get_session)],
):
    soft_delete_products(session, command.product_ids)
    return Response(status_code=204)


default_openapi = app.openapi


def openapi():
    schema = default_openapi()
    components = schema["components"]["schemas"]
    for name, definition in request_definitions.items():
        # Price has a distinct response representation. Unit is shared.
        components.setdefault(name, definition)
    product_schema = components["ProductResponse"]
    product_schema["properties"]["price"] = {"$ref": "#/components/schemas/PriceResponse"}
    # ProductResponse inherits the request fields first. List id first, matching
    # product_json, so Swagger UI examples have the same order as real responses.
    properties = product_schema["properties"]
    product_schema["properties"] = {"id": properties.pop("id"), **properties}
    product_schema["required"] = ["id", *(name for name in product_schema["required"] if name != "id")]
    components["PriceResponse"] = {
        "type": "object",
        "required": ["amount", "currency"],
        "properties": {
            "amount": {"type": "number", "minimum": 0},
            "currency": {"type": "string", "pattern": "^[A-Z]{3}$"},
        },
    }
    components["Price"] = request_definitions["Price"]
    # Parameter validation failures are reported as 400 problems, not FastAPI's 422.
    for path in schema["paths"].values():
        for operation in path.values():
            operation["responses"].pop("422", None)
    components.pop("HTTPValidationError", None)
    components.pop("ValidationError", None)
    return schema


app.openapi = openapi
