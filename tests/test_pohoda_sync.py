"""Testy PohodaSync – bez živej POHODY a bez živého e-shopu.

Spustenie:  .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
import contextlib
import copy
import email
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from pathlib import Path
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["POHODASYNC_NO_LOCAL_DEFAULTS"] = "1"  # testy nesmú závisieť od lokálneho local_defaults.json
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import pohoda_sync as ps  # noqa: E402

SCHEMA_DIR = Path(os.environ.get("POHODA_SCHEMA_DIR",
                                 r"C:\Program Files (x86)\STORMWARE\POHODA SK\InfoSK\Schema\version_2"))
FIXTURES = HERE / "fixtures"  # anonymizované odpovede POHODY so skutočnou štruktúrou


def test_settings():
    """Predvolené nastavenia doplnené o vymyslené firemné údaje pre testy."""
    settings = copy.deepcopy(ps.DEFAULT_SETTINGS)
    settings["pohoda"].update(ico="12345678", database="12345678_2026.mdb")
    settings["eshop"]["orders_endpoint"] = "index.php?route=pohoda/orders/latest&token=TESTTOKEN"
    settings["update"].update(repo="vlastnik/repo", check_on_start=False)  # testy sa nepýtajú skutočného GitHubu
    return settings


try:
    from lxml import etree
    SCHEMA = etree.XMLSchema(etree.parse(str(SCHEMA_DIR / "data.xsd"))) if SCHEMA_DIR.exists() else None
except ImportError:  # pragma: no cover
    etree, SCHEMA = None, None


def second_order(order_id=1002, number="OBJ-2026-1002"):
    return {
        "id": order_id, "number": number, "date": "2025-12-04",
        "customer": {"company": "Firma & Syn s.r.o.", "name": "Ján Novák", "street": "Hlavná 1",
                     "city": "Nitra", "zip": "94901", "email": "jan@example.com", "phone": "+421900000000",
                     "ico": "12345678", "dic": "2021234567", "ic_dph": "SK2021234567"},
        "items": [{"name": "Udiareň \"Mini\" <test>", "qty": 2, "unit": "ks", "unit_price": "10,50",
                   "vat_rate": "19", "vat_amount": 1.995, "code": "A-1"}],
        "payment": {"code": "bank", "string": "Prevodom"},
    }


class FakeEshop:
    def __init__(self):
        self.orders = []
        self.callbacks = []
        self.stock_posts = []
        self.callback_status = 200
        self.orders_status = None
        self.stock_form_status = None  # napr. 413 – e-shop odmietne zásoby poslané ako formulár
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body=b"", ctype="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                query = parse_qs(urlparse(self.path).query)
                if "order_id" in query:
                    outer.callbacks.append((query["order_id"][0], query.get("success", [""])[0],
                                            query.get("token", [""])[0]))
                    self._send(outer.callback_status, b'{"ok":true}')
                elif outer.orders_status:
                    self._send(outer.orders_status, b'{"error":"x"}')
                elif not outer.orders:
                    self._send(404, b"[]")
                else:
                    self._send(200, json.dumps(outer.orders).encode("utf-8"))

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                ctype = self.headers.get("Content-Type", "")
                multipart = ctype.startswith("multipart/")
                if multipart:  # PHP ho číta rovnako ako formulár – $_POST['xml']
                    message = email.message_from_bytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + raw)
                    fields = {part.get_param("name", header="content-disposition"):
                              part.get_payload(decode=True).decode("utf-8") for part in message.get_payload()}
                    xml = fields.get("xml", "")
                else:
                    xml = parse_qs(raw.decode("utf-8")).get("xml", [""])[0]
                outer.stock_posts.append((dict(self.headers), xml, self.path))
                status = outer.stock_form_status if outer.stock_form_status and not multipart else 200
                self._send(status, b"OK", "text/plain")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class FakeGitHub:
    """Lokálny server namiesto api.github.com a github.com (release so súborom PohodaSync.exe)."""

    def __init__(self):
        self.release = None          # JSON pre /repos/vlastnik/repo/releases/latest, None = 404
        self.asset = b""             # obsah PohodaSync.exe na stiahnutie
        self.headers = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802
                outer.headers.append(dict(self.headers))
                if self.path == "/repos/vlastnik/repo/releases/latest" and outer.release is not None:
                    body, code = json.dumps(outer.release).encode("utf-8"), 200
                elif self.path == "/download/PohodaSync.exe":
                    body, code = outer.asset, 200
                else:
                    body, code = b'{"message":"Not Found"}', 404
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def publish(self, tag, asset, digest=True, size=None):
        self.asset = asset
        entry = {"name": "PohodaSync.exe", "size": len(asset) if size is None else size,
                 "browser_download_url": f"{self.url}/download/PohodaSync.exe"}
        if digest:
            entry["digest"] = "sha256:" + ps.hashlib.sha256(asset).hexdigest()
        self.release = {"tag_name": tag, "body": "Novinky", "html_url": f"{self.url}/release", "assets": [entry]}

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pohodasync_update_"))
        self.gh = FakeGitHub()
        patches = [mock.patch.object(ps, "GITHUB_API", self.gh.url),
                   mock.patch.object(ps, "UPDATE_DOWNLOAD_PREFIX", self.gh.url + "/")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.exe = self.tmp / "PohodaSync.exe"
        self.exe.write_bytes(b"MZ stara verzia")

    def tearDown(self):
        self.gh.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_version_comparison(self):
        self.assertEqual(ps.parse_version("v1.2.0"), (1, 2, 0, 0))
        self.assertEqual(ps.parse_version("1.2"), ps.parse_version("v1.2.0"))
        self.assertGreater(ps.parse_version("v1.10.0"), ps.parse_version("1.9.9"))
        self.assertEqual(ps.parse_version("v2.0.0-beta"), (2, 0, 0, 0))

    def test_check_for_update(self):
        settings = test_settings()
        self.assertIsNone(ps.check_for_update(settings))                    # žiadny release (404)
        self.gh.publish(f"v{ps.APP_VERSION}", b"MZ x")
        self.assertIsNone(ps.check_for_update(settings))                    # rovnaká verzia
        self.gh.publish("v9.1.0", b"MZ nova verzia")
        info = ps.check_for_update(settings)
        self.assertEqual((info.version, info.asset_size), ("9.1.0", 14))
        self.assertEqual(info.sha256, ps.hashlib.sha256(b"MZ nova verzia").hexdigest())
        self.assertTrue(self.gh.headers[-1]["User-Agent"].startswith("PohodaSync/"))
        self.gh.release["assets"] = []
        with self.assertRaises(ps.UpdateError):                              # release bez PohodaSync.exe
            ps.check_for_update(settings)

    def test_download_checks_size_digest_and_source(self):
        self.gh.publish("v9.1.0", b"MZ nova verzia")
        info = ps.check_for_update(test_settings())
        new = ps.download_update(info, self.exe)
        self.assertEqual((new.name, new.read_bytes()), ("PohodaSync.new.exe", b"MZ nova verzia"))
        new.unlink()

        bad = copy.copy(info)
        bad.sha256 = "0" * 64
        with self.assertRaises(ps.UpdateError) as ctx:
            ps.download_update(bad, self.exe)
        self.assertIn("SHA-256", str(ctx.exception))
        self.gh.publish("v9.1.0", b"<html>nie program</html>", digest=False)
        with self.assertRaises(ps.UpdateError):
            ps.download_update(ps.check_for_update(test_settings()), self.exe)
        bad.asset_url = "https://example.com/PohodaSync.exe"
        with self.assertRaises(ps.UpdateError):
            ps.download_update(bad, self.exe)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["PohodaSync.exe"])  # bez zvyškov

    def _fake_exe(self, passed):
        bat = self.tmp / "PohodaSync.new.bat"
        result = "SELFTEST PASSED" if passed else "SELFTEST FAILED"
        bat.write_text(f'@echo off\r\necho {result}> "%~2"\r\nexit /b {0 if passed else 1}\r\n', encoding="cp1250")
        return bat

    def test_new_version_must_pass_selftest(self):
        ps.verify_update_exe(self._fake_exe(passed=True))
        broken = self._fake_exe(passed=False)
        with self.assertRaises(ps.UpdateError):
            ps.verify_update_exe(broken)
        self.assertFalse(broken.exists())                                   # nepoužiteľná verzia sa zmaže

    def test_install_swaps_files_and_cleanup_removes_old(self):
        new, old = ps.update_paths(self.exe)
        new.write_bytes(b"MZ nova verzia")
        ps.install_update(new, self.exe)
        self.assertEqual(self.exe.read_bytes(), b"MZ nova verzia")
        self.assertEqual(old.read_bytes(), b"MZ stara verzia")
        self.assertFalse(new.exists())
        ps.cleanup_update_leftovers(self.exe, wait_s=1)
        self.assertFalse(old.exists())

    def test_child_env_drops_variables_of_this_bundle(self):
        bundle = r"C:\Temp\_MEI12345"
        env = {"QT_PLUGIN_PATH": bundle + r"\PySide6\plugins", "_PYI_ARCHIVE_FILE": "x.exe",
               "PATH": bundle + r";C:\Windows", "INE": "ostane"}
        with mock.patch.object(sys, "_MEIPASS", bundle, create=True), mock.patch.dict(os.environ, env):
            child = ps.child_env()
        self.assertNotIn("QT_PLUGIN_PATH", child)
        self.assertNotIn("_PYI_ARCHIVE_FILE", child)
        self.assertEqual(child["PATH"], r"C:\Windows")
        self.assertEqual((child["INE"], child["PYINSTALLER_RESET_ENVIRONMENT"]), ("ostane", "1"))

    def test_version_info_follows_app_version(self):
        target = self.tmp / "version_info.txt"
        ps.write_version_info(target)
        nums = ", ".join(str(n) for n in ps.parse_version(ps.APP_VERSION))
        for text in (target.read_text("utf-8"), (HERE.parent / "version_info.txt").read_text("utf-8")):
            self.assertIn(f"filevers=({nums})", text)
            self.assertIn(f"StringStruct('ProductVersion', '{ps.APP_VERSION}')", text)

    def test_update_only_in_built_exe(self):
        tmp = Path(tempfile.mkdtemp())
        core = ps.AppCore(ps.Paths(tmp / "data"))
        try:
            core.exe = None                                                  # beh zo zdrojového .py
            with self.assertRaises(ps.UpdateError):
                core.execute("update_download", None)
        finally:
            core.history._db.close()
            shutil.rmtree(tmp, ignore_errors=True)


class Env:
    """Dočasné prostredie: falošná POHODA (.bat → fake_pohoda.py) + falošný e-shop."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pohodasync_test_"))
        self.eshop = FakeEshop()
        bat = self.tmp / "Pohoda.bat"
        bat.write_text(f'@echo off\r\n"{sys.executable}" "{HERE / "fake_pohoda.py"}" %*\r\nexit /b %ERRORLEVEL%\r\n',
                       encoding="cp1250")
        self.state_file = self.tmp / "pohoda_state.json"
        self._clear_fake_pohoda_vars()
        os.environ["FAKE_POHODA_STATE"] = str(self.state_file)
        # falošná POHODA zapisuje odpovede pred skončením – na chýbajúce netreba čakať 30 s
        self._wait_patch = mock.patch.object(ps.PohodaRunner, "RESPONSE_WAIT_S", 0.3)
        self._wait_patch.start()
        # priečinky POHODY (Data, Log) hľadať len v dočasnom priečinku, nie v skutočnom C:\ProgramData
        self._env_patch = mock.patch.dict(os.environ, {"PROGRAMDATA": str(self.tmp / "ProgramData")})
        self._env_patch.start()
        settings = test_settings()
        settings["pohoda"]["exe"] = str(bat)
        settings["pohoda"]["password"] = "tajne heslo"
        settings["eshop"]["base_url"] = f"http://127.0.0.1:{self.eshop.port}"
        settings["stock"]["url"] = f"http://127.0.0.1:{self.eshop.port}/zasoby.php"
        self.paths = ps.Paths(self.tmp / "data")
        self.core = ps.AppCore(self.paths)
        self.core.update_settings(settings)

    @property
    def pohoda_state(self):
        return json.loads(self.state_file.read_text("utf-8")) if self.state_file.exists() else {}

    @staticmethod
    def _clear_fake_pohoda_vars():
        for var in [v for v in os.environ if v.startswith("FAKE_POHODA_")]:
            os.environ.pop(var, None)

    def close(self):
        self._wait_patch.stop()
        self._env_patch.stop()
        self._clear_fake_pohoda_vars()  # ani po neúspešnom teste nesmú ovplyvniť ďalšie
        self.eshop.stop()
        self.core.history._db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


