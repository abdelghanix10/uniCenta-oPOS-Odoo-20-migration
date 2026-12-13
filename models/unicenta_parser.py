# Copyright (c) 2026
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html)
"""
Streaming parser for uniCenta oPOS MySQL dump files (``mysqldump`` format).

The dump is never loaded entirely in memory.  We read it line by line and
only decode the ``INSERT INTO ... VALUES ...`` statements of the tables we
are interested in.  This makes it possible to migrate a 300+ MB dump from an
Odoo worker/shell without exhausting RAM.

Supported MySQL literal syntax found in uniCenta dumps:
    * quoted strings with backslash escapes (\\n, \\r, \\', \\", \\\\, \\0 ...)
    * doubled single quotes ('') as an escaped quote
    * the ``_binary '...'`` prefix used for BLOB columns
    * ``b'1'`` bit literals
    * ``NULL``, integers, floats (including negative/exponent notation)
"""

import logging
import re

_logger = logging.getLogger(__name__)

# Column order of the uniCenta oPOS 5.x tables that are relevant for Odoo.
# Used to turn each VALUES tuple into a dict.
UNICENTA_COLUMNS = {
    "categories": [
        "id", "name", "parentid", "image", "texttip", "catshowname", "catorder",
    ],
    "closedcash": [
        "money", "host", "hostsequence", "datestart", "dateend", "nosales",
    ],
    "customers": [
        "id", "searchkey", "taxid", "name", "taxcategory", "card", "maxdebt",
        "address", "address2", "postal", "city", "region", "country",
        "firstname", "lastname", "email", "phone", "phone2", "fax", "notes",
        "visible", "curdate", "curdebt", "image", "isvip", "discount",
        "memodate",
    ],
    "locations": ["id", "name", "address"],
    "orders": [
        "id", "orderid", "qty", "details", "attributes", "notes", "ticketid",
        "ordertime", "displayid", "auxiliary", "completetime",
    ],
    "payments": [
        "id", "receipt", "payment", "total", "tip", "transid", "isprocessed",
        "returnmsg", "notes", "tendered", "cardname", "voucher",
    ],
    "people": ["id", "name", "apppassword", "card", "role", "visible", "image"],
    "products": [
        "id", "reference", "code", "codetype", "name", "pricebuy", "pricesell",
        "category", "taxcat", "attributeset_id", "stockcost", "stockvolume",
        "image", "iscom", "isscale", "isconstant", "printkb", "sendstatus",
        "isservice", "attributes", "display", "isvprice", "isverpatrib",
        "texttip", "warranty", "stockunits", "printto", "supplier", "uom",
        "memodate",
    ],
    "products_cat": ["product", "catorder"],
    "receipts": ["id", "money", "datenew", "attributes", "person"],
    "stockcurrent": ["location", "product", "attributesetinstance_id", "units"],
    "stockdiary": [
        "id", "datenew", "reason", "location", "product",
        "attributesetinstance_id", "units", "price", "appuser", "supplier",
        "supplierdoc",
    ],
    "suppliers": [
        "id", "searchkey", "taxid", "name", "maxdebt", "address", "address2",
        "postal", "city", "region", "country", "firstname", "lastname",
        "email", "phone", "phone2", "fax", "notes", "visible", "curdate",
        "curdebt", "vatid",
    ],
    "taxcategories": ["id", "name"],
    "taxes": [
        "id", "name", "category", "custcategory", "parentid", "rate",
        "ratecascade", "rateorder",
    ],
    "taxlines": ["id", "receipt", "taxid", "base", "amount"],
    "ticketlines": [
        "ticket", "line", "product", "attributesetinstance_id", "units",
        "price", "taxid", "attributes",
    ],
    "tickets": ["id", "tickettype", "ticketid", "person", "customer", "status"],
    "uom": ["id", "name"],
}

