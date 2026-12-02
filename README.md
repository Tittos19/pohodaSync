# PohodaSync by Titto

Windows program, ktorý prepája internetový obchod s účtovníctvom **POHODA SK** (Stormware).
Beží na pozadí v systémovej lište a zostaví sa ako jeden portable súbor `PohodaSync.exe`.

![Prehľad](docs/prehlad.png)

## Čo robí

- **Objednávky → faktúry:** stiahne nové objednávky z e-shopu a ukáže ich na kontrolu.
  V POHODE vytvorí **prijatú objednávku** a **vydanú faktúru** (so skladovými zásobami podľa kódu
  a formou úhrady) a e-shopu potvrdí, že je objednávka spracovaná.
- **Zásoby → e-shop:** vyexportuje stav zásob z POHODY a pošle ho na e-shop, ručne alebo
  automaticky v nastavenom intervale. Automatické posielanie je predvolene vypnuté.
- **Testovací režim** (predvolene zapnutý): všetka automatika je pozastavená a objednávky sa dajú
  - len stiahnuť a zobraziť, vrátane presného XML pre POHODU,
  - vložiť do POHODY **bez označenia na webe**,
  - vložiť a označiť na webe (bežný postup).
- **Bezpečnosť dát:**
  - každý doklad sa kontroluje zvlášť podľa odpovede POHODY;
  - texty sa orežú podľa limitov XSD schém POHODY a špeciálne znaky sa ošetria;
  - jedna objednávka nikdy nedostane druhú faktúru omylom;
  - chybné XML sa odložia do priečinka `chyby`.
- História objednávok a synchronizácií, podrobný denník, upozornenia v lište, spúšťanie
  po prihlásení do Windows (bez administrátorských práv).
- **Aktualizácia z GitHubu:** program zistí novú verziu v GitHub Releases a po potvrdení ju stiahne,
  overí a reštartuje sa do nej. Nastavenia aj história ostanú zachované.

![Náhľad objednávok](docs/nahlad-objednavok.png)

## Požiadavky

- Windows 10/11, **POHODA SK** s XML komunikáciou. Program spúšťa `Pohoda.exe /XML`.
  Generované XML je overené XSD schémami POHODY 14405 (jeseň 2026). Počas importu nesmie byť
  účtovná jednotka otvorená v POHODE.
- E-shop s rozhraním podľa nasledujúcej kapitoly (napr. vlastný modul pre OpenCart).
- Zostavenie zo zdrojov: Python 3.11.

## Rozhranie e-shopu

**Nové objednávky:** `GET {base_url}/{orders_endpoint}`
(napr. `index.php?route=pohoda/orders/latest&token=…`)

- `404` = žiadne nové objednávky.
- `200` = JSON pole objednávok:

```json
[{
  "id": 1001, "number": "OBJ-2026-1001", "date": "2026-01-15",
  "customer": {"company": "", "name": "Jana Testovacia", "street": "Hlavná 1", "city": "Bratislava",
               "zip": "81101", "email": "jana@example.com", "phone": "0900000000",
               "ico": "", "dic": "", "ic_dph": ""},
  "items": [{"name": "Tovar", "code": "10001", "qty": 1, "unit": "ks",
             "unit_price": 116.18, "vat_rate": 23, "vat_amount": 26.72}],
  "payment": {"code": "cod", "method": "Dobierka", "string": "Dobierka"}
}]
```

Význam polí:
- `unit_price` je cena za jednotku **bez DPH**.
- `vat_rate` je v percentách (0 / 5 / 19 / 23).
- `code` je kód skladovej zásoby v POHODE.
- `payment.string` je názov formy úhrady v POHODE.
- `ico`, `dic`, `ic_dph` sú nepovinné.

**Potvrdenie spracovania:** `GET` na ten istý endpoint s parametrami `&order_id={id}&success=true`
(očakáva sa `200`).

**Zásoby:** `POST` na adresu pre zásoby, `application/x-www-form-urlencoded`, pole `xml` obsahuje
odpoveď POHODY na export zásob (`lStk:listStock`, položky `stk:stockHeader` s `stk:code`
a `stk:count`).

- Export sa robí bez formátovania (`format_output = 0`), aby bol čo najmenší.
- Ak e-shop prenos preruší alebo vráti `413`, program to skúsi ešte raz ako `multipart/form-data`
  s rovnakým poľom `xml`. PHP ho číta rovnako (`$_POST['xml']`) a dáta sú asi o 30 % menšie.
