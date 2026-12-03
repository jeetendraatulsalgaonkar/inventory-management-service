import re
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from iso4217 import Currency
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, RootModel, StrictStr, field_validator


# Validation runs for every product of a request, which can hold thousands, so the
# patterns are compiled once and the common cases take a fast path.
SURROGATE = re.compile(r"[\ud800-\udfff]")
SKU = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
DECIMAL_TEXT = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
CURRENCY_CODES = frozenset(currency.code for currency in Currency)


def postgres_text(value: str) -> str:
    # ASCII text cannot contain surrogates, so only other text needs the search.
    if "\0" in value or (not value.isascii() and SURROGATE.search(value)):
        raise ValueError("must contain valid Unicode text without NUL")
    return value


def iso_currency(value: str) -> str:
    if value not in CURRENCY_CODES:
        Currency(value)                 # raises the library's error for an unknown code
    return value


def nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


Text = Annotated[StrictStr, AfterValidator(postgres_text)]
Nonblank = Annotated[Text, AfterValidator(nonblank)]
AttributeKey = Annotated[Nonblank, Field(max_length=64)]
AttributeValue = Annotated[Text, Field(max_length=255)]


class Unit(StrEnum):
    PIECE = "PIECE"
    BOX = "BOX"
    PACK = "PACK"
    PALLET = "PALLET"
    GRAM = "GRAM"
    KILOGRAM = "KILOGRAM"
    MILLILITER = "MILLILITER"
    LITER = "LITER"
    CENTIMETER = "CENTIMETER"
    METER = "METER"
    SQUARE_METER = "SQUARE_METER"
    CUBIC_METER = "CUBIC_METER"


