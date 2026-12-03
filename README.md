# Inventory Management Service

Inventory Management Service is a product catalog API built with Python 3.12 or newer, FastAPI, Pydantic v2, SQLAlchemy 2.0, PostgreSQL 18, and Alembic. It implements **Create Products** (one or more per request), **Get Product by ID**, **List Products** with search, filters, sorting, and pagination, and **Soft-delete Products**. New products use the standard-library UUIDv4 generator. Existing UUIDv7 identifiers remain valid; no database migration is needed. The schema uses no PostgreSQL 17/18-specific features; the full test suite also passes on PostgreSQL 16.

## Run Python directly on Windows

Install Python 3.12 or newer and PostgreSQL 18, and start the local PostgreSQL service. Using `psql` or pgAdmin as a PostgreSQL administrator, create a development role and an empty database once:

```sql
CREATE ROLE inventra LOGIN PASSWORD 'inventra_dev';
CREATE DATABASE inventra OWNER inventra;
```

These credentials are for local development. From the project root, run the following PowerShell commands, adjusting `DATABASE_URL` if your local credentials or port differ:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
$env:DATABASE_URL = 'postgresql+psycopg://inventra:inventra_dev@127.0.0.1:5432/inventra?connect_timeout=5'
.\.venv\Scripts\python.exe -m uvicorn inventory_management_service.main:app --reload
```

Open [Swagger UI](http://localhost:8000/docs) to try requests, [ReDoc](http://localhost:8000/redoc) for the API reference, or [OpenAPI JSON](http://localhost:8000/openapi.json) to import into an API client. Stop the server with Ctrl+C. Set `DATABASE_URL` again whenever starting from a new terminal.

On macOS or Linux use `python3.12 -m venv .venv`, `.venv/bin/python`, and `export DATABASE_URL=...` (see the next section for a complete walkthrough). Run migrations from the project root. Revision `0001` is an Alembic baseline for an empty database. Existing Flyway-managed Inventra databases require a separate adoption plan. The baseline downgrade drops the products table and is intended for disposable databases.

## Run on Linux without Docker or root (PostgreSQL 16)

These commands create a throwaway PostgreSQL cluster owned by your user under `/tmp/inventra-pg`, so they need neither Docker nor `sudo`. The original walkthrough was verified with Python 3.14 and PostgreSQL 16 on Ubuntu 24.04; the commands below target Python 3.12. Adjust `PG_BIN` if `pg_config --bindir` reports a different directory, and pick another port if 5432 is taken.

```bash
# One-time: PostgreSQL cluster, development database, and dedicated test database/role.
export PG_BIN=/usr/lib/postgresql/16/bin PGDATA=/tmp/inventra-pg/data
mkdir -p /tmp/inventra-pg
echo postgres > /tmp/inventra-pg/pwfile
"$PG_BIN/initdb" -D "$PGDATA" -U postgres --auth=scram-sha-256 --pwfile=/tmp/inventra-pg/pwfile -E UTF8 --locale=C.UTF-8
"$PG_BIN/pg_ctl" -D "$PGDATA" -l /tmp/inventra-pg/server.log -w start \
  -o "-c listen_addresses=127.0.0.1 -c port=5432 -c unix_socket_directories=/tmp/inventra-pg"
export PGPASSWORD=postgres
psql -h 127.0.0.1 -U postgres -v ON_ERROR_STOP=1 \
  -c "CREATE ROLE inventra LOGIN PASSWORD 'inventra_dev'" \
  -c "CREATE DATABASE inventra OWNER inventra" \
  -c "CREATE DATABASE inventra_test"
psql -h 127.0.0.1 -U postgres -d inventra_test -v ON_ERROR_STOP=1 -f tests/init-test-db.sql
unset PGPASSWORD

# One-time: Python environment (from the project root).
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt

# Verify: database-independent unit tests, then the full verification against PostgreSQL.
.venv/bin/python -m pytest -m "not postgres" -q
INVENTRA_TEST_DATABASE_URL='postgresql+psycopg://inventra_test:inventra_test@127.0.0.1:5432/inventra_test' \
  .venv/bin/python -m pytest --require-postgres
echo "exit code: $?"    # 0 only if every test, including every PostgreSQL test, ran and passed