@unittest.skipIf(SCHEMA is None, "XSD schémy POHODY alebo lxml nie sú k dispozícii")
class SchemaTests(unittest.TestCase):
    def assert_valid(self, xml_text, label):
        doc = etree.fromstring(xml_text.encode("utf-8"))
        ok = SCHEMA.validate(etree.ElementTree(doc))
        self.assertTrue(ok, f"{label}: {SCHEMA.error_log}")

    def test_generated_documents_match_installed_pohoda_schema(self):
        settings = test_settings()
        for raw in (ps.SAMPLE_ORDER, second_order()):
            order = ps.normalize_order(raw)
            self.assert_valid(ps.build_order_xml(order, settings), f"objednávka {order.number}")
            self.assert_valid(ps.build_invoice_xml(order, settings), f"faktúra {order.number}")
        self.assert_valid(ps.build_stock_request_xml(settings), "export zásob")
        settings["stock"]["only_internet"] = True
        internet = ps.build_stock_request_xml(settings)
        self.assertIn("<ftr:internet>true</ftr:internet>", internet)
        self.assert_valid(internet, "export zásob – len Internet")

    def test_overlong_customer_fields_are_clipped_to_schema_limits(self):
        raw = second_order()
        raw["customer"].update(name="X" * 200, city="Y" * 100, street="Z" * 100, zip="1" * 30,
                               phone="9" * 60, email="e" * 150, company="C" * 400)
        raw["items"][0]["unit"] = "balenie po 12 kusov"
        order = ps.normalize_order(raw)
        self.assert_valid(ps.build_order_xml(order, test_settings()), "orezaná objednávka")
        self.assert_valid(ps.build_invoice_xml(order, test_settings()), "orezaná faktúra")

    def test_validator_rejects_the_old_failing_invoice(self):
        """Kontrola testu: faktúra v tvare pôvodného skriptu (text > 90 znakov) schémou neprejde."""
        self.assertFalse(SCHEMA.validate(etree.parse(str(FIXTURES / "faktura_povodny_tvar_dlhy_text.xml"))))