INSERT_RE = re.compile(r"^INSERT\s+INTO\s+`([^`]+)`\s+VALUES\s*(.*)$", re.S | re.I)
_INT_RE = re.compile(r"[+-]?\d+$")
_FLOAT_RE = re.compile(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")

_ESCAPES = {
    "0": "\0",
    "b": "\b",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "Z": "\x1a",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "%": "%",
    "_": "_",
}


def _decode_quoted(s, i):
    """Decode a single-quoted MySQL string starting at ``i`` (the quote)."""
    i += 1
    out = []
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 1
            if i < n:
                out.append(_ESCAPES.get(s[i], "\\" + s[i]))
                i += 1
            continue
        if c == "'":
            if i + 1 < n and s[i + 1] == "'":  # '' == escaped quote
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        out.append(c)
        i += 1
    return "".join(out), i


def _decode_value(s, i):
    """Decode one value at ``i``; return ``(value, new_index)``."""
    n = len(s)
    # Skip the _binary / _utf8mb4 introducer used by mysqldump for blobs.
    if s.startswith("_binary ", i):
        i += len("_binary ")
    elif s.startswith("_utf8mb4 ", i):
        i += len("_utf8mb4 ")
    while i < n and s[i] in " \t\r\n":
        i += 1

    if i < n and s[i] == "'":
        return _decode_quoted(s, i)

    # Bit literal: b'1' / b'0'
    if i + 1 < n and s[i] == "b" and s[i + 1] == "'":
        j = s.find("'", i + 2)
        if j == -1:
            return s[i + 2 :], n
        return s[i + 2 : j], j + 1

    # Unquoted numeric / NULL token.
    j = i
    while j < n and s[j] not in ",)":
        j += 1
    token = s[i:j].strip()
    i = j
    if token in ("NULL", "\\N", ""):
        return None, i
    if _INT_RE.match(token):
        return int(token), i
    if _FLOAT_RE.match(token):
        return float(token), i
    return token, i


def parse_values(payload):
    """Yield lists of python values from the ``VALUES (...),(...);`` payload."""
    n = len(payload)
    i = 0
    while i < n:
        c = payload[i]
        if c != "(":
            i += 1
            continue
        i += 1
        row = []
        while i < n:
            while i < n and payload[i] in " \t\r\n":
                i += 1
            if i < n and payload[i] == ")":
                i += 1
                break
            value, i = _decode_value(payload, i)
            row.append(value)
            while i < n and payload[i] in " \t\r\n":
                i += 1
            if i < n and payload[i] == ",":
                i += 1
                continue
            if i < n and payload[i] == ")":
                i += 1
                break
            i += 1
        yield row
        while i < n and payload[i] in " \t\r\n":
            i += 1
        if i < n and payload[i] == ",":
            i += 1
            continue
        if i < n and payload[i] == ";":
            return


def iter_insert_statements(stream):
    """Yield complete INSERT statements from a text stream (multi-line safe)."""
    buffer = ""
    for line in stream:
        if not buffer and not line.lstrip().upper().startswith("INSERT INTO `"):
            continue
        buffer += line
        if line.rstrip().endswith(";"):
            yield buffer
            buffer = ""
    if buffer.strip():
        yield buffer


class UnicentaDumpParser:
    """Parse selected tables of a uniCenta oPOS SQL dump, streaming rows."""

    def __init__(self, path, tables=None, columns_map=None):
        self.path = path
        self.tables = set(tables) if tables else None
        self.columns_map = columns_map or UNICENTA_COLUMNS

    def iter_rows(self, tables=None):
        """Yield ``(table_name, row_dict_or_list)`` for every matching row.

        ``tables`` optionally overrides the table filter of this parser.
        """
        wanted = set(tables) if tables is not None else self.tables
        with open(self.path, "r", encoding="utf-8", errors="replace") as stream:
            for statement in iter_insert_statements(stream):
                match = INSERT_RE.match(statement.strip())
                if not match:
                    continue
                table = match.group(1).lower()
                if wanted and table not in wanted:
                    continue
                columns = self.columns_map.get(table)
                for values in parse_values(match.group(2)):
                    if columns:
                        # Rows with a different arity are skipped defensively.
                        if len(values) == len(columns):
                            yield table, dict(zip(columns, values))
                        else:
                            _logger.warning(
                                "Skipping malformed row in %s (%s values)",
                                table, len(values),
                            )
                    else:
                        yield table, values

    def count(self, table):
        """Return the number of rows for ``table`` (one streaming pass)."""
        return sum(1 for name, _row in self.iter_rows([table]) if name == table)