# Run the API. Startup applies migrations and seeds the 115 sample products.
export DATABASE_URL='postgresql+psycopg://inventra:inventra_dev@127.0.0.1:5432/inventra?connect_timeout=5'
.venv/bin/python -m uvicorn inventory_management_service.main:app --reload
```

Then open [Swagger UI](http://localhost:8000/docs). In a new terminal, export `PG_BIN` and `PGDATA` again. Stop the cluster with `"$PG_BIN/pg_ctl" -D "$PGDATA" stop`, or remove it completely with `rm -rf /tmp/inventra-pg` after stopping it. If the pytest run reports skipped tests, `INVENTRA_TEST_DATABASE_URL` was not set.

## Startup migrations and sample products

Application startup runs `alembic upgrade head` before accepting requests. The database role must have permission to apply schema changes.

- **Ordering.** No request is answered until the migrations have committed. A single uvicorn process opens its port only after startup. With `--workers` or `--reload`, the parent process holds the port earlier, but requests wait until a worker has finished starting.
- **Failure.** If a migration fails, the whole upgrade rolls back (all revisions run in one transaction), the process exits with a non-zero status, and the port is never opened. For example, a database with a `products` table that these migrations did not create fails with `relation "products" already exists` and is left unchanged.
- **Concurrency.** Concurrent application processes serialize startup migrations with a PostgreSQL advisory lock. Exactly one applies them, and the others find the database at head. The migration transaction always runs at READ COMMITTED, even if the database or role defaults to REPEATABLE READ or SERIALIZABLE. With those defaults, a waiting process would not see the migration committed while it waited, and would fail at startup.
- **Repeated startups** change nothing: existing product IDs, edited values, soft deletions, and removed sample products stay as they are.

Revision `0002` executes `migrations/sql/0002_sample_products.sql`, inserting all 115 sample products (the original 15 plus 100 additional color variants). The SQL uses `ON CONFLICT (sku) DO NOTHING`, preserving existing product data. Alembic records the revision so later starts do not seed again. This seeds every database upgraded to head, including new databases. Downgrading to `0001` preserves seed rows because they may have been edited or referenced; downgrading to base drops the products table.

The catalog is also available in `data/sample-products.json`, with a standalone copy of the insert script at `data/sample-products.sql`. Keep the versioned migration SQL unchanged after deployment; add a new migration for future catalog changes. Include the `migrations` directory and `alembic.ini` when deploying the Python application.

To apply migrations without starting the API:

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic current
```

## Create products

`POST /api/v1/products` creates any number of products: there is no upper limit, so a request with 10,000 or 100,000 products succeeds like one with a single product. The body is a JSON array of product objects, even for a single product:

```powershell
$body = @'
[
  {
    "sku": " lap-dell-1 ",
    "name": "Dell XPS 15",
    "description": "15-inch business laptop",
    "category": "ELECTRONICS",
    "price": {"amount": 1499.99, "currency": "EUR"},
    "unitOfMeasure": "PIECE",
    "attributes": {"brand": "Dell"}
  },
  {
    "sku": "dock-usb-c-1",
    "name": "USB-C Dock",
    "category": "ELECTRONICS",
    "price": {"amount": "89.99", "currency": "EUR"},
    "unitOfMeasure": "PIECE",
    "attributes": {}
  }
]
'@
$result = Invoke-WebRequest -Method Post -Uri http://localhost:8000/api/v1/products -ContentType application/json -Body $body
$result.StatusCode
$result.Content
```

```bash
curl -s -X POST http://localhost:8000/api/v1/products -H 'Content-Type: application/json' \
  -d '[{"sku":"lap-dell-2","name":"Dell XPS 13","category":"ELECTRONICS","price":{"amount":1199.5,"currency":"EUR"},"unitOfMeasure":"PIECE","attributes":{}}]'
```

