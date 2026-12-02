#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PohodaSync – prepojenie e-shopu s účtovníctvom POHODA.

* Ručne: stiahne nové objednávky z e-shopu, vytvorí v POHODE prijatú objednávku
  a vydanú faktúru a e-shopu potvrdí, že je objednávka spracovaná.
* Zásoby: vyexportuje stav zásob z POHODY a pošle ho na e-shop – ručne alebo
  automaticky v intervale (predvolene vypnuté).
* Testovací režim: pozastaví automatiku a ponúkne bezpečné spôsoby sťahovania.

Beží ako portable aplikácia v systémovej lište. Nastavenia, história a denník sa
ukladajú do priečinka PohodaSync_data vedľa .exe súboru. Údaje konkrétnej firmy
(token e-shopu, IČO, …) patria do local_defaults.json, ktorý nie je v gite.

Autor: Titto
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import traceback
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlencode
from xml.sax.saxutils import escape as _xml_escape

import requests
import urllib3

APP_NAME = "PohodaSync"
APP_AUTHOR = "Titto"
APP_VERSION = "1.2.2"
APP_TITLE = f"{APP_NAME} by {APP_AUTHOR}"
APP_USER_MODEL_ID = f"{APP_AUTHOR}.{APP_NAME}"

# Všeobecné predvolené nastavenia (bez údajov konkrétnej firmy). Skutočné hodnoty – token
# e-shopu, IČO, databázu, adresy – dodá súbor local_defaults.json, ktorý nie je v gite
# (pozri local_defaults.example.json). build.bat ho vloží priamo do .exe.
GENERIC_DEFAULTS: dict = {
    "pohoda": {
        "exe": r"C:\Program Files (x86)\STORMWARE\POHODA SK\Pohoda.exe",
        "user": "Admin",
        "password": "",
        "ico": "",
        "database": "",
        "default_rate_vat": "high",
        "timeout_min": 15,
    },
    "eshop": {
        "base_url": "",
        "orders_endpoint": "index.php?route=pohoda/orders/latest&token=",
        "timeout": 15,
        "verify_ssl": False,
    },
    "stock": {
        "enabled": False,  # predvolene vypnuté – zapína sa v Nastaveniach
        "url": "",
        "interval_min": 60,
        "only_internet": False,  # len zásoby s príznakom Internet (ftr:internet) – menší export
        "request_file": "",      # vlastná požiadavka na export (napr. zasoby.xml pôvodného programu)
    },
    "orders_auto": {
        "enabled": False,
        "interval_min": 15,
    },
    "app": {
        "test_mode": True,  # testovací režim: automatika pozastavená, 3 spôsoby sťahovania objednávok
        "autostart": False,
        "start_minimized": False,
        "notifications": True,
    },
    "update": {
        "repo": "Tittos19/pohodaSync",  # GitHub repozitár, z ktorého releasov sa sťahuje nová verzia
        "check_on_start": True,          # len skontroluje a upozorní, inštaluje sa až po potvrdení
    },
}

# Spôsoby ručného sťahovania objednávok (v testovacom režime sú dostupné všetky tri)
ORDER_MODES = {
    "preview": ("1 · Len stiahnuť a zobraziť",
                "Objednávky sa iba zobrazia (položky aj XML pre POHODU). Nič sa neuloží ani neoznačí."),
    "import_nomark": ("2 · Vložiť do POHODY bez označenia na webe",
                      "V POHODE sa vytvorí objednávka a faktúra, e-shop sa NEOZNAČÍ – objednávky prídu znova."),
    "import": ("3 · Vložiť do POHODY a označiť na webe",
               "Bežný postup: objednávka a faktúra v POHODE a e-shopu sa potvrdí spracovanie."),
}

RATE_CHOICES = [
    ("high", "Základná sadzba (23 %)"),
    ("low", "Znížená sadzba (19 %)"),
    ("third", "2. znížená sadzba (5 %)"),
    ("none", "Bez DPH (0 %)"),
]
ALLOWED_RATES = {"none", "high", "low", "third", "historyHigh", "historyLow", "historyThird"}
# Slovenské sadzby DPH (od 2025) → kódy sadzieb POHODY
VAT_PERCENT_TO_CODE = {0: "none", 5: "third", 19: "low", 23: "high"}

# Dĺžkové limity polí podľa XSD schém POHODY (type.xsd, order.xsd, invoice.xsd)
LIMITS = {
    "item_text": 90, "header_text": 240, "unit": 10,
    "company": 255, "name": 64, "street": 64, "city": 45, "zip": 15,
    "email": 98, "phone": 40, "ico": 15, "dic": 18, "icdph": 18,
}

NS = {
    "dat": "http://www.stormware.cz/schema/version_2/data.xsd",
    "rsp": "http://www.stormware.cz/schema/version_2/response.xsd",
    "rdc": "http://www.stormware.cz/schema/version_2/documentresponse.xsd",
    "ord": "http://www.stormware.cz/schema/version_2/order.xsd",
    "inv": "http://www.stormware.cz/schema/version_2/invoice.xsd",
    "typ": "http://www.stormware.cz/schema/version_2/type.xsd",
    "lStk": "http://www.stormware.cz/schema/version_2/list_stock.xsd",
    "ftr": "http://www.stormware.cz/schema/version_2/filter.xsd",
}

# Hlavičky pri odosielaní zásob – rovnaké ako pôvodný program na zásoby, ktoré firewall
# e-shopu pozná a púšťa.
STOCK_UPLOAD_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/58.0.3029.110 Safari/537.3"),
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/x-www-form-urlencoded",
}

STOCK_SIZE_HINT = ("E-shop zrejme neprijme takú veľkú požiadavku – zmenšite export v Nastaveniach "
                   "(len zásoby s príznakom Internet alebo vlastná požiadavka, napr. zasoby.xml pôvodného programu).")

POHODA_SYSTEM_DBS = {"ciselniky", "globaldata", "psc", "phlog", "pohodasys", "sestavy", "svatky"}

log = logging.getLogger(APP_NAME)


# =============================================================================
#  Cesty a nastavenia
# =============================================================================