class DefaultsTests(unittest.TestCase):
    def test_safe_defaults_and_branding(self):
        self.assertFalse(ps.DEFAULT_SETTINGS["stock"]["enabled"])      # zásoby sa samé neposielajú
        self.assertTrue(ps.DEFAULT_SETTINGS["app"]["test_mode"])
        self.assertEqual(ps.APP_TITLE, "PohodaSync by Titto")
        self.assertEqual(set(ps.ORDER_MODES), {"preview", "import_nomark", "import"})

    def test_generic_defaults_contain_no_company_data(self):
        generic = ps.GENERIC_DEFAULTS
        self.assertEqual(generic["pohoda"]["ico"], "")
        self.assertEqual(generic["pohoda"]["database"], "")
        self.assertEqual(generic["eshop"]["base_url"], "")
        self.assertTrue(generic["eshop"]["orders_endpoint"].endswith("token="))
        self.assertEqual(generic["stock"]["url"], "")

    def test_local_defaults_file_is_merged_and_comments_dropped(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / ps.LOCAL_DEFAULTS_FILE).write_text(json.dumps(
                {"_info": "komentár", "pohoda": {"ico": "87654321"}, "eshop": {"base_url": "https://x.example"}}),
                encoding="utf-8")
            with mock.patch.dict(os.environ, {"POHODASYNC_NO_LOCAL_DEFAULTS": ""}), \
                    mock.patch.object(ps, "app_dir", return_value=tmp):
                merged = ps.load_default_settings()
            self.assertEqual(merged["pohoda"]["ico"], "87654321")
            self.assertEqual(merged["pohoda"]["user"], "Admin")          # zvyšok zo všeobecných hodnôt
            self.assertEqual(merged["eshop"]["base_url"], "https://x.example")
            self.assertNotIn("_info", merged)
        finally:
            shutil.rmtree(tmp)


class PohodaDirsTests(unittest.TestCase):
    """Kde má Pohoda.exe dáta a logy – podľa PhDir.ini vedľa neho."""

    PHDIR = '[Dirs]\r\n; komentár\r\nAll={all}\r\nData={data}\r\nBackup=\r\nLog={log}\r\n'

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patch = mock.patch.dict(os.environ, {"PROGRAMDATA": str(self.tmp / "ProgramData")})
        patch.start()
        self.addCleanup(patch.stop)

    def install(self, folder, all_="", data="", log=""):
        exe = self.tmp / folder / "Pohoda.exe"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"MZ")
        (exe.parent / "PhDir.ini").write_bytes(self.PHDIR.format(all=all_, data=data, log=log).encode("cp1250"))
        return exe

    def test_empty_all_means_program_folder(self):
        """2. PC: C:\\PohodaSK\\Pohoda.exe, dáta v C:\\PohodaSK\\Data, logy v C:\\PohodaSK\\Log."""
        exe = self.install("PohodaSK")
        (exe.parent / "Data").mkdir()
        (exe.parent / "Data" / "12345678_2025.mdb").write_bytes(b"")
        (exe.parent / "Log").mkdir()
        self.assertEqual(ps.detect_databases(exe), ["12345678_2025.mdb"])
        self.assertEqual(ps.pohoda_log_dirs(exe), [exe.parent / "Log"])

    def test_explicit_and_relative_paths(self):
        exe = self.install("Program", all_=f'"{self.tmp / "Spolocne"}\\"', log="Logy")
        (self.tmp / "Spolocne" / "Data").mkdir(parents=True)
        (self.tmp / "Spolocne" / "Data" / "12345678_2026.mdb").write_bytes(b"")
        (exe.parent / "Logy").mkdir()
        self.assertEqual(ps.detect_databases(exe), ["12345678_2026.mdb"])
        self.assertEqual(ps.pohoda_log_dirs(exe), [exe.parent / "Logy"])     # Log= relatívne k programu

    def test_data_of_another_installation_do_not_count(self):
        """2. PC: Pohoda.exe v Program Files ukazuje do ProgramData – databáza druhej inštalácie tam nie je."""
        other = self.tmp / "ProgramData" / "STORMWARE" / "POHODA SK"
        (other / "Data").mkdir(parents=True)
        exe = self.install("ProgramFiles", all_=f'"{other}\\"')
        side = self.install("PohodaSK")
        (side.parent / "Data").mkdir()
        (side.parent / "Data" / "12345678_2025.mdb").write_bytes(b"")
        self.assertEqual(ps.detect_databases(exe), [])
        self.assertEqual(ps.detect_databases(side), ["12345678_2025.mdb"])

    def test_without_phdir_falls_back_to_program_data(self):
        exe = self.tmp / "Iny" / "Pohoda.exe"
        exe.parent.mkdir()
        default = self.tmp / "ProgramData" / "STORMWARE" / "POHODA SK" / "Data"
        default.mkdir(parents=True)
        (default / "12345678_2024.mdb").write_bytes(b"")
        (default / "pohodasys.mdb").write_bytes(b"")                             # systémová – nie je jednotka
        self.assertEqual(ps.detect_databases(exe), ["12345678_2024.mdb"])