class Price(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Decimal = Field(ge=0, max_digits=19, decimal_places=4, allow_inf_nan=False)
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")

    @field_validator("amount", mode="before")
    @classmethod
    def decimal_input(cls, value):
        if type(value) not in (int, Decimal, str):
            raise ValueError("must be a decimal amount")
        if isinstance(value, str) and not DECIMAL_TEXT.fullmatch(value):
            raise ValueError("must be a decimal amount")
        return value

    @field_validator("amount")
    @classmethod
    def raw_scale(cls, value: Decimal) -> Decimal:
        if value.as_tuple().exponent < -4:
            raise ValueError("must have at most 4 fractional digits")
        return value

    @field_validator("currency")
    @classmethod
    def iso_currency(cls, value: str) -> str:
        return iso_currency(value)


class CreateProduct(BaseModel):
    model_config = ConfigDict(extra="forbid", loc_by_alias=True)

    sku: Nonblank = Field(max_length=64)
    name: Nonblank = Field(max_length=255)
    description: Text | None = Field(default=None, max_length=2000)
    category: Nonblank = Field(max_length=100)
    price: Price
    unit_of_measure: Unit = Field(alias="unitOfMeasure")
    attributes: dict[AttributeKey, AttributeValue] = Field(max_length=50)

    @field_validator("sku")
    @classmethod
    def canonical_sku(cls, value: str) -> str:
        stripped = value.strip()
        if not SKU.fullmatch(stripped):
            raise ValueError("must start with a letter or digit and use only letters, digits, '.', '_' or '-'")
        return stripped.upper()


class CreateProducts(RootModel[list[CreateProduct]]):
    """Body of the create request: a JSON array of the products to create."""

    root: list[CreateProduct] = Field(
        min_length=1,
        description=(
            "Products to create: at least one, with no upper limit. Each product is accepted "
            "or rejected on its own: invalid products, products whose SKU is already used, and "
            "products that repeat the SKU of an earlier product of the request are rejected, "
            "and the others are created."
        ),
    )


MAX_DELETE_BATCH = 100


class DeleteProducts(BaseModel):
    """Body of the soft-delete request: the IDs of the products to mark as deleted."""

    model_config = ConfigDict(extra="forbid", loc_by_alias=True)

    product_ids: list[UUID] = Field(
        alias="productIds",
        min_length=1,
        max_length=MAX_DELETE_BATCH,
        description=f"IDs of the products to soft-delete: 1 to {MAX_DELETE_BATCH}, each at most once.",
        json_schema_extra={"uniqueItems": True},
    )

    @field_validator("product_ids")
    @classmethod
    def distinct(cls, value: list[UUID]) -> list[UUID]:
        # Compare parsed UUIDs, so different spellings of one ID also count as a repeat.
        seen, repeated = set(), []
        for product_id in value:
            if product_id in seen and product_id not in repeated:
                repeated.append(product_id)
            seen.add(product_id)
        if repeated:
            raise ValueError("must not repeat a product ID: " + ", ".join(map(str, repeated)))
        return value


class ProductResponse(CreateProduct):
    id: UUID
    # Create always returns ACTIVE. Reads can also return the other non-deleted
    # statuses allowed by ck_products_status; DELETED products are never returned.
    status: Literal["ACTIVE", "INACTIVE", "DISCONTINUED"]
    created_at: datetime = Field(alias="createdAt")
    updated_at: datetime = Field(alias="updatedAt")
    version: int


class CreateProductsResult(BaseModel):
    """Outcome of a create request. Every product of the request is either created or rejected."""

    created_count: int = Field(alias="createdCount")
    rejected_count: int = Field(alias="rejectedCount")
    created_products: list[str] = Field(
        alias="createdProducts", description="SKUs of the created products, in request order.",
    )
    rejected_products: list[str | None] = Field(alias="rejectedProducts", description=(
        "SKUs of the rejected products, one per rejected product, in request order. A SKU is "
        "canonical (trimmed and uppercased) when it is valid, as sent when it is an invalid "
        "string, and null when it is missing or not a string."
    ))
    processing_time: str = Field(
        alias="processingTime",
        pattern=r"^([0-9]+\.[0-9]{2} seconds|[0-9]+ minutes?, [0-9]+ seconds?)$",
        examples=["0.94 seconds", "2 minutes, 5 seconds"],
        description=(
            "Time the server spent on the request, from receiving the complete body to building "
            "the response: parsing, validation, storage, and the response itself. Network "
            "transfer is not included. Under a minute, it is seconds with two decimals, such as "
            "\"12.47 seconds\"; from a minute on, whole minutes and seconds, such as "
            "\"2 minutes, 5 seconds\"."
        ),
    )


class ProductSort(StrEnum):
    NAME = "name"
    SKU = "sku"
    CATEGORY = "category"
    PRICE = "price"
    CREATED_AT = "createdAt"
    UPDATED_AT = "updatedAt"


class SortDirection(StrEnum):
    ASC = "asc"
    DESC = "desc"


def blank_to_none(value: str | None) -> str | None:
    return (value or "").strip() or None


Amount = Annotated[Decimal, Field(ge=0, max_digits=19, decimal_places=4, allow_inf_nan=False)]


class ProductQuery(BaseModel):
    """Query parameters of the product list. Unknown parameters are rejected."""

    model_config = ConfigDict(extra="forbid")

    page: int = Field(1, ge=1, le=2_147_483_647, description="1-based page number.")
    size: int = Field(20, ge=1, le=100, description="Products per page, at most 100.")
    search: Annotated[Text | None, AfterValidator(blank_to_none)] = Field(
        None,
        max_length=255,
        description=(
            "Case-insensitive search. Every whitespace-separated term must occur in the "
            "SKU, name, or description. Blank means no filter."
        ),
    )
    category: Annotated[Text | None, AfterValidator(blank_to_none)] = Field(
        None, max_length=100, description="Exact category, case-insensitive. Blank means no filter.",
    )
    min_price: Amount | None = Field(None, alias="minPrice", description="Inclusive lower bound on price.amount.")
    max_price: Amount | None = Field(None, alias="maxPrice", description="Inclusive upper bound on price.amount.")
    currency: StrictStr | None = Field(
        None,
        pattern=r"^[A-Z]{3}$",
        description="ISO 4217 price currency. Price bounds compare amounts without conversion.",
    )
    sort: ProductSort = Field(ProductSort.NAME, description="Sort field. Ties are broken by id.")
    direction: SortDirection = Field(SortDirection.ASC, description="Sort direction.")

    @field_validator("currency")
    @classmethod
    def iso_currency(cls, value: str | None) -> str | None:
        return value if value is None else iso_currency(value)


class ProductPage(BaseModel):
    items: list[ProductResponse]
    page: int
    size: int
    total_items: int = Field(alias="totalItems")
    total_pages: int = Field(alias="totalPages")
