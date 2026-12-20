# AnyCompany Retail (安源零售) workshop data

Synthetic retail data and five synthetic policy documents for the AnyCompany Retail lab
(lab 5) of the Workshop Studio workshop *AgentCore Launchpad: an end-to-end agent ops
journey*. Every row, name, order and document here is made up. Nothing comes from a real
company or a real customer.

The company runs 11 physical stores in nine Chinese cities and one online store (`S900`).
Orders and refunds run from January 2025 to November 2026, and the monthly net-sales
targets cover 2026. The tables hold members, products, promotions, orders and their lines,
returns and refunds. The documents set the
metric definitions, data classification, membership, promotion pricing and returns rules
that the lab's agents must follow.

## Contents

```
data/<table>.csv   10 tables, UTF-8, comma-separated, header row, LF line ends, no quoting
docs/*.md          5 policy documents (Chinese)
SHA256SUMS         SHA-256 of every file under data/ and docs/
```

Empty fields are NULL (`serialization.null.format` is the empty string). Dates are
`YYYY-MM-DD`, `orders.order_ts` is `YYYY-MM-DD HH:MM:SS`, and money is in yuan.

### Tables and data classification

The documents classify fields as L1 (public), L2 (internal) and L3 (sensitive), see
`docs/rt-dat-001-data-classification.md`. The L3 fields are kept in their own two tables,
so an agent that may read only L1 and L2 is given only the first eight tables.

| Table | Level | Rows | Key | Content |
|---|---|---:|---|---|
| `stores` | L1/L2 | 12 | `store_id` | Stores, region, open and close dates, manager |
| `products` | L1/L2 | 101 | `sku` | Products, category, brand, list price (no cost) |
| `promotions` | L2 | 19 | `promo_id` | Promotions and their approvers |
| `customers` | L2 | 3,200 | `customer_id` | Members without personal fields: gender, city, tier |
| `orders` | L2 | 42,060 | `order_id` | Orders, channel, status, coupons, paid amount |
| `order_items` | L2 | 79,179 | `order_id`, `line_no` | Order lines with list price, discount, line amount |
| `returns` | L2 | 4,145 | `return_id` | Returns, refund amount and date, approval level |
| `sales_targets` | L2 | 138 | `store_id`, `target_month` | Monthly net-sales targets |
| `customers_pii` | **L3** | 3,200 | `customer_id` | `customer_name`, `phone`, `email`, `birth_year` |
| `product_costs` | **L3** | 101 | `sku` | `unit_cost` |

`customers` joined with `customers_pii` on `customer_id`, and `products` joined with
`product_costs` on `sku`, give back the original two tables.

### Changes from the original synthetic set

The data was generated for an internal demo as eight tables. For this sample:

- `customers` and `products` were split as above. No value changed in the split.
- `customers_pii.phone` was replaced with `000-0000-` followed by the customer number
  (`C000123` becomes `000-0000-000123`). The generated numbers had the shape of real
  11-digit mainland mobile numbers and could belong to real people. The new values cannot
  be dialled and stay unique per customer. No lab answer uses a phone number.
- Product brands that resembled real trademarks were renamed to invented ones (in
  `products.brand` and the brand prefix of `products.product_name`), and store names that
  carried a real shopping mall or complex name were renamed to invented complex names (in
  `stores.store_name` and in the one document that names a store). The same mapping is used
  everywhere; city, district and street names are unchanged, and so is the private label
  安源优选. No number changed.
- Emails were already `memberNNNNNN@example.com` and are unchanged.

All brand, complex and person names are invented.

## Verify the files

`SHA256SUMS` covers every file under `data/` and `docs/` (not this README). The workshop
pins the hash of `SHA256SUMS` itself. From this folder:

```sh
sha256sum -c SHA256SUMS
sha256sum SHA256SUMS   # 03b698ab45646b639301b09e1fb7240d434f2d56f95cfdac0d95f633d92dd0e4
```

Keep the bytes as they are: no reformatting, no line-ending or trailing-newline changes.

## How the workshop uses it

At boot, the workshop instance clones this repository at the workshop's pinned tag and
checks these files against the `SHA256SUMS` the workshop pins. It then uploads the
tables to a per-team S3 bucket (`anyretail/<table>/` for L1/L2,
`anyretail-l3/<table>/` for L3), creates the AWS Glue database `anyretail` with all
10 tables, and puts the five documents in a managed Amazon Bedrock knowledge base. Two
AWS Context connections, Glue and knowledge base, are prebuilt. The learner creates an
Agent Context that maps only the eight L1/L2 tables, then builds a business-insight agent
and a refund agent on it in the Launchpad console, and turns returns policy
RT-RET-001 §6 into AgentCore Gateway policies with the Greenlight steward.

The workshop, not this sample, holds the lab pages, answer keys and seed scripts. To
rebuild this folder from the eight original tables, use `tools/build_lab5_dataset.py` in
the workshop repository; it also checks row counts, totals and the joins.

If you change a file here, the workshop's pinned `SHA256SUMS` must change with it, or
the lab 5 seed stops before it uploads anything.
