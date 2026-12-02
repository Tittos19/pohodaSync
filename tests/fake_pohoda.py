"""Falošná POHODA pre testy: správa sa ako `Pohoda.exe /XML user heslo config.ini`.

Načíta config.ini (Windows-1250), spracuje všetky XML v input_dir, každé overí
XSD schémou POHODY (ak je nainštalovaná) a do response_dir zapíše odpoveď
v štruktúre responsePack. Správanie sa riadi premennými prostredia:

FAKE_POHODA_STATE  – JSON súbor so stavom (existujúce objednávky, faktúry)
FAKE_POHODA_FAIL   – čísla objednávok oddelené čiarkou, ktorých FAKTÚRA zlyhá
FAKE_POHODA_RC     – návratový kód (napr. -6 = databáza nedostupná)
FAKE_POHODA_SKIP   – "1" = nevytvorí žiadne odpovede
FAKE_POHODA_INV_NORESP – čísla objednávok, ktorých FAKTÚRU POHODA vôbec nespracuje
                     (ani doklad, ani odpoveď) – ako keby skončila uprostred dávky
FAKE_POHODA_GLOBAL_ERROR + FAKE_POHODA_LOG_DIR – ako skutočná POHODA, keď nemôže spracovať nič
                     (napr. treba prevod účtovnej jednotky): žiadne odpovede, kód 0, chyba
                     v LOG_DIR/xml_err.xml a LOG_DIR/_BatchPh_tmp_<pid>.log
"""
import configparser
import json
import os
import sys
import time
from pathlib import Path

SCHEMA_DIR = Path(os.environ.get("POHODA_SCHEMA_DIR",
                                 r"C:\Program Files (x86)\STORMWARE\POHODA SK\InfoSK\Schema\version_2"))
RSP = "http://www.stormware.cz/schema/version_2/response.xsd"
RDC = "http://www.stormware.cz/schema/version_2/documentresponse.xsd"
LSTK = "http://www.stormware.cz/schema/version_2/list_stock.xsd"
STK = "http://www.stormware.cz/schema/version_2/stock.xsd"
TYP = "http://www.stormware.cz/schema/version_2/type.xsd"


def load_schema():
    try:
        from lxml import etree
        return etree.XMLSchema(etree.parse(str(SCHEMA_DIR / "data.xsd")))
    except Exception:  # noqa: BLE001
        return None


def esc(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("\n", "&#xA;"))


def pack(pack_id, item_state, body="", note=""):
    note_attr = f' note="{esc(note)}"' if note else ""
    return (f'<?xml version="1.0" encoding="Windows-1250"?>\n'
            f'<rsp:responsePack version="2.0" id="{pack_id}" state="ok" programVersion="14405.9 (18.11.2026)" '
            f'ico="12345678" xmlns:rsp="{RSP}" xmlns:rdc="{RDC}" xmlns:typ="{TYP}" '
            f'xmlns:lStk="{LSTK}" xmlns:stk="{STK}">\n'
            f'\t<rsp:responsePackItem version="2.0" id="{pack_id}" state="{item_state}"{note_attr}>{body}'
            f'</rsp:responsePackItem>\n</rsp:responsePack>\n')