- V Nastaveniach sa dá export obmedziť na zásoby s príznakom **Internet**, alebo použiť **vlastnú
  požiadavku** (XML súbor pre POHODU, napr. s filtrom podľa skladu).

## Zostavenie

```bat
copy local_defaults.example.json local_defaults.json   &rem vyplňte údaje firmy
build.bat
```

`build.bat` vytvorí `.venv`, nainštaluje balíky, spustí testy a zostaví `dist\PohodaSync.exe`.

**`local_defaults.json`** obsahuje predvolené nastavenia firmy: cestu k POHODE, IČO, databázu,
adresu e-shopu a token. Je v `.gitignore` a nesmie sa dostať do repozitára. `build.bat` ho vloží
priamo do .exe. Môže ležať aj vedľa hotového `PohodaSync.exe`.

`build.bat release` zostaví `dist\release\PohodaSync.exe` **bez** `local_defaults.json`, určený
na zverejnenie v GitHub Releases (pozri nižšie).

Spustenie zo zdrojov bez zostavenia:

```bat
.venv\Scripts\python.exe pohoda_sync.py
```

## Dáta programu

Vedľa .exe vznikne priečinok `PohodaSync_data`. Pri presune programu presuňte aj ten.

| Súbor / priečinok | Obsah |
|---|---|
| `nastavenia.json` | nastavenia z okna Nastavenia (vrátane hesla k POHODE ako obyčajný text) |
| `historia.sqlite` | história objednávok a synchronizácií zásob |
| `dennik.log` | podrobný denník (rotuje sa) |
| `chyby\` | XML požiadavky a odpovede POHODY pri chybách |
| `praca\` | dočasné pracovné súbory (staršie ako 30 dní sa mažú) |

Priečinok obsahuje údaje zákazníkov, preto je v `.gitignore`.

## Aktualizácie

Program sa pri spustení (dá sa vypnúť v Nastaveniach) alebo tlačidlom **Skontrolovať aktualizácie**
opýta GitHubu na najnovší release repozitára (`update.repo` v nastaveniach). Ak je novší ako
nainštalovaná verzia, v ľavom paneli sa objaví tlačidlo **Nová verzia**. Po potvrdení program:

1. stiahne súbor `PohodaSync.exe` z releasu ako `PohodaSync.new.exe` a overí veľkosť a SHA-256,
   ktorý uvádza GitHub;
2. novú verziu spustí so `--selftest`. Ak neprejde, nič sa nemení;
3. počká na koniec prebiehajúcej úlohy (napr. importu do POHODY), uloží nastavenia do
   `nastavenia.json`, premenuje sa na `PohodaSync.old.exe`, novú verziu presunie na svoje miesto
   a reštartuje sa do nej. Nová verzia `PohodaSync.old.exe` po štarte zmaže.

Ak sa nová verzia nespustí, stačí premenovať `PohodaSync.old.exe` späť na `PohodaSync.exe`.
Do priečinka s programom musí byť možné zapisovať (portable umiestnenie, nie Program Files).

### Vydanie novej verzie

1. Zvýšte `APP_VERSION` v `pohoda_sync.py` (napr. `1.2.0` → `1.3.0`).
2. Spustite `build.bat release`. Na konci vypíše tag a SHA-256 a overí, že v .exe nie sú firemné
   údaje.
3. Na GitHube: **Releases → Draft a new release**, tag `v1.3.0`, priložte súbor
   `dist\release\PohodaSync.exe` (presne s týmto názvom), do popisu napíšte novinky a zverejnite.

Release musí ísť vždy z `build.bat release`. Bežný `build.bat` vkladá do .exe `local_defaults.json`
s údajmi firmy a taký súbor nesmie byť verejný.

## Testy

```bat
set QT_QPA_PLATFORM=offscreen
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Testy nepoužívajú živú POHODU ani e-shop. `tests/fake_pohoda.py` sa správa ako `Pohoda.exe /XML`
a lokálny HTTP server hrá e-shop. Vygenerované XML sa overuje XSD schémami z nainštalovanej
POHODY (`InfoSK\Schema\version_2`, iná cesta cez premennú `POHODA_SCHEMA_DIR`). Ak POHODA nie je
nainštalovaná, tieto testy sa preskočia. `tests/fixtures/` obsahuje anonymizované odpovede POHODY.

## Autor

**Titto**