def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _is_writable(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / ".zapis_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


@dataclass
class Paths:
    root: Path

    @classmethod
    def default(cls) -> "Paths":
        folder = app_dir() / f"{APP_NAME}_data"
        if not _is_writable(folder):  # napr. .exe v Program Files
            folder = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / APP_NAME
            folder.mkdir(parents=True, exist_ok=True)
        return cls(folder)

    @property
    def settings(self) -> Path:
        return self.root / "nastavenia.json"

    @property
    def state(self) -> Path:
        return self.root / "stav.json"

    @property
    def log_file(self) -> Path:
        return self.root / "dennik.log"

    @property
    def history(self) -> Path:
        return self.root / "historia.sqlite"

    @property
    def jobs(self) -> Path:
        return self.root / "praca"

    @property
    def errors(self) -> Path:
        return self.root / "chyby"

    @property
    def last_stock_export(self) -> Path:
        return self.root / "posledny_export_zasob.xml"

    def ensure(self) -> None:
        for folder in (self.root, self.jobs, self.errors):
            folder.mkdir(parents=True, exist_ok=True)


def deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


LOCAL_DEFAULTS_FILE = "local_defaults.json"


def _strip_comments(data):
    """Kľúče začínajúce „_“ slúžia v JSON ako komentáre – do nastavení nepatria."""
    if isinstance(data, dict):
        return {k: _strip_comments(v) for k, v in data.items() if not str(k).startswith("_")}
    return data


def load_default_settings() -> dict:
    """Všeobecné predvolené hodnoty doplnené o local_defaults.json (ak existuje).

    Hľadá sa vedľa .exe / skriptu a vo vnútri .exe (build.bat ho tam pribalí).
    Premenná POHODASYNC_NO_LOCAL_DEFAULTS=1 ho vypne (používajú testy).
    """
    if os.environ.get("POHODASYNC_NO_LOCAL_DEFAULTS"):
        return copy.deepcopy(GENERIC_DEFAULTS)
    candidates = [app_dir() / LOCAL_DEFAULTS_FILE]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(Path(bundle) / LOCAL_DEFAULTS_FILE)
    for path in candidates:
        if path.is_file():
            try:
                return deep_merge(GENERIC_DEFAULTS, _strip_comments(json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError) as exc:
                log.warning("%s sa nedá načítať (%s) – použijem všeobecné predvolené hodnoty.", path, exc)
    return copy.deepcopy(GENERIC_DEFAULTS)


DEFAULT_SETTINGS: dict = load_default_settings()


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        log.warning("Súbor %s sa nedá načítať (%s) – použijem predvolené hodnoty.", path.name, exc)
        try:
            shutil.copy2(path, path.with_suffix(path.suffix + ".poskodeny"))
        except OSError:
            pass
        return default


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_settings(paths: Paths) -> dict:
    return deep_merge(DEFAULT_SETTINGS, _read_json(paths.settings, {}))


def save_settings(paths: Paths, settings: dict) -> None:
    _write_json(paths.settings, settings)


def setup_file_logging(paths: Paths) -> None:
    log.setLevel(logging.INFO)
    handler = RotatingFileHandler(paths.log_file, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)


# =============================================================================
#  Pomocné funkcie
# =============================================================================

def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def norm_text(value) -> str:
    """Odstráni nadbytočné medzery (aj dvojité medzery z e-shopu)."""
    return " ".join(str(value).split()) if value is not None else ""


def clip(value, limit: int) -> str:
    text = norm_text(value)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def xml_text(value, limit: int | None = None) -> str:
    """Bezpečný text do XML: oreže na limit schémy a escapuje &, <, >, úvodzovky."""
    text = clip(value, limit) if limit else norm_text(value)
    return _xml_escape(text, {'"': "&quot;", "'": "&apos;"})


def to_decimal(value, default: str = "0") -> Decimal:
    if value is None or (isinstance(value, str) and not value.strip()):
        return Decimal(default)
    try:
        return Decimal(str(value).replace(",", ".").strip())
    except InvalidOperation:
        return Decimal(default)


def fmt_dec(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text


def round2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def safe_stem(text: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._")
    return stem[:80] or "doklad"


def sanitize_rate(rate: str) -> str:
    rate = (rate or "").split(";", 1)[0].strip()
    return rate if rate in ALLOWED_RATES else "none"


def vat_code_for(item: dict, default_code: str) -> str:
    raw = item.get("vat_rate")
    if raw is None or isinstance(raw, bool) or (isinstance(raw, str) and not raw.strip()):
        return default_code
    try:
        percent = int(Decimal(str(raw).replace(",", ".")))
    except (InvalidOperation, ValueError):
        return default_code
    return VAT_PERCENT_TO_CODE.get(percent, "none")


def fmt_money(value) -> str:
    text = f"{float(value):,.2f}".replace(",", " ").replace(".", ",")
    return f"{text} €"


def fmt_dt(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return iso


def fmt_date(iso_date: str | None) -> str:
    try:
        return datetime.strptime((iso_date or "")[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return iso_date or ""


def human_delta(delta: timedelta) -> str:
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 60:
        return f"{seconds} s"
    minutes, _ = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min"


def read_pohoda_text(path: Path) -> str:
    """Prečíta XML z POHODY podľa deklarovaného kódovania (zvyčajne Windows-1250)."""
    raw = path.read_bytes()
    match = re.search(rb'encoding="([^"]+)"', raw[:200])
    encoding = match.group(1).decode("ascii", "ignore") if match else "cp1250"
    try:
        return raw.decode(encoding, errors="replace")
    except LookupError:
        return raw.decode("cp1250", errors="replace")


_TOKEN_RE = re.compile(r"(token=)[^&\s'\"()]+", re.IGNORECASE)


def redact(text) -> str:
    """Skryje token e-shopu – requests ho pri chybe spojenia vloží do správy spolu s adresou."""
    return _TOKEN_RE.sub(r"\1***", str(text))


def open_path(path: Path) -> None:
    try:
        os.startfile(str(path))  # type: ignore[attr-defined]
    except (AttributeError, OSError) as exc:
        log.warning("Nedá sa otvoriť %s: %s", path, exc)


# =============================================================================
#  Objednávky z e-shopu a XML pre POHODU
# =============================================================================

@dataclass
class Order:
    raw: dict
    id: str
    number: str
    date: str
    customer: dict
    items: list
    payment: dict

    @property
    def key(self) -> str:
        return self.id or self.number

    @property
    def ext_id(self) -> str:
        return f"WEB-{self.id or self.number}"

    @property
    def customer_label(self) -> str:
        return norm_text(self.customer.get("company")) or norm_text(self.customer.get("name")) or "—"

    @property
    def total_net(self) -> Decimal:
        total = Decimal("0")
        for item in self.items:
            total += to_decimal(item.get("qty"), "1") * to_decimal(item.get("unit_price"))
        return round2(total)

    @property
    def payment_label(self) -> str:
        return norm_text(self.payment.get("string") or self.payment.get("method") or self.payment.get("code"))


def normalize_order(raw: dict) -> Order:
    order_id = norm_text(raw.get("id"))
    number = norm_text(raw.get("number")) or (
        f"OBJ-{order_id}" if order_id else f"OBJ-{datetime.now():%Y%m%d%H%M%S}")
    order_date = norm_text(raw.get("date"))[:10] or date.today().isoformat()
    customer = raw.get("customer") if isinstance(raw.get("customer"), dict) else {}
    items = [it for it in (raw.get("items") or []) if isinstance(it, dict)]
    payment = raw.get("payment") if isinstance(raw.get("payment"), dict) else {}
    return Order(raw=raw, id=order_id, number=number, date=order_date,
                 customer=customer, items=items, payment=payment)


def _address_xml(customer: dict, indent: str) -> str:
    fields = [
        ("company", customer.get("company"), LIMITS["company"]),
        ("name", customer.get("name"), LIMITS["name"]),
        ("street", customer.get("street"), LIMITS["street"]),
        ("city", customer.get("city"), LIMITS["city"]),
        ("zip", customer.get("zip"), LIMITS["zip"]),
    ]
    # Pripravené na e-faktúry: IČO / DIČ / IČ DPH sa pošlú, ak ich e-shop dodá.
    optional = [
        ("ico", customer.get("ico"), LIMITS["ico"]),
        ("dic", customer.get("dic"), LIMITS["dic"]),
        ("icDph", customer.get("ic_dph") or customer.get("icdph"), LIMITS["icdph"]),
    ]
    fields += [f for f in optional if norm_text(f[1])]
    fields += [
        ("phone", customer.get("phone"), LIMITS["phone"]),
        ("email", customer.get("email"), LIMITS["email"]),
    ]
    return "\n".join(f"{indent}<typ:{tag}>{xml_text(value, limit)}</typ:{tag}>" for tag, value, limit in fields)


def build_order_xml(order: Order, settings: dict) -> str:
    ico = xml_text(settings["pohoda"]["ico"])
    default_rate = sanitize_rate(settings["pohoda"]["default_rate_vat"])
    number = xml_text(order.number)
    items = []
    for item in order.items:
        items.append(f"""        <ord:orderItem>
          <ord:text>{xml_text(item.get("name") or "Položka", LIMITS["item_text"])}</ord:text>
          <ord:quantity>{fmt_dec(to_decimal(item.get("qty"), "1"))}</ord:quantity>
          <ord:unit>{xml_text(item.get("unit") or "ks", LIMITS["unit"])}</ord:unit>
          <ord:rateVAT>{vat_code_for(item, default_rate)}</ord:rateVAT>
          <ord:homeCurrency>
            <typ:unitPrice>{fmt_dec(to_decimal(item.get("unit_price")))}</typ:unitPrice>
          </ord:homeCurrency>
        </ord:orderItem>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<dat:dataPack xmlns:dat="{NS['dat']}" xmlns:ord="{NS['ord']}" xmlns:typ="{NS['typ']}"
  id="{number}" ico="{ico}" application="{APP_NAME}" version="2.0" note="{xml_text('Objednávka prijatá ' + order.number)}">
  <dat:dataPackItem id="{number}" version="2.0">
    <ord:order version="2.0">
      <ord:orderHeader>
        <ord:orderType>receivedOrder</ord:orderType>
        <ord:number>
          <typ:numberRequested>{number}</typ:numberRequested>
        </ord:number>
        <ord:extId>
          <typ:ids>{xml_text(order.ext_id)}</typ:ids>
          <typ:exSystemName>WEB</typ:exSystemName>
        </ord:extId>
        <ord:date>{xml_text(order.date)}</ord:date>
        <ord:text>{xml_text('Objednávka ' + order.number, LIMITS['header_text'])}</ord:text>
        <ord:partnerIdentity>
          <typ:address>
{_address_xml(order.customer, '            ')}
          </typ:address>
        </ord:partnerIdentity>
      </ord:orderHeader>
      <ord:orderDetail>
{chr(10).join(items)}
      </ord:orderDetail>
      <ord:orderSummary>
        <ord:roundingDocument>math2one</ord:roundingDocument>
      </ord:orderSummary>
    </ord:order>
  </dat:dataPackItem>
</dat:dataPack>
"""


def build_invoice_xml(order: Order, settings: dict) -> str:
    ico = xml_text(settings["pohoda"]["ico"])
    default_rate = sanitize_rate(settings["pohoda"]["default_rate_vat"])
    number = xml_text(order.number)
    fa_id = xml_text("FA-" + order.number)
    items = []
    for item in order.items:
        price = to_decimal(item.get("unit_price"))
        vat_amount = round2(to_decimal(item.get("vat_amount")))
        code = norm_text(item.get("code"))
        stock = f"""
          <inv:stockItem>
            <typ:stockItem>
              <typ:ids>{xml_text(code)}</typ:ids>
            </typ:stockItem>
          </inv:stockItem>""" if code else ""
        items.append(f"""        <inv:invoiceItem>
          <inv:text>{xml_text(item.get("name") or "Položka", LIMITS["item_text"])}</inv:text>
          <inv:quantity>{fmt_dec(to_decimal(item.get("qty"), "1"))}</inv:quantity>
          <inv:unit>{xml_text(item.get("unit") or "ks", LIMITS["unit"])}</inv:unit>
          <inv:rateVAT>{vat_code_for(item, default_rate)}</inv:rateVAT>
          <inv:homeCurrency>
            <typ:unitPrice>{fmt_dec(price)}</typ:unitPrice>
            <typ:price>{fmt_dec(price)}</typ:price>
            <typ:priceVAT>{fmt_dec(vat_amount)}</typ:priceVAT>
          </inv:homeCurrency>{stock}
        </inv:invoiceItem>""")
    payment = norm_text(order.payment.get("string"))
    payment_xml = f"""
        <inv:paymentType>
          <typ:ids>{xml_text(payment)}</typ:ids>
        </inv:paymentType>""" if payment else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<dat:dataPack xmlns:dat="{NS['dat']}" xmlns:inv="{NS['inv']}" xmlns:typ="{NS['typ']}"
  id="{fa_id}" ico="{ico}" application="{APP_NAME}" version="2.0" note="{xml_text('Faktúra z objednávky ' + order.number)}">
  <dat:dataPackItem id="{fa_id}" version="2.0">
    <inv:invoice version="2.0">
      <inv:invoiceHeader>
        <inv:invoiceType>issuedInvoice</inv:invoiceType>
        <inv:numberOrder>{number}</inv:numberOrder>
        <inv:dateOrder>{xml_text(order.date)}</inv:dateOrder>
        <inv:text>{xml_text('Faktúra z objednávky ' + order.number, LIMITS['header_text'])}</inv:text>
        <inv:date>{xml_text(order.date)}</inv:date>
        <inv:dateTax>{xml_text(order.date)}</inv:dateTax>
        <inv:dateAccounting>{xml_text(order.date)}</inv:dateAccounting>{payment_xml}
        <inv:partnerIdentity>
          <typ:address>
{_address_xml(order.customer, '            ')}
          </typ:address>
        </inv:partnerIdentity>
      </inv:invoiceHeader>
      <inv:invoiceDetail>
{chr(10).join(items)}
      </inv:invoiceDetail>
      <inv:invoiceSummary>
        <inv:roundingDocument>none</inv:roundingDocument>
        <inv:roundingVAT>none</inv:roundingVAT>
      </inv:invoiceSummary>
    </inv:invoice>
  </dat:dataPackItem>
</dat:dataPack>
"""


def build_stock_request_xml(settings: dict) -> str:
    """Požiadavka na export zásob. Bez filtra = všetky zásoby; s `only_internet` len zásoby
    s príznakom Internet (oficiálna ukážka Stormware zasoby_04_v2.0.xml)."""
    ico = xml_text(settings["pohoda"]["ico"])
    request = ("<lStk:requestStock>\n        <ftr:filter>\n          <ftr:internet>true</ftr:internet>\n"
               "        </ftr:filter>\n      </lStk:requestStock>"
               if settings["stock"].get("only_internet") else "<lStk:requestStock/>")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<dat:dataPack xmlns:dat="{NS['dat']}" xmlns:lStk="{NS['lStk']}" xmlns:ftr="{NS['ftr']}"
  id="ZASOBY" ico="{ico}" application="{APP_NAME}" version="2.0" note="Export zásob pre e-shop">
  <dat:dataPackItem id="ZASOBY" version="2.0">
    <lStk:listStockRequest version="2.0" stockVersion="2.0">
      {request}
    </lStk:listStockRequest>
  </dat:dataPackItem>
</dat:dataPack>
"""


def stock_request_bytes(settings: dict) -> tuple[bytes, str]:
    """(obsah požiadavky, popis do denníka). Vlastný súbor sa použije bez zmeny (aj jeho kódovanie)."""
    custom = norm_text(settings["stock"].get("request_file"))
    if custom:
        path = Path(custom)
        try:
            return path.read_bytes(), f"vlastná požiadavka {path}"
        except OSError as exc:
            raise PohodaError(f"Vlastnú požiadavku na export zásob sa nepodarilo načítať ({path}): {exc}") from None
    label = "len zásoby s príznakom Internet" if settings["stock"].get("only_internet") else "všetky zásoby"
    return build_stock_request_xml(settings).encode("utf-8"), label


# =============================================================================
#  Odpovede POHODY
# =============================================================================

_EXISTS_RE = re.compile(r"(už|již)\s+existuje", re.IGNORECASE)


@dataclass
class PackItemResult:
    id: str
    state: str
    ok: bool
    exists: bool
    message: str
    produced_number: str = ""
    warnings: list = field(default_factory=list)


@dataclass
class ResponseResult:
    pack_state: str
    pack_note: str
    items: list
    root: ET.Element | None = None

    def first(self) -> PackItemResult | None:
        return self.items[0] if self.items else None


def parse_response(path: Path) -> ResponseResult:
    raw = path.read_bytes()
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        text = read_pohoda_text(path)
        root = ET.fromstring(re.sub(r'encoding="[^"]+"', 'encoding="UTF-8"', text, count=1).encode("utf-8"))
    rsp, rdc = NS["rsp"], NS["rdc"]
    items = []
    for pack_item in root.findall(f"{{{rsp}}}responsePackItem"):
        state = pack_item.get("state", "")
        note = norm_text(pack_item.get("note", ""))
        inner_states = [child.get("state") for child in pack_item if child.get("state")]
        errors, warnings, notes = [], [], [note]
        for detail in pack_item.iter(f"{{{rdc}}}detail"):
            d_state = (detail.findtext(f"{{{rdc}}}state") or "").strip()
            d_note = norm_text(detail.findtext(f"{{{rdc}}}note"))
            notes.append(d_note)
            if d_state == "error":
                errors.append(d_note)
            elif d_state == "warning" and d_note:
                warnings.append(d_note)
        produced = pack_item.find(f".//{{{rdc}}}producedDetails/{{{rdc}}}number")
        ok = state in ("ok", "warning") and all(s in ("ok", "warning") for s in inner_states)
        exists = any(_EXISTS_RE.search(n or "") for n in notes)
        message = note or "; ".join(e for e in errors if e) or ""
        items.append(PackItemResult(
            id=pack_item.get("id", ""), state=state, ok=ok, exists=exists, message=message,
            produced_number=(produced.text or "").strip() if produced is not None else "",
            warnings=warnings))
    return ResponseResult(root.get("state", ""), norm_text(root.get("note", "")), items, root)


def count_stock_items(result: ResponseResult) -> int:
    if result.root is None:
        return 0
    return sum(1 for _ in result.root.iter(f"{{{NS['lStk']}}}stock"))


# =============================================================================
#  Spúšťanie POHODY (XML komunikácia cez príkazový riadok)
# =============================================================================

class PohodaError(RuntimeError):
    pass


class EshopError(RuntimeError):
    pass


def pohoda_dirs(exe: Path) -> dict[str, Path]:
    """Priečinky POHODY podľa PhDir.ini vedľa Pohoda.exe: {"all", "data", "log"}; bez PhDir.ini {}.

    `All` je nadradený priečinok, z ktorého sa odvodzujú ostatné, ak nie sú zadané explicitne.
    Prázdny `All` = priečinok s Pohoda.exe (staršie inštalácie typu C:\\PohodaSK\\Data, ...\\Log).
    Relatívne cesty sa berú voči priečinku s Pohoda.exe.
    """
    ini = exe.parent / "PhDir.ini"
    values: dict[str, str] = {}
    try:
        for line in ini.read_text(encoding="cp1250", errors="replace").splitlines():
            match = re.match(r'\s*(All|Data|Log)\s*=\s*"?([^";]*)"?', line, re.IGNORECASE)
            if match:
                values[match.group(1).lower()] = match.group(2).strip()
    except OSError:
        return {}

    def resolve(text: str) -> Path:
        path = Path(text)
        return path if path.is_absolute() else exe.parent / path

    root = resolve(values["all"]) if values.get("all") else exe.parent
    return {"all": root,
            "data": resolve(values["data"]) if values.get("data") else root / "Data",
            "log": resolve(values["log"]) if values.get("log") else root / "Log"}


def _existing_dirs(candidates: list[Path]) -> list[Path]:
    seen, result = set(), []
    for folder in candidates:
        key = str(folder).lower().rstrip("\\/")
        if key not in seen and folder.is_dir():
            seen.add(key)
            result.append(folder)
    return result


def pohoda_data_dirs(exe: Path) -> list[Path]:
    """Kde má tento Pohoda.exe databázy. PhDir.ini je záväzný – nehľadá sa inde, inak by sa databáza
    „našla“ aj v dátach inej inštalácie POHODY, s ktorou tento Pohoda.exe nepracuje."""
    dirs = pohoda_dirs(exe)
    if dirs:
        return _existing_dirs([dirs["data"]])
    program_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
    return _existing_dirs([exe.parent / "Data", program_data / "STORMWARE" / "POHODA SK" / "Data",
                           program_data / "STORMWARE" / "POHODA" / "Data"])


PATH_HINT = ("Presuňte PohodaSync.exe spolu s priečinkom PohodaSync_data do priečinka bez diakritiky, "
             "napr. C:\\PohodaSync.")


def path_diacritics(path: Path) -> str:
    """Znaky mimo ASCII (diakritika) v ceste – napr. „ýč“ pre „Nový priečinok“."""
    return "".join(sorted({ch for ch in str(path) if ord(ch) > 127}))


def path_warning(path: Path) -> str:
    """Upozornenie na cestu, ktorú POHODA dostane v konfigurácii XML a s ktorou nemusí fungovať.

    Prejaví sa tak, že POHODA skončí s kódom 0, ale nevytvorí žiadnu odpoveď (nenájde požiadavky).
    """
    chars = path_diacritics(path)
    if not chars:
        return ""
    return (f"Cesta k dátam programu obsahuje diakritiku ({chars}):\n{path}\n\n"
            f"POHODA s takou cestou nemusí fungovať. {PATH_HINT}")


def missing_response_hint(work_dir: Path) -> str:
    """Doplnok k hláseniu, keď POHODA nevytvorila odpoveď a do svojho priečinka Log nič nezapísala."""
    chars = path_diacritics(work_dir)
    return f" Možná príčina: cesta k dátam programu obsahuje diakritiku ({chars}). {PATH_HINT}" if chars else ""


# Keď POHODA nevie spracovať požiadavky ako celok (potrebný prevod účtovnej jednotky, vypršaná
# licencia…), skončí s kódom 0, do response_dir nezapíše nič a chybu uloží do svojho priečinka Log:
# xml_err.xml (responsePack s note) alebo _BatchPh_tmp_<pid>.log / Batch.log (záznam „3 - Error“).
_POHODA_LOG_HEADER = re.compile(r"^#[^,]*, (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),.*, (\d) - \w+\s*$")
POHODA_ERROR_HINTS = {
    "prevod účtovnej jednotky": "Otvorte túto účtovnú jednotku v POHODE a potvrďte prevod (býva potrebný "
                                "po aktualizácii POHODY), potom ju zatvorte a skúste to znova.",
    "platnosť tejto verzie": "Licencia POHODY na tomto počítači vypršala – treba ju predĺžiť alebo aktivovať.",
}


def pohoda_log_dirs(exe: Path) -> list[Path]:
    """Priečinok Log POHODY: podľa PhDir.ini, inak vedľa priečinka Data (…\\POHODA SK\\Log)."""
    dirs = pohoda_dirs(exe)
    if dirs:
        return _existing_dirs([dirs["log"]])
    return _existing_dirs([folder.parent / "Log" for folder in pohoda_data_dirs(exe)])


def _log_entry_errors(text: str, since: datetime) -> list[str]:
    errors, current = [], None
    for line in text.splitlines():
        match = _POHODA_LOG_HEADER.match(line)
        if match:
            current = None
            try:
                stamp = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if stamp >= since and int(match.group(2)) <= 4:  # 1–4 chyby a varovania, 6 = informácia
                current = []
                errors.append(current)
        elif current is not None and line.strip() and not line.startswith("---"):
            current.append(line.strip())
    return [norm_text(" ".join(lines)) for lines in errors if lines]


def pohoda_logged_error(exe: Path, since: datetime) -> str:
    """Chyba, ktorú POHODA od `since` zapísala do svojho priečinka Log, s radou, čo s ňou. Inak ''."""
    since = since - timedelta(seconds=2)
    found: list[str] = []
    for folder in pohoda_log_dirs(exe):
        for path in [folder / "xml_err.xml", folder / "Batch.log", *sorted(folder.glob("_BatchPh_tmp_*.log"))]:
            try:
                if not path.is_file() or datetime.fromtimestamp(path.stat().st_mtime) < since:
                    continue
                if path.suffix.lower() == ".xml":
                    result = parse_response(path)
                    found += [result.pack_note] + [item.message for item in result.items]
                else:
                    found += _log_entry_errors(read_pohoda_text(path), since)
            except (OSError, ET.ParseError):
                continue
    message = " ".join(dict.fromkeys(m for m in found if m))  # bez opakovaní, v poradí výskytu
    hints = [hint for key, hint in POHODA_ERROR_HINTS.items() if key in message.lower()]
    return " ".join([message, *hints]).strip()


def detect_databases(exe: Path) -> list[str]:
    found = []
    for folder in pohoda_data_dirs(exe):
        for mdb in sorted(folder.glob("*.mdb")):
            if mdb.stem.lower() not in POHODA_SYSTEM_DBS and mdb.name not in found:
                found.append(mdb.name)
    # účtovné jednotky (IČO_rok) dopredu, novší rok skôr
    found.sort(key=lambda n: (not re.match(r"^\d+_\d{4}\.mdb$", n, re.I), [-ord(c) for c in n]))
    return found


_SKIP_TOP_DIRS = {"windows", "users", "programdata", "$recycle.bin", "system volume information",
                  "recovery", "perflogs", "$windows.~bt", "$windows.~ws"}


def _subdirs(folder: Path) -> list[Path]:
    try:
        return [p for p in folder.iterdir() if p.is_dir()]
    except OSError:
        return []


def find_pohoda_installations() -> list[Path]:
    """Pohoda.exe v Program Files\\STORMWARE\\* a do dvoch úrovní na systémovom disku (napr. C:\\PohodaSK).

    Na jednom PC môžu byť dve inštalácie s rôznymi dátami (2. PC: Program Files aj C:\\PohodaSK).
    """
    found: list[Path] = []
    for env, default in (("ProgramFiles(x86)", r"C:\Program Files (x86)"), ("ProgramFiles", r"C:\Program Files")):
        found += [folder / "Pohoda.exe" for folder in _subdirs(Path(os.environ.get(env, default)) / "STORMWARE")]
    drive = Path(os.environ.get("SystemDrive", "C:") + "\\")
    for top in _subdirs(drive):
        if top.name.lower() in _SKIP_TOP_DIRS or top.name.lower().startswith("program files"):
            continue
        found += [top / "Pohoda.exe"] + [sub / "Pohoda.exe" for sub in _subdirs(top)]
    seen, result = set(), []
    for exe in found:
        key = str(exe).lower()
        if key not in seen and exe.is_file():
            seen.add(key)
            result.append(exe)
    return result


def installations_with_database(database: str, exclude: Path | None = None) -> list[Path]:
    """Ostatné inštalácie POHODY, v ktorých dátach je databáza `database`."""
    skip = str(exclude).lower() if exclude else ""
    return [exe for exe in find_pohoda_installations()
            if str(exe).lower() != skip and database.lower() in (d.lower() for d in detect_databases(exe))]


def wrong_exe_hint(exe: Path, database: str) -> str:
    """Rada, ak databáza nie je v dátach zvoleného Pohoda.exe (2. PC: dve inštalácie POHODY). Inak ''."""
    data_dirs = pohoda_data_dirs(exe)
    known = [d.lower() for d in detect_databases(exe)]
    if not data_dirs or not database or database.lower() in known:
        return ""
    if not known and not pohoda_dirs(exe):  # bez PhDir.ini a bez jednotiek nevieme isto, kde má POHODA dáta
        return ""
    others = installations_with_database(database, exclude=exe)
    where = (f" Databáza je v inštalácii {others[0]} – vyberte tento Pohoda.exe v Nastaveniach."
             if others else " Vyberte v Nastaveniach Pohoda.exe, ktorý používate (cesta z ikony POHODY).")
    return (f"Databáza {database} sa nenašla v dátach tohto Pohoda.exe ({data_dirs[0]}). "
            f"Pravdepodobne je vybraná iná inštalácia POHODY.{where}")


class PohodaRunner:
    """Spustí `Pohoda.exe /XML` nad priečinkom s požiadavkami a počká na odpovede."""

    RESPONSE_WAIT_S = 30  # ako dlho po skončení POHODY ešte čakať na súbory s odpoveďami

    RC_HINTS = {
        -6: ("POHODA sa nevedela pripojiť k databáze. Najčastejšie je účtovná jednotka "
             "otvorená v POHODE (zatvorte ju), alebo nesedí meno, heslo či názov databázy."),
        # chyby prípravy dávky podľa dokumentácie Stormware (XML – spracovanie z príkazového riadku)
        551: "POHODA nenašla konfiguračný súbor (INI).",
        553: "POHODA nevedela otvoriť databázu – skontrolujte jej názov a či patrí k vybranému Pohoda.exe.",
        554: "POHODA nevedela prihlásiť používateľa – skontrolujte meno a heslo v Nastaveniach.",
        555: "Používateľ v POHODE nemá právo na XML import (Dátová komunikácia).",
        557: "Vypršal čas na aktiváciu POHODY – aktivujte licenciu.",
    }

    def __init__(self, settings: dict, logger: logging.Logger = log):
        self.cfg = settings["pohoda"]
        self.log = logger

    def run(self, work_dir: Path, expected: list[str], compact_output: bool = False) -> None:
        """compact_output – odpoveď bez odsadenia (format_output = 0) ako pôvodný program na zásoby.

        Export zásob sa posiela na e-shop ako formulár, kde sa každý prázdny znak kóduje na 3 znaky:
        formátovaný export niekoľkých tisíc položiek mal vyše 13 MB a e-shop ho neprijal (write
        timeout), bez formátovania má o tretinu menej.
        """
        exe = Path(self.cfg["exe"])
        if not exe.is_file():
            raise PohodaError(f"Pohoda.exe sa nenašla: {exe}. Opravte cestu v Nastaveniach.")
        database = norm_text(self.cfg.get("database"))
        if not database:
            raise PohodaError("V Nastaveniach nie je zadaná databáza POHODY.")
        warning = path_warning(work_dir)
        if warning:
            self.log.warning(warning)
        req_dir, resp_dir = work_dir / "Request", work_dir / "Response"
        req_dir.mkdir(parents=True, exist_ok=True)
        resp_dir.mkdir(parents=True, exist_ok=True)
        ini = work_dir / "pohoda_xml.ini"
        ini_text = (f"[XML]\ninput_dir = {req_dir}\nresponse_dir = {resp_dir}\n"
                    f"database = {database}\ncheck_duplicity = 0\nformat_output = {0 if compact_output else 1}\n")
        try:
            ini.write_bytes(ini_text.encode("cp1250"))
        except UnicodeEncodeError:
            ini.write_text(ini_text, encoding="utf-8")

        user = self.cfg.get("user") or ""
        cmd = [str(exe), "/XML", user, self.cfg.get("password") or "", str(ini)]
        self.log.info("Spúšťam POHODU (/XML, používateľ %s, databáza %s)…", user or "—", database)
        timeout = max(1, int(self.cfg.get("timeout_min") or 15)) * 60
        started = time.monotonic()
        started_at = datetime.now()
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise PohodaError(f"POHODA neodpovedala ani po {timeout // 60} min.") from exc
        except OSError as exc:
            raise PohodaError(f"POHODU sa nepodarilo spustiť: {exc}") from exc
        rc = proc.returncode
        if rc > 0x7FFFFFFF:
            rc -= 1 << 32
        for label, data in (("výstup", proc.stdout), ("chybový výstup", proc.stderr)):
            text = (data or b"").decode("cp1250", errors="replace").strip()
            if text:
                self.log.info("POHODA %s: %s", label, text[:500])
        self.log.info("POHODA skončila za %.1f s (kód %s).", time.monotonic() - started, rc)

        deadline = time.monotonic() + self.RESPONSE_WAIT_S
        missing = [name for name in expected if not (resp_dir / name).exists()]
        while missing and time.monotonic() < deadline:
            time.sleep(0.5)
            missing = [name for name in expected if not (resp_dir / name).exists()]
        if missing:
            logged = pohoda_logged_error(exe, started_at)
            if logged:
                raise PohodaError(f"POHODA požiadavky nespracovala: {logged}")
        if missing and len(missing) == len(expected):  # nespravila nič – je to vôbec správna POHODA?
            wrong = wrong_exe_hint(exe, database)
            if wrong:
                raise PohodaError(f"POHODA nevytvorila žiadnu odpoveď. {wrong}")
        if rc != 0:
            hint = self.RC_HINTS.get(rc, "")
            if missing:
                raise PohodaError(f"POHODA skončila s chybovým kódom {rc}. {hint}".strip())
            self.log.warning("POHODA vrátila kód %s, odpovede však vytvorila. %s", rc, hint)
        if missing:
            self.log.warning("POHODA nevytvorila odpoveď pre: %s", ", ".join(missing))


# =============================================================================
#  E-shop
# =============================================================================

class EshopClient:
    def __init__(self, settings: dict, logger: logging.Logger = log):
        cfg = settings["eshop"]
        self.base_url = norm_text(cfg["base_url"]).rstrip("/")
        self.endpoint = norm_text(cfg["orders_endpoint"]).lstrip("/")
        self.timeout = max(5, int(cfg.get("timeout") or 15))
        self.verify = bool(cfg.get("verify_ssl"))
        self.stock_url = norm_text(settings["stock"]["url"])
        self.log = logger
        self.session = requests.Session()
        if not self.verify:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    @property
    def orders_url(self) -> str:
        return f"{self.base_url}/{self.endpoint}"

    def fetch_orders(self) -> list[dict]:
        if not self.base_url:
            raise EshopError("V Nastaveniach nie je zadaná adresa e-shopu.")
        try:
            resp = self.session.get(self.orders_url, timeout=self.timeout, verify=self.verify)
        except requests.RequestException as exc:
            raise EshopError(f"E-shop nie je dostupný: {redact(exc)}") from None
        if resp.status_code == 404:
            self.log.info("E-shop: žiadne nové objednávky.")
            return []
        if resp.status_code == 401:
            raise EshopError("E-shop odmietol prístup (HTTP 401) – skontrolujte token v Nastaveniach.")
        if resp.status_code >= 400:
            raise EshopError(f"E-shop vrátil chybu HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise EshopError(f"E-shop nevrátil platný JSON: {resp.text[:200]}") from exc
        if isinstance(data, dict) and isinstance(data.get("orders"), list):
            data = data["orders"]
        if not isinstance(data, list):
            self.log.warning("E-shop nevrátil zoznam objednávok – ignorujem odpoveď.")
            return []
        orders = [o for o in data if isinstance(o, dict)]
        self.log.info("E-shop: stiahnuté objednávky: %d.", len(orders))
        return orders

    def confirm_order(self, order_id: str) -> bool:
        sep = "&" if "?" in self.orders_url else "?"
        url = f"{self.orders_url}{sep}{urlencode({'order_id': order_id, 'success': 'true'})}"
        try:
            resp = self.session.get(url, timeout=self.timeout, verify=self.verify)
        except requests.RequestException as exc:
            self.log.warning("Potvrdenie objednávky %s e-shopu zlyhalo: %s", order_id, redact(exc))
            return False
        if resp.status_code == 200:
            return True
        self.log.warning("Potvrdenie objednávky %s e-shopu zlyhalo: HTTP %s", order_id, resp.status_code)
        return False

    STOCK_TIMEOUT = (20, 300)  # (spojenie, čítanie/zápis) – veľký export na pomalšej linke

    def upload_stock(self, xml_text: str) -> None:
        """POST poľa `xml` ako formulár – rovnako ako pôvodný program na zásoby.

        Ak e-shop prenos preruší (napr. „write operation timed out“) alebo ho odmietne pre veľkosť
        (413), skúsi sa raz multipart/form-data: PHP ho číta rovnako ($_POST['xml']), ale obsah sa
        nekóduje (%XX), takže je asi o 30 % menší. Neúplný prvý pokus e-shop nespracoval.
        """
        if not self.stock_url:
            raise EshopError("V Nastaveniach chýba adresa e-shopu pre zásoby.")
        body = urlencode({"xml": xml_text}).encode("ascii")
        self.log.info("Posielam zásoby na e-shop (formulár, %.1f MB)…", len(body) / 1_000_000)
        problem = ""
        try:
            resp = requests.post(self.stock_url, headers=STOCK_UPLOAD_HEADERS, data=body,
                                 timeout=self.STOCK_TIMEOUT, verify=self.verify)
            if resp.status_code == 413:
                problem = "HTTP 413 – príliš veľké dáta"
        except requests.ConnectTimeout as exc:
            raise EshopError(f"E-shop pre zásoby nie je dostupný: {redact(exc)}") from None
        except requests.ConnectionError as exc:
            problem = redact(exc)
        except requests.RequestException as exc:
            raise EshopError(f"Zásoby sa nepodarilo odoslať: {redact(exc)}") from None
        if problem:
            self.log.warning("E-shop zásoby neprijal (%s). Skúšam menší formát multipart (%.1f MB)…",
                             problem, len(xml_text.encode("utf-8")) / 1_000_000)
            headers = {k: v for k, v in STOCK_UPLOAD_HEADERS.items() if k != "Content-Type"}
            try:
                resp = requests.post(self.stock_url, headers=headers, files={"xml": (None, xml_text)},
                                     timeout=self.STOCK_TIMEOUT, verify=self.verify)
            except requests.RequestException as exc:
                raise EshopError(f"Zásoby sa nepodarilo odoslať ani v menšom formáte: {redact(exc)}. "
                                 f"{STOCK_SIZE_HINT}") from None
        if resp.status_code == 413:
            raise EshopError(f"E-shop odmietol zásoby pre veľkosť (HTTP 413). {STOCK_SIZE_HINT}")
        if resp.status_code == 403:
            raise EshopError("Odoslanie zásob zablokoval firewall e-shopu (HTTP 403).")
        if resp.status_code != 200:
            raise EshopError(f"E-shop odmietol zásoby: HTTP {resp.status_code} – {resp.text[:200]}")
        answer = norm_text(resp.text)[:200]
        self.log.info("E-shop prijal zásoby.%s", f" Odpoveď: {answer}" if answer else "")


# =============================================================================
#  História (SQLite)
# =============================================================================

STATUS_DONE = "Hotovo"
STATUS_UNCONFIRMED = "Nepotvrdené e-shopu"
STATUS_ORDER_ONLY = "Objednávka v POHODE"
STATUS_NOT_MARKED = "Na webe neoznačené"
STATUS_ERROR = "Chyba"


class History:
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS orders(
        order_key TEXT PRIMARY KEY, order_id TEXT, number TEXT, order_date TEXT,
        customer TEXT, items INTEGER DEFAULT 0, total REAL DEFAULT 0,
        obj_ok INTEGER DEFAULT 0, fa_ok INTEGER DEFAULT 0, callback_ok INTEGER DEFAULT 0,
        invoice_number TEXT DEFAULT '', status TEXT DEFAULT '', message TEXT DEFAULT '',
        created_at TEXT, updated_at TEXT);
    CREATE TABLE IF NOT EXISTS stock_runs(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, items INTEGER, sent INTEGER,
        seconds REAL, ok INTEGER, message TEXT);
    """

    def __init__(self, path: Path):
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(self.SCHEMA)
            self._db.commit()

    def get_order(self, key: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM orders WHERE order_key=?", (key,)).fetchone()
        return dict(row) if row else None

    def save_order(self, order: Order, **fields) -> None:
        data = {
            "order_key": order.key, "order_id": order.id, "number": order.number,
            "order_date": order.date, "customer": order.customer_label,
            "items": len(order.items), "total": float(order.total_net),
        }
        data.update(fields)
        cols = list(data)
        now = now_iso()
        sql = (f"INSERT INTO orders ({', '.join(cols)}, created_at, updated_at) "
               f"VALUES ({', '.join('?' * len(cols))}, ?, ?) ON CONFLICT(order_key) DO UPDATE SET "
               + ", ".join(f"{c}=excluded.{c}" for c in cols if c != "order_key")
               + ", updated_at=excluded.updated_at")
        with self._lock:
            self._db.execute(sql, [data[c] for c in cols] + [now, now])
            self._db.commit()

    def recent_orders(self, limit: int = 1000) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM orders ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def add_stock_run(self, items: int, sent: bool, seconds: float, ok: bool, message: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO stock_runs(ts, items, sent, seconds, ok, message) VALUES (?,?,?,?,?,?)",
                             (now_iso(), items, int(sent), round(seconds, 1), int(ok), message))
            self._db.commit()

    def recent_stock_runs(self, limit: int = 300) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM stock_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def last_stock_run(self, sent_only: bool = True) -> dict | None:
        query = "SELECT * FROM stock_runs" + (" WHERE sent=1 OR ok=0" if sent_only else "") + " ORDER BY id DESC LIMIT 1"
        with self._lock:
            row = self._db.execute(query).fetchone()
        return dict(row) if row else None


# =============================================================================
#  Úlohy: import objednávok a synchronizácia zásob
# =============================================================================

@dataclass
class ImportSummary:
    fetched: int = 0
    invoiced: int = 0
    confirmed_only: int = 0
    unconfirmed: int = 0
    not_marked: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.failed == 0

    def text(self) -> str:
        if not self.fetched:
            return "Žiadne nové objednávky."
        parts = [f"vyfakturované: {self.invoiced}"]
        if self.not_marked:
            parts.append(f"na webe neoznačené (test): {self.not_marked}")
        if self.confirmed_only:
            parts.append(f"už vyfakturované skôr: {self.confirmed_only}")
        if self.skipped:
            parts.append(f"preskočené – už majú faktúru: {self.skipped}")
        if self.unconfirmed:
            parts.append(f"nepotvrdené e-shopu: {self.unconfirmed}")
        if self.failed:
            parts.append(f"chyby: {self.failed}")
        return f"Objednávky: {self.fetched} – " + ", ".join(parts) + "."


@dataclass
class StockSummary:
    ok: bool
    items: int
    sent: bool
    seconds: float
    message: str


@dataclass
class JobFailure:
    message: str


def new_job_dir(paths: Paths, kind: str) -> Path:
    folder = paths.jobs / f"{datetime.now():%Y%m%d-%H%M%S}-{kind}"
    suffix = 1
    while folder.exists():
        suffix += 1
        folder = paths.jobs / f"{datetime.now():%Y%m%d-%H%M%S}-{kind}-{suffix}"
    folder.mkdir(parents=True)
    return folder


class OrderImporter:
    def __init__(self, settings: dict, paths: Paths, history: History,
                 pohoda: PohodaRunner, eshop: EshopClient, logger: logging.Logger = log):
        self.settings, self.paths, self.history = settings, paths, history
        self.pohoda, self.eshop, self.log = pohoda, eshop, logger

    def run(self, raw_orders: list[dict], confirm: bool = True, reimport: bool = False) -> ImportSummary:
        """confirm=False – e-shop sa neoznačí (test); reimport=True – vytvorí faktúru aj pre už vyfakturované."""
        orders: list[Order] = []
        seen: set[str] = set()
        for raw in raw_orders:
            order = normalize_order(raw)
            if order.key in seen:
                self.log.warning("Objednávka %s je v dávke viackrát – spracujem ju raz.", order.number)
                continue
            seen.add(order.key)
            orders.append(order)
        summary = ImportSummary(fetched=len(orders))
        if not orders:
            return summary
        job = new_job_dir(self.paths, "objednavky")

        pending: list[Order] = []
        for order in orders:
            row = self.history.get_order(order.key)
            if row and row.get("fa_ok") and not reimport:
                if confirm:
                    self.log.info("%s už má faktúru z %s – novú nevytváram, iba potvrdzujem e-shopu.",
                                  order.number, fmt_dt(row.get("updated_at")))
                    summary.confirmed_only += 1
                    self._confirm(order, summary)
                else:
                    self.log.info("%s už má faktúru z %s – preskakujem.", order.number,
                                  fmt_dt(row.get("updated_at")))
                    summary.skipped += 1
                continue
            if row and row.get("fa_ok"):
                self.log.warning("%s už má faktúru – na požiadanie vytváram ďalšiu (testovací režim).", order.number)
            pending.append(order)

        stems = {o.key: safe_stem(o.number) for o in pending}

        # --- krok 1: prijaté objednávky ---
        ok_orders: list[Order] = []
        if pending:
            step = job / "1_objednavky"
            (step / "Request").mkdir(parents=True)
            for order in pending:
                (step / "Request" / f"{stems[order.key]}.xml").write_text(
                    build_order_xml(order, self.settings), encoding="utf-8")
            self.log.info("Krok 1/2: importujem objednávky do POHODY (%d)…", len(pending))
            run_error = self._run_pohoda(step, [f"{stems[o.key]}.xml" for o in pending])
            for order in pending:
                result = self._result(step, stems[order.key], run_error)
                if result.ok or result.exists:
                    ok_orders.append(order)
                    note = " (už existovala)" if result.exists and not result.ok else ""
                    self.log.info("Objednávka %s je v POHODE%s.", order.number, note)
                    self.history.save_order(order, obj_ok=1, status=STATUS_ORDER_ONLY, message="")
                else:
                    self._fail(order, "Objednávka", result.message, step, stems[order.key], summary)

        # --- krok 2: vydané faktúry ---
        if ok_orders:
            step = job / "2_faktury"
            (step / "Request").mkdir(parents=True)
            for order in ok_orders:
                (step / "Request" / f"FA-{stems[order.key]}.xml").write_text(
                    build_invoice_xml(order, self.settings), encoding="utf-8")
            self.log.info("Krok 2/2: vytváram faktúry v POHODE (%d)…", len(ok_orders))
            run_error = self._run_pohoda(step, [f"FA-{stems[o.key]}.xml" for o in ok_orders])
            for order in ok_orders:
                result = self._result(step, f"FA-{stems[order.key]}", run_error)
                if result.ok:
                    summary.invoiced += 1
                    for warning in result.warnings:
                        self.log.info("Faktúra k %s – upozornenie POHODY: %s", order.number, warning)
                    self.log.info("Faktúra k objednávke %s vytvorená%s.", order.number,
                                  f" (č. {result.produced_number})" if result.produced_number else "")
                    if confirm:
                        self.history.save_order(order, obj_ok=1, fa_ok=1, invoice_number=result.produced_number,
                                                status=STATUS_UNCONFIRMED, message="")
                        self._confirm(order, summary)
                    else:
                        summary.not_marked += 1
                        self.log.info("Objednávka %s sa na webe neoznačila (testovací režim).", order.number)
                        self.history.save_order(order, obj_ok=1, fa_ok=1, invoice_number=result.produced_number,
                                                status=STATUS_NOT_MARKED, message="")
                else:
                    self._fail(order, "Faktúra", result.message, step, f"FA-{stems[order.key]}", summary)

        if summary.failed:
            self.log.info("Pracovné súbory ponechané v %s", job)
        else:
            shutil.rmtree(job, ignore_errors=True)
        return summary

    def _run_pohoda(self, step: Path, files: list[str]) -> str:
        """Spustí POHODU a chybu vráti ako text.

        Aj keď POHODA skončí chybou (časový limit, pád), odpovede, ktoré stihla vytvoriť, sa musia
        vyhodnotiť. Inak by sa už vytvorená faktúra považovala za chybu a pri ďalšom behu by
        vznikla znova (faktúra nemá extId, POHODA ju neodduplikuje).
        """
        try:
            self.pohoda.run(step, files)
            return ""
        except PohodaError as exc:
            done = sum(1 for name in files if (step / "Response" / name).exists())
            if done:
                self.log.warning("POHODA skončila chybou, no stihla vytvoriť %d z %d odpovedí – vyhodnotím ich.",
                                 done, len(files))
            return str(exc)

    def _result(self, step: Path, stem: str, run_error: str = "") -> PackItemResult:
        path = step / "Response" / f"{stem}.xml"
        if not path.exists():
            return PackItemResult(stem, "missing", False, False,
                                  run_error or "POHODA nevytvorila odpoveď." + missing_response_hint(step))
        try:
            response = parse_response(path)
        except (ET.ParseError, OSError) as exc:
            message = f"Odpoveď POHODY sa nedá prečítať: {exc}"
            return PackItemResult(stem, "invalid", False, False, f"{run_error} {message}".strip())
        item = response.first()
        if item is None:
            return PackItemResult(stem, response.pack_state, False, False,
                                  response.pack_note or "Odpoveď POHODY neobsahuje výsledok.")
        return item

    def _confirm(self, order: Order, summary: ImportSummary) -> None:
        if not order.id:
            self.log.warning("Objednávka %s nemá ID – e-shopu sa nedá potvrdiť.", order.number)
            summary.unconfirmed += 1
            return
        if self.eshop.confirm_order(order.id):
            self.log.info("E-shopu potvrdená objednávka %s.", order.number)
            self.history.save_order(order, obj_ok=1, fa_ok=1, callback_ok=1, status=STATUS_DONE)
        else:
            summary.unconfirmed += 1
            self.history.save_order(order, obj_ok=1, fa_ok=1, callback_ok=0, status=STATUS_UNCONFIRMED,
                                    message="E-shop nepotvrdil spracovanie – skúsi sa znova pri ďalšom sťahovaní.")

    def _fail(self, order: Order, where: str, message: str, step: Path, stem: str,
              summary: ImportSummary) -> None:
        message = message or "Neznáma chyba."
        summary.failed += 1
        summary.errors.append(f"{order.number}: {where} – {message}")
        self.log.error("%s %s zlyhala: %s", where, order.number, message)
        self.history.save_order(order, status=STATUS_ERROR, message=f"{where}: {message}")
        target = self.paths.errors / f"{datetime.now():%Y-%m-%d}"
        target.mkdir(parents=True, exist_ok=True)
        for sub, suffix in (("Request", "poziadavka"), ("Response", "odpoved")):
            src = step / sub / f"{stem}.xml"
            if src.exists():
                shutil.copy2(src, target / f"{stem}.{suffix}.xml")


class StockSync:
    def __init__(self, settings: dict, paths: Paths, history: History,
                 pohoda: PohodaRunner, eshop: EshopClient, logger: logging.Logger = log):
        self.settings, self.paths, self.history = settings, paths, history
        self.pohoda, self.eshop, self.log = pohoda, eshop, logger

    def run(self, send: bool = True) -> StockSummary:
        started = time.monotonic()
        job = new_job_dir(self.paths, "zasoby")
        try:
            (job / "Request").mkdir(parents=True)
            request, label = stock_request_bytes(self.settings)
            (job / "Request" / "zasoby.xml").write_bytes(request)
            self.log.info("Exportujem zásoby z POHODY (%s)…", label)
            self.pohoda.run(job, ["zasoby.xml"], compact_output=True)
            response_path = job / "Response" / "zasoby.xml"
            if not response_path.exists():
                raise PohodaError("POHODA nevytvorila odpoveď s exportom zásob." + missing_response_hint(job))
            result = parse_response(response_path)
            item = result.first()
            if result.pack_state == "error" or item is None or not item.ok:
                reason = (item.message if item else "") or result.pack_note or "neznámy dôvod"
                raise PohodaError(f"Export zásob z POHODY zlyhal: {reason}")
            count = count_stock_items(result)
            shutil.copy2(response_path, self.paths.last_stock_export)
            self.log.info("POHODA vyexportovala %d skladových položiek.", count)
            if send:
                self.eshop.upload_stock(read_pohoda_text(response_path))
            seconds = time.monotonic() - started
            message = (f"Odoslaných {count} položiek na e-shop." if send
                       else f"Test: POHODA vyexportovala {count} položiek (na e-shop sa neodoslalo).")
            self.history.add_stock_run(count, send, seconds, True, message)
            shutil.rmtree(job, ignore_errors=True)
            return StockSummary(True, count, send, seconds, message)
        except (PohodaError, EshopError, ET.ParseError, OSError) as exc:
            seconds = time.monotonic() - started
            self.history.add_stock_run(0, send, seconds, False, str(exc))
            self.log.info("Pracovné súbory ponechané v %s", job)
            raise


class AppCore:
    """Nezávislé od GUI – drží nastavenia, históriu a vykonáva úlohy."""

    def __init__(self, paths: Paths):
        self.paths = paths
        paths.ensure()
        self.settings = load_settings(paths)
        self.history = History(paths.history)
        self.state = _read_json(paths.state, {})
        self._state_lock = threading.Lock()
        # program, ktorý sa pri aktualizácii vymení (zo zdrojového .py sa neaktualizuje)
        self.exe: Path | None = Path(sys.executable) if getattr(sys, "frozen", False) else None
        self.path_warning = path_warning(paths.root)  # diakritika v ceste → POHODA nemusí fungovať
        if self.path_warning:
            log.warning(self.path_warning)

    def snapshot(self) -> dict:
        return copy.deepcopy(self.settings)

    def update_settings(self, new_settings: dict) -> None:
        self.settings = deep_merge(DEFAULT_SETTINGS, new_settings)
        save_settings(self.paths, self.settings)

    def set_state(self, key: str, value) -> None:
        with self._state_lock:
            self.state[key] = value
            try:
                _write_json(self.paths.state, self.state)
            except OSError as exc:
                log.warning("Stav sa nepodarilo uložiť: %s", exc)

    def cleanup_old_jobs(self, days: int = 30) -> None:
        limit = time.time() - days * 86400
        for folder in self.paths.jobs.glob("*"):
            try:
                if folder.is_dir() and folder.stat().st_mtime < limit:
                    shutil.rmtree(folder, ignore_errors=True)
            except OSError:
                pass

    def execute(self, kind: str, payload=None):
        settings = self.snapshot()
        eshop = EshopClient(settings)
        try:
            return self._execute(kind, payload, settings, PohodaRunner(settings), eshop)
        finally:
            eshop.session.close()

    def _execute(self, kind: str, payload, settings: dict, pohoda: PohodaRunner, eshop: EshopClient):
        importer = OrderImporter(settings, self.paths, self.history, pohoda, eshop)
        if kind == "orders_fetch":  # payload = spôsob (preview / import_nomark / import)
            return {"mode": payload or "import", "orders": eshop.fetch_orders()}
        if kind == "orders_import":  # payload = {"orders": [...], "confirm": bool, "reimport": bool}
            job = payload or {}
            return importer.run(job.get("orders") or [], confirm=bool(job.get("confirm", True)),
                                reimport=bool(job.get("reimport", False)))
        if kind == "orders_auto":
            return importer.run(eshop.fetch_orders())
        if kind in ("stock_sync", "stock_test"):
            return StockSync(settings, self.paths, self.history, pohoda, eshop).run(send=kind == "stock_sync")
        if kind == "eshop_test":
            orders = eshop.fetch_orders()
            return f"Spojenie s e-shopom funguje. Nových objednávok na spracovanie: {len(orders)}."
        if kind == "update_check":
            return check_for_update(settings)
        if kind == "update_download":  # payload = UpdateInfo → cesta k overenej novej verzii
            if self.exe is None:
                raise UpdateError("Aktualizácia funguje iba v zostavenom PohodaSync.exe.")
            new = download_update(payload, self.exe)
            verify_update_exe(new)
            return new
        raise ValueError(f"Neznáma úloha: {kind}")


# =============================================================================
#  Autoštart s Windows (HKCU – bez administrátorských práv)
# =============================================================================

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --tray'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return f'"{pythonw if pythonw.exists() else sys.executable}" "{Path(__file__).resolve()}" --tray'


def set_autostart(enabled: bool) -> None:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
    except (ImportError, OSError) as exc:
        log.warning("Autoštart sa nepodarilo nastaviť: %s", exc)


# =============================================================================
#  Aktualizácia programu z GitHub Releases
# =============================================================================
#
#  1. check_for_update  – GitHub API /releases/latest, porovná verziu s APP_VERSION
#  2. download_update   – stiahne PohodaSync.exe z releasu ako PohodaSync.new.exe
#                         (kontrola veľkosti, SHA-256 z GitHubu, hlavičky MZ)
#  3. verify_update_exe – nová verzia musí prejsť vlastným --selftest
#  4. install_update    – bežiaci .exe sa premenuje na PohodaSync.old.exe (Windows to dovolí,
#                         prepísať ho nie), nový sa presunie na jeho miesto
#  5. spawn_detached    – spustí novú verziu a stará sa ukončí; nová po štarte zmaže .old.exe

class UpdateError(RuntimeError):
    pass


GITHUB_API = "https://api.github.com"
UPDATE_DOWNLOAD_PREFIX = "https://github.com/"  # browser_download_url releasu (GitHub ďalej presmeruje)
UPDATE_ASSET = f"{APP_NAME}.exe"


@dataclass
class UpdateInfo:
    version: str
    tag: str
    notes: str
    page_url: str
    asset_url: str
    asset_size: int
    sha256: str = ""


def parse_version(text: str) -> tuple[int, int, int, int]:
    """„v1.2.0“ → (1, 2, 0, 0). Prípona za pomlčkou (napr. -beta) sa ignoruje."""
    numbers = [int(n) for n in re.findall(r"\d+", (text or "").split("-", 1)[0])][:4]
    return tuple(numbers + [0] * (4 - len(numbers)))  # type: ignore[return-value]


def _update_headers() -> dict:
    return {"User-Agent": f"{APP_NAME}/{APP_VERSION}", "Accept": "application/vnd.github+json"}


def check_for_update(settings: dict, current: str = APP_VERSION, logger: logging.Logger = log) -> UpdateInfo | None:
    """Vráti údaje o novšej verzii na GitHube, alebo None, ak je aktuálna verzia najnovšia."""
    repo = norm_text(settings.get("update", {}).get("repo"))
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise UpdateError("V nastaveniach chýba GitHub repozitár pre aktualizácie (vlastník/názov).")
    try:
        resp = requests.get(f"{GITHUB_API}/repos/{repo}/releases/latest", headers=_update_headers(), timeout=20)
    except requests.RequestException as exc:
        raise UpdateError(f"GitHub nie je dostupný: {exc}") from None
    if resp.status_code == 404:
        logger.info("Aktualizácie: na GitHube zatiaľ nie je vydaná žiadna verzia.")
        return None
    if resp.status_code in (403, 429):
        raise UpdateError("GitHub dočasne obmedzil počet otázok – skúste to o hodinu.")
    if resp.status_code != 200:
        raise UpdateError(f"GitHub vrátil chybu HTTP {resp.status_code}.")
    try:
        data = resp.json()
    except ValueError:
        raise UpdateError("GitHub nevrátil platnú odpoveď.") from None
    tag = norm_text(data.get("tag_name"))
    if parse_version(tag) <= parse_version(current):
        logger.info("Aktualizácie: používate najnovšiu verziu (%s).", current)
        return None
    asset = next((a for a in data.get("assets") or [] if isinstance(a, dict) and a.get("name") == UPDATE_ASSET), None)
    if asset is None:
        raise UpdateError(f"Verzia {tag} na GitHube neobsahuje súbor {UPDATE_ASSET}.")
    digest = str(asset.get("digest") or "")
    info = UpdateInfo(
        version=tag.lstrip("vV"), tag=tag, notes=str(data.get("body") or "").strip(),
        page_url=str(data.get("html_url") or ""), asset_url=str(asset.get("browser_download_url") or ""),
        asset_size=int(asset.get("size") or 0),
        sha256=digest.split(":", 1)[1].lower() if digest.lower().startswith("sha256:") else "")
    logger.info("Aktualizácie: k dispozícii je verzia %s (používate %s).", info.version, current)
    return info


def update_paths(exe: Path) -> tuple[Path, Path]:
    """(nová verzia počas sťahovania, záloha pôvodnej verzie) vedľa programu."""
    return exe.with_name(f"{exe.stem}.new{exe.suffix}"), exe.with_name(f"{exe.stem}.old{exe.suffix}")


def download_update(info: UpdateInfo, exe: Path, logger: logging.Logger = log) -> Path:
    if not info.asset_url.startswith(UPDATE_DOWNLOAD_PREFIX):
        raise UpdateError(f"Neočakávaná adresa na stiahnutie: {info.asset_url}")
    if not _is_writable(exe.parent):
        raise UpdateError(f"Do priečinka {exe.parent} sa nedá zapisovať – aktualizujte program ručne.")
    new, _ = update_paths(exe)
    part = new.with_name(new.name + ".part")
    digest, size = hashlib.sha256(), 0
    logger.info("Sťahujem verziu %s (%.1f MB)…", info.version, info.asset_size / 1_000_000)
    try:
        with requests.get(info.asset_url, headers={"User-Agent": _update_headers()["User-Agent"]},
                          stream=True, timeout=60) as resp:
            if resp.status_code != 200:
                raise UpdateError(f"Stiahnutie zlyhalo: HTTP {resp.status_code}.")
            with open(part, "wb") as handle:
                for chunk in resp.iter_content(1 << 16):
                    handle.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
        with open(part, "rb") as handle:
            header = handle.read(2)
        problem = ""
        if info.asset_size and size != info.asset_size:
            problem = f"nesedí veľkosť ({size} B namiesto {info.asset_size} B)"
        elif info.sha256 and digest.hexdigest() != info.sha256:
            problem = "nesedí kontrolný súčet SHA-256"
        elif header != b"MZ":
            problem = "nie je to program pre Windows"
        if problem:
            raise UpdateError(f"Stiahnutý súbor je poškodený – {problem}.")
        os.replace(part, new)
    except requests.RequestException as exc:
        raise UpdateError(f"Stiahnutie zlyhalo: {exc}") from None
    except OSError as exc:
        raise UpdateError(f"Novú verziu sa nepodarilo uložiť: {exc}") from None
    finally:
        part.unlink(missing_ok=True)
    if not info.sha256:
        logger.warning("GitHub neuviedol kontrolný súčet – overená je iba veľkosť a spustenie.")
    return new


def child_env() -> dict:
    """Prostredie pre spustenie iného PohodaSync.exe bez premenných PyInstalleru tohto procesu.

    Inak by nový proces zdedil napr. QT_PLUGIN_PATH do dočasného priečinka _MEI tohto procesu,
    ktorý sa po jeho skončení zmaže.
    """
    bundle = (getattr(sys, "_MEIPASS", "") or "").lower()
    env = {}
    for key, value in os.environ.items():
        if key.startswith("_PYI_") or key == "_MEIPASS2":
            continue
        if bundle and key.upper() == "PATH":
            value = os.pathsep.join(p for p in value.split(os.pathsep) if not p.lower().startswith(bundle))
        elif bundle and bundle in value.lower():
            continue
        env[key] = value
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def verify_update_exe(path: Path, logger: logging.Logger = log) -> None:
    """Nová verzia sa nainštaluje, iba ak sa spustí a prejde vlastným selftestom."""
    report = path.with_name(path.stem + ".selftest.txt")
    report.unlink(missing_ok=True)
    env = child_env()
    env["QT_QPA_PLATFORM"] = "offscreen"
    try:
        proc = subprocess.run([str(path), "--selftest", str(report)], env=env, timeout=180,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        passed = proc.returncode == 0 and report.is_file() and "SELFTEST PASSED" in report.read_text(
            encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Kontrola novej verzie zlyhala: %s", exc)
        passed = False
    finally:
        report.unlink(missing_ok=True)
    if not passed:
        path.unlink(missing_ok=True)
        raise UpdateError("Nová verzia neprešla kontrolou (selftest), preto sa nenainštaluje.")
    logger.info("Nová verzia prešla kontrolou (selftest).")


def install_update(new: Path, exe: Path, logger: logging.Logger = log) -> None:
    _, old = update_paths(exe)
    try:
        old.unlink(missing_ok=True)
        os.replace(exe, old)  # bežiaci .exe sa dá premenovať, nie prepísať
    except OSError as exc:
        raise UpdateError(f"Pôvodnú verziu sa nepodarilo odložiť: {exc}") from None
    try:
        os.replace(new, exe)
    except OSError as exc:
        os.replace(old, exe)
        raise UpdateError(f"Novú verziu sa nepodarilo presunúť na miesto pôvodnej: {exc}") from None
    logger.info("Nová verzia je na mieste, pôvodná ostala ako %s.", old.name)


def spawn_detached(args: list[str]) -> None:
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(args, env=child_env(), close_fds=True, creationflags=flags,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def cleanup_update_leftovers(exe: Path, wait_s: float = 60) -> None:
    """Zmaže PohodaSync.old.exe / .new.exe. Starý proces môže chvíľu ešte bežať, preto sa skúša opakovane."""
    deadline = time.monotonic() + wait_s
    for leftover in update_paths(exe):
        while leftover.exists():
            try:
                leftover.unlink()
                log.info("Zmazaný zvyšok po aktualizácii: %s", leftover.name)
            except OSError:
                if time.monotonic() > deadline:
                    log.warning("Súbor %s sa nepodarilo zmazať – zmažte ho ručne.", leftover.name)
                    break
                time.sleep(1)


def write_version_info(path: Path) -> None:
    """Metadáta .exe (Vlastnosti → Podrobnosti) pre PyInstaller – verzia sa berie z APP_VERSION."""
    nums = ", ".join(str(n) for n in parse_version(APP_VERSION))
    strings = [("CompanyName", APP_AUTHOR), ("FileDescription", f"{APP_TITLE} - prepojenie e-shopu s POHODOU"),
               ("FileVersion", APP_VERSION), ("InternalName", APP_NAME),
               ("LegalCopyright", f"(c) {date.today().year} {APP_AUTHOR}"),
               ("OriginalFilename", f"{APP_NAME}.exe"), ("ProductName", APP_TITLE), ("ProductVersion", APP_VERSION)]
    table = ",\n".join(f"        StringStruct('{key}', '{value}')" for key, value in strings)
    path.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=({nums}),
    prodvers=({nums}),
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('041B04B0', [
{table}
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [0x041B, 1200])])
  ]
)
""", encoding="utf-8", newline="\n")


# =============================================================================
#  GUI (PySide6)
# =============================================================================

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QRectF, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import (QAction, QActionGroup, QColor, QFont, QIcon, QLinearGradient,  # noqa: E402,F401
                           QPainter, QPen, QPixmap)
from PySide6.QtNetwork import QLocalServer, QLocalSocket  # noqa: E402
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,  # noqa: E402
                               QFileDialog, QFormLayout, QFrame, QGraphicsDropShadowEffect,
                               QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
                               QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
                               QSpinBox, QSplitter, QStackedWidget, QSystemTrayIcon, QTableWidget,
                               QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

C_ACCENT = "#2563eb"
C_OK = "#16a34a"
C_WARN = "#d97706"
C_ERR = "#dc2626"
C_MUTED = "#6b7280"

QSS = """
* { font-family: "Segoe UI"; font-size: 10pt; color: #111827; }
QMainWindow, #Content { background: #f4f6fa; }
#Sidebar { background: #111827; }
#Sidebar QLabel { color: #e5e7eb; }
#AppName { color: #ffffff; font-size: 15pt; font-weight: 600; }
#AppSub, #SideFoot { color: #9ca3af; font-size: 8.5pt; }
#AppAuthor { color: #60a5fa; font-size: 9pt; font-weight: 600; letter-spacing: 0.5px; }
QPushButton[nav="true"] { color: #d1d5db; background: transparent; border: none; text-align: left;
    padding: 10px 14px; border-radius: 8px; font-size: 10.5pt; }
QPushButton[nav="true"]:hover { background: #1f2937; color: #ffffff; }
QPushButton[nav="true"]:checked { background: #2563eb; color: #ffffff; font-weight: 600; }
QPushButton#SideQuit { color: #9ca3af; background: transparent; border: 1px solid #374151;
    border-radius: 8px; padding: 6px 10px; }
QPushButton#SideQuit:hover { color: #ffffff; border-color: #6b7280; }
QPushButton#SideUpdate { color: #ffffff; background: #16a34a; border: none; border-radius: 8px;
    padding: 8px 10px; font-weight: 600; text-align: left; }
QPushButton#SideUpdate:hover { background: #15803d; }
#Card { background: #ffffff; border: 1px solid #e5e7eb; border-radius: 12px; }
#CardTitle { font-size: 11pt; font-weight: 600; }
#PageTitle { font-size: 19pt; font-weight: 600; }
#PageSub, #Muted { color: #6b7280; }
#Value { font-size: 13pt; font-weight: 600; }
QPushButton { background: #ffffff; border: 1px solid #d1d5db; border-radius: 8px; padding: 7px 14px; }
QPushButton:hover { background: #f9fafb; border-color: #9ca3af; }
QPushButton:pressed { background: #f3f4f6; }
QPushButton:disabled { color: #9ca3af; background: #f3f4f6; border-color: #e5e7eb; }
QPushButton#Primary { background: #2563eb; color: #ffffff; border: 1px solid #2563eb; font-weight: 600; }
QPushButton#Primary:hover { background: #1d4ed8; border-color: #1d4ed8; }
QPushButton#Primary:disabled { background: #93c5fd; border-color: #93c5fd; color: #ffffff; }
QPushButton#Link { background: transparent; border: none; color: #2563eb; padding: 4px 2px; text-align: left; }
QPushButton#Link:hover { text-decoration: underline; }
QPushButton#Warn { background: #fff7ed; border: 1px solid #fdba74; color: #9a3412; font-weight: 600; }
QPushButton#Warn:hover { background: #ffedd5; border-color: #fb923c; }
QPushButton#Warn:disabled { background: #f3f4f6; border-color: #e5e7eb; color: #9ca3af; }
#TestBanner { background: #fff7ed; border-bottom: 1px solid #fed7aa; }
#TestBanner QLabel { color: #9a3412; }
QPushButton#BannerButton { background: #ffffff; border: 1px solid #fdba74; color: #9a3412; padding: 5px 12px; }
QPushButton#BannerButton:hover { background: #ffedd5; }
QTabWidget::pane { border: 1px solid #e5e7eb; border-radius: 8px; background: #ffffff; top: -1px; }
QTabBar::tab { background: transparent; padding: 7px 14px; border: none; color: #6b7280; }
QTabBar::tab:selected { color: #111827; border-bottom: 2px solid #2563eb; font-weight: 600; }
QPlainTextEdit#Code { font-family: Consolas, "Cascadia Mono", monospace; font-size: 9pt; background: #f8fafc;
    border: none; color: #0f172a; }
QSplitter::handle { background: transparent; height: 8px; }
QLineEdit, QComboBox, QSpinBox { background: #ffffff; border: 1px solid #d1d5db; border-radius: 6px;
    padding: 5px 8px; min-height: 22px; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border: 1px solid #2563eb; }
QComboBox { padding-right: 26px; }
QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: center right; width: 24px;
    border: none; }
QComboBox QAbstractItemView { background: #ffffff; border: 1px solid #d1d5db; selection-background-color: #dbeafe;
    selection-color: #111827; outline: none; }
QSpinBox { padding-right: 24px; min-width: 90px; }
QSpinBox::up-button, QSpinBox::down-button { subcontrol-origin: border; width: 22px; border: none;
    border-left: 1px solid #e5e7eb; background: #f9fafb; }
QSpinBox::up-button { subcontrol-position: top right; border-top-right-radius: 6px; }
QSpinBox::down-button { subcontrol-position: bottom right; border-bottom-right-radius: 6px; }
QSpinBox::up-button:hover, QSpinBox::down-button:hover { background: #eef2ff; }
QGroupBox { background: #ffffff; border: 1px solid #e5e7eb; border-radius: 12px; margin-top: 16px;
    padding: 18px 16px 12px 16px; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; left: 14px; padding: 0 6px; }
QGroupBox QLabel, QGroupBox QCheckBox { font-weight: normal; }
QTableWidget { background: #ffffff; border: 1px solid #e5e7eb; border-radius: 10px;
    gridline-color: #f1f5f9; selection-background-color: #dbeafe; selection-color: #111827;
    alternate-background-color: #f9fafb; }
QHeaderView::section { background: #f9fafb; border: none; border-bottom: 1px solid #e5e7eb;
    padding: 8px 6px; font-weight: 600; color: #374151; }
QPlainTextEdit#Log { background: #0f172a; color: #e2e8f0; border-radius: 10px; border: none;
    font-family: Consolas, "Cascadia Mono", monospace; font-size: 9.5pt; padding: 8px; }
QListWidget#Activity { background: transparent; border: none; }
QListWidget#Activity::item { padding: 6px 2px; border-bottom: 1px solid #f1f5f9; }
QStatusBar { background: #ffffff; border-top: 1px solid #e5e7eb; }
QStatusBar QLabel { color: #374151; }
QScrollArea { background: transparent; border: none; }
QProgressBar { border: none; background: #e5e7eb; border-radius: 3px; max-height: 6px; }
QProgressBar::chunk { background: #2563eb; border-radius: 3px; }
"""

STATE_COLORS = {"idle": None, "busy": "#f59e0b", "error": "#ef4444", "paused": "#9ca3af", "test": "#f97316"}


def _arrow_png(path: Path, up: bool) -> None:
    size = 20  # kreslí sa 2× väčšie kvôli ostrosti na HiDPI
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#4b5563"))
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QPolygonF
    if up:
        points = [QPointF(3, 14), QPointF(17, 14), QPointF(10, 6)]
    else:
        points = [QPointF(3, 6), QPointF(17, 6), QPointF(10, 14)]
    painter.drawPolygon(QPolygonF(points))
    painter.end()
    pixmap.save(str(path), "PNG")


def build_stylesheet() -> str:
    """QSS + šípky pre rozbaľovacie a číselné polia (Qt ich pri vlastnom štýle nekreslí)."""
    import tempfile
    folder = Path(tempfile.gettempdir()) / f"{APP_NAME}_ui_{APP_VERSION}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        down, up = folder / "arrow_down.png", folder / "arrow_up.png"
        if not down.exists():
            _arrow_png(down, up=False)
        if not up.exists():
            _arrow_png(up, up=True)
    except OSError:
        return QSS
    d, u = down.as_posix(), up.as_posix()
    return QSS + f"""
QComboBox::down-arrow {{ image: url("{d}"); width: 10px; height: 10px; }}
QSpinBox::down-arrow {{ image: url("{d}"); width: 9px; height: 9px; }}
QSpinBox::up-arrow {{ image: url("{u}"); width: 9px; height: 9px; }}
"""


def render_logo(size: int, badge: str | None = None) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    margin = size * 0.04
    rect = QRectF(margin, margin, size - 2 * margin, size - 2 * margin)
    gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
    gradient.setColorAt(0, QColor("#3b82f6"))
    gradient.setColorAt(1, QColor("#1e3a8a"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(gradient)
    painter.drawRoundedRect(rect, size * 0.22, size * 0.22)
    if size >= 32:  # jemný kruh synchronizácie
        pen = QPen(QColor(255, 255, 255, 90))
        pen.setWidthF(size * 0.05)
        painter.setPen(pen)
        ring = rect.adjusted(size * 0.14, size * 0.14, -size * 0.14, -size * 0.14)
        painter.drawArc(ring, 30 * 16, 120 * 16)
        painter.drawArc(ring, 210 * 16, 120 * 16)
    font = QFont("Segoe UI")
    font.setPixelSize(max(9, int(size * 0.56)))
    font.setWeight(QFont.Weight.Bold)
    painter.setFont(font)
    painter.setPen(QColor("#ffffff"))
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "P")
    if badge:
        radius = size * 0.19
        center_x, center_y = size - radius - margin, size - radius - margin
        painter.setPen(QPen(QColor("#ffffff"), max(1.0, size * 0.04)))
        painter.setBrush(QColor(badge))
        painter.drawEllipse(QRectF(center_x - radius, center_y - radius, 2 * radius, 2 * radius))
    painter.end()
    return pixmap


def app_icon(state: str = "idle") -> QIcon:
    icon = QIcon()
    for size in (16, 20, 24, 32, 40, 48, 64, 128, 256):
        icon.addPixmap(render_logo(size, STATE_COLORS.get(state)))
    return icon


def write_ico(path: Path) -> None:
    images = []
    for size in (16, 24, 32, 48, 64, 128, 256):
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        render_logo(size).save(buffer, "PNG")
        buffer.close()
        images.append((size, bytes(data)))
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, blobs = b"", b""
    for size, png in images:
        dim = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset + len(blobs))
        blobs += png
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + entries + blobs)


class LogBridge(QObject):
    record = Signal(int, str, str)


class QtLogHandler(logging.Handler):
    def __init__(self, bridge: LogBridge):
        super().__init__(logging.INFO)
        self.bridge = bridge

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + "".join(traceback.format_exception(*record.exc_info)).rstrip()
            self.bridge.record.emit(record.levelno, datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
                                    message)
        except Exception:  # noqa: BLE001 – logovanie nesmie zhodiť aplikáciu
            pass


class JobRunner(QObject):
    """Úlohy beží postupne v jednom vlákne na pozadí – POHODA nikdy nebeží dvakrát naraz."""

    job_started = Signal(str)
    job_finished = Signal(str, object)

    def __init__(self, core: AppCore):
        super().__init__()
        self.core = core
        self._queue: queue.Queue = queue.Queue()
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self.current: str | None = None
        threading.Thread(target=self._loop, name=f"{APP_NAME}-worker", daemon=True).start()

    def submit(self, kind: str, payload=None) -> bool:
        with self._lock:
            if kind in self._pending:
                return False
            self._pending.add(kind)
        self._queue.put((kind, payload))
        return True

    def pending(self) -> set[str]:
        with self._lock:
            return set(self._pending)

    def busy(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def _loop(self) -> None:
        while True:
            kind, payload = self._queue.get()
            self.current = kind
            self.job_started.emit(kind)
            try:
                result = self.core.execute(kind, payload)
            except (PohodaError, EshopError, UpdateError) as exc:
                log.error("%s", exc)
                result = JobFailure(str(exc))
            except Exception as exc:  # noqa: BLE001
                log.exception("Neočakávaná chyba v úlohe %s", kind)
                result = JobFailure(f"Neočakávaná chyba: {exc}")
            self.current = None
            with self._lock:
                self._pending.discard(kind)
            self.job_finished.emit(kind, result)


JOB_LABELS = {
    "orders_fetch": "Sťahujem objednávky z e-shopu",
    "orders_import": "Prenášam objednávky do POHODY",
    "orders_auto": "Automatický import objednávok",
    "stock_sync": "Synchronizujem zásoby",
    "stock_test": "Test exportu zásob",
    "eshop_test": "Testujem spojenie s e-shopom",
    "update_check": "Kontrolujem aktualizácie",
    "update_download": "Sťahujem a overujem novú verziu",
}


# ---------------------------------------------------------------- widgety

def page_header(title: str, subtitle: str) -> QWidget:
    box = QWidget()
    layout = QVBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(2)
    head = QLabel(title)
    head.setObjectName("PageTitle")
    sub = QLabel(subtitle)
    sub.setObjectName("PageSub")
    layout.addWidget(head)
    layout.addWidget(sub)
    return box


def label(text: str = "", name: str | None = None, wrap: bool = True) -> QLabel:
    widget = QLabel(text)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(wrap)
    widget.setTextFormat(Qt.TextFormat.RichText)
    return widget


def button(text: str, name: str | None = None, slot=None) -> QPushButton:
    widget = QPushButton(text)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    if name:
        widget.setObjectName(name)
    if slot:
        widget.clicked.connect(slot)
    return widget


class Card(QFrame):
    def __init__(self, title: str, icon: str = ""):
        super().__init__()
        self.setObjectName("Card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(8)
        head = QLabel(f"{icon}  {title}" if icon else title)
        head.setObjectName("CardTitle")
        layout.addWidget(head)
        self.body = layout
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(18)
        shadow.setOffset(0, 2)
        shadow.setColor(QColor(15, 23, 42, 22))
        self.setGraphicsEffect(shadow)


def make_table(headers: list[str], stretch_col: int, fixed: dict | None = None) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setWordWrap(False)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(stretch_col, QHeaderView.ResizeMode.Stretch)
    for col, width in (fixed or {}).items():  # stĺpce s dlhým textom – pevná šírka + tooltip
        header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        table.setColumnWidth(col, width)
    header.setHighlightSections(False)
    header.setMinimumSectionSize(60)
    table.setTextElideMode(Qt.TextElideMode.ElideRight)
    return table


def table_item(text, color: str | None = None, bold: bool = False, right: bool = False,
               tooltip: str | None = None) -> QTableWidgetItem:
    item = QTableWidgetItem(str(text))
    if color:
        item.setForeground(QColor(color))
    if bold:
        font = item.font()
        font.setBold(True)
        item.setFont(font)
    if right:
        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    if tooltip:
        item.setToolTip(tooltip)
    return item


STATUS_STYLE = {STATUS_DONE: C_OK, STATUS_UNCONFIRMED: C_WARN, STATUS_ORDER_ONLY: C_ACCENT,
                STATUS_NOT_MARKED: "#7c3aed", STATUS_ERROR: C_ERR}


class OrderActions(QWidget):
    """Tlačidlá na sťahovanie objednávok. V testovacom režime tri spôsoby, inak jeden bežný."""

    STYLES = {"preview": None, "import_nomark": "Warn", "import": "Primary"}

    def __init__(self, win: "MainWindow", vertical: bool = True):
        super().__init__()
        layout = QVBoxLayout(self) if vertical else QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        if not vertical:
            layout.addStretch(1)
        self.caption = label("Stiahnuť objednávky z e-shopu a…", "Muted")
        if vertical:
            layout.addWidget(self.caption)
        self.buttons: dict[str, QPushButton] = {}
        for mode, style in self.STYLES.items():
            text, tip = ORDER_MODES[mode]
            btn = button(text, style, lambda _=False, m=mode: win.manual_orders(m))
            btn.setToolTip(tip)
            layout.addWidget(btn)
            self.buttons[mode] = btn

    def set_test_mode(self, on: bool) -> None:
        self.caption.setVisible(on)
        self.buttons["preview"].setVisible(on)
        self.buttons["import_nomark"].setVisible(on)
        self.buttons["import"].setText(ORDER_MODES["import"][0] if on else "Stiahnuť objednávky a vyfakturovať")

    def set_enabled(self, enabled: bool) -> None:
        for btn in self.buttons.values():
            btn.setEnabled(enabled)


class TestBanner(QFrame):
    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.setObjectName("TestBanner")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(28, 10, 28, 10)
        text = label("🧪&nbsp; <b>Testovací režim</b> – automatické odosielanie zásob je pozastavené. "
                     "Objednávky môžete len zobraziť alebo vložiť do POHODY bez označenia na webe.")
        layout.addWidget(text, 1)
        layout.addWidget(button("Vypnúť testovací režim", "BannerButton", lambda: win.set_test_mode(False)))


# ---------------------------------------------------------------- stránky

class DashboardPage(QWidget):
    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 20)
        root.setSpacing(18)
        root.addWidget(page_header("Prehľad", "Prepojenie e-shopu s účtovníctvom POHODA"))

        grid = QGridLayout()
        grid.setSpacing(18)

        orders = Card("Objednávky → faktúry", "🧾")
        self.o_value = label("Zatiaľ nespustené", "Value")
        self.o_detail = label("", "Muted")
        self.o_auto = label("", "Muted")
        self.order_actions = OrderActions(win, vertical=True)
        for widget in (self.o_value, self.o_detail, self.o_auto):
            orders.body.addWidget(widget)
        orders.body.addStretch(1)
        orders.body.addWidget(self.order_actions)

        stock = Card("Zásoby → e-shop", "📦")
        self.s_value = label("Zatiaľ nespustené", "Value")
        self.s_detail = label("", "Muted")
        self.s_next = label("", "Muted")
        self.btn_stock = button("Synchronizovať zásoby teraz", "Primary", lambda: win.manual_stock())
        self.btn_stock_test = button("Test exportu z POHODY (bez odoslania)", "Link", lambda: win.submit("stock_test"))
        for widget in (self.s_value, self.s_detail, self.s_next):
            stock.body.addWidget(widget)
        stock.body.addStretch(1)
        stock.body.addWidget(self.btn_stock_test)
        stock.body.addWidget(self.btn_stock)

        status = Card("Stav systému", "🩺")
        self.st_pohoda = label()
        self.st_db = label()
        self.st_eshop = label()
        self.st_data = label()
        for widget in (self.st_pohoda, self.st_db, self.st_eshop, self.st_data):
            status.body.addWidget(widget)
        status.body.addStretch(1)
        status.body.addWidget(button("Otvoriť priečinok s dátami", None, lambda: open_path(win.core.paths.root)))

        activity = Card("Posledné udalosti", "🕘")
        self.activity = QListWidget()
        self.activity.setObjectName("Activity")
        self.activity.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.activity.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        activity.body.addWidget(self.activity)

        grid.addWidget(orders, 0, 0)
        grid.addWidget(stock, 0, 1)
        grid.addWidget(status, 0, 2)
        grid.addWidget(activity, 1, 0, 1, 3)
        grid.setRowStretch(1, 1)
        for col, stretch in enumerate((5, 4, 4)):  # karta objednávok je širšia kvôli trom tlačidlám
            grid.setColumnStretch(col, stretch)
        root.addLayout(grid, 1)

    def add_activity(self, text: str, kind: str = "info") -> None:
        icon = {"ok": "✅", "warn": "⚠️", "error": "❌", "info": "ℹ️"}.get(kind, "•")
        item = QListWidgetItem(f"{datetime.now():%d.%m. %H:%M}    {icon}  {text}")
        if kind == "error":
            item.setForeground(QColor(C_ERR))
        self.activity.insertItem(0, item)
        while self.activity.count() > 200:
            self.activity.takeItem(self.activity.count() - 1)

    def refresh_status(self) -> None:
        settings = self.win.core.settings
        exe = Path(settings["pohoda"]["exe"])
        ok = exe.is_file()
        self.st_pohoda.setText(f"<b>POHODA</b><br><span style='color:{C_OK if ok else C_ERR}'>"
                               f"{'✔ nájdená' if ok else '✖ Pohoda.exe sa nenašla'}</span>")
        database = settings["pohoda"]["database"]
        known = detect_databases(exe) if ok else []
        db_ok = database in known
        data_dirs = pohoda_data_dirs(exe) if ok else []
        where = ""
        if not db_ok and database:
            others = installations_with_database(database, exclude=exe)
            if others:
                where = (f"<br><span style='color:{C_ERR}'>Je v inštalácii {html.escape(str(others[0]))} – "
                         "vyberte ju v Nastaveniach (Pohoda.exe).</span>")
        self.st_db.setText(f"<b>Databáza</b><br>{html.escape(database)} "
                           f"<span style='color:{C_OK if db_ok else C_WARN}'>"
                           f"{'✔' if db_ok else '– nenašla sa v dátach tohto Pohoda.exe'}</span>{where}")
        self.st_db.setToolTip("Dáta tohto Pohoda.exe: " + (", ".join(str(d) for d in data_dirs) or "nenájdené"))
        self.st_eshop.setText(f"<b>E-shop</b><br>{html.escape(settings['eshop']['base_url'])}")
        root = self.win.core.paths.root
        shown = str(root) if len(str(root)) <= 38 else "…\\" + "\\".join(root.parts[-2:])
        warning = self.win.core.path_warning
        problem = (f"<br><span style='color:{C_ERR}'>⚠ cesta obsahuje diakritiku – POHODA s ňou nemusí "
                   "fungovať</span>" if warning else "")
        self.st_data.setText(f"<b>Dáta programu</b>{problem}<br>"
                             f"<span style='color:{C_MUTED}'>{html.escape(shown)}</span>")
        self.st_data.setToolTip(warning or str(root))


class OrdersPage(QWidget):
    HEADERS = ["Objednávka", "Dátum obj.", "Zákazník", "Položky", "Suma bez DPH", "Faktúra", "Stav", "Poznámka"]

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 20)
        root.setSpacing(14)
        root.addWidget(page_header("Objednávky", "História objednávok prenesených z e-shopu do POHODY"))
        bar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Hľadať objednávku, zákazníka, stav…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.apply_filter)
        bar.addWidget(self.search, 1)
        bar.addWidget(button("Obnoviť", None, self.refresh))
        bar.addWidget(button("Priečinok s chybami", None, lambda: open_path(win.core.paths.errors)))
        root.addLayout(bar)
        self.order_actions = OrderActions(win, vertical=False)
        root.addWidget(self.order_actions)
        self.table = make_table(self.HEADERS, 7, fixed={2: 180})
        root.addWidget(self.table, 1)

    def refresh(self) -> None:
        rows = self.win.core.history.recent_orders()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            status = row.get("status") or ""
            changed = f"Naposledy spracované: {fmt_dt(row.get('updated_at'))}"
            values = [
                table_item(row.get("number") or "", bold=True, tooltip=changed),
                table_item(fmt_date(row.get("order_date"))),
                table_item(row.get("customer") or ""),
                table_item(row.get("items") or 0, right=True),
                table_item(fmt_money(row.get("total") or 0), right=True),
                table_item(row.get("invoice_number") or ("✔" if row.get("fa_ok") else "")),
                table_item(status, STATUS_STYLE.get(status), bold=True),
                table_item(row.get("message") or "", tooltip=row.get("message") or None),
            ]
            for c, item in enumerate(values):
                self.table.setItem(r, c, item)
        self.table.setSortingEnabled(True)
        self.apply_filter()

    def apply_filter(self) -> None:
        needle = self.search.text().strip().lower()
        for r in range(self.table.rowCount()):
            text = " ".join(self.table.item(r, c).text().lower() for c in range(self.table.columnCount())
                            if self.table.item(r, c))
            self.table.setRowHidden(r, bool(needle) and needle not in text)


class StockPage(QWidget):
    HEADERS = ["Čas", "Položiek", "Odoslané", "Trvanie", "Stav", "Správa"]

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 20)
        root.setSpacing(14)
        root.addWidget(page_header("Zásoby", "Export stavu zásob z POHODY a jeho odoslanie na e-shop"))
        bar = QHBoxLayout()
        self.info = label("", "Muted")
        bar.addWidget(self.info, 1)
        bar.addWidget(button("Posledný export (XML)", None, self.open_last_export))
        bar.addWidget(button("Test exportu", None, lambda: win.submit("stock_test")))
        bar.addWidget(button("Synchronizovať teraz", "Primary", lambda: win.manual_stock()))
        root.addLayout(bar)
        self.table = make_table(self.HEADERS, 5)
        root.addWidget(self.table, 1)

    def open_last_export(self) -> None:
        path = self.win.core.paths.last_stock_export
        if path.exists():
            open_path(path)
        else:
            QMessageBox.information(self, APP_NAME, "Zatiaľ neprebehol žiadny export zásob.")

    def refresh(self) -> None:
        settings = self.win.core.settings["stock"]
        if not settings["enabled"]:
            self.info.setText("Automatické odosielanie zásob je <b>vypnuté</b> (zapnete ho v Nastaveniach).")
        elif self.win.test_mode:
            self.info.setText("Automatické odosielanie je zapnuté, ale v <b>testovacom režime je pozastavené</b>.")
        else:
            self.info.setText(f"Automatická synchronizácia každých <b>{settings['interval_min']} min</b> → "
                              f"{html.escape(settings['url'])}")
        rows = self.win.core.history.recent_stock_runs()
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            ok = bool(row.get("ok"))
            values = [
                table_item(fmt_dt(row.get("ts"))),
                table_item(row.get("items") or 0, right=True),
                table_item("áno" if row.get("sent") else "nie (test)"),
                table_item(f"{row.get('seconds') or 0:.1f} s", right=True),
                table_item("OK" if ok else "Chyba", C_OK if ok else C_ERR, bold=True),
                table_item(row.get("message") or "", tooltip=row.get("message") or None),
            ]
            for c, item in enumerate(values):
                self.table.setItem(r, c, item)


class LogPage(QWidget):
    COLORS = {logging.ERROR: "#f87171", logging.WARNING: "#fbbf24", logging.INFO: "#e2e8f0"}

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 20)
        root.setSpacing(14)
        root.addWidget(page_header("Denník", "Podrobný záznam činnosti programu"))
        bar = QHBoxLayout()
        bar.addStretch(1)
        bar.addWidget(button("Vymazať okno", None, lambda: self.view.clear()))
        bar.addWidget(button("Otvoriť súbor denníka", None, lambda: open_path(win.core.paths.log_file)))
        root.addLayout(bar)
        self.view = QPlainTextEdit()
        self.view.setObjectName("Log")
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(5000)
        root.addWidget(self.view, 1)

    def append(self, level: int, ts: str, message: str) -> None:
        color = self.COLORS.get(level, "#e2e8f0") if level < logging.ERROR else self.COLORS[logging.ERROR]
        if logging.WARNING <= level < logging.ERROR:
            color = self.COLORS[logging.WARNING]
        body = html.escape(message).replace("\n", "<br>")
        self.view.appendHtml(f"<span style='color:#64748b'>{ts}</span>&nbsp;&nbsp;"
                             f"<span style='color:{color}'>{body}</span>")


class SettingsPage(QWidget):
    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 24, 28, 20)
        outer.setSpacing(12)
        outer.addWidget(page_header("Nastavenia", "Pripojenie k POHODE a e-shopu, automatické úlohy"))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        inner.setObjectName("Content")
        form_root = QVBoxLayout(inner)
        form_root.setContentsMargins(0, 0, 8, 0)
        form_root.setSpacing(6)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        # POHODA
        box = QGroupBox("POHODA")
        form = self._form(box)
        self.exe = QLineEdit()
        exe_row = QHBoxLayout()
        exe_row.addWidget(self.exe, 1)
        exe_row.addWidget(button("Vybrať…", None, self.browse_exe))
        form.addRow("Pohoda.exe", exe_row)
        self.user = QLineEdit()
        form.addRow("Používateľ", self.user)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Heslo", self.password)
        self.ico = QLineEdit()
        form.addRow("IČO účtovnej jednotky", self.ico)
        self.database = QComboBox()
        self.database.setEditable(True)
        db_row = QHBoxLayout()
        db_row.addWidget(self.database, 1)
        db_row.addWidget(button("Načítať zoznam", None, self.reload_databases))
        form.addRow("Databáza", db_row)
        self.rate = QComboBox()
        for code, text in RATE_CHOICES:
            self.rate.addItem(text, code)
        form.addRow("Predvolená sadzba DPH", self.rate)
        self.pohoda_timeout = QSpinBox()
        self.pohoda_timeout.setRange(1, 120)
        self.pohoda_timeout.setSuffix(" min")
        form.addRow("Max. čas behu POHODY", self.pohoda_timeout)
        form_root.addWidget(box)

        # E-shop
        box = QGroupBox("E-shop")
        form = self._form(box)
        self.base_url = QLineEdit()
        form.addRow("Adresa e-shopu", self.base_url)
        self.endpoint = QLineEdit()
        form.addRow("Endpoint objednávok", self.endpoint)
        self.eshop_timeout = QSpinBox()
        self.eshop_timeout.setRange(5, 300)
        self.eshop_timeout.setSuffix(" s")
        form.addRow("Časový limit", self.eshop_timeout)
        self.verify_ssl = QCheckBox("Overovať SSL certifikát e-shopu")
        form.addRow("", self.verify_ssl)
        form.addRow("", button("Otestovať spojenie s e-shopom", None, self.test_eshop))
        form_root.addWidget(box)

        # Zásoby
        box = QGroupBox("Synchronizácia zásob")
        form = self._form(box)
        self.stock_enabled = QCheckBox("Automaticky posielať stav zásob na e-shop (predvolene vypnuté)")
        form.addRow("", self.stock_enabled)
        self.stock_url = QLineEdit()
        form.addRow("Adresa pre zásoby", self.stock_url)
        self.stock_interval = QSpinBox()
        self.stock_interval.setRange(5, 1440)
        self.stock_interval.setSuffix(" min")
        form.addRow("Interval", self.stock_interval)
        self.stock_internet = QCheckBox("Exportovať len zásoby s príznakom Internet (menší export)")
        form.addRow("Rozsah exportu", self.stock_internet)
        self.stock_request = QLineEdit()
        self.stock_request.setPlaceholderText("prázdne = požiadavka programu; napr. zasoby.xml pôvodného programu")
        self.stock_request.setToolTip("XML požiadavka pre POHODU, ktorá sa použije namiesto vlastnej "
                                      "(má prednosť pred voľbou Internet).")
        request_row = QHBoxLayout()
        request_row.addWidget(self.stock_request, 1)
        request_row.addWidget(button("Vybrať…", None, self.browse_stock_request))
        form.addRow("Vlastná požiadavka", request_row)
        form_root.addWidget(box)

        # Automatický import objednávok
        box = QGroupBox("Objednávky")
        form = self._form(box)
        self.orders_auto = QCheckBox("Automaticky sťahovať a fakturovať nové objednávky (bez potvrdenia)")
        form.addRow("", self.orders_auto)
        self.orders_interval = QSpinBox()
        self.orders_interval.setRange(5, 1440)
        self.orders_interval.setSuffix(" min")
        form.addRow("Interval", self.orders_interval)
        form_root.addWidget(box)

        # Aplikácia
        box = QGroupBox("Režim")
        form = self._form(box)
        self.test_mode = QCheckBox("Testovací režim")
        form.addRow("", self.test_mode)
        form.addRow("", label("Pozastaví všetky automatické úlohy (aj odosielanie zásob) a pri objednávkach ponúkne "
                              "tri možnosti: len zobraziť, vložiť do POHODY bez označenia na webe, alebo vložiť "
                              "a označiť na webe.", "Muted"))
        form_root.addWidget(box)

        box = QGroupBox("Aplikácia")
        form = self._form(box)
        self.autostart = QCheckBox("Spúšťať automaticky po prihlásení do Windows")
        self.start_min = QCheckBox("Po spustení skryť do systémovej lišty")
        self.notifications = QCheckBox("Zobrazovať upozornenia (výsledky úloh a chyby)")
        for widget in (self.autostart, self.start_min, self.notifications):
            form.addRow("", widget)
        form_root.addWidget(box)

        box = QGroupBox("Aktualizácie")
        form = self._form(box)
        self.update_check = QCheckBox("Pri spustení skontrolovať, či je na GitHube nová verzia "
                                      "(inštaluje sa až po potvrdení)")
        form.addRow("", self.update_check)
        update_row = QHBoxLayout()
        update_row.addWidget(label(f"Nainštalovaná verzia <b>{APP_VERSION}</b>", "Muted"), 1)
        update_row.addWidget(button("Skontrolovať aktualizácie", None, lambda: win.check_updates(manual=True)))
        form.addRow("", update_row)
        self._update_repo = ""
        form_root.addWidget(box)
        form_root.addStretch(1)

        bar = QHBoxLayout()
        self.saved_label = label("", "Muted")
        bar.addWidget(self.saved_label, 1)
        bar.addWidget(button("Predvolené hodnoty", None, self.reset_defaults))
        bar.addWidget(button("Zahodiť zmeny", None, self.load))
        bar.addWidget(button("Uložiť nastavenia", "Primary", self.save))
        outer.addLayout(bar)

    @staticmethod
    def _form(box: QGroupBox) -> QFormLayout:
        form = QFormLayout(box)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(10)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        return form

    def browse_exe(self) -> None:
        start = self.exe.text() or r"C:\Program Files (x86)\STORMWARE"
        path, _ = QFileDialog.getOpenFileName(self, "Vyberte Pohoda.exe", start, "Pohoda.exe (Pohoda.exe);;Programy (*.exe)")
        if path:
            self.exe.setText(str(Path(path)))
            self.reload_databases()

    def browse_stock_request(self) -> None:
        start = self.stock_request.text() or str(Path(self.exe.text()).parent)
        path, _ = QFileDialog.getOpenFileName(self, "Vyberte požiadavku na export zásob", start,
                                              "XML (*.xml);;Všetky súbory (*)")
        if path:
            self.stock_request.setText(str(Path(path)))

    def reload_databases(self) -> None:
        current = self.database.currentText().strip()
        found = detect_databases(Path(self.exe.text().strip()))
        self.database.clear()
        self.database.addItems(found)
        if current and current not in found:
            self.database.insertItem(0, current)
        self.database.setCurrentText(current or (found[0] if found else ""))
        if not found:
            self.saved_label.setText(f"<span style='color:{C_WARN}'>V dátovom priečinku POHODY sa nenašla "
                                     "žiadna databáza – názov zadajte ručne.</span>")

    def load(self, settings: dict | None = None) -> None:
        s = settings or self.win.core.settings
        p, e, st, oa, a = s["pohoda"], s["eshop"], s["stock"], s["orders_auto"], s["app"]
        self.exe.setText(p["exe"])
        self.user.setText(p["user"])
        self.password.setText(p["password"])
        self.ico.setText(str(p["ico"]).strip())
        self.database.clear()
        self.database.addItems(detect_databases(Path(p["exe"])))
        self.database.setCurrentText(p["database"])
        index = self.rate.findData(sanitize_rate(p["default_rate_vat"]))
        self.rate.setCurrentIndex(max(0, index))
        self.pohoda_timeout.setValue(int(p.get("timeout_min") or 15))
        self.base_url.setText(e["base_url"])
        self.endpoint.setText(e["orders_endpoint"])
        self.eshop_timeout.setValue(int(e["timeout"]))
        self.verify_ssl.setChecked(bool(e["verify_ssl"]))
        self.stock_enabled.setChecked(bool(st["enabled"]))
        self.stock_url.setText(st["url"])
        self.stock_interval.setValue(int(st["interval_min"]))
        self.stock_internet.setChecked(bool(st.get("only_internet")))
        self.stock_request.setText(st.get("request_file") or "")
        self.orders_auto.setChecked(bool(oa["enabled"]))
        self.orders_interval.setValue(int(oa["interval_min"]))
        self.test_mode.setChecked(bool(a.get("test_mode")))
        self.autostart.setChecked(bool(a["autostart"]))
        self.start_min.setChecked(bool(a["start_minimized"]))
        self.notifications.setChecked(bool(a["notifications"]))
        self.update_check.setChecked(bool(s["update"]["check_on_start"]))
        self._update_repo = s["update"]["repo"]
        if settings is None:
            self.saved_label.setText("")

    def collect(self) -> dict:
        return {
            "pohoda": {
                "exe": self.exe.text().strip(), "user": self.user.text().strip(),
                "password": self.password.text(), "ico": self.ico.text().strip(),
                "database": self.database.currentText().strip(),
                "default_rate_vat": self.rate.currentData(), "timeout_min": self.pohoda_timeout.value(),
            },
            "eshop": {
                "base_url": self.base_url.text().strip(), "orders_endpoint": self.endpoint.text().strip(),
                "timeout": self.eshop_timeout.value(), "verify_ssl": self.verify_ssl.isChecked(),
            },
            "stock": {
                "enabled": self.stock_enabled.isChecked(), "url": self.stock_url.text().strip(),
                "interval_min": self.stock_interval.value(), "only_internet": self.stock_internet.isChecked(),
                "request_file": self.stock_request.text().strip(),
            },
            "orders_auto": {"enabled": self.orders_auto.isChecked(), "interval_min": self.orders_interval.value()},
            "app": {
                "test_mode": self.test_mode.isChecked(),
                "autostart": self.autostart.isChecked(), "start_minimized": self.start_min.isChecked(),
                "notifications": self.notifications.isChecked(),
            },
            "update": {"repo": self._update_repo, "check_on_start": self.update_check.isChecked()},
        }

    def validate(self, data: dict) -> list[str]:
        problems = []
        if not Path(data["pohoda"]["exe"]).is_file():
            problems.append("Pohoda.exe sa na zadanej ceste nenašla.")
        if not data["pohoda"]["database"]:
            problems.append("Nie je zadaná databáza POHODY.")
        if not re.fullmatch(r"\d{6,10}", data["pohoda"]["ico"] or ""):
            problems.append("IČO nevyzerá správne (očakávam 6 – 10 číslic).")
        if not data["eshop"]["base_url"].lower().startswith(("http://", "https://")):
            problems.append("Adresa e-shopu musí začínať http:// alebo https://.")
        if data["stock"]["enabled"] and not data["stock"]["url"].lower().startswith(("http://", "https://")):
            problems.append("Adresa pre zásoby musí začínať http:// alebo https://.")
        if data["stock"]["request_file"] and not Path(data["stock"]["request_file"]).is_file():
            problems.append("Vlastná požiadavka na export zásob sa nenašla.")
        return problems

    def save(self) -> None:
        data = self.collect()
        problems = self.validate(data)
        if problems:
            answer = QMessageBox.warning(
                self, APP_NAME, "Nastavenia obsahujú problémy:\n\n• " + "\n• ".join(problems)
                + "\n\nChcete ich napriek tomu uložiť?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel)
            if answer != QMessageBox.StandardButton.Save:
                return
        self.win.apply_settings(data)
        self.saved_label.setText(f"<span style='color:{C_OK}'>✔ Uložené {datetime.now():%H:%M:%S}</span>")

    def reset_defaults(self) -> None:
        answer = QMessageBox.question(self, APP_NAME, "Načítať do formulára predvolené hodnoty? "
                                      "Uložia sa až tlačidlom „Uložiť nastavenia“.")
        if answer == QMessageBox.StandardButton.Yes:
            self.load(copy.deepcopy(DEFAULT_SETTINGS))
            self.saved_label.setText(f"<span style='color:{C_WARN}'>Predvolené hodnoty načítané – neuložené.</span>")

    def test_eshop(self) -> None:
        data = self.collect()
        if data != {k: self.win.core.settings[k] for k in data}:
            answer = QMessageBox.question(self, APP_NAME, "Test použije uložené nastavenia. "
                                          "Uložiť zmeny pred testom?")
            if answer == QMessageBox.StandardButton.Yes:
                self.save()
        self.win.submit("eshop_test")


def code_view() -> QPlainTextEdit:
    view = QPlainTextEdit()
    view.setObjectName("Code")
    view.setReadOnly(True)
    view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    return view


class OrdersDialog(QDialog):
    """Zoznam stiahnutých objednávok s detailom (položky, XML pre POHODU, údaje z e-shopu)."""

    TEXTS = {
        "preview": ("Len zobrazenie",
                    "Nič sa neuloží do POHODY ani neoznačí na webe. Kliknite na objednávku a dole uvidíte "
                    "položky aj presné XML, ktoré by sa poslalo do POHODY."),
        "import_nomark": ("Vložiť do POHODY bez označenia na webe",
                          "Označené objednávky sa vložia do POHODY (prijatá objednávka + vydaná faktúra). "
                          "Na e-shope sa NEOZNAČIA, takže prídu znova pri ďalšom sťahovaní."),
        "import": ("Vložiť do POHODY a označiť na webe",
                   "Označené objednávky sa vložia do POHODY a e-shopu sa potvrdí ich spracovanie. "
                   "Neoznačené ostanú na e-shope na neskôr."),
    }
    BUTTONS = {"import_nomark": ("Vložiť do POHODY bez označenia", "Warn"),
               "import": ("Vložiť do POHODY a označiť na webe", "Primary")}

    def __init__(self, orders: list[Order], history: History, settings: dict, mode: str = "import",
                 test_mode: bool = False, parent=None):
        super().__init__(parent)
        self.orders, self.mode, self.settings = orders, mode, settings
        self.selectable = mode != "preview"
        title_text, info = self.TEXTS.get(mode, self.TEXTS["import"])
        self.setWindowTitle(f"Objednávky z e-shopu – {title_text}")
        self.resize(1060, 700)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)
        title = QLabel(f"{title_text} &nbsp;·&nbsp; na e-shope je <b>{len(orders)}</b> nových objednávok")
        title.setObjectName("CardTitle")
        root.addWidget(title)
        root.addWidget(label(info, "Muted"))

        self.table = make_table(["", "Objednávka", "Dátum", "Zákazník", "Položky", "Suma bez DPH", "Platba",
                                 "Poznámka"], 3, fixed={7: 300})
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setRowCount(len(orders))
        any_invoiced = False
        for r, order in enumerate(orders):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            check.setCheckState(Qt.CheckState.Checked)
            self.table.setItem(r, 0, check)
            row = history.get_order(order.key)
            note = ""
            if row and row.get("fa_ok"):
                any_invoiced = True
                invoice = row.get("invoice_number")
                note = "Už má faktúru" + (f" č. {invoice}" if invoice else "")
                note += {"import": " – iba sa označí na webe", "import_nomark": " – preskočí sa"}.get(mode, "")
            elif row and row.get("status") == STATUS_ERROR:
                note = f"Predtým chyba: {row.get('message')}"
            long_names = [it for it in order.items if len(norm_text(it.get("name"))) > LIMITS["item_text"]]
            if long_names and not note:
                note = f"Dlhý názov položky sa skráti na {LIMITS['item_text']} znakov"
            values = [
                table_item(order.number, bold=True),
                table_item(fmt_date(order.date)),
                table_item(order.customer_label),
                table_item(len(order.items), right=True),
                table_item(fmt_money(order.total_net), right=True),
                table_item(order.payment_label),
                table_item(note, C_WARN if note else None, tooltip=note or None),
            ]
            for c, item in enumerate(values, start=1):
                self.table.setItem(r, c, item)
        self.table.setColumnHidden(0, not self.selectable)

        self.items_table = make_table(["Názov položky", "Kód", "Množstvo", "MJ", "Cena/MJ bez DPH", "DPH %",
                                       "DPH"], 0)
        self.order_xml, self.invoice_xml, self.raw_json = code_view(), code_view(), code_view()
        self.tabs = QTabWidget()
        self.tabs.addTab(self.items_table, "Položky")
        self.tabs.addTab(self.order_xml, "XML objednávky pre POHODU")
        self.tabs.addTab(self.invoice_xml, "XML faktúry pre POHODU")
        self.tabs.addTab(self.raw_json, "Údaje z e-shopu (JSON)")
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.tabs)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter, 1)

        self._reimport_allowed = self.selectable and test_mode and any_invoiced
        self.reimport_box = QCheckBox("Vložiť znova aj objednávky, ktoré už majú faktúru (v POHODE vznikne ďalšia faktúra)")
        self.reimport_box.setVisible(self._reimport_allowed)
        root.addWidget(self.reimport_box)

        bar = QHBoxLayout()
        bar.addStretch(1)
        self.ok_button: QPushButton | None = None
        if self.selectable:
            bar.addWidget(button("Zrušiť", None, self.reject))
            self._ok_text, style = self.BUTTONS.get(mode, self.BUTTONS["import"])
            self.ok_button = button("", style, self.accept)
            bar.addWidget(self.ok_button)
        else:
            bar.addWidget(button("Zavrieť", "Primary", self.accept))
        root.addLayout(bar)

        self.table.currentCellChanged.connect(lambda row, *_: self.show_detail(row))
        self.table.itemChanged.connect(self._update_button)
        if orders:
            self.table.selectRow(0)
            self.show_detail(0)
        self._update_button()

    @property
    def reimport(self) -> bool:
        return self._reimport_allowed and self.reimport_box.isChecked()

    def show_detail(self, row: int) -> None:
        if not 0 <= row < len(self.orders):
            return
        order = self.orders[row]
        default_rate = dict(RATE_CHOICES).get(sanitize_rate(self.settings["pohoda"]["default_rate_vat"]), "")
        self.items_table.setRowCount(len(order.items))
        for r, item in enumerate(order.items):
            name = norm_text(item.get("name"))
            vat = item.get("vat_rate")
            values = [
                table_item(clip(name, LIMITS["item_text"]), C_WARN if len(name) > LIMITS["item_text"] else None,
                           tooltip=name),
                table_item(norm_text(item.get("code"))),
                table_item(fmt_dec(to_decimal(item.get("qty"), "1")), right=True),
                table_item(norm_text(item.get("unit")) or "ks"),
                table_item(fmt_money(to_decimal(item.get("unit_price"))), right=True),
                table_item(f"{vat} %" if vat not in (None, "") else f"predvolená – {default_rate}"),
                table_item(fmt_money(round2(to_decimal(item.get("vat_amount")))), right=True),
            ]
            for c, cell in enumerate(values):
                self.items_table.setItem(r, c, cell)
        self.order_xml.setPlainText(build_order_xml(order, self.settings))
        self.invoice_xml.setPlainText(build_invoice_xml(order, self.settings))
        self.raw_json.setPlainText(json.dumps(order.raw, ensure_ascii=False, indent=2))

    def _checked_rows(self) -> list[int]:
        if not self.selectable:
            return []
        return [r for r in range(self.table.rowCount())
                if self.table.item(r, 0).checkState() == Qt.CheckState.Checked]

    def _update_button(self, *_):
        if self.ok_button is None:
            return
        count = len(self._checked_rows())
        self.ok_button.setText(f"{self._ok_text} ({count})")
        self.ok_button.setEnabled(count > 0)

    def selected_raw(self) -> list[dict]:
        return [self.orders[r].raw for r in self._checked_rows()]


# ---------------------------------------------------------------- hlavné okno

class MainWindow(QMainWindow):
    def __init__(self, core: AppCore, bridge: LogBridge, start_hidden: bool):
        super().__init__()
        self.core = core
        self.runner = JobRunner(core)
        self.runner.job_started.connect(self.on_job_started)
        self.runner.job_finished.connect(self.on_job_finished)
        self._quitting = False
        self._tray_hint_shown = False
        self.paused = False
        self.errors = {"orders": False, "stock": False}
        self.started_at = datetime.now()
        self.next_stock: datetime | None = None
        self.next_orders: datetime | None = None
        self.update_info: UpdateInfo | None = None
        self._update_check_manual = False
        self._ready_update: Path | None = None  # stiahnutá a overená nová verzia, čaká na voľný JobRunner
        self._updating = False                  # od stiahnutia po reštart sa už nespúšťajú nové úlohy
        self.instance_server: QLocalServer | None = None

        self.setWindowTitle(APP_TITLE)
        self.setWindowIcon(app_icon())
        self.resize(1240, 780)
        self.setMinimumSize(960, 620)
        self._build_ui()
        self._build_tray()
        self._build_statusbar()
        bridge.record.connect(self.log_page.append)

        self.settings_page.load()
        self.dashboard.refresh_status()
        self.refresh_pages()
        self._restore_last_results()
        self._apply_mode_ui()
        self.reschedule(initial=True)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)
        self.tick()
        if self.core.settings["update"].get("check_on_start"):
            QTimer.singleShot(8000, lambda: self.check_updates(manual=False))
        if self.core.path_warning:
            self.dashboard.add_activity("Cesta k dátam programu obsahuje diakritiku – POHODA s ňou nemusí "
                                        "fungovať (podrobnosti v Stave systému).", "error")
            QTimer.singleShot(300, self._warn_bad_path)

        if start_hidden and QSystemTrayIcon.isSystemTrayAvailable():
            self.notify(APP_NAME, "Beží na pozadí. Ovládanie nájdete v systémovej lište.")
        else:
            self.show()

    # ---- stavba UI
    def _build_ui(self) -> None:
        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(224)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(14, 18, 14, 14)
        side.setSpacing(4)
        brand = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(render_logo(40))
        brand.addWidget(logo)
        names = QVBoxLayout()
        names.setSpacing(0)
        app_name = QLabel(APP_NAME)
        app_name.setObjectName("AppName")
        app_sub = QLabel(f"by {APP_AUTHOR}")
        app_sub.setObjectName("AppAuthor")
        app_sub.setToolTip(f"{APP_NAME} – prepojenie e-shopu s POHODOU. Autor: {APP_AUTHOR}")
        names.addWidget(app_name)
        names.addWidget(app_sub)
        brand.addLayout(names, 1)
        side.addLayout(brand)
        side.addSpacing(22)

        self.stack = QStackedWidget()
        self.stack.setObjectName("Content")
        self.dashboard = DashboardPage(self)
        self.orders_page = OrdersPage(self)
        self.stock_page = StockPage(self)
        self.log_page = LogPage(self)
        self.settings_page = SettingsPage(self)
        self.nav_buttons: list[QPushButton] = []
        pages = [("🏠   Prehľad", self.dashboard), ("🧾   Objednávky", self.orders_page),
                 ("📦   Zásoby", self.stock_page), ("📜   Denník", self.log_page),
                 ("⚙️   Nastavenia", self.settings_page)]
        for index, (text, page) in enumerate(pages):
            self.stack.addWidget(page)
            nav = QPushButton(text)
            nav.setProperty("nav", True)
            nav.setCheckable(True)
            nav.setCursor(Qt.CursorShape.PointingHandCursor)
            nav.clicked.connect(lambda _=False, i=index: self.show_page(i))
            side.addWidget(nav)
            self.nav_buttons.append(nav)
        side.addStretch(1)
        self.update_button = button("", "SideUpdate", self.offer_update)
        self.update_button.hide()
        side.addWidget(self.update_button)
        side.addSpacing(6)
        self.side_state = QLabel("")
        self.side_state.setObjectName("SideFoot")
        self.side_state.setWordWrap(True)
        side.addWidget(self.side_state)
        side.addSpacing(8)
        side.addWidget(button("Ukončiť program", "SideQuit", self.quit_app))
        foot = QLabel(f"verzia {APP_VERSION} · © {APP_AUTHOR}")
        foot.setObjectName("SideFoot")
        side.addWidget(foot)

        content = QWidget()
        content.setObjectName("Content")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        self.banner = TestBanner(self)
        content_layout.addWidget(self.banner)
        content_layout.addWidget(self.stack, 1)

        layout.addWidget(sidebar)
        layout.addWidget(content, 1)
        self.setCentralWidget(central)
        self.show_page(0)

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(app_icon(), self)
        self.tray.setToolTip(APP_TITLE)
        self.tray_menu = QMenu(self)
        self.pause_action = QAction("Pozastaviť automatické úlohy", self, checkable=True)
        self.pause_action.toggled.connect(self.set_paused)
        self.test_action = QAction("Testovací režim", self, checkable=True)
        self.test_action.toggled.connect(self.set_test_mode)
        self._rebuild_tray_menu()
        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self.on_tray_activated)
        self.tray.messageClicked.connect(self.bring_to_front)
        self.tray.show()

    def _rebuild_tray_menu(self) -> None:
        menu = self.tray_menu
        menu.clear()
        title = menu.addAction(APP_TITLE)
        title.setEnabled(False)
        menu.addAction("Otvoriť okno", self.bring_to_front)
        menu.addSeparator()
        if self.test_mode:
            for mode in ("preview", "import_nomark", "import"):
                menu.addAction(ORDER_MODES[mode][0] + "…", lambda _=False, m=mode: self.manual_orders(m))
            menu.addAction("Odoslať stav zásob na web (test)…", self.manual_stock)
        else:
            menu.addAction("Stiahnuť objednávky a vyfakturovať…", lambda _=False: self.manual_orders("import"))
            menu.addAction("Synchronizovať zásoby teraz", self.manual_stock)
        menu.addSeparator()
        self.test_action.blockSignals(True)
        self.test_action.setChecked(self.test_mode)
        self.test_action.blockSignals(False)
        menu.addAction(self.test_action)
        self.pause_action.setEnabled(not self.test_mode)
        menu.addAction(self.pause_action)
        menu.addAction("Skontrolovať aktualizácie…", lambda _=False: self.check_updates(manual=True))
        menu.addSeparator()
        menu.addAction("Ukončiť", self.quit_app)

    def _build_statusbar(self) -> None:
        bar = self.statusBar()
        bar.setSizeGripEnabled(False)
        self.status_label = QLabel("Pripravený")
        self.status_label.setContentsMargins(12, 0, 0, 0)
        bar.addWidget(self.status_label, 1)
        self.busy_bar = QProgressBar()
        self.busy_bar.setRange(0, 0)
        self.busy_bar.setFixedWidth(120)
        self.busy_bar.hide()
        bar.addPermanentWidget(self.busy_bar)
        self.next_label = QLabel("")
        bar.addPermanentWidget(self.next_label)
        self.pause_button = QPushButton("⏸  Pozastaviť automatiku")
        self.pause_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pause_button.clicked.connect(lambda: self.set_paused(not self.paused))
        bar.addPermanentWidget(self.pause_button)

    # ---- navigácia a okno
    def show_page(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        for i, nav in enumerate(self.nav_buttons):
            nav.setChecked(i == index)
        page = self.stack.currentWidget()
        if hasattr(page, "refresh"):
            page.refresh()

    def refresh_pages(self) -> None:
        self.orders_page.refresh()
        self.stock_page.refresh()

    def bring_to_front(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            if self.isVisible() and not self.isMinimized():
                self.hide()
            else:
                self.bring_to_front()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._quitting or not QSystemTrayIcon.isSystemTrayAvailable():
            event.accept()
            return
        event.ignore()
        self.hide()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            self.notify(APP_NAME, "Program beží ďalej na pozadí a robí automatické úlohy. "
                                  "Ukončíte ho cez ikonu v systémovej lište.")

    def quit_app(self) -> None:
        if self.runner.busy():
            answer = QMessageBox.question(
                self, APP_NAME, "Práve prebieha úloha (napr. komunikácia s POHODOU). "
                "Ukončením ju prerušíte. Naozaj ukončiť?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._quitting = True
        log.info("PohodaSync sa ukončuje.")
        self.tray.hide()
        QApplication.quit()

    def notify(self, title: str, message: str, level: str = "info") -> None:
        if not self.core.settings["app"]["notifications"] and level == "info":
            return
        icon = {"info": QSystemTrayIcon.MessageIcon.Information,
                "warn": QSystemTrayIcon.MessageIcon.Warning,
                "error": QSystemTrayIcon.MessageIcon.Critical}[level]
        if self.tray.isVisible():
            self.tray.showMessage(title, message, icon, 8000)

    # ---- úlohy
    def submit(self, kind: str, payload=None) -> None:
        if self._updating:
            self.status_label.setText("Program sa aktualizuje – nové úlohy sa už nespúšťajú.")
            return
        if self.runner.submit(kind, payload):
            if self.runner.current and self.runner.current != kind:
                self.status_label.setText(f"{JOB_LABELS.get(kind, kind)} – čaká, kým skončí predchádzajúca úloha…")
        else:
            self.status_label.setText(f"{JOB_LABELS.get(kind, kind)} – už prebieha alebo čaká v poradí.")

    def manual_orders(self, mode: str = "import") -> None:
        if mode not in ORDER_MODES or (mode != "import" and not self.test_mode):
            mode = "import"
        self.bring_to_front()
        self.submit("orders_fetch", mode)

    def manual_stock(self) -> None:
        if self.test_mode:
            answer = QMessageBox.question(
                self, APP_NAME, "Testovací režim: naozaj odoslať aktuálny stav zásob z POHODY na e-shop?\n\n"
                "Ak chcete len skontrolovať export bez odoslania, použite „Test exportu z POHODY“.")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.submit("stock_sync")

    def _set_order_buttons_enabled(self, enabled: bool) -> None:
        self.dashboard.order_actions.set_enabled(enabled)
        self.orders_page.order_actions.set_enabled(enabled)

    def on_job_started(self, kind: str) -> None:
        self.status_label.setText(f"{JOB_LABELS.get(kind, kind)}…")
        self.busy_bar.show()
        self.update_tray_state()
        if kind in ("orders_fetch", "orders_import", "orders_auto"):
            self._set_order_buttons_enabled(False)
        if kind in ("stock_sync", "stock_test"):
            self.dashboard.btn_stock.setEnabled(False)
            self.dashboard.btn_stock_test.setEnabled(False)
            self.dashboard.s_next.setText("Prebieha…")

    def on_job_finished(self, kind: str, result) -> None:
        failed = isinstance(result, JobFailure)
        show_error = True
        if kind == "orders_fetch":
            self._after_fetch(result)
        elif kind in ("orders_import", "orders_auto"):
            self._after_import(kind, result)
        elif kind in ("stock_sync", "stock_test"):
            self._after_stock(kind, result)
        elif kind == "eshop_test":
            if failed:
                QMessageBox.warning(self, APP_NAME, f"Spojenie s e-shopom zlyhalo:\n\n{result.message}")
            else:
                QMessageBox.information(self, APP_NAME, str(result))
        elif kind == "update_check":
            show_error = self._after_update_check(result)
        elif kind == "update_download":
            self._after_update_download(result)
        if not self.runner.busy():
            self.busy_bar.hide()
            if not (failed and show_error) and kind != "orders_fetch":
                self.status_label.setText("Pripravený")
        if failed and show_error:
            self.status_label.setText(f"Chyba: {result.message}")
        pending = self.runner.pending()
        self._set_order_buttons_enabled(not pending & {"orders_fetch", "orders_import", "orders_auto"})
        self.dashboard.btn_stock.setEnabled(not pending & {"stock_sync", "stock_test"})
        self.dashboard.btn_stock_test.setEnabled(not pending & {"stock_sync", "stock_test"})
        self.update_tray_state()
        self.refresh_pages()
        self.update_labels()
        if self._ready_update and not self.runner.busy():
            self._install_ready_update()

    def _after_fetch(self, result) -> None:
        if isinstance(result, JobFailure):
            self.errors["orders"] = True
            self.dashboard.add_activity(f"Sťahovanie objednávok zlyhalo: {result.message}", "error")
            QMessageBox.warning(self, APP_NAME, f"Objednávky sa nepodarilo stiahnuť:\n\n{result.message}")
            return
        mode, raw_orders = result.get("mode", "import"), result.get("orders") or []
        if not raw_orders:
            self.errors["orders"] = False
            self._record_orders_run("Žiadne nové objednávky.", True)
            self.dashboard.add_activity("Na e-shope nie sú žiadne nové objednávky.", "info")
            self.status_label.setText("Žiadne nové objednávky.")
            QMessageBox.information(self, APP_NAME, "Na e-shope nie sú žiadne nové objednávky.")
            return
        orders = [normalize_order(o) for o in raw_orders]
        if mode == "preview":
            self.dashboard.add_activity(f"Zobrazené objednávky z e-shopu: {len(orders)} (bez uloženia).", "info")
        dialog = OrdersDialog(orders, self.core.history, self.core.snapshot(), mode, self.test_mode, self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if mode == "preview":
            self.status_label.setText("Pripravený")
        elif accepted and dialog.selected_raw():
            self.submit("orders_import", {"orders": dialog.selected_raw(), "confirm": mode == "import",
                                          "reimport": dialog.reimport})
        else:
            self.status_label.setText("Import objednávok zrušený.")

    def _after_import(self, kind: str, result) -> None:
        auto = kind == "orders_auto"
        if auto:
            self.next_orders = self._next_time("orders_auto")
        if isinstance(result, JobFailure):
            self.errors["orders"] = True
            self._record_orders_run(result.message, False)
            self.dashboard.add_activity(f"Import objednávok zlyhal: {result.message}", "error")
            self.notify("Import objednávok zlyhal", result.message, "error")
            return
        summary: ImportSummary = result
        self.errors["orders"] = not summary.ok
        self._record_orders_run(summary.text(), summary.ok)
        if summary.fetched == 0:
            return
        kind_icon = "ok" if summary.ok and not summary.unconfirmed else ("warn" if summary.ok else "error")
        self.dashboard.add_activity(summary.text(), kind_icon)
        for err in summary.errors:
            self.dashboard.add_activity(err, "error")
        if summary.ok:
            self.notify("Objednávky spracované", summary.text())
        else:
            self.notify("Pri importe objednávok nastali chyby", summary.text() + "\nPodrobnosti v okne Objednávky.",
                        "error")
            if not auto:
                QMessageBox.warning(self, APP_NAME, summary.text() + "\n\n" + "\n".join(summary.errors))

    def _after_stock(self, kind: str, result) -> None:
        if kind == "stock_sync":
            self.next_stock = self._next_time("stock_sync", failed=isinstance(result, JobFailure))
        if isinstance(result, JobFailure):
            self.errors["stock"] = True
            self._show_stock_result(False, kind == "stock_sync", now_iso(), result.message)
            self.dashboard.add_activity(f"Synchronizácia zásob zlyhala: {result.message}", "error")
            self.notify("Synchronizácia zásob zlyhala", result.message, "error")
            return
        summary: StockSummary = result
        self.errors["stock"] = False
        self._show_stock_result(True, summary.sent, now_iso(), summary.message)  # aj úspešný test zmaže chybu
        self.dashboard.add_activity(summary.message, "ok")
        if not summary.sent:
            QMessageBox.information(self, APP_NAME, summary.message)

    def _show_stock_result(self, ok: bool, sent: bool, ts: str, message: str) -> None:
        when = fmt_dt(ts)
        if not ok:
            value = f"<span style='color:{C_ERR}'>Chyba</span> · {when}"
        else:
            value = when if sent else f"Test exportu OK · {when}"
        self.dashboard.s_value.setText(value)
        self.dashboard.s_detail.setText(html.escape(message))

    def _warn_bad_path(self) -> None:
        if self.isVisible():
            QMessageBox.warning(self, APP_NAME, self.core.path_warning)
        else:
            self.notify("Problém s umiestnením programu", self.core.path_warning, "warn")

    # ---- aktualizácia
    def check_updates(self, manual: bool = False) -> None:
        self._update_check_manual = self._update_check_manual or manual
        self.submit("update_check")

    def _after_update_check(self, result) -> bool:
        """Vráti False, ak sa chyba nemá ukázať (automatická kontrola pri štarte, napr. bez internetu)."""
        manual, self._update_check_manual = self._update_check_manual, False
        if isinstance(result, JobFailure):
            if manual:
                QMessageBox.warning(self, APP_NAME, f"Aktualizácie sa nepodarilo skontrolovať:\n\n{result.message}")
            return manual
        self.update_info = result
        self.update_button.setVisible(result is not None)
        if result is None:
            if manual:
                QMessageBox.information(self, APP_NAME, f"Používate najnovšiu verziu {APP_VERSION}.")
            return True
        self.update_button.setText(f"⬆  Nová verzia {result.version}")
        self.update_button.setToolTip("Stiahnuť a nainštalovať novú verziu z GitHubu")
        if manual:
            self.offer_update()
        else:
            self.dashboard.add_activity(f"Na GitHube je nová verzia {result.version}.", "info")
            self.notify("Nová verzia programu", f"{APP_NAME} {result.version} je k dispozícii. "
                                                "Nainštalujete ju tlačidlom v ľavom paneli.")
        return True

    def offer_update(self) -> None:
        info = self.update_info
        if info is None:
            return
        self.bring_to_front()
        if self.core.exe is None:
            QMessageBox.information(self, APP_NAME, f"Je k dispozícii verzia {info.version}.\n\nProgram beží "
                                    "zo zdrojového kódu – aktualizujte ho cez git pull a build.bat.")
            return
        notes = info.notes if len(info.notes) <= 1200 else info.notes[:1200] + "…"
        box = QMessageBox(QMessageBox.Icon.Question, APP_NAME,
                          f"Nainštalovať verziu {info.version}? (teraz máte {APP_VERSION})",
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        box.setInformativeText(
            "Program novú verziu stiahne z GitHubu, overí ju a reštartuje sa. Nastavenia, história "
            "aj denník ostanú zachované. Prebiehajúca úloha sa najprv dokončí."
            + (f"<br><br><b>Čo je nové:</b><br>{html.escape(notes).replace(chr(10), '<br>')}" if notes else ""))
        if box.exec() == QMessageBox.StandardButton.Yes:
            self.submit("update_download", info)

    def _after_update_download(self, result) -> None:
        if isinstance(result, JobFailure):
            self.dashboard.add_activity(f"Aktualizácia zlyhala: {result.message}", "error")
            QMessageBox.warning(self, APP_NAME, f"Aktualizácia sa nepodarila:\n\n{result.message}\n\n"
                                "Program pokračuje v doterajšej verzii.")
            return
        self._ready_update = result
        self._updating = True
        if self.runner.busy():
            self.status_label.setText("Nová verzia je stiahnutá – nainštaluje sa po dokončení prebiehajúcej úlohy.")

    def _install_ready_update(self) -> None:
        new, self._ready_update = self._ready_update, None
        version = self.update_info.version if self.update_info else "?"
        try:
            # firemné nastavenia vložené do pôvodného .exe sa uložia, release na GitHube ich nemá
            save_settings(self.core.paths, self.core.settings)
            install_update(new, self.core.exe)
        except (UpdateError, OSError) as exc:
            self._updating = False
            log.error("Aktualizácia zlyhala: %s", exc)
            QMessageBox.warning(self, APP_NAME, f"Aktualizácia sa nepodarila:\n\n{exc}\n\n"
                                "Program pokračuje v doterajšej verzii.")
            return
        log.info("Reštartujem do verzie %s…", version)
        if self.instance_server is not None:
            self.instance_server.close()  # nová inštancia sa inak „pripojí“ k tejto a hneď skončí
        try:
            spawn_detached([str(self.core.exe), "--updated"] + ([] if self.isVisible() else ["--tray"]))
        except OSError as exc:
            log.error("Novú verziu sa nepodarilo spustiť: %s", exc)
            QMessageBox.warning(self, APP_NAME, f"Verzia {version} je nainštalovaná, ale nepodarilo sa ju "
                                f"spustiť ({exc}).\nSpustite {self.core.exe.name} ručne.")
        self._quitting = True
        self.tray.hide()
        QApplication.quit()

    def after_update(self) -> None:
        log.info("Program bol aktualizovaný na verziu %s.", APP_VERSION)
        self.dashboard.add_activity(f"Program bol aktualizovaný na verziu {APP_VERSION}.", "ok")
        self.notify(APP_NAME, f"Program bol aktualizovaný na verziu {APP_VERSION}.")

    def _record_orders_run(self, text: str, ok: bool) -> None:
        self.core.set_state("orders_last", {"ts": now_iso(), "text": text, "ok": ok})
        self._show_orders_last()

    def _show_orders_last(self) -> None:
        last = self.core.state.get("orders_last")
        if not last:
            return
        self.dashboard.o_value.setText(fmt_dt(last.get("ts")))
        color = C_MUTED if last.get("ok") else C_ERR
        self.dashboard.o_detail.setText(f"<span style='color:{color}'>{html.escape(last.get('text', ''))}</span>")

    def _restore_last_results(self) -> None:
        self._show_orders_last()
        last = self.core.history.last_stock_run(sent_only=False)  # aj test – inak by ostala stará chyba
        if last:
            self._show_stock_result(bool(last.get("ok")), bool(last.get("sent")), last.get("ts"),
                                    last.get("message") or "")
            self.errors["stock"] = not last.get("ok")

    # ---- plánovanie
    def _next_time(self, kind: str, failed: bool = False) -> datetime | None:
        settings = self.core.settings
        if kind == "stock_sync":
            if not settings["stock"]["enabled"]:
                return None
            minutes = int(settings["stock"]["interval_min"])
        else:
            if not settings["orders_auto"]["enabled"]:
                return None
            minutes = int(settings["orders_auto"]["interval_min"])
        if failed:
            minutes = min(minutes, 15)  # po chybe skúsiť skôr
        return datetime.now() + timedelta(minutes=minutes)

    def reschedule(self, initial: bool = False) -> None:
        settings = self.core.settings
        now = datetime.now()
        if settings["stock"]["enabled"]:
            interval = timedelta(minutes=int(settings["stock"]["interval_min"]))
            earliest = self.started_at + timedelta(minutes=2) if initial else now + timedelta(seconds=30)
            last = self.core.history.last_stock_run()
            due = datetime.fromisoformat(last["ts"]) + interval if last and last.get("ok") else earliest
            self.next_stock = max(earliest, due)
        else:
            self.next_stock = None
        if settings["orders_auto"]["enabled"]:
            interval = timedelta(minutes=int(settings["orders_auto"]["interval_min"]))
            self.next_orders = now + (timedelta(minutes=1) if initial else interval)
        else:
            self.next_orders = None
        self.update_labels()

    def tick(self) -> None:
        now = datetime.now()
        if not self.paused and not self.test_mode and not self._updating:  # v testovacom režime nič automaticky
            if self.next_stock and now >= self.next_stock and "stock_sync" not in self.runner.pending():
                self.next_stock = None
                self.submit("stock_sync")
            if self.next_orders and now >= self.next_orders and not self.runner.pending() & {
                    "orders_auto", "orders_fetch", "orders_import"}:
                self.next_orders = None
                self.submit("orders_auto")
        self.update_labels()

    def update_labels(self) -> None:
        now = datetime.now()
        settings = self.core.settings
        if self.test_mode:
            stock_text = "Testovací režim – automatické odosielanie zásob je pozastavené"
        elif self.paused:
            stock_text = "Automatika je pozastavená"
        elif not settings["stock"]["enabled"]:
            stock_text = "Automatické odosielanie zásob je vypnuté"
        elif self.next_stock:
            stock_text = f"Ďalšia synchronizácia o {human_delta(self.next_stock - now)} ({self.next_stock:%H:%M})"
        else:
            stock_text = "Synchronizácia prebieha…"
        if "stock_sync" not in self.runner.pending() and "stock_test" not in self.runner.pending():
            self.dashboard.s_next.setText(stock_text)
        if self.test_mode:
            orders_text = "Testovací režim – vyberte spôsob sťahovania"
        elif settings["orders_auto"]["enabled"]:
            orders_text = ("Automatický import je pozastavený" if self.paused else
                           f"Automaticky každých {settings['orders_auto']['interval_min']} min"
                           + (f" · ďalší o {human_delta(self.next_orders - now)}" if self.next_orders else ""))
        else:
            orders_text = "Sťahovanie objednávok je ručné"
        self.dashboard.o_auto.setText(orders_text)
        self.next_label.setText(stock_text + "   ")
        if self.test_mode:
            state = "🧪 Testovací režim\nautomatika pozastavená"
        else:
            state = "⏸ Automatika pozastavená" if self.paused else "● Automatika beží"
        self.side_state.setText(state + ("\n⚠ Posledná úloha skončila chybou" if any(self.errors.values()) else ""))
        self.tray.setToolTip(f"{APP_TITLE}\n{stock_text}")

    @property
    def test_mode(self) -> bool:
        return bool(self.core.settings["app"].get("test_mode"))

    def set_test_mode(self, on: bool) -> None:
        on = bool(on)
        if on != self.test_mode:
            if not on:
                stock = self.core.settings["stock"]
                stock_info = (f"každých {stock['interval_min']} min" if stock["enabled"]
                              else "vypnuté v Nastaveniach")
                answer = QMessageBox.question(
                    self, APP_NAME, "Vypnúť testovací režim?\n\n"
                    f"• Automatické odosielanie zásob: {stock_info}\n"
                    "• Objednávky sa budú sťahovať bežne – vložiť do POHODY a označiť na webe.")
                if answer != QMessageBox.StandardButton.Yes:
                    self._apply_mode_ui()
                    return
            data = self.core.snapshot()
            data["app"]["test_mode"] = on
            self.core.update_settings(data)
            log.info("Testovací režim %s.", "zapnutý" if on else "vypnutý")
            if not on:
                self.reschedule()
        self.settings_page.test_mode.setChecked(on)
        self._apply_mode_ui()

    def _apply_mode_ui(self) -> None:
        on = self.test_mode
        self.banner.setVisible(on)
        self.dashboard.order_actions.set_test_mode(on)
        self.orders_page.order_actions.set_test_mode(on)
        self.dashboard.btn_stock.setText("Odoslať stav zásob na web (test)" if on else "Synchronizovať zásoby teraz")
        self.pause_button.setEnabled(not on)
        self._rebuild_tray_menu()
        self.stock_page.refresh()
        self.update_tray_state()
        self.update_labels()

    def set_paused(self, paused: bool) -> None:
        if paused == self.paused:
            return
        self.paused = paused
        self.pause_action.blockSignals(True)
        self.pause_action.setChecked(paused)
        self.pause_action.blockSignals(False)
        self.pause_button.setText("▶  Obnoviť automatiku" if paused else "⏸  Pozastaviť automatiku")
        log.info("Automatické úlohy %s.", "pozastavené" if paused else "obnovené")
        if not paused:
            self.reschedule()
        self.update_tray_state()
        self.update_labels()

    def update_tray_state(self) -> None:
        if self.runner.busy():
            state = "busy"
        elif any(self.errors.values()):
            state = "error"
        elif self.test_mode:
            state = "test"
        elif self.paused:
            state = "paused"
        else:
            state = "idle"
        if getattr(self, "_tray_state", None) != state:
            self._tray_state = state
            self.tray.setIcon(app_icon(state))

    # ---- nastavenia
    def apply_settings(self, data: dict) -> None:
        old = self.core.snapshot()
        self.core.update_settings(data)
        if data["app"]["autostart"] != old["app"]["autostart"] or data["app"]["autostart"]:
            set_autostart(data["app"]["autostart"])
        log.info("Nastavenia uložené.")
        new = self.core.settings
        if old["app"].get("test_mode") != new["app"].get("test_mode"):
            log.info("Testovací režim %s.", "zapnutý" if new["app"].get("test_mode") else "vypnutý")
        if (old["stock"] != new["stock"] or old["orders_auto"] != new["orders_auto"]
                or old["app"].get("test_mode") != new["app"].get("test_mode")):
            self.reschedule()
        self.dashboard.refresh_status()
        self.refresh_pages()
        self._apply_mode_ui()


# =============================================================================
#  Jedna inštancia, selftest, štart
# =============================================================================

INSTANCE_KEY = f"{APP_NAME}-{os.environ.get('USERNAME', 'user')}"


def notify_running_instance() -> bool:
    socket = QLocalSocket()
    socket.connectToServer(INSTANCE_KEY)
    if not socket.waitForConnected(400):
        return False
    socket.write(b"show")
    socket.flush()
    socket.waitForBytesWritten(400)
    socket.disconnectFromServer()
    return True


def start_instance_server(window: MainWindow) -> QLocalServer:
    QLocalServer.removeServer(INSTANCE_KEY)
    server = QLocalServer(window)
    server.listen(INSTANCE_KEY)

    def on_connection():
        conn = server.nextPendingConnection()
        if conn:
            conn.readyRead.connect(conn.readAll)
            conn.disconnected.connect(conn.deleteLater)
        window.bring_to_front()

    server.newConnection.connect(on_connection)
    return server


# Vymyslená ukážková objednávka (selftest a testy) – žiadne skutočné osobné údaje.
SAMPLE_ORDER = {
    "id": 1001, "number": "OBJ-2026-1001", "date": "2026-01-15",
    "customer": {"company": "", "name": "Jana  Testovacia", "street": "Hlavná  1",
                 "city": "Bratislava ", "zip": "81101", "email": "jana@example.com", "phone": "0900000000"},
    "items": [
        {"name": "#10001 Testovacia položka s veľmi dlhým názvom, ktorý presahuje limit POHODY deväťdesiat znakov",
         "qty": 1, "unit": "ks", "unit_price": 116.18, "vat_rate": 23, "vat_amount": 26.7214, "code": "10001"},
        {"name": "Doprava DPD (Váha: 5.00kg)", "qty": 1, "unit": "ks", "unit_price": 4.055, "vat_amount": 0},
        {"name": "Poplatok za dobierku & <balné>", "qty": 1, "unit_price": 1.0},
    ],
    "payment": {"code": "cod", "method": "Dobierka", "string": "Dobierka"},
}


def run_selftest(report: Path | None) -> int:
    lines, ok = [], True

    def check(name: str, condition: bool) -> None:
        nonlocal ok
        ok &= bool(condition)
        lines.append(f"{'OK  ' if condition else 'FAIL'} {name}")

    settings = copy.deepcopy(DEFAULT_SETTINGS)
    order = normalize_order(SAMPLE_ORDER)
    order_xml = build_order_xml(order, settings)
    invoice_xml = build_invoice_xml(order, settings)
    stock_xml = build_stock_request_xml(settings)
    for name, text in (("objednávka", order_xml), ("faktúra", invoice_xml), ("zásoby", stock_xml)):
        try:
            ET.fromstring(text.encode("utf-8"))
            check(f"XML {name} je dobre formované", True)
        except ET.ParseError as exc:
            check(f"XML {name} je dobre formované ({exc})", False)
    longest = max(len(m) for m in re.findall(r"<ord:text>([^<]*)</ord:text>", order_xml))
    check("text položky ≤ 90 znakov", longest <= 90)
    check("escapovanie &", "&amp; &lt;balné&gt;" in order_xml)
    check("DPH zaokrúhlená na centy", "<typ:priceVAT>26.72</typ:priceVAT>" in invoice_xml)
    sample_response = ('<?xml version="1.0" encoding="Windows-1250"?><rsp:responsePack version="2.0" state="ok" '
                       f'xmlns:rsp="{NS["rsp"]}"><rsp:responsePackItem id="X" state="error" '
                       'note="violates maxLength"/></rsp:responsePack>').encode("cp1250")
    tmp = Path(os.environ.get("TEMP", ".")) / f"{APP_NAME}_selftest.xml"
    tmp.write_bytes(sample_response)
    try:
        parsed = parse_response(tmp)
        check("chyba položky sa rozpozná aj pri state=ok balíka", parsed.first() and not parsed.first().ok)
    finally:
        tmp.unlink(missing_ok=True)
    try:
        app = QApplication.instance() or QApplication([])
        check("ikona sa vykreslí", not app_icon().isNull())
    except Exception as exc:  # noqa: BLE001
        check(f"Qt ({exc})", False)
    has_local = DEFAULT_SETTINGS != GENERIC_DEFAULTS
    lines.append(f"INFO local_defaults.json: {'pribalené' if has_local else 'nie (všeobecné predvolené hodnoty)'}")
    lines.append("SELFTEST " + ("PASSED" if ok else "FAILED"))
    text = "\n".join(lines)
    if report:
        report.write_text(text, encoding="utf-8")
    elif sys.stdout:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(text.encode(encoding, errors="replace").decode(encoding, errors="replace"))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=APP_NAME, add_help=False)
    parser.add_argument("--tray", action="store_true", help="spustiť skryté v systémovej lište")
    parser.add_argument("--make-icon", metavar="ICO")
    parser.add_argument("--selftest", nargs="?", const="", metavar="REPORT")
    parser.add_argument("--updated", action="store_true", help="spustené po aktualizácii (uprace starú verziu)")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--write-version-info", metavar="TXT", help="metadáta .exe pre PyInstaller (build.bat)")
    args, _ = parser.parse_known_args(argv)

    if args.version:
        if sys.stdout:
            print(APP_VERSION)
        return 0
    if args.write_version_info:
        write_version_info(Path(args.write_version_info))
        return 0
    if args.selftest is not None:
        return run_selftest(Path(args.selftest) if args.selftest else None)
    if args.make_icon:
        app = QApplication([])  # noqa: F841 – QPixmap potrebuje QApplication
        write_ico(Path(args.make_icon))
        return 0

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
        except (AttributeError, OSError):
            pass

    app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setStyle("Fusion")
    app.setStyleSheet(build_stylesheet())
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)

    if notify_running_instance():
        return 0

    paths = Paths.default()
    paths.ensure()
    setup_file_logging(paths)
    bridge = LogBridge()
    log.addHandler(QtLogHandler(bridge))

    def excepthook(exc_type, exc, tb):
        log.error("Neošetrená chyba: %s", "".join(traceback.format_exception(exc_type, exc, tb)))

    sys.excepthook = excepthook

    core = AppCore(paths)
    core.cleanup_old_jobs()
    if core.exe is not None:  # PohodaSync.old.exe po aktualizácii (starý proces môže ešte chvíľu bežať)
        threading.Thread(target=cleanup_update_leftovers, args=(core.exe,), daemon=True).start()
    if core.settings["app"]["autostart"]:
        set_autostart(True)  # aktualizuje cestu, ak sa portable .exe presunul
    log.info("%s %s spustený. Dáta: %s", APP_NAME, APP_VERSION, paths.root)
    start_hidden = args.tray or bool(core.settings["app"]["start_minimized"])
    window = MainWindow(core, bridge, start_hidden)
    window.instance_server = start_instance_server(window)  # musí žiť počas behu
    if args.updated:
        window.after_update()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