def main():
    from lxml import etree

    ini_path = Path(sys.argv[4])
    cfg = configparser.ConfigParser()
    cfg.read_string(ini_path.read_bytes().decode("cp1250"))
    req, resp = Path(cfg["XML"]["input_dir"]), Path(cfg["XML"]["response_dir"])
    state_path = Path(os.environ.get("FAKE_POHODA_STATE", str(ini_path.with_suffix(".state.json"))))
    state = json.loads(state_path.read_text("utf-8")) if state_path.exists() else {"orders": [], "invoices": {}}
    fail = {x for x in os.environ.get("FAKE_POHODA_FAIL", "").split(",") if x}
    inv_noresp = {x for x in os.environ.get("FAKE_POHODA_INV_NORESP", "").split(",") if x}
    schema = load_schema()
    log = state.setdefault("calls", [])
    log.append({"user": sys.argv[2], "password": sys.argv[3], "database": cfg["XML"]["database"],
                "format_output": cfg["XML"].get("format_output"),
                "files": sorted(p.name for p in req.glob("*.xml"))})

    global_error = os.environ.get("FAKE_POHODA_GLOBAL_ERROR")
    if global_error:
        log_dir = Path(os.environ["FAKE_POHODA_LOG_DIR"])
        (log_dir / "xml_err.xml").write_bytes(
            (f'<?xml version="1.0" encoding="Windows-1250"?>\n<rsp:responsePack version="2.0" id="" state="error" '
             f'programVersion="14405.9 (18.11.2026)" note="{esc(global_error)}" xmlns:rsp="{RSP}">'
             f'</rsp:responsePack>').encode("cp1250"))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        (log_dir / f"_BatchPh_tmp_{os.getpid()}.log").write_bytes(
            (f"#_BatchPh_tmp_{os.getpid()}, {stamp}, , , test@PC, [], , 3 - Error\r\n{global_error}\r\n\r\n")
            .encode("cp1250"))
        return 0

    if os.environ.get("FAKE_POHODA_SKIP") != "1":
        for path in sorted(req.glob("*.xml")):
            doc = etree.parse(str(path))
            root = doc.getroot()
            pack_id = root.get("id")
            if schema is not None and not schema.validate(doc):
                note = "Nepodarila sa validácia dokumentu podľa schémy.\n" + str(schema.error_log.last_error)
                out = pack(pack_id, "error", note=note)
            elif root.find(".//{http://www.stormware.cz/schema/version_2/order.xsd}order") is not None:
                number = root.findtext(".//{http://www.stormware.cz/schema/version_2/type.xsd}numberRequested")
                if number in state["orders"]:
                    out = pack(pack_id, "error", note="Importovaný záznam už existuje.")
                else:
                    state["orders"].append(number)
                    out = pack(pack_id, "ok", f'<ord:orderResponse xmlns:ord="http://www.stormware.cz/schema/'
                                             f'version_2/order.xsd" version="2.0" state="ok"><rdc:producedDetails>'
                                             f'<rdc:id>{len(state["orders"])}</rdc:id></rdc:producedDetails>'
                                             f'</ord:orderResponse>')
            elif root.find(".//{http://www.stormware.cz/schema/version_2/invoice.xsd}invoice") is not None:
                number = root.findtext(".//{http://www.stormware.cz/schema/version_2/invoice.xsd}numberOrder")
                if number in inv_noresp:
                    continue
                if number in fail:
                    out = pack(pack_id, "error", note=f"Simulovaná chyba faktúry {number}")
                else:
                    count = sum(len(v) for v in state["invoices"].values()) + 1
                    inv_no = f"26{count:06d}"
                    state["invoices"].setdefault(number, []).append(inv_no)
                    out = pack(pack_id, "ok",
                               f'<inv:invoiceResponse xmlns:inv="http://www.stormware.cz/schema/version_2/'
                               f'invoice.xsd" version="2.0" state="ok"><rdc:importDetails><rdc:detail>'
                               f'<rdc:state>warning</rdc:state><rdc:errno>606</rdc:errno>'
                               f'<rdc:note>Upozornenie: test</rdc:note></rdc:detail></rdc:importDetails>'
                               f'<rdc:producedDetails><rdc:id>{count}</rdc:id><rdc:number>{inv_no}</rdc:number>'
                               f'</rdc:producedDetails></inv:invoiceResponse>')
            elif root.find(f".//{{{LSTK}}}listStockRequest") is not None:
                stocks = "".join(
                    f'<lStk:stock version="2.0"><stk:stockHeader><stk:id>{i}</stk:id><stk:code>{code}</stk:code>'
                    f'<stk:name>{esc(name)}</stk:name><stk:count>{cnt}</stk:count></stk:stockHeader></lStk:stock>'
                    for i, (code, name, cnt) in enumerate(
                        [("10001", "Testovacia položka – žltý kôň", 4), ("10002", "Náhradný diel č. 2", 0),
                         ("10003", "Príslušenstvo ľavé", 12)], start=1))
                out = pack(pack_id, "ok", f'<lStk:listStock version="2.0" dateTimeStamp="2026-12-01T10:00:00" '
                                          f'dateValidFrom="2026-12-01" state="ok">{stocks}</lStk:listStock>')
            else:
                out = pack(pack_id, "error", note="Neznámy typ požiadavky")
            (resp / path.name).write_bytes(out.encode("cp1250", errors="replace"))

    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    return int(os.environ.get("FAKE_POHODA_RC", "0"))


if __name__ == "__main__":
    sys.exit(main())