class XmlContentTests(unittest.TestCase):
    def test_values_and_mapping(self):
        order = ps.normalize_order(second_order())
        xml = ps.build_invoice_xml(order, test_settings())
        self.assertIn("<inv:rateVAT>low</inv:rateVAT>", xml)          # "19" ako text → low
        self.assertIn("<typ:unitPrice>10.5</typ:unitPrice>", xml)      # "10,50" → 10.5
        self.assertIn("<typ:priceVAT>2</typ:priceVAT>", xml)           # 1.995 → 2.00
        self.assertIn("<typ:ids>Prevodom</typ:ids>", xml)
        self.assertIn("<typ:icDph>SK2021234567</typ:icDph>", xml)
        self.assertIn("Firma &amp; Syn s.r.o.", xml)
        self.assertIn("Udiareň &quot;Mini&quot; &lt;test&gt;", xml)
        sample = ps.build_order_xml(ps.normalize_order(ps.SAMPLE_ORDER), test_settings())
        self.assertIn("<typ:name>Jana Testovacia</typ:name>", sample)  # dvojitá medzera odstránená
        self.assertEqual(ps.normalize_order(second_order()).total_net, ps.Decimal("21.00"))


class ResponseTests(unittest.TestCase):
    def test_pohoda_error_responses(self):
        result = ps.parse_response(FIXTURES / "odpoved_objednavka_maxlength.xml")
        self.assertEqual(result.pack_state, "ok")      # práve toto pôvodný skript mylne považoval za úspech
        self.assertFalse(result.first().ok)
        self.assertIn("maxLength", result.first().message)
        self.assertIn("deväťdesiat", result.first().message)  # Windows-1250 sa dekóduje správne
        fa = ps.parse_response(FIXTURES / "odpoved_faktura_zly_prvok.xml")
        self.assertFalse(fa.first().ok)
        self.assertIn("numberRequested", fa.first().message)

    def test_exists_detection(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            path = tmp / "r.xml"
            path.write_bytes(('<?xml version="1.0" encoding="Windows-1250"?><rsp:responsePack state="ok" '
                              f'xmlns:rsp="{ps.NS["rsp"]}"><rsp:responsePackItem id="A" state="error" '
                              'note="Importovaný záznam už existuje."/></rsp:responsePack>').encode("cp1250"))
            item = ps.parse_response(path).first()
            self.assertFalse(item.ok)
            self.assertTrue(item.exists)
        finally:
            shutil.rmtree(tmp)


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.close)

    @contextlib.contextmanager
    def expect_log(self, fragment):
        """Zámerne vyvolané varovanie/chyba: overí ho a nepustí ho do výstupu testov.

        Neočakávané varovania ostávajú viditeľné (logging.lastResort ich vypíše na stderr).
        """
        with self.assertLogs(ps.log, "WARNING") as logs:
            yield
        self.assertIn(fragment, "\n".join(logs.output))

    def test_import_then_rerun_does_not_duplicate_invoices(self):
        env = self.env
        env.eshop.orders = [ps.SAMPLE_ORDER, second_order()]
        summary = env.core.execute("orders_auto")
        self.assertEqual((summary.fetched, summary.invoiced, summary.failed), (2, 2, 0), summary.errors)
        self.assertEqual(sorted(c[0] for c in env.eshop.callbacks), ["1001", "1002"])
        self.assertTrue(all(c[1] == "true" and c[2] == "TESTTOKEN" for c in env.eshop.callbacks))
        calls = env.pohoda_state["calls"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["files"], ["OBJ-2026-1001.xml", "OBJ-2026-1002.xml"])
        self.assertEqual(calls[1]["files"], ["FA-OBJ-2026-1001.xml", "FA-OBJ-2026-1002.xml"])  # bez OBJ
        self.assertEqual(calls[0]["password"], "tajne heslo")
        self.assertEqual(calls[0]["database"], "12345678_2026.mdb")
        self.assertEqual(calls[0]["format_output"], "1")      # odpovede k dokladom ostávajú čitateľné
        row = env.core.history.get_order("1001")
        self.assertEqual(row["status"], ps.STATUS_DONE)
        self.assertEqual(row["invoice_number"], "26000001")
        self.assertEqual(list(env.paths.jobs.iterdir()), [])  # úspech → pracovné súbory zmazané

        # e-shop vráti tie isté objednávky znova → žiadna nová faktúra, iba potvrdenie
        env.eshop.callbacks.clear()
        summary = env.core.execute("orders_auto")
        self.assertEqual((summary.invoiced, summary.confirmed_only), (0, 2))
        self.assertEqual(len(env.eshop.callbacks), 2)
        self.assertEqual({k: len(v) for k, v in env.pohoda_state["invoices"].items()},
                         {"OBJ-2026-1001": 1, "OBJ-2026-1002": 1})

    def test_import_without_marking_on_web(self):
        env = self.env
        orders = [ps.SAMPLE_ORDER, second_order()]
        nomark = {"orders": orders, "confirm": False, "reimport": False}
        summary = env.core.execute("orders_import", nomark)
        self.assertEqual((summary.invoiced, summary.not_marked, summary.failed), (2, 2, 0), summary.errors)
        self.assertEqual(env.eshop.callbacks, [])                       # web sa neoznačil
        self.assertEqual(env.core.history.get_order("1001")["status"], ps.STATUS_NOT_MARKED)

        # opakovane bez označenia → už majú faktúru, preskočí sa (žiadna nová faktúra)
        summary = env.core.execute("orders_import", nomark)
        self.assertEqual((summary.invoiced, summary.skipped), (0, 2))
        self.assertEqual(env.eshop.callbacks, [])

        # test: vložiť znova aj s existujúcou faktúrou → objednávka „už existuje“, vznikne ďalšia faktúra
        with self.expect_log("na požiadanie vytváram ďalšiu"):
            summary = env.core.execute("orders_import", {"orders": [ps.SAMPLE_ORDER], "confirm": False,
                                                         "reimport": True})
        self.assertEqual((summary.invoiced, summary.failed), (1, 0), summary.errors)
        self.assertEqual(len(env.pohoda_state["invoices"]["OBJ-2026-1001"]), 2)

        # bežný postup (vložiť a označiť) → nová faktúra sa nevytvorí, iba sa označí na webe
        summary = env.core.execute("orders_import", {"orders": orders, "confirm": True})
        self.assertEqual((summary.invoiced, summary.confirmed_only), (0, 2))
        self.assertEqual(sorted(c[0] for c in env.eshop.callbacks), ["1001", "1002"])
        self.assertEqual(env.core.history.get_order("1002")["status"], ps.STATUS_DONE)

    def test_fetch_returns_mode(self):
        self.env.eshop.orders = [ps.SAMPLE_ORDER]
        result = self.env.core.execute("orders_fetch", "preview")
        self.assertEqual(result["mode"], "preview")
        self.assertEqual(len(result["orders"]), 1)
        self.assertEqual(self.env.eshop.callbacks, [])
        self.assertFalse(self.env.state_file.exists())                # POHODA sa vôbec nespustila

    def test_duplicate_order_in_one_batch_is_processed_once(self):
        env = self.env
        env.eshop.orders = [ps.SAMPLE_ORDER, ps.SAMPLE_ORDER]
        with self.expect_log("je v dávke viackrát"):
            summary = env.core.execute("orders_auto")
        self.assertEqual((summary.fetched, summary.invoiced), (1, 1))
        self.assertEqual(len(env.pohoda_state["invoices"]["OBJ-2026-1001"]), 1)

    def test_invoice_failure_is_isolated_per_order(self):
        env = self.env
        os.environ["FAKE_POHODA_FAIL"] = "OBJ-2026-1002"
        env.eshop.orders = [ps.SAMPLE_ORDER, second_order()]
        with self.expect_log("Faktúra OBJ-2026-1002 zlyhala"):
            summary = env.core.execute("orders_auto")
        self.assertEqual((summary.invoiced, summary.failed), (1, 1))
        self.assertEqual([c[0] for c in env.eshop.callbacks], ["1001"])   # úspešná potvrdená aj tak
        self.assertEqual(env.core.history.get_order("1002")["status"], ps.STATUS_ERROR)
        error_files = sorted(p.name for p in env.paths.errors.rglob("*.xml"))
        self.assertEqual(error_files, ["FA-OBJ-2026-1002.odpoved.xml", "FA-OBJ-2026-1002.poziadavka.xml"])

        # oprava a nový pokus: objednávka už existuje → vytvorí sa iba faktúra
        os.environ.pop("FAKE_POHODA_FAIL")
        env.eshop.orders = [second_order()]
        summary = env.core.execute("orders_auto")
        self.assertEqual((summary.invoiced, summary.failed), (1, 0), summary.errors)
        self.assertEqual(env.core.history.get_order("1002")["status"], ps.STATUS_DONE)

    def test_callback_failure_is_retried_without_new_invoice(self):
        env = self.env
        env.eshop.callback_status = 500
        env.eshop.orders = [ps.SAMPLE_ORDER]
        with self.expect_log("HTTP 500"):
            summary = env.core.execute("orders_auto")
        self.assertEqual((summary.invoiced, summary.unconfirmed), (1, 1))
        self.assertEqual(env.core.history.get_order("1001")["status"], ps.STATUS_UNCONFIRMED)
        env.eshop.callback_status = 200
        summary = env.core.execute("orders_auto")
        self.assertEqual((summary.invoiced, summary.confirmed_only, summary.unconfirmed), (0, 1, 0))
        self.assertEqual(env.core.history.get_order("1001")["status"], ps.STATUS_DONE)
        self.assertEqual(len(env.pohoda_state["invoices"]["OBJ-2026-1001"]), 1)

    def test_database_locked_error(self):
        env = self.env
        os.environ["FAKE_POHODA_RC"] = "-6"
        os.environ["FAKE_POHODA_SKIP"] = "1"
        env.eshop.orders = [ps.SAMPLE_ORDER]
        with self.expect_log("kódom -6"):
            summary = env.core.execute("orders_auto")
        self.assertEqual(summary.failed, 1)
        self.assertIn("kódom -6", summary.errors[0])
        self.assertIn("zatvorte ju", summary.errors[0])
        self.assertEqual(env.eshop.callbacks, [])

    def test_partial_pohoda_failure_keeps_invoices_it_created(self):
        """POHODA skončí chybou, no časť faktúr už vytvorila → tie sa nesmú pri ďalšom behu zopakovať."""
        env = self.env
        os.environ["FAKE_POHODA_RC"] = "1"
        os.environ["FAKE_POHODA_INV_NORESP"] = "OBJ-2026-1002"
        env.eshop.orders = [ps.SAMPLE_ORDER, second_order()]
        with self.expect_log("stihla vytvoriť 1 z 2 odpovedí"):
            summary = env.core.execute("orders_auto")
        self.assertEqual((summary.invoiced, summary.failed), (1, 1), summary.errors)
        self.assertIn("OBJ-2026-1002", summary.errors[0])
        self.assertIn("kódom 1", summary.errors[0])
        self.assertEqual([c[0] for c in env.eshop.callbacks], ["1001"])
        self.assertEqual(env.core.history.get_order("1001")["status"], ps.STATUS_DONE)
        self.assertEqual(env.core.history.get_order("1002")["status"], ps.STATUS_ERROR)

        # ďalší beh: 1001 sa iba potvrdí, faktúra vznikne len pre 1002
        for var in ("FAKE_POHODA_RC", "FAKE_POHODA_INV_NORESP"):
            os.environ.pop(var)
        summary = env.core.execute("orders_auto")
        self.assertEqual((summary.invoiced, summary.confirmed_only, summary.failed), (1, 1, 0), summary.errors)
        self.assertEqual({k: len(v) for k, v in env.pohoda_state["invoices"].items()},
                         {"OBJ-2026-1001": 1, "OBJ-2026-1002": 1})

    def test_eshop_token_is_not_leaked_in_errors(self):
        env = self.env
        error = ps.requests.ConnectionError(
            "HTTPConnectionPool(host='127.0.0.1', port=1): Max retries exceeded with url: "
            "/index.php?route=pohoda/orders/latest&token=TESTTOKEN (Caused by NewConnectionError)")
        with mock.patch.object(ps.requests.Session, "get", side_effect=error), \
                self.assertLogs(ps.log, "WARNING") as logs:
            with self.assertRaises(ps.EshopError) as ctx:
                env.core.execute("orders_fetch")
            self.assertFalse(ps.EshopClient(env.core.settings).confirm_order("1001"))
        self.assertNotIn("TESTTOKEN", str(ctx.exception))
        self.assertIn("token=***", str(ctx.exception))
        self.assertNotIn("TESTTOKEN", "\n".join(logs.output))

    def test_pohoda_error_from_its_log_folder_is_shown(self):
        """2. PC: POHODA skončila s kódom 0 bez odpovede, dôvod zapísala do ProgramData\\…\\Log."""
        env = self.env
        log_dir = env.tmp / "ProgramData" / "STORMWARE" / "POHODA SK" / "Log"
        (log_dir.parent / "Data").mkdir(parents=True)
        log_dir.mkdir()
        (log_dir / "_BatchPh_tmp_1.log").write_bytes(    # stará chyba – nesmie sa ukázať
            "#_BatchPh_tmp_1, 2024-12-23 15:07:10, , , x@PC, [], , 3 - Error\r\nPlatnosť skončila 2024\r\n"
            .encode("cp1250"))
        os.environ["FAKE_POHODA_LOG_DIR"] = str(log_dir)
        os.environ["FAKE_POHODA_GLOBAL_ERROR"] = "K spracovaniu je potrebné najskôr vykonať prevod účtovnej jednotky."

        with self.assertRaises(ps.PohodaError) as ctx:  # v aplikácii ho zaloguje a zobrazí JobRunner
            env.core.execute("stock_test")
        message = str(ctx.exception)
        self.assertIn("POHODA požiadavky nespracovala: K spracovaniu je potrebné najskôr vykonať prevod", message)
        self.assertIn("Otvorte túto účtovnú jednotku v POHODE", message)          # rada, čo s tým
        self.assertNotIn("2024", message)
        self.assertEqual(message.count("prevod účtovnej jednotky."), 1)          # xml_err aj .log → raz

        env.eshop.orders = [ps.SAMPLE_ORDER]
        with self.expect_log("prevod účtovnej jednotky"):
            summary = env.core.execute("orders_auto")
        self.assertEqual(summary.failed, 1)
        self.assertIn("prevod účtovnej jednotky", summary.errors[0])
        self.assertEqual(env.eshop.callbacks, [])

    def test_path_with_diacritics_is_reported(self):
        """Na inom PC bol program v „C:\\PohodaSK\\Nový priečinok“ – POHODA skončila s kódom 0 bez odpovede."""
        self.assertEqual(ps.path_warning(Path(r"C:\PohodaSync\PohodaSync_data")), "")
        self.assertEqual(ps.path_diacritics(Path(r"C:\PohodaSK\Nový priečinok")), "ýč")
        paths = ps.Paths(self.env.tmp / "Nový priečinok" / "PohodaSync_data")
        with self.expect_log("obsahuje diakritiku (ýč)"):
            core = ps.AppCore(paths)
        self.addCleanup(core.history._db.close)
        core.update_settings(self.env.core.snapshot())
        os.environ["FAKE_POHODA_SKIP"] = "1"                          # POHODA nič nezapíše, skončí s kódom 0
        with self.expect_log("diakritiku"), self.assertRaises(ps.PohodaError) as ctx:
            core.execute("stock_test")
        self.assertIn("Možná príčina: cesta k dátam programu obsahuje diakritiku", str(ctx.exception))
        self.assertIn(r"C:\PohodaSync", str(ctx.exception))

    def test_stock_sync_sends_pohoda_export(self):
        env = self.env
        result = env.core.execute("stock_sync")
        self.assertTrue(result.ok)
        self.assertEqual(result.items, 3)
        headers, xml_text, path = env.eshop.stock_posts[0]
        self.assertEqual(path, "/zasoby.php")
        self.assertIn("Chrome/58", headers["User-Agent"])
        self.assertIn("<stk:code>10001</stk:code>", xml_text)
        self.assertIn("Testovacia položka – žltý kôň", xml_text)          # diakritika prežila
        self.assertTrue(env.paths.last_stock_export.exists())
        self.assertEqual(env.core.history.last_stock_run()["items"], 3)
        # bez formátovania ako pôvodný program – formátovaný export e-shop pre veľkosť neprijal
        self.assertEqual(env.pohoda_state["calls"][-1]["format_output"], "0")

    def test_stock_upload_falls_back_to_multipart(self):
        """2. PC: e-shop prestal prijímať veľký formulár – druhý pokus ide ako menší multipart."""
        env = self.env
        env.eshop.stock_form_status = 413
        with self.expect_log("Skúšam menší formát multipart"):
            result = env.core.execute("stock_sync")
        self.assertTrue(result.ok)
        (form_headers, _, _), (multi_headers, xml, _) = env.eshop.stock_posts
        self.assertIn("x-www-form-urlencoded", form_headers["Content-Type"])
        self.assertIn("multipart/form-data", multi_headers["Content-Type"])
        self.assertIn("Chrome/58", multi_headers["User-Agent"])                  # hlavičky ako pôvodne
        self.assertIn("Testovacia položka – žltý kôň", xml)                       # obsah bez zmeny

        env.eshop.stock_posts.clear()
        env.eshop.stock_form_status = None
        real_post = ps.requests.post
        calls = []

        def interrupted_first(*args, **kwargs):  # presne chyba z 2. PC
            calls.append(kwargs.get("files") is not None)
            if len(calls) == 1:
                raise ps.requests.ConnectionError(
                    "('Connection aborted.', TimeoutError('The write operation timed out'))")
            return real_post(*args, **kwargs)

        with mock.patch.object(ps.requests, "post", side_effect=interrupted_first), \
                self.expect_log("write operation timed out"):
            self.assertTrue(env.core.execute("stock_sync").ok)
        self.assertEqual(calls, [False, True])
        self.assertEqual(len(env.eshop.stock_posts), 1)

    def test_stock_request_options(self):
        env = self.env
        settings = env.core.snapshot()
        settings["stock"]["only_internet"] = True
        env.core.update_settings(settings)
        env.core.execute("stock_test")
        self.assertEqual(env.pohoda_state["calls"][-1]["files"], ["zasoby.xml"])

        custom = env.tmp / "povodna_zasoby.xml"                                   # ako zasoby.xml starého programu
        custom.write_bytes(ps.build_stock_request_xml(test_settings()).replace("UTF-8", "Windows-1250")
                           .replace("Export zásob pre e-shop", "Pôvodná požiadavka").encode("cp1250"))
        settings["stock"]["request_file"] = str(custom)
        env.core.update_settings(settings)
        with self.assertLogs(ps.log, "INFO") as logs:
            result = env.core.execute("stock_test")
        self.assertEqual(result.items, 3)
        self.assertIn("vlastná požiadavka", "\n".join(logs.output))
        self.assertFalse(env.paths.jobs.exists() and any(env.paths.jobs.iterdir()))

        settings["stock"]["request_file"] = str(env.tmp / "neexistuje.xml")
        env.core.update_settings(settings)
        with self.assertRaises(ps.PohodaError) as ctx:
            env.core.execute("stock_test")
        self.assertIn("Vlastnú požiadavku", str(ctx.exception))

    def test_wrong_pohoda_installation_is_detected(self):
        """2. PC: vybraný Pohoda.exe z Program Files, ostrá POHODA s dátami je v C:\\PohodaSK."""
        env = self.env
        unused = env.tmp / "ProgramData" / "STORMWARE" / "POHODA SK"
        (unused / "Data").mkdir(parents=True)
        (env.tmp / "PhDir.ini").write_bytes(f'[Dirs]\r\nAll="{unused}\\"\r\n'.encode("cp1250"))  # vedľa Pohoda.bat
        drive = env.tmp / "disk"
        real = drive / "PohodaSK" / "Pohoda.exe"
        (real.parent / "Data").mkdir(parents=True)
        real.write_bytes(b"MZ")
        (real.parent / "PhDir.ini").write_bytes(b"[Dirs]\r\nAll=\r\n")
        (real.parent / "Data" / "12345678_2026.mdb").write_bytes(b"")
        os.environ["FAKE_POHODA_SKIP"] = "1"                                      # POHODA nespraví nič, kód 0
        with mock.patch.dict(os.environ, {"SystemDrive": str(drive), "ProgramFiles": str(env.tmp / "pf"),
                                          "ProgramFiles(x86)": str(env.tmp / "pf86")}):
            self.assertEqual(ps.find_pohoda_installations(), [real])
            with self.assertRaises(ps.PohodaError) as ctx:
                env.core.execute("stock_test")
        message = str(ctx.exception)
        self.assertIn("Databáza 12345678_2026.mdb sa nenašla v dátach tohto Pohoda.exe", message)
        self.assertIn(f"Databáza je v inštalácii {real}", message)

    def test_stock_test_mode_does_not_upload(self):
        env = self.env
        result = env.core.execute("stock_test")
        self.assertEqual((result.ok, result.sent, result.items), (True, False, 3))
        self.assertEqual(env.eshop.stock_posts, [])

    def test_eshop_statuses(self):
        env = self.env
        self.assertEqual(env.core.execute("orders_fetch")["orders"], [])  # 404 = nič nové
        env.eshop.orders_status = 401
        with self.assertRaises(ps.EshopError) as ctx:
            env.core.execute("orders_fetch")
        self.assertIn("401", str(ctx.exception))

    def test_missing_pohoda_exe(self):
        settings = self.env.core.snapshot()
        settings["pohoda"]["exe"] = r"C:\neexistuje\Pohoda.exe"
        self.env.core.update_settings(settings)
        with self.assertRaises(ps.PohodaError):
            self.env.core.execute("stock_sync")


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ps.QApplication.instance() or ps.QApplication([])
        cls.app.setStyle("Fusion")
        cls.app.setStyleSheet(ps.build_stylesheet())

    def setUp(self):
        # upratovanie hneď po každom kroku – aj keď MainWindow(...) zlyhá, nič nezostane viseť
        self.env = Env()
        self.addCleanup(self.env.close)
        self.bridge = ps.LogBridge()
        self.handler = ps.QtLogHandler(self.bridge)
        ps.log.addHandler(self.handler)
        self.addCleanup(ps.log.removeHandler, self.handler)
        self.addCleanup(ps.log.setLevel, ps.log.level)
        ps.log.setLevel(ps.logging.INFO)  # v programe nastavuje setup_file_logging()
        self.win = ps.MainWindow(self.env.core, self.bridge, start_hidden=False)
        self.addCleanup(self._close_window)

    def _close_window(self):
        self.win._quitting = True
        self.win.timer.stop()
        self.win.close()

    def pump(self, seconds=0.2):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.02)

    def wait_idle(self, timeout=60):
        end = time.monotonic() + timeout
        self.pump(0.3)
        while self.win.runner.busy() and time.monotonic() < end:
            self.pump(0.1)
        self.pump(0.3)
        self.assertFalse(self.win.runner.busy())

    def test_full_gui_flow_and_screenshots(self):
        win, env = self.win, self.env
        shots = Path(os.environ.get("SCREENSHOT_DIR", env.tmp / "shots"))
        shots.mkdir(parents=True, exist_ok=True)

        win.submit("stock_sync")                       # beží na pozadí cez JobRunner
        self.wait_idle()
        self.assertEqual(len(env.eshop.stock_posts), 1)
        self.assertIn("3 položiek", win.dashboard.s_detail.text())

        env.eshop.orders = [ps.SAMPLE_ORDER, second_order()]
        win.submit("orders_import", {"orders": env.eshop.orders, "confirm": False})  # režim 2 – bez označenia
        self.wait_idle()
        self.assertEqual(win.orders_page.table.rowCount(), 2)
        self.assertIn("na webe neoznačené (test): 2", win.dashboard.o_detail.text())
        self.assertEqual(env.eshop.callbacks, [])

        # testovací režim (predvolený): pás, tri tlačidlá, automatika pozastavená
        self.assertTrue(win.test_mode)
        self.assertFalse(win.banner.isHidden())
        actions = win.dashboard.order_actions.buttons
        self.assertFalse(actions["preview"].isHidden())
        self.assertFalse(actions["import_nomark"].isHidden())
        self.assertIn("pozastavené", win.dashboard.s_next.text())
        self.assertIn("(test)", win.dashboard.btn_stock.text())
        settings = env.core.snapshot()
        settings["stock"]["enabled"] = True
        win.apply_settings(settings)
        win.next_stock = ps.datetime.now() - ps.timedelta(seconds=1)  # termín už uplynul…
        win.tick()
        self.assertNotIn("stock_sync", win.runner.pending())          # …ale v teste sa nič neodošle

        dialog = ps.OrdersDialog([ps.normalize_order(o) for o in env.eshop.orders], env.core.history,
                                 env.core.snapshot(), "import_nomark", True, win)
        dialog.table.item(1, 0).setCheckState(ps.Qt.CheckState.Unchecked)
        self.assertEqual([o["id"] for o in dialog.selected_raw()], [1001])
        self.assertIn("(1)", dialog.ok_button.text())
        self.assertTrue(dialog._reimport_allowed)                       # už vyfakturované → ponúkne „vložiť znova“
        self.assertIn("preskočí sa", dialog.table.item(0, 7).text())
        dialog.resize(1060, 640)
        dialog.grab().save(str(shots / "5_dialog_vlozit_bez_oznacenia.png"))

        preview = ps.OrdersDialog([ps.normalize_order(o) for o in env.eshop.orders], env.core.history,
                                  env.core.snapshot(), "preview", True, win)
        self.assertTrue(preview.table.isColumnHidden(0))
        self.assertEqual(preview.selected_raw(), [])
        self.assertIn("<ord:orderType>receivedOrder</ord:orderType>", preview.order_xml.toPlainText())
        self.assertIn("issuedInvoice", preview.invoice_xml.toPlainText())
        preview.tabs.setCurrentIndex(1)
        preview.resize(1060, 640)
        preview.grab().save(str(shots / "7_dialog_len_zobrazit.png"))

        before = copy.deepcopy(env.core.settings)
        win.settings_page.load()
        self.assertEqual(win.settings_page.collect(), before)

        for index, name in enumerate(["1_prehlad_test", "2_objednavky", "3_zasoby", "4_dennik", "6_nastavenia"]):
            win.show_page(index)
            self.pump(0.2)
            win.grab().save(str(shots / f"{name}.png"))

        # vypnutie testovacieho režimu (potvrdenie odklikneme)
        with mock.patch.object(ps.QMessageBox, "question", return_value=ps.QMessageBox.StandardButton.Yes):
            win.set_test_mode(False)
        self.assertFalse(env.core.settings["app"]["test_mode"])
        self.assertTrue(win.banner.isHidden())
        self.assertTrue(actions["preview"].isHidden())
        self.assertEqual(actions["import"].text(), "Stiahnuť objednávky a vyfakturovať")
        self.assertIsNotNone(win.next_stock)                            # automatika znova naplánovaná
        win.set_paused(True)
        self.assertIn("pozastavená", win.side_state.text())
        win.set_paused(False)
        win.show_page(0)
        self.pump(0.2)
        win.grab().save(str(shots / "1_prehlad_normal.png"))

    def test_stock_card_shows_latest_result(self):
        """2. PC: po chybe o 19:13 prešiel test o 20:01, karta však ďalej ukazovala „Chyba“."""
        win = self.win
        os.environ["FAKE_POHODA_SKIP"] = "1"
        win.submit("stock_test")
        self.wait_idle()
        self.assertIn("Chyba", win.dashboard.s_value.text())
        self.assertTrue(win.errors["stock"])

        os.environ.pop("FAKE_POHODA_SKIP")
        with mock.patch.object(ps.QMessageBox, "information"):
            win.submit("stock_test")
            self.wait_idle()
        self.assertIn("Test exportu OK", win.dashboard.s_value.text())
        self.assertIn("vyexportovala 3 položiek", win.dashboard.s_detail.text())
        self.assertFalse(win.errors["stock"])

        win.dashboard.s_value.setText("")                                    # ako po reštarte programu
        win._restore_last_results()
        self.assertIn("Test exportu OK", win.dashboard.s_value.text())
        self.assertFalse(win.errors["stock"])

    def test_path_with_diacritics_warns_on_start(self):
        paths = ps.Paths(self.env.tmp / "Nový priečinok" / "PohodaSync_data")
        core = ps.AppCore(paths)
        self.addCleanup(core.history._db.close)
        core.update_settings(self.env.core.snapshot())
        with mock.patch.object(ps.QMessageBox, "warning") as box:
            win = ps.MainWindow(core, self.bridge, start_hidden=False)
            self.addCleanup(win.close)
            self.addCleanup(win.timer.stop)
            win._quitting = True
            self.pump(0.8)
        self.assertIn("diakritiku", box.call_args[0][2])
        self.assertIn("cesta obsahuje diakritiku", win.dashboard.st_data.text())
        self.assertIn("diakritiku", win.dashboard.activity.item(0).text())
        self.assertEqual(self.win.core.path_warning, "")                 # bežná cesta bez upozornenia

    def test_update_flow(self):
        win, env = self.win, self.env
        exe = env.tmp / "PohodaSync.exe"
        exe.write_bytes(b"MZ stara verzia")
        env.core.exe = exe
        info = ps.UpdateInfo("9.0.0", "v9.0.0", "Novinky:\n- <b>oprava</b>", "https://github.com/x/y/releases",
                             "https://github.com/x/y/releases/download/v9.0.0/PohodaSync.exe", 15)

        with mock.patch.object(ps, "check_for_update", return_value=None), \
                mock.patch.object(ps.QMessageBox, "information") as info_box:
            win.check_updates(manual=True)
            self.wait_idle()
        self.assertIn("najnovšiu verziu", info_box.call_args[0][2])
        self.assertTrue(win.update_button.isHidden())

        with mock.patch.object(ps, "check_for_update", return_value=info):  # automatická kontrola pri štarte
            win.check_updates(manual=False)
            self.wait_idle()
        self.assertFalse(win.update_button.isHidden())
        self.assertIn("9.0.0", win.update_button.text())
        shots = Path(os.environ.get("SCREENSHOT_DIR", env.tmp / "shots"))
        shots.mkdir(parents=True, exist_ok=True)
        win.show_page(4)
        win.settings_page.findChild(ps.QScrollArea).verticalScrollBar().setValue(10_000)
        self.pump(0.2)
        win.grab().save(str(shots / "8_nova_verzia.png"))

        def fake_download(_info, target):
            new = ps.update_paths(target)[0]
            new.write_bytes(b"MZ nova verzia")
            return new

        env.paths.settings.unlink()
        with mock.patch.object(ps, "download_update", side_effect=fake_download), \
                mock.patch.object(ps, "verify_update_exe") as verify, \
                mock.patch.object(ps.QMessageBox, "exec", return_value=ps.QMessageBox.StandardButton.Yes), \
                mock.patch.object(ps, "spawn_detached") as spawn, \
                mock.patch.object(ps.QApplication, "quit") as quit_app:
            win.update_button.click()
            self.wait_idle()
        verify.assert_called_once()
        self.assertEqual(spawn.call_args[0][0], [str(exe), "--updated"])
        quit_app.assert_called_once()
        self.assertEqual(exe.read_bytes(), b"MZ nova verzia")
        self.assertEqual((env.tmp / "PohodaSync.old.exe").read_bytes(), b"MZ stara verzia")
        self.assertTrue(env.paths.settings.exists())               # nastavenia uložené pred výmenou
        win.submit("stock_sync")
        self.assertNotIn("stock_sync", win.runner.pending())        # počas reštartu už nič nové


if __name__ == "__main__":
    unittest.main(verbosity=2)
