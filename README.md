# uniCenta oPOS → Odoo 20 migration addon

Imports historical data from a **uniCenta oPOS 5.x MySQL dump** (created with
`mysqldump`) into an Odoo 20 database.

| Source table | Rows | Odoo target |
|---|---:|---|
| `categories` | 1 | `product.category` |
| `taxcategories` / `taxes` / `taxlines` | 1 / 1 / 100,437 | `account.tax` + order taxes |
| `products` | 25 | `product.product` / `product.template` |
| `customers` / `suppliers` | 0 / 1 | `res.partner` |
| `people` | 2 | `res.users` |
| `locations` | 1 | `stock.location` |
| `closedcash` | 289 | `pos.session` (one per cash session) |
| `tickets` + `receipts` | 100,437 | `pos.order` |
| `ticketlines` | 193,924 | `pos.order.line` |
| `payments` | 100,437 | `pos.payment` |
| `stockcurrent` | 25 | `stock.quant` (optional) |

The dump is read as a stream, so a 300 MB file is **not** loaded into memory.

## Installation

1. The addon folder is in `C:\Program Files\Odoo 20.0.20261018\server\odoo\addons`.
2. **Apps → Update Apps List**, then install **uniCenta oPOS Data Migration**.
3. Upgrade the module if you are updating from a previous version of this addon
   (`-u unicenta_opos_migration` or Apps → Upgrade).

> The two menu actions use Odoo 20's `list` view type (`list,form`), not the
> obsolete `tree` type, so opening **uniCenta ID mappings** and
> **uniCenta migration log** no longer raises `View types not defined tree`.

## Usage — 3-step wizard

Go to **Point of Sale → Configuration → Import uniCenta oPOS**.

### Step 1 — Source
* **Upload SQL dump** (`.sql`) **or** enter a server-side path. An uploaded
  file is saved under the system temp folder and its path is filled in
  automatically.
* Choose the **Company**.
* Choose **Import into POS** — every imported session, order and payment is
  assigned to this Point of Sale instead of creating new POS configs.
* Choose **Opened By / Cashier** (`res.users`) — set on imported sessions and
  used as the order user when the employee is unknown.
* Choose a **Default payment method** — fallback for SQL payment types that
  are not mapped explicitly.
* Tick the entities to import and set the options (dry run, batch size, max
  orders, date range, currency, posting, stock).
* Click **Preview**.

### Step 2 — Preview & Mapping
The wizard shows source counts (tickets, lines, payments, sessions, products)
and one notebook tab per selected entity. Each tab contains **two tables**:

* **SQL → Odoo** — one row per source record with a selector for the Odoo
  record to reuse. Leave the selector empty to create a new Odoo record.
* **Available Odoo records** — a read-only catalog to help choose IDs.

Tabs are provided for Categories, Products, Customers & Suppliers, Employees,
Taxes and Payment Methods. Click **Back** to change the source/options, or
**Confirm Import** to continue.

### Step 3 — Imported
The result summary (created/skipped counts and step messages) is shown in the
wizard and stored in **uniCenta migration log**.

### Behaviour details
* **Taxes disabled** → products and order lines use the existing **0% sale
  tax** (one is created if missing). Taxes are not imported.
* **Taxes enabled** → the tax mapping tab is used; unmapped taxes are imported
  and products/orders fall back to the 0% tax.
* **Sessions** → `Opening Balance = 0`, `Closing Balance = net cash payments`
  recorded for that closed-cash session (stored on the linked bank statement).
* **Customers vs suppliers** mapping keys are qualified (`customers:<id>` /
  `suppliers:<id>`) because both tables can reuse the same id.

Re-running is safe: `unicenta.mapping` remembers imported source rows.

## Full import from Odoo shell

```powershell
Get-Content "C:\Program Files\Odoo 20.0.20261018\server\odoo\addons\unicenta_opos_migration\scripts\import_from_shell.py" |
  & "C:\Program Files\Odoo 20.0.20261018\python\python.exe" `
    "C:\Program Files\Odoo 20.0.20261018\server\odoo-bin" shell `
    -d YOUR_DATABASE -c "C:\Program Files\Odoo 20.0.20261018\server\odoo.conf" --no-http
```

Edit the `options` dict first (you can pass `pos_config_id`, `session_user_id`,
`default_payment_method_id` and a `mapping` dict there too).

## Notes and limitations

* `orders` (kitchen orders), `shifts`, `places`, `floors`, `reservations`,
  `vouchers` and attribute tables are not imported (empty or no Odoo equivalent).
* The sample tax rate is `0`, so totals equal the sum of line subtotals.
* Uploading a 300 MB file through the browser may hit web-server upload limits;
  use the server-path option for the full file.
* Source password hashes are not imported; staff logins are
  `unicenta_<name>_<source id>`.

## Files

```
unicenta_opos_migration/
├── __init__.py
├── __manifest__.py
├── README.md
├── models/
│   ├── unicenta_parser.py        # streaming MySQL dump parser
│   ├── unicenta_mapping.py       # id mapping + migration log models
│   ├── mapping_line.py           # preview/mapping rows (transient)
│   ├── unicenta_migrator.py      # migration engine
│   ├── migration_wizard.py       # 3-step UI wizard
│   └── res_config_settings.py    # default path setting
├── views/
│   ├── migration_wizard_views.xml
│   ├── menus.xml
│   └── res_config_settings_views.xml
├── security/ir.access.csv
└── scripts/import_from_shell.py
```

## Verification

Tested on Odoo 20.0 with the supplied dump:

* 100,437 tickets / 193,924 lines / 100,437 payments parsed in ~40 s.
* Preview populates all mapping tabs; uploaded files are parsed correctly.
* Selected POS, cashier and payment method are applied to sessions/orders.
* **Posted imports**: orders are created as Paid, payments are added, then the
  state is set to Done — this avoids
  `You cannot edit a payment for a posted order`.
* Cash payment methods are linked to the chosen POS (a private copy is created
  if the selected cash method belongs to another POS), so
  `payment method ... not allowed in the config` cannot occur.
* Re-running with another POS moves already-imported sessions to that POS.
* Taxes disabled → 0% tax on products and lines; taxes enabled → mapped tax used.
* Session opening balance `0`, closing balance = net cash (e.g. `5134.0`);
  balances are also filled for sessions imported by older versions on re-run.
* Both menu actions expose `list,form` views and load list views successfully.