Each product is created or rejected on its own. A product is rejected when it is invalid, when a stored product already uses its SKU (soft-deleted products keep their SKUs reserved), or when an earlier product of the same request uses its SKU. The other products are created, in one transaction. They share one `createdAt`, and their UUIDv4 ids are random. Chronological sorting uses `createdAt`, with `id` as a deterministic tiebreaker; products from the same batch share a timestamp and are not guaranteed to appear in request order. See [Large requests](#large-requests) for how large requests are processed and how long they take.

The response reports the outcome of every product and how long the server took:

```json
{
  "createdCount": 2,
  "rejectedCount": 4,
  "createdProducts": ["MIX-NEW-1", "MIX-NEW-2"],
  "rejectedProducts": ["MIX-NEW-1", "DEMO-LAPTOP-001", "bad sku", null],
  "processingTime": "0.03 seconds"
}
```

This is the response to six products: `mix-new-1`, a repeat of `MIX-NEW-1`, the taken `demo-laptop-001`, one with the invalid SKU `bad sku`, a `null` element, and `mix-new-2`.

- `createdCount` and `rejectedCount` add up to the number of products in the request.
- `createdProducts` lists the SKUs of the created products, canonical (trimmed and uppercased), in request order. Read a created product with [List products](#list-products), for example `?search=MIX-NEW-1`, and then [Get a product](#get-a-product) by its `id`.
- `rejectedProducts` lists the SKU of each rejected product, one entry per product, in request order. A SKU can therefore appear in both lists when a request repeats it. A rejected SKU is canonical when it is valid, as sent when it is an invalid string, and `null` when it is missing or not a string.
- `processingTime` is the time that the server spent on the request: from receiving the complete request body to building the response, covering parsing, validation, storage, and the response itself. Sending the request and the response over the network is not included, so clients measure a longer time. Under a minute, it is given in seconds with two decimals, such as `"0.94 seconds"` or `"12.47 seconds"`. From a minute on, it is given in whole minutes and seconds, such as `"1 minute, 5 seconds"` or `"2 minutes, 0 seconds"`, with singular units for 1. The time is rounded before the unit is chosen, so 59.996 seconds is `"1 minute, 0 seconds"`. Minutes keep counting past an hour, as in `"61 minutes, 1 second"`.

A product is rejected when:

- it breaks the [validation rules](#validation-rules) or is not a JSON object;
- a stored product, possibly soft-deleted, already uses its SKU, including a product that a concurrent request committed first;
- an earlier valid product of the same request has the same SKU after trimming and uppercasing. That first product is the one processed, and an invalid product does not claim its SKU.

The response does not say which of these applies to a product, or which field of an invalid product is wrong. Check the product against the validation rules, or send it alone: a request with only invalid products returns 400, and one with only taken SKUs returns 409.

The status code depends on whether anything was created:

- **201 Created** when at least one product was created, even if others were rejected. The response has no `Location` header, because a request can create several resources.
- **409 Conflict** with `urn:inventra:problem:duplicate-sku` when no product was created and at least one was rejected as `duplicate-sku` or `repeated-sku`.
- **400 Bad Request** with `urn:inventra:problem:validation-error` when no product was created because every product is invalid.

The 409 and 400 responses are RFC 9457 `application/problem+json` documents. They carry the same outcome members as the 201 response, with `createdCount` 0 and an empty `createdProducts`. Their `detail` counts the products with a taken SKU and the invalid ones, for example `No product was created: 1 product(s) have a SKU that is already used and 1 product(s) are invalid.`

A request whose body is not a non-empty array of products is rejected as a whole with **400**. No product is examined, and the `detail` names the cause:

| Request | `type` | `detail` |
| --- | --- | --- |
| No body, or only whitespace | `malformed-request` | `The request body is missing. Send a JSON array of at least 1 product.` |
| JSON `null` | `malformed-request` | `The request body is null. Send a JSON array of at least 1 product.` |
| Invalid JSON, including `NaN` and `Infinity` | `malformed-request` | `The request body is not valid JSON. ...` |
| A JSON object, such as a single product without the array (the former request format) | `malformed-request` | `The request body must be a JSON array of products, not a single product object. ...` |
| A JSON string, number, or boolean | `malformed-request` | `The request body must be a JSON array of products, not a JSON string.` (or `number`, `boolean`) |
| `[]` | `validation-error` | `The product list is empty. Send a JSON array of at least 1 product.` |

The number of products never causes a 400. **415 Unsupported Media Type** covers a body sent without a JSON media type. Unexpected failures return a generic **500**.

PostgreSQL decides which SKUs are taken, during the insert itself. When requests race for a SKU, exactly one of them creates it; a request that finds the SKU inserted but not yet committed by another one waits for it, then rejects it as `duplicate-sku` if the other request committed and creates it otherwise. This works at every default isolation level, because create always runs at READ COMMITTED. Products are inserted in SKU order, so concurrent requests with overlapping SKUs in any order cannot deadlock.

### Large requests

Every step is streamlined for large requests:

- **Storage.** All products of the request are streamed with one binary `COPY` into a temporary staging table. One `INSERT ... SELECT ... ON CONFLICT ON CONSTRAINT uk_products_sku DO NOTHING RETURNING sku` then moves them into `products`. PostgreSQL skips each row whose SKU is taken and returns the SKUs it stored, race-free and in one transaction. The role needs the default `TEMPORARY` privilege on the database; the staging table is dropped at commit. For comparison, 10,000 products took 2.9 s with the previous ORM inserts and 5.0 s with multi-row `INSERT` statements of 100 products each. Per-product `INSERT`s or separately committed batches would not be faster.
- **Concurrency.** Parsing and validating the body is CPU-bound work in proportion to its size. It runs in a worker thread, like the database work, so the event loop keeps serving other requests while a large request is processed. Concurrent requests run in parallel; the tests create eight batches at the same time, and overlapping batches in opposite orders.
- **Validation** uses precompiled patterns and a fast path for currency codes.
- **Response.** The create response lists SKUs, not product representations, so its size stays small: about 15 bytes per product. Get and list share one serializer that assembles each product from values encoded by the standard library's C JSON encoder, with exact JSON-number prices.

End-to-end times over HTTP against one uvicorn process and PostgreSQL 16, measured on a 4-core development VM with shared storage. The range covers repeated runs. The client time includes the network transfer; the server time is the reported `processingTime`:

| Products | Request body | Response | Client time | Server time | Server memory (peak RSS) |
| --- | --- | --- | --- | --- | --- |
| 10,000 | 2.4 MB | 0.2 MB | 1.0 to 1.3 s | 0.9 to 1.2 s | 140 MB |
| 10,000, of which 1,000 SKUs are taken | 2.4 MB | 0.2 MB | 1.0 s | 1.0 s | 140 MB |
| 50,000 | 12 MB | 0.8 MB | 6.0 to 6.1 s | 5.8 s | 300 MB |
| 100,000 | 25 MB | 1.7 MB | 12.5 to 19.6 s | 12.3 to 19.1 s | 490 MB |

During periods of disk contention on the VM, some runs took several times longer. Before these changes, 10,000 products took about 3.8 s and 100,000 about 58 s in-process. A test posts 10,000 products to a running server with a 30-second client timeout.

A synchronous request is still limited by server memory, about 5 KB per product at peak, and by the timeouts of proxies and clients. Clients with millions of products, or deployments behind short proxy timeouts, should send them in several requests of, for example, 10,000 to 50,000 products. See [Extension points](#extension-points) for an asynchronous import.

### Validation rules

The fields of each product follow these rules:

| Field | Rules |
| --- | --- |
| `sku` | Required, 64 characters maximum before trimming. Starts with an ASCII letter or digit. Remaining characters can also include `.`, `_`, and `-`. Trimmed and uppercased. |
| `name`, `category` | Required, nonblank, at most 255 and 100 characters respectively. Trimmed. Category is free text. |
| `description` | Optional, at most 2,000 characters. Trimmed. Blank text becomes null. |
| `price.amount` | Required, nonnegative, up to 15 integer and 4 fractional digits. Accepts JSON numbers or plain decimal strings. The response emits an exact JSON number. Clients using binary floating-point should use a decimal-aware parser when full precision matters. |
| `price.currency` | Required, uppercase ISO 4217 code, validated against the installed ISO 4217 table. |
| `unitOfMeasure` | Required. `PIECE`, `BOX`, `PACK`, `PALLET`, `GRAM`, `KILOGRAM`, `MILLILITER`, `LITER`, `CENTIMETER`, `METER`, `SQUARE_METER`, or `CUBIC_METER`. |
| `attributes` | Required JSON object with up to 50 entries. Use `{}` for none. Keys are nonblank, at most 64 characters. Values are strings of at most 255 characters. |

## Get a product

`GET /api/v1/products/{productId}` returns the product with the same representation as each item of List products: `id` first, then the product fields, with an exact JSON-number price, canonical SKU, UTC timestamps, and `version`. Get and list share one serializer, so both representations are identical. `status` can be `ACTIVE`, `INACTIVE`, or `DISCONTINUED`; every created product starts as `ACTIVE`.

```bash
B=http://localhost:8000/api/v1/products
# A seeded product (sample IDs are fixed by the seed migration).
curl -s "$B/01a1b052-ec7c-76db-a862-e0da4baa5110"
# Read a product that a create request created: the response lists its SKU,
# so find the product's id by that SKU, then get it.
curl -s -X POST "$B" -H 'Content-Type: application/json' \
  -d '[{"sku":"lap-dell-3","name":"Dell XPS 13","category":"ELECTRONICS","price":{"amount":1199.5,"currency":"EUR"},"unitOfMeasure":"PIECE","attributes":{}}]'
ID=$(curl -s "$B?search=LAP-DELL-3" \
  | python3 -c 'import json, sys; print(next(p["id"] for p in json.load(sys.stdin)["items"] if p["sku"] == "LAP-DELL-3"))')
curl -s "$B/$ID"
```

```powershell
Invoke-RestMethod http://localhost:8000/api/v1/products/01a1b052-ec7c-76db-a862-e0da4baa5110
```

- **200 OK** returns the product.
- **404 Not Found** uses `urn:inventra:problem:product-not-found` and includes `productId`. [Soft-deleted products](#soft-delete-products) (`deleted_at` set, status `DELETED`) return the same 404 as products that never existed.
- **400 Bad Request** uses `urn:inventra:problem:validation-error` when the ID is not a UUID, with an `errors` entry for `productId`.

## List products

`GET /api/v1/products` returns one page of products that are not soft-deleted:

```json
{"items": [{"id": "01a1b052-ec7d-74d0-bf78-a2852fecfcd6", "sku": "DEMO-MONITOR-001", "...": "..."}], "page": 1, "size": 20, "totalItems": 115, "totalPages": 6}
```

`items` use the Get Product representation. A page past the end returns `200` with empty `items` and the real totals. Within one response, the count and the page are read from one snapshot, so `totalItems`, `totalPages`, and `items` describe the same state even if products are created, changed, or deleted while the request runs.

| Parameter | Default | Rules |
| --- | --- | --- |
| `page` | `1` | 1-based page number, 1 to 2,147,483,647. |
| `size` | `20` | Products per page, 1 to 100. |
| `search` | none | Case-insensitive. Every whitespace-separated term must occur in the SKU, name, or description, so `ring binder blue` finds `A4 Ring Binder - Blue`. `%`, `_` and `\` match literally. At most 255 characters. Blank means no filter. |
| `category` | none | Exact category, case-insensitive and trimmed, so `electronics` matches `ELECTRONICS`. Blank means no filter. |
| `minPrice`, `maxPrice` | none | Inclusive bounds on `price.amount`, nonnegative, up to 15 integer and 4 fractional digits. `minPrice` must not exceed `maxPrice`. |
| `currency` | none | Uppercase ISO 4217 code. Price bounds compare amounts without currency conversion, so combine them with `currency` when the catalog has several currencies. |
| `sort` | `name` | `name`, `sku`, `category`, `price`, `createdAt`, or `updatedAt`. |
| `direction` | `asc` | `asc` or `desc`. |

Ties in the sort order are always broken by product `id` in the same direction, so the order is total and deterministic. This matters for the sample catalog because all 115 seeded products share one `createdAt`. Text sorting follows the database collation.

Paging uses offsets. Page `n` returns rows `(n - 1) Ãƒâ€” size + 1` to `n Ãƒâ€” size` of the ordering as it is when that page is requested. Nothing is kept between requests. This guarantees:

- **Unchanged data:** paging from page 1 to `totalPages` returns every matching product exactly once, in order, and repeating a request returns the same page.
- **Changes between page requests:** pages can repeat or omit products, by as many positions as there were changes before the current position.
  - A product that *enters* the part already paged through moves later pages back, so the last product already shown appears again. It may have been created, updated to sort there, or updated to start matching the filters. If an update moved it there, it is not shown at all.
  - A product that *leaves* the part already paged through moves later pages forward, so the next product is omitted. It may have been soft-deleted, updated to sort later, or updated to stop matching the filters. If an update moved it later, it is shown again.
  - Changes that affect only later positions do not shift later pages, and neither do updates that change neither the sort key nor filter membership. With `sort=updatedAt`, every update changes the sort key.
  - `totalItems` and `totalPages` describe the data at each request, so they can change between pages.

A client that needs one complete pass without repeats or omissions must page through while the data does not change. Otherwise it should de-duplicate by `id` and accept that products can be missed. Gap-free paging under concurrent changes would need keyset pagination, which is an API change.

Filters combine with AND. Unknown parameters, such as a misspelled `categroy`, are rejected instead of being ignored. Invalid parameters return **400** `urn:inventra:problem:validation-error` with one `errors` entry per parameter; unexpected failures return a generic **500**.

```bash
B=http://localhost:8000/api/v1/products
curl -s "$B?size=5"                                               # first 5 by name
curl -s "$B?page=2&size=5"                                        # next 5
curl -s "$B?search=ring%20binder"                                 # all ring binder variants
curl -s "$B?category=electronics&sort=price&direction=desc"       # most expensive electronics first
curl -s "$B?minPrice=10&maxPrice=50&currency=EUR&sort=price"      # 10.00 to 50.00 EUR, cheapest first
curl -s "$B?search=black&category=ELECTRONICS&maxPrice=100"       # combined filters
curl -s "$B?size=500"                                             # 400: size must be at most 100
```

To print a compact table:

```bash
curl -s "$B?size=100" | python3 -c 'import json, sys
for p in json.load(sys.stdin)["items"]: print(p["sku"], p["name"], p["price"]["amount"], sep="\t")'
```

```powershell
$page = Invoke-RestMethod 'http://localhost:8000/api/v1/products?category=electronics&sort=price&direction=desc&size=5'
$page.totalItems
$page.items | Format-Table sku, name, @{n='price'; e={$_.price.amount}}
```

In Swagger UI, expand **GET /api/v1/products**, choose **Try it out**, and fill in the parameters; `sort` and `direction` are drop-down lists.

## Product status

Every product has a `status`. It is stored in the `products.status` column (`varchar(16) NOT NULL`, created by revision `0001`), mapped as `Product.status`, and included in every product representation: the create response, Get a product, and each item of List products.

| Status | Meaning |
| --- | --- |
| `ACTIVE` | Every created product starts as `ACTIVE`. |
| `INACTIVE`, `DISCONTINUED` | Allowed by the database and shown by Get and List. No endpoint sets them yet. |
| `DELETED` | Set by [soft delete](#soft-delete-products). Get and List never return these products. |

The database accepts only these values (`ck_products_status`) and ties `DELETED` to the deletion time: `status` is `DELETED` exactly when `deleted_at` is set (`ck_products_deleted_state`), and `deleted_at` is never earlier than `created_at` (`ck_products_deleted_at`). `deleted_at` is internal and not part of the API representation.

## Soft-delete products

`DELETE /api/v1/products` marks products as deleted. The JSON body lists their IDs in `productIds`:

```json
{"productIds": ["01a1b052-ec7c-76db-a862-e0da4baa5110", "01a1b052-ec7d-74d0-bf78-a283a884700e"]}
```

Nothing is physically deleted. In one transaction, each listed product gets status `DELETED`, `deleted_at` and `updatedAt` set to the deletion time, and `version` incremented; every other column keeps its value. The deletion time is never earlier than the product's previous `updatedAt`, even if another server's clock runs ahead. Afterwards:

- Get a product returns 404 for the product, and List products neither returns nor counts it.
- Its SKU stays reserved: creating a product with the same SKU returns 409.
- The row stays in the `products` table.

The request is all or nothing. If any listed product does not exist or is already deleted, nothing is deleted, and the 404 response lists those IDs. As with Get, deleted products and products that never existed are indistinguishable.

```bash
B=http://localhost:8000/api/v1/products
# Soft-delete two seeded products (sample IDs are fixed by the seed migration).
curl -si -X DELETE "$B" -H 'Content-Type: application/json' \
  -d '{"productIds": ["01a1b052-ec7c-76db-a862-e0da4baa5110", "01a1b052-ec7d-74d0-bf78-a283a884700e"]}'
# 204 No Content. Reads no longer return them:
curl -s -o /dev/null -w '%{http_code}\n' "$B/01a1b052-ec7c-76db-a862-e0da4baa5110"    # 404
curl -s "$B?size=1" | python3 -c 'import json, sys; print(json.load(sys.stdin)["totalItems"])'    # 113 after a fresh seed
# Repeating the request deletes nothing and reports both IDs (404):
curl -s -X DELETE "$B" -H 'Content-Type: application/json' \
  -d '{"productIds": ["01a1b052-ec7c-76db-a862-e0da4baa5110", "01a1b052-ec7d-74d0-bf78-a283a884700e"]}'
# Without product IDs, the request is rejected (400):
curl -s -X DELETE "$B" -H 'Content-Type: application/json' -d '{"productIds": []}'
# The rows are still stored, marked DELETED:
PGPASSWORD=inventra_dev psql -h 127.0.0.1 -U inventra -d inventra \
  -c "SELECT sku, status, deleted_at, version FROM products WHERE status = 'DELETED'"
```

```powershell
$body = '{"productIds": ["01a1b052-ec7c-76db-a862-e0da4baa5110"]}'
$result = Invoke-WebRequest -Method Delete -Uri http://localhost:8000/api/v1/products -ContentType application/json -Body $body
$result.StatusCode    # 204
```

- **204 No Content**: every listed product is now marked `DELETED`.
- **400 Bad Request** with `urn:inventra:problem:malformed-request` when the body is missing, JSON `null`, or not a JSON object (a bare array of IDs is not accepted), when `productIds` is `null`, is not an array, or holds a non-string, and for unknown properties.
- **400 Bad Request** with `urn:inventra:problem:validation-error` when `productIds` is missing or empty, has more than 100 IDs, repeats an ID, or holds a string that is not a UUID. Each `errors` entry names the field, such as `productIds` or `productIds.2`.
- **404 Not Found** with `urn:inventra:problem:products-not-found`: `productIds` lists the IDs that do not exist or are already deleted, in request order. Nothing was deleted.
- **415 Unsupported Media Type** when a body is sent without a JSON media type. Unexpected failures return a generic **500**.

IDs accept the same spellings as the Get path: any letter case, with or without hyphens, in braces, or with a `urn:uuid:` prefix. A request holds at most 100 IDs, the size of the largest list page; delete larger sets in several requests.

Concurrent requests that list the same product delete it once: one succeeds, and the other returns 404 for that product and deletes nothing. Rows are locked in id order, so such requests cannot deadlock. A request that waits for another transaction's lock on a listed product sees that transaction's outcome even if the database defaults to REPEATABLE READ or SERIALIZABLE, because the deletion always runs at READ COMMITTED.

Some HTTP clients and proxies do not forward a DELETE body; such a request fails with 400. In Swagger UI, expand **DELETE /api/v1/products**, choose **Try it out**, and replace the example ID with IDs from the list endpoint.

## Test

The unit tests need no database:

- `tests/test_api.py` covers the HTTP contract of create, get, list, and soft delete through FastAPI's in-process client with stubbed services: success responses, every validation rule and its boundary values, malformed JSON, unknown properties, media types, 404/405/409/415/500 problem documents, parameter validation, and the OpenAPI document. For create, it covers the outcome members of every response (counts, the SKU lists, and the processing time), checked against the documented schema, for requests of 1 to 10,000 products, without a `Location`. It also covers validation in a worker thread instead of the event loop, and the specific 400 for a missing, whitespace-only, `null`, or empty body, a single object instead of an array, scalars, and invalid JSON. Such rejected bodies report no outcome. For the processing time, it checks that it includes validation and storage and never exceeds the time the client measured. Using a simulated clock, it checks the format from 0 seconds to more than an hour: seconds with two decimals under a minute, then minutes and seconds with singular units, and rounding at the 60-second boundary. It also checks that 201, 409, and 400 all report it, and that the clock is read exactly twice. For partial creation, it covers 201 when at least one product is created alongside taken, invalid, repeated, and non-object products. One created product among 999 rejections is still 201, rejected SKUs are listed in request order, and the reported SKU of an invalid product is canonical, as sent, or null. An invalid product does not claim its SKU. It covers 409 when nothing is created and a SKU is taken, and 400 when every product is invalid, including 50,000 of them. Every validation rule is checked both through the API, which rejects the product, and through the schema, whose error names the field. It also checks that a bad or repeated product at the end of 20,000 is rejected alone, that lone surrogates stay valid UTF-8, and that the serializer round-trips any text. It also checks that get and list return the same product representation, including `id` and `status`, with exact JSON-number prices and UTC timestamps. For soft delete, it covers the 204 response, missing and `null` bodies, missing, `null`, empty, oversized, and repeated ID lists, invalid IDs, and the 404 that lists every missing ID, and it runs the real service on a `FakeSession` end to end. Tests compare JSON member sets, not member order.
- `tests/test_service.py` runs the service layer against an in-memory `FakeSession` (in `tests/conftest.py`): how create commands become rows staged with one binary `COPY`, with the declared type of every column, and moved with one `INSERT ... ON CONFLICT DO NOTHING` in one READ COMMITTED transaction. They also check that the products whose SKU the database skipped are reported as taken in request order and not returned as created, that 10,000 products need no more statements than one, one creation time and ids in request order, and that database errors store nothing and propagate, not-found handling, and the rules that must hold even without PostgreSQL. These are the soft-delete filter, identical criteria for the count and the page, the `id` tiebreaker, and the REPEATABLE READ snapshot. For soft deletion, they check all or nothing with missing IDs reported in request order, the fields it changes and keeps, one deletion time per request that never precedes a product's previous `updated_at`, the READ COMMITTED transaction, and the row-lock query in id order. Statements are compared structurally, not as SQL text. What the filters, search, ordering, and paging actually return is verified against PostgreSQL.
- `tests/test_startup.py` checks that startup runs the migrations and stops when they fail. Its PostgreSQL tests start the real application (uvicorn in separate processes) against isolated schemas. They cover a fresh database, repeated restarts after products were edited, soft-deleted, or removed, an upgrade from release `0001` that already holds products (including one with a sample SKU), four concurrent startups under each isolation level, that no request is answered while migrations are in progress (one process and `--workers 2`), and failed migrations that roll back without opening the port. A fixture holds the migration lock so that the tests control when startup may proceed.

Run them from the project root after installing `requirements-dev.txt`.

```powershell
.\.venv\Scripts\python.exe -m pytest -m "not postgres" -q
```

For the full suite, create a separate local test database once as a PostgreSQL administrator:

```sql
CREATE DATABASE inventra_test;
```

Then run the role setup script as that administrator (replace `postgres` with your administrator username if needed):

```powershell
psql -h localhost -U postgres -d inventra_test -f tests/init-test-db.sql
```

### Full verification

Run the complete suite against that database with `--require-postgres`:

```powershell
$env:INVENTRA_TEST_DATABASE_URL = 'postgresql+psycopg://inventra_test:inventra_test@localhost:5432/inventra_test'
.\.venv\Scripts\python.exe -m pytest --require-postgres
$LASTEXITCODE
Remove-Item Env:INVENTRA_TEST_DATABASE_URL
```

```bash
INVENTRA_TEST_DATABASE_URL='postgresql+psycopg://inventra_test:inventra_test@127.0.0.1:5432/inventra_test' \
  .venv/bin/python -m pytest --require-postgres
echo $?
```

This is the command to use when a passing result must mean that the PostgreSQL integration tests ran. A plain `pytest` run still skips them when no test database is configured and still exits 0, as before. Before any test starts, `--require-postgres` checks the configuration, read from the environment or `.env`, and refuses to run if:

- `INVENTRA_TEST_DATABASE_URL` is missing or is not a valid URL;
- the URL does not use `postgresql+psycopg` with a database and role both named `inventra_test` (an accidentally supplied development URL is rejected here);
- `DATABASE_URL` also names `inventra_test`;
- PostgreSQL does not answer within 5 seconds;
- the server reports a different database or role, the role has SUPERUSER or CREATEDB, or it lacks CREATE on the database;
- only part of the suite would run: individual tests are selected, tests are deselected with `-k`, `-m`, or `--lf`, or a test module is not collected. Naming the project or the `tests` folder is fine.

After the run, it fails if any test failed, any PostgreSQL test was skipped, no PostgreSQL test ran, or a test schema it created still exists. A summary line reports the outcome.

| Exit code | Meaning |
| --- | --- |
| 0 | Every test ran and passed, including every PostgreSQL integration test, and all test schemas were removed. |
| 1 | A test failed, or the verification was incomplete (skipped PostgreSQL tests or leftover schemas). |
| 4 | Refused before running: configuration missing, invalid, or unsafe, the database is unreachable, or only part of the suite was selected. |

The verification touches only the test database: each PostgreSQL test creates its own `test_<random>` schema and drops it. `DATABASE_URL` is removed from the test process after the checks, so no test can reach the development database through the application. One test starts the application with uvicorn on a free port, pointed at its test schema, and stops that process itself. A server you have running on port 8000 is not affected.

The PostgreSQL tests cover Alembic upgrade, downgrade and re-upgrade, committed rows, exact prices, normalized duplicate rejection, and concurrent inserts. For creation, they check that a request is stored in one transaction with one creation time and ids in request order. They check that products whose SKU a seeded, soft-deleted, or earlier-created product uses are rejected while the others are created, and that exactly the created rows are added. They cover every kind of rejection in one request, and that a request that creates nothing (all taken, taken and invalid, all invalid) or whose body is rejected leaves every row unchanged. They check that 10,000 varied products, including text with tabs, backslashes, and line breaks, are stored exactly as sent and read back identically, and that 10,000 products with 1,000 taken SKUs and one invalid product create the other 8,999. Concurrent disjoint requests all succeed, and concurrent requests sharing a SKU create it once. Two requests with 2,000 overlapping SKUs in opposite orders do not deadlock: this test failed with a deadlock before rows were inserted in SKU order. A request waiting for another transaction's uncommitted insert of one of its SKUs rejects it if that transaction commits and creates it if it rolls back, at every default isolation level. POST also works over HTTP against uvicorn, including 10,000 products within a 30-second client timeout, with a reported processing time, parsed back into seconds, that does not exceed what the client measured. For reads, they cover create-then-get round trips, hiding soft-deleted products, gap-free and duplicate-free paging over unchanged data for every sort field and direction over the seeded catalog, search (including literal `%`, `_` and `\`), category, price and currency filters checked against `data/sample-products.json`, and UTC output under a non-UTC session time zone. For soft delete, they check that deleted rows stay stored with only `status`, `deleted_at`, `updated_at`, and `version` changed, that Get and List hide them, that a request with an unknown or already deleted ID and a request without product IDs leave every row unchanged, that SKUs stay reserved, that rows written by a server whose clock runs ahead can be deleted, that Get and List show each stored status, that concurrent requests delete a product once, that a request waiting for a locked product reports it as not found if it was deleted meanwhile, at every default isolation level, and that DELETE works over HTTP against uvicorn. For paging under change, they apply creations, soft deletions, sort-key updates, other updates, and filter-membership changes between page requests. Each resulting page must equal the slice of the current ordering, and the tests check the exact repeat or omission that follows. A commit injected between the count and the page query of one request shows that a response never mixes two states. Each test migrates a fresh schema and drops only that schema at cleanup. The fixture requires an explicit test URL and a dedicated `inventra_test` database and role. The role has permission to create schemas in that database and has neither superuser nor CREATEDB privileges. Without the test URL, a plain pytest run reports the PostgreSQL tests as skipped; `--require-postgres` refuses to run instead.

IDE test runners such as PyCharm do not inherit variables set in a terminal. Instead of setting `INVENTRA_TEST_DATABASE_URL` in each run configuration, you can put it in a `.env` file in the project root. The file is git-ignored, and a variable set in the environment takes precedence:

```
INVENTRA_TEST_DATABASE_URL=postgresql+psycopg://inventra_test:inventra_test@localhost:5432/inventra_test
```

Only the tests read `.env`; the application still needs `DATABASE_URL` in its environment. A configured database failure fails the tests. To use the full verification from PyCharm, add `--require-postgres` to the pytest run configuration's *Additional Arguments*, with the project or the `tests` folder as the target.

### Coverage

`requirements-dev.txt` includes pytest-cov. Add `--cov` to the full verification to measure line and branch coverage of the `inventory_management_service` package. `.coveragerc` configures the measurement and fails the run with exit code 1 unless total coverage is more than 95%:

```powershell
$env:INVENTRA_TEST_DATABASE_URL = 'postgresql+psycopg://inventra_test:inventra_test@localhost:5432/inventra_test'
.\.venv\Scripts\python.exe -m pytest --require-postgres --cov
$LASTEXITCODE
Remove-Item Env:INVENTRA_TEST_DATABASE_URL
```

```bash
INVENTRA_TEST_DATABASE_URL='postgresql+psycopg://inventra_test:inventra_test@127.0.0.1:5432/inventra_test' \
  .venv/bin/python -m pytest --require-postgres --cov
echo $?
```

The report lists the lines and branches that no test ran. The full suite currently covers about 99%, and the unit tests alone (`pytest -m "not postgres" --cov`) about 97%. Coverage is measured in the pytest process only, so the engine and session factory in `db.py`, which run in the uvicorn processes that some tests start, are reported as missed. A partial run, such as a single test file, covers less and can fail the threshold. For an HTML report as well, add `--cov-report=term --cov-report=html` and open `htmlcov/index.html`.

## Extension points

- **Read indexes.** The list queries do not add indexes; the sample catalog is small, and each list request counts all matching rows. For large catalogs, add a new Alembic revision with partial indexes `WHERE deleted_at IS NULL` on the sort keys plus `id`, for example `(name, id)`, and on `lower(category)`. Substring search needs a `pg_trgm` GIN index to avoid sequential scans. For deep paging, consider keyset (cursor) pagination on the same `(sort key, id)` order.
- **Update** can reuse the mapped version column for stale-write detection. Define the request and concurrency contract when implementing the route.
- **Restore** of soft-deleted products would clear `deleted_at` and set a non-deleted status in one update, as `ck_products_deleted_state` requires. Their SKUs are still reserved, so restoring cannot create duplicates.
- **Asynchronous import.** Create accepts any number of products, but a synchronous request is bounded by server memory and proxy timeouts. For millions of products, an import job would accept the body with `202 Accepted`, store it with the same `COPY`, and report progress at a status URL. A deployment that needs hard request-size limits can cap the body size at the reverse proxy. Soft delete still accepts at most 100 IDs per request.

The registered product operations are POST, GET by ID, GET list, and DELETE (soft delete). The project separates HTTP handling and Pydantic schemas (`main.py`, `schemas.py`) from the transactions and queries (`service.py`) and the ORM model.
