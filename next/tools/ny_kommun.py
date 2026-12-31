#!/usr/bin/env python3
"""Make a CAIA kommunprofil for any Swedish municipality from open data.

    .venv/bin/python tools/ny_kommun.py Eskilstuna --out /etc/caia/kommun
    .venv/bin/python tools/ny_kommun.py 0484 --out ../eskilstuna --plan "Klimatplan för Eskilstuna"

It starts from the bundled template (`src/caia/kommuner/exempel/`) and fills
in what open sources can answer, so a new municipality starts from its own
numbers instead of national schablons:

    data/kommunrapport_vaxthusgaser_totalt.csv   SMHI, Nationella emissionsdatabasen
                                                 (territorial greenhouse gases per
                                                 sector and year, the same export
                                                 Karlstad's file came from)
    data/energianvandning_bostader.csv           SCB TAB3654 (EN0203A), residential
                                                 final energy use, all fuels
    parameters_library.md                        BASE_pop (SCB TAB638), the latest
                                                 emissions year in the LOOKUPs, the
                                                 transport share of the total
    kommun.toml                                  name, county, a local context
                                                 built from the numbers above
    KALLOR.md                                    what was fetched, from where,
                                                 when, and what is still missing

Everything else in the library stays a schablon until the municipality fills
it in. Konsumtionskompassen (SEI) is not fetched: its licence (CC BY-NC-ND)
is the municipality's to accept, see docs/DATAFORMAT.md.

Network: GET requests only, to statistikdatabasen.scb.se (API v2) and
nationellaemissionsdatabasen.smhi.se. `--offline DIR` reads the three raw
answers from files instead (used by the tests).

The profile is checked with caia.kommun before the tool says it is done.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree

NEXT = Path(__file__).resolve().parent.parent
TEMPLATE = NEXT / "src" / "caia" / "kommuner" / "exempel"

SCB = "https://statistikdatabasen.scb.se/api/v2/tables"
SCB_ENERGY = "TAB3654"      # Slutanvändning (MWh) efter län och kommun, förbrukarkategori, bränsletyp
SCB_POPULATION = "TAB638"   # Folkmängden efter region, civilstånd, ålder och kön
SMHI = "https://nationellaemissionsdatabasen.smhi.se/api/getexcelfile/"

# SCB förbrukarkategori codes, in the order DATAFORMAT.md lists the rows.
ENERGY_CATEGORIES = (("98", "Småhus"), ("97", "Flerbostadshus"), ("964", "Fritidshus"))
ALL_FUELS = "955"

EMISSIONS_FILE = "kommunrapport_vaxthusgaser_totalt.csv"
ENERGY_FILE = "energianvandning_bostader.csv"

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
USER_AGENT = "caia-ny-kommun/1.0 (+https://github.com/karlstadskommun/caia)"


class NyKommunError(RuntimeError):
    """Something the user must fix or know. The message says what."""


# --------------------------------------------------------------------------- fetch

def _get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed https hosts)
        return resp.read()


def _scb_url(table: str, codes: dict[str, list[str]]) -> str:
    query = [("lang", "sv"), ("outputFormat", "json-stat2")]
    query += [(f"valueCodes[{k}]", ",".join(v)) for k, v in codes.items()]
    return f"{SCB}/{table}/data?{urllib.parse.urlencode(query, safe=',[]')}"


@dataclass
class Raw:
    """The three answers the profile is built from, as fetched."""
    regions: dict          # SCB metadata for the energy table (region codes and names)
    energy: dict           # json-stat2
    population: dict       # json-stat2
    emissions_xlsx: bytes  # SMHI export


def fetch(code: str, regions: dict) -> Raw:
    energy = json.loads(_get(_scb_url(SCB_ENERGY, {
        "Region": [code],
        "Forbrukningskategri": [c for c, _ in ENERGY_CATEGORIES],
        "Bransle": [ALL_FUELS],
        "ContentsCode": ["EN0203AE"],
        "Tid": ["*"],
    })))
    population = json.loads(_get(_scb_url(SCB_POPULATION, {
        "Region": [code], "ContentsCode": ["BE0101N1"], "Tid": ["*"],
    })))
    smhi = SMHI + "?" + urllib.parse.urlencode(
        {"county": int(code[:2]), "municipality": int(code), "sub": "GGT"})
    return Raw(regions, energy, population, _get(smhi, timeout=120))


def fetch_regions() -> dict:
    return json.loads(_get(f"{SCB}/{SCB_ENERGY}/metadata?lang=sv"))


def read_offline(folder: Path) -> Raw:
    return Raw(
        regions=json.loads((folder / "regions.json").read_text(encoding="utf-8")),
        energy=json.loads((folder / "energy.json").read_text(encoding="utf-8")),
        population=json.loads((folder / "population.json").read_text(encoding="utf-8")),
        emissions_xlsx=(folder / "emissions.xlsx").read_bytes(),
    )


# --------------------------------------------------------------------------- parse

def resolve(query: str, regions: dict) -> tuple[str, str]:
    """(four-digit code, name) for a municipality given by name or code."""
    cat = regions["dimension"]["Region"]["category"]
    labels: dict[str, str] = cat["label"]
    kommuner = {c: n for c, n in labels.items() if re.fullmatch(r"\d{4}", c)}
    q = query.strip()
    if re.fullmatch(r"\d{4}", q):
        if q not in kommuner:
            raise NyKommunError(f"Kommunkoden {q} finns inte hos SCB.")
        return q, kommuner[q]
    hits = [(c, n) for c, n in kommuner.items() if n.casefold() == q.casefold()]
    if len(hits) == 1:
        return hits[0]
    near = sorted(n for n in kommuner.values() if n.casefold().startswith(q.casefold()[:3]))
    hint = f" Menade du: {', '.join(near[:8])}?" if near else ""
    raise NyKommunError(f"Hittar ingen kommun som heter {query!r} hos SCB.{hint}")


def _jsonstat_cells(ds: dict) -> dict[tuple[str, ...], float | None]:
    """json-stat2 as {(code per dimension, ...): value}. The value order follows
    each dimension's own index, never the order the codes were asked for in."""
    dims = ds["id"]
    orders = []
    for d in dims:
        index = ds["dimension"][d]["category"]["index"]
        if isinstance(index, list):
            orders.append(index)
        else:
            orders.append(sorted(index, key=index.get))
    sizes = ds["size"]
    values = ds["value"]
    if isinstance(values, dict):  # sparse form
        values = [values.get(str(i)) for i in range(_product(sizes))]
    cells: dict[tuple[str, ...], float | None] = {}
    for flat, v in enumerate(values):
        key, rest = [], flat
        for size, order in zip(reversed(sizes), reversed(orders)):
            key.append(order[rest % size])
            rest //= size
        cells[tuple(reversed(key))] = v
    return cells


def _product(xs: list[int]) -> int:
    out = 1
    for x in xs:
        out *= x
    return out


def _by(ds: dict, dim: str) -> dict[str, float | None]:
    """Values keyed on one dimension, the others having a single code each."""
    pos = ds["id"].index(dim)
    wide = [d for d, size in zip(ds["id"], ds["size"]) if d != dim and size != 1]
    if wide:
        # More than one code in another dimension (SCB did not sum it away):
        # keying on `dim` alone would keep an arbitrary slice.
        raise NyKommunError(f"SCB:s svar har flera värden per {dim} ({', '.join(wide)}).")
    return {k[pos]: v for k, v in _jsonstat_cells(ds).items()}


def population(ds: dict) -> tuple[int, int]:
    """(year, folkmängd 31 december) for the latest year with a value."""
    years = {y: v for y, v in _by(ds, "Tid").items() if v is not None}
    if not years:
        raise NyKommunError("SCB gav ingen folkmängd för kommunen.")
    y = max(years)
    return int(y), int(years[y])


def energy(ds: dict) -> tuple[int, dict[str, int]]:
    """(year, MWh per category) for the latest year where all three categories
    have a value. SCB blanks a cell it may not publish ("..", here null), and
    a total with one category missing would be quietly too low."""
    cells = _jsonstat_cells(ds)
    dims = ds["id"]
    ti, ki = dims.index("Tid"), dims.index("Forbrukningskategri")
    by_year: dict[str, dict[str, float | None]] = {}
    for key, v in cells.items():
        by_year.setdefault(key[ti], {})[key[ki]] = v
    complete = [y for y, row in by_year.items()
                if all(row.get(c) is not None for c, _ in ENERGY_CATEGORIES)]
    if not complete:
        raise NyKommunError("SCB har inget år där småhus, flerbostadshus och fritidshus alla har ett värde.")
    y = max(complete)
    return int(y), {name: int(round(by_year[y][c])) for c, name in ENERGY_CATEGORIES}


def read_xlsx(data: bytes) -> list[list[object]]:
    """The first sheet of an .xlsx as rows of cell values. Stdlib only: the tool
    must run in the app's own environment, which has no spreadsheet library."""
    with zipfile.ZipFile(BytesIO(data)) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ElementTree.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", _NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t")))
        sheets = sorted(n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        if not sheets:
            raise NyKommunError("SMHI:s export innehåller inget kalkylblad.")
        root = ElementTree.fromstring(z.read(sheets[0]))
    rows: list[list[object]] = []
    for row in root.iter(f"{{{_NS['m']}}}row"):
        out: list[object] = []
        for c in row.findall("m:c", _NS):
            col = _col_index(c.get("r", ""))
            while col is not None and len(out) < col:
                out.append("")
            t = c.get("t")
            v = c.find("m:v", _NS)
            if t == "s" and v is not None:
                out.append(shared[int(v.text)])
            elif t == "inlineStr":
                out.append("".join(x.text or "" for x in c.iter(f"{{{_NS['m']}}}t")))
            elif t == "str" and v is not None:
                out.append(v.text or "")
            elif v is not None and v.text is not None:
                num = float(v.text)
                out.append(int(num) if num.is_integer() and "." not in v.text and "E" not in v.text else num)
            else:
                out.append("")
        rows.append(out)
    return rows


def _col_index(ref: str) -> int | None:
    m = re.match(r"([A-Z]+)", ref)
    if not m:
        return None
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


@dataclass
class Emissions:
    lan: str
    kommun: str
    years: list[int]
    total: dict[int, float]
    transport: dict[int, float]
    csv: str


def emissions(rows: list[list[object]]) -> Emissions:
    """SMHI's export in the layout caia.data reads (DATAFORMAT.md): five
    metadata lines, a year row, the column header, one row per sector,
    semicolons, decimal comma, UTF-8."""
    header_at = next((i for i, r in enumerate(rows) if r and str(r[0]).strip() == "Huvudsektor"), None)
    if header_at is None or header_at < 1:
        raise NyKommunError("SMHI:s export har inte den väntade layouten (ingen rad som börjar med Huvudsektor).")
    year_cells = list(rows[header_at - 1][4:])
    while year_cells and not str(year_cells[-1]).strip():
        year_cells.pop()
    try:
        years = [int(float(y)) for y in year_cells]
    except ValueError:
        # A header like "2015*" would otherwise be dropped and shift every
        # later value one column, here and in caia.data's reader alike.
        raise NyKommunError(f"SMHI:s årtalsrad har något annat än årtal: {year_cells}") from None
    if not years or any(not 1900 < y < 2200 for y in years):
        raise NyKommunError(f"SMHI:s export saknar läsbara årtal: {year_cells}")
    data = [r for r in rows[header_at + 1:] if r and str(r[0]).strip()]
    totals = [r for r in data if str(r[0]).strip() == "Alla" and str(r[1]).strip() == "Alla"]
    if len(totals) != 1:
        raise NyKommunError("SMHI:s export saknar raden för alla sektorer.")
    lan, kommun = str(totals[0][2]).strip(), str(totals[0][3]).strip()
    transport = [r for r in data if str(r[0]).strip() == "Transporter" and str(r[1]).strip() == "Alla"]

    def series(r: list[object]) -> dict[int, float]:
        vals = list(r[4:4 + len(years)])
        return {y: float(v) for y, v in zip(years, vals) if isinstance(v, (int, float))}

    total = series(totals[0])
    if not total:
        raise NyKommunError("SMHI:s rad för alla sektorer har inga tal.")
    # Years after the last one with a total are dropped: caia.data's reader
    # strips trailing blanks from the row and then finds one value too few.
    years = [y for y in years if y <= max(total)]

    meta = rows[:header_at - 1]
    meta = (meta + [[]] * 5)[:5]  # the reader skips exactly five lines
    width = 4 + len(years)

    def line(cells: list[object]) -> str:
        cells = [_cell(c) for c in cells] + [""] * (width - len(cells))
        return ";".join(cells[:width])

    out = [line(m) for m in meta]
    out.append(line(["", "", "", ""] + [str(y) for y in years]))
    out.append(line(rows[header_at]))
    out += [line(r) for r in data]
    return Emissions(lan, kommun, years, series(totals[0]),
                     series(transport[0]) if transport else {}, "\n".join(out) + "\n")


def _cell(c: object) -> str:
    if isinstance(c, float):
        return f"{c:.4f}".replace(".", ",")
    return str(c).replace(";", ",").replace("\n", " ").strip()


def energy_csv(categories: dict[str, int], pop: int) -> tuple[str, float]:
    total = sum(categories.values())
    per_person = round(total / pop, 2)
    lines = ["Kategori,MWh"] + [f"{k},{v}" for k, v in categories.items()]
    lines += [f"Totalt,{total}", f"Per person,{per_person:.2f}"]
    return "\n".join(lines) + "\n", per_person


# --------------------------------------------------------------------------- write

def default_namn(ort: str) -> str:
    """'Karlstad' -> 'Karlstads kommun', 'Eskilstuna' -> 'Eskilstuna kommun'.
    A few use Stad; --namn overrides when the rule is wrong."""
    if ort.endswith(("s", "x", "z")) or ort[-1].lower() in "aeiouyåäö":
        return f"{ort} kommun"
    return f"{ort}s kommun"


def _genitive(namn: str) -> str:
    return namn if namn.endswith(("s", "x", "z")) else namn + "s"


def _thousands(n: float) -> str:
    return f"{round(n):,}".replace(",", " ")


def _set_row(lines: list[str], param_id: str, **cols: str) -> None:
    """Set named columns of one parameter row, finding the columns by the
    table header above the row (sections need not share a layout)."""
    header: list[str] | None = None
    for i, ln in enumerate(lines):
        if ln.startswith("| Parameter_ID |"):
            header = [c.strip() for c in ln.strip().strip("|").split("|")]
            continue
        if ln.startswith(f"| {param_id} |"):
            if header is None:
                raise NyKommunError(f"Raden {param_id} står inte under någon tabellrubrik.")
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if len(cells) != len(header):
                raise NyKommunError(f"Raden {param_id} har {len(cells)} kolumner, rubriken {len(header)}.")
            for name, value in cols.items():
                if name not in header:
                    raise NyKommunError(f"Kolumnen {name} finns inte i tabellen för {param_id}.")
                if "|" in value:
                    raise NyKommunError(f"Värdet för {param_id}/{name} får inte innehålla |.")
                cells[header.index(name)] = value
            lines[i] = "| " + " | ".join(cells) + " |"
            return
    raise NyKommunError(f"Parametern {param_id} finns inte i mallens parameterbibliotek.")


def build_library(template: str, *, pop_year: int, pop: int, em: Emissions,
                  en_year: int, per_person: float, fetched: str) -> str:
    lines = template.splitlines()
    lines = [ln.replace(
        "I den här mallen är alla lokala värden tomma, så varje parameter använder sitt "
        "standardvärde (nationell schablon) tills kommunen fyller i sina egna.",
        f"Profilen skapades {fetched} med tools/ny_kommun.py ur öppna data (SCB och SMHI); "
        "de lokala värden som står ifyllda kommer därifrån och KALLOR.md säger varifrån. "
        "Övriga rader använder sitt standardvärde (nationell schablon) tills kommunen fyller i sina egna.")
        for ln in lines]
    y = max(em.total)
    src = f"hämtad {fetched} med tools/ny_kommun.py"
    _set_row(lines, "BASE_pop", **{
        "Lokalt_värde": _thousands(pop), "Ar_galler": str(pop_year),
        "Kommentar": f"SCB, folkmängd 31 december {pop_year} (TAB638), {src}."})
    lookup = f'LOOKUP(DATA_EMISSIONS_TOTAL, "Totala utsläpp", {y})'
    _set_row(lines, "BASE_co2_total_territorial", **{"Lokalt_värde": lookup, "Ar_galler": str(y)})
    percap_note = ("Beräknat" if pop_year == y else
                   f"Beräknat: utsläppen {y} delat med folkmängden {pop_year} (BASE_pop), "
                   "de senaste åren SMHI och SCB redovisar")
    _set_row(lines, "BASE_co2_percap_territorial", **{
        "Lokalt_värde": f"{lookup} / BASE_pop", "Ar_galler": str(y), "Kommentar": percap_note})
    if y in em.transport and em.total.get(y):
        share = round(100 * em.transport[y] / em.total[y])
        _set_row(lines, "BASE_share_transport_in_territorial", **{
            "Lokalt_värde": f"{share} %", "Ar_galler": str(y),
            "Kommentar": f"SMHI/RUS {y}: Transporter {_thousands(em.transport[y])} av "
                         f"{_thousands(em.total[y])} ton CO2e, ur datafilen, {src}."})
    # The template's comment carries Karlstad's figure; the library goes to the
    # agents, so it must carry this municipality's.
    _set_row(lines, "HEAT_energy_use_percap_res", **{
        "Ar_galler": str(en_year),
        "Kommentar": f"Ersätter m2-mått då lokal data ges per person "
                     f"({f'{per_person:.2f}'.replace('.', ',')} MWh/år {en_year}, SCB), {src}."})
    return "\n".join(lines) + "\n"


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _plain_text(label: str, value: str) -> str:
    """User-given text for kommun.toml: one line, no control characters."""
    if _CONTROL.search(value):
        raise NyKommunError(f"{label} får inte innehålla radbrytningar eller styrtecken.")
    if not value.strip():
        raise NyKommunError(f"{label} är tomt.")
    return value.strip()


def _toml_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def _toml_multiline(s: str) -> str:
    """Body of a TOML multi-line basic string ("\"\"\"...\"\"\"")."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def build_toml(*, slug: str, namn: str, ort: str, lan: str, plan: str, pop_year: int, pop: int,
               em: Emissions, en_year: int, en_total: int, per_person: float, fetched: str) -> str:
    lokal = build_toml_lokal(namn=namn, pop_year=pop_year, pop=pop, em=em, en_year=en_year,
                             en_total=en_total, per_person=per_person)
    return _toml_template(slug=slug, namn=namn, ort=ort, lan=lan, plan=plan, lokal=lokal, fetched=fetched)


def build_toml_lokal(*, namn: str, pop_year: int, pop: int, em: Emissions, en_year: int,
                     en_total: int, per_person: float) -> str:
    """The local context the agents read, from the fetched numbers only."""
    y = max(em.total)
    parts = [f"{namn} har {_thousands(pop)} invånare (SCB, 31 december {pop_year})."]
    parts.append(f"De territoriella växthusgasutsläppen var {_thousands(em.total[y])} ton CO2e {y} "
                 "(SMHI, Nationella emissionsdatabasen)"
                 + (f", varav transporter {round(100 * em.transport[y] / em.total[y])} procent." if y in em.transport
                    else "."))
    parts.append(f"Bostäderna använde {_thousands(en_total)} MWh energi {en_year}, "
                 f"{f'{per_person:.2f}'.replace('.', ',')} MWh per invånare (SCB).")
    parts.append("Uppgifter om kommunkoncernens storlek, antal anställda och kommunens egna mål saknas "
                 "i den här profilen; gör rimliga antaganden och markera dem.")
    return "\n".join(parts)


def _toml_template(*, slug: str, namn: str, ort: str, lan: str, plan: str, lokal: str, fetched: str) -> str:
    return f'''# Kommunprofil för CAIA: {namn}.
#
# Skapad {fetched} med tools/ny_kommun.py ur öppna data (SCB och SMHI).
# KALLOR.md i samma mapp säger varifrån varje tal kommer och vad som saknas.
# Fyll gärna i plan och lokal_kontext med det ni vet: talen här är det enda
# verktyget vet om kommunen.

slug = {_toml_str(slug)}

# Kommunens namn som det skrivs i löptext ("Utgå ifrån att åtgärden handlar om ...").
namn = {_toml_str(namn)}

# Ortnamnet. Används i rubrikerna i datakontexten och som kolumnnamn i
# Konsumtionskompassens export, om ni lägger till den.
ort = {_toml_str(ort)}

# Länet som det står i den nationella utsläppsexporten (SMHI/RUS).
lan = {_toml_str(lan)}

# Planen åtgärderna tillhör (startsidan: "... klimatnytta av åtgärder i ...").
plan = {_toml_str(plan)}

# Det agenterna får veta om kommunen. Baslinjeagenten räknar med talen här,
# så skriv bara det ni vet.
lokal_kontext = """
{_toml_multiline(lokal)}
"""
'''


def build_sources(*, namn: str, code: str, pop_year: int, em: Emissions, en_year: int, fetched: str,
                  plan_given: bool) -> str:
    y = max(em.total)
    plan_line = ("" if plan_given else
                 "- **Planens namn.** `plan` i kommun.toml är en platshållare. Skriv namnet på er klimatplan.\n")
    return f"""# Källor för {namn}s profil

Skapad {fetched} med `tools/ny_kommun.py` (kommunkod {code}). Kör verktyget igen för nyare tal;
det skriver över filerna nedan men rör inget annat i mappen.

## Hämtat

| Fil | Källa | År |
| --- | --- | --- |
| `data/{EMISSIONS_FILE}` | SMHI, Nationella emissionsdatabasen, växthusgaser totalt per sektor ({SMHI}) | {em.years[0]}–{y} |
| `data/{ENERGY_FILE}` | SCB, slutanvändning av energi i småhus, flerbostadshus och fritidshus, alla bränsletyper ({SCB_ENERGY}) | {en_year} |
| `parameters_library.md`, `BASE_pop` | SCB, folkmängd 31 december ({SCB_POPULATION}) | {pop_year} |
| `parameters_library.md`, `BASE_share_transport_in_territorial` | Räknat ur utsläppsfilen: Transporter delat med alla sektorer | {y} |

Energiåret är det senaste där SCB redovisar alla tre hustyperna. En ruta SCB inte får publicera
lämnas tom av SCB, och då hade totalen blivit för låg.

## Saknas, och hur ni lägger till det

{plan_line}- **Konsumtionsbaserade utsläpp** (`DATA_CONSUMPTION_FOOTPRINT`, `DATA_HOUSEHOLD_TIME_SERIES`): exportera från
  [Konsumtionskompassen](https://konsumtionskompassen.se/). Licensen är CC BY-NC-ND 4.0, så det är kommunens
  beslut att använda dem. Format: docs/DATAFORMAT.md.
- **Kommunkoncernens egna utsläpp** (`DATA_MUNICIPAL_ORG`): kommunens egen beräkning, om den finns.
- **Medborgarundersökning** (`DATA_CITIZEN_SURVEY_2024`): kommunens egen.
- **Resvaneundersökning**: skriv av talen i parameterbibliotekets sektion 2, med tabell och sida.
- **Utsläppspotter** (`potter.toml`) för portföljen: se docs/DATAFORMAT.md.
- **Övriga lokala värden** i parameterbiblioteket: alla rader utan ifyllt värde använder nationell schablon,
  och verktyget visar vilka det är (knappen Parametrar).

Kontrollera profilen med `CAIA_KOMMUN_DIR=<mappen> .venv/bin/python -m caia.kommun`.
"""


def slugify(name: str) -> str:
    s = name.casefold()
    for a, b in (("å", "a"), ("ä", "a"), ("ö", "o"), ("é", "e"), ("ü", "u")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def make_profile(raw: Raw, query: str, out: Path, *, namn: str | None = None, plan: str | None = None,
                 slug: str | None = None, today: date | None = None) -> Path:
    code, ort = resolve(query, raw.regions)
    fetched = (today or date.today()).isoformat()
    pop_year, pop = population(raw.population)
    en_year, cats = energy(raw.energy)
    en_pop = pop if en_year == pop_year else _pop_for(raw.population, en_year)
    en_text, per_person = energy_csv(cats, en_pop)
    em = emissions(read_xlsx(raw.emissions_xlsx))
    if em.kommun.casefold() != ort.casefold():
        raise NyKommunError(f"SMHI svarade med {em.kommun!r}, inte {ort!r}. Inget skrevs.")
    namn = _plain_text("--namn", namn) if namn is not None else default_namn(ort)
    slug = slug or slugify(ort)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", slug):
        raise NyKommunError(f"--slug {slug!r}: bara små bokstäver, siffror, - och _.")
    plan_given = plan is not None
    plan = _plain_text("--plan", plan) if plan_given else f"{_genitive(namn)} klimatarbete"

    # Every file is built and the toml parsed before anything is written, so a
    # bad answer or bad input leaves the folder as it was. A disk error halfway
    # through the writes can still leave a mix; kommun.toml goes last.
    toml_text = build_toml(
        slug=slug, namn=namn, ort=ort, lan=em.lan, plan=plan, pop_year=pop_year, pop=pop, em=em,
        en_year=en_year, en_total=sum(cats.values()), per_person=per_person, fetched=fetched)
    try:
        parsed = tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError as e:
        raise NyKommunError(f"kommun.toml blev oläslig ({e}). Inget skrevs.") from e
    lokal = build_toml_lokal(namn=namn, pop_year=pop_year, pop=pop, em=em, en_year=en_year,
                             en_total=sum(cats.values()), per_person=per_person)
    if ((parsed.get("namn"), parsed.get("plan"), str(parsed.get("lokal_kontext", "")).strip())
            != (namn, plan, lokal)):
        raise NyKommunError("kommun.toml läses inte tillbaka som den skrevs. Inget skrevs.")
    files = {
        Path("data") / EMISSIONS_FILE: em.csv,
        Path("data") / ENERGY_FILE: en_text,
        Path("parameters_library.md"): build_library(
            (TEMPLATE / "parameters_library.md").read_text(encoding="utf-8"),
            pop_year=pop_year, pop=pop, em=em, en_year=en_year, per_person=per_person, fetched=fetched),
        Path("KALLOR.md"): build_sources(
            namn=namn, code=code, pop_year=pop_year, em=em, en_year=en_year, fetched=fetched,
            plan_given=plan_given),
        Path("kommun.toml"): toml_text,  # last: a folder with kommun.toml counts as a profile
    }
    (out / "data").mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        tmp = out / rel.with_name(rel.name + ".tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(out / rel)
        finally:
            tmp.unlink(missing_ok=True)
    return out


def _pop_for(ds: dict, year: int) -> int:
    v = _by(ds, "Tid").get(str(year))
    if v is None:
        raise NyKommunError(f"SCB har ingen folkmängd för {year}, energiåret.")
    return int(v)


def check(out: Path) -> str:
    """Load the profile the way the app does and return caia.kommun's report."""
    src = str(NEXT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from caia import kommun as k  # noqa: PLC0415 (after sys.path)
    before = k._active
    try:
        profile = k.load(out)
    except k.KommunProfilError as e:
        raise NyKommunError(f"Profilen skrevs men går inte att läsa: {e}") from e
    k.set_active(profile)
    try:
        return k._report(profile)
    except k.KommunProfilError as e:
        raise NyKommunError(f"Profilen skrevs men går inte att läsa: {e}") from e
    finally:
        k.set_active(before)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kommun", help="kommunens namn (Eskilstuna) eller kommunkod (0484)")
    ap.add_argument("--out", required=True, type=Path, help="mappen profilen skrivs till")
    ap.add_argument("--namn", help='namnet i löptext, om regeln gissar fel ("Göteborgs Stad")')
    ap.add_argument("--plan", help="namnet på kommunens klimatplan")
    ap.add_argument("--slug", help="profilens namn (små bokstäver), annars ur ortnamnet")
    ap.add_argument("--offline", type=Path, help="läs SCB:s och SMHI:s svar ur en mapp i stället för nätet")
    ap.add_argument("--force", action="store_true", help="skriv i en mapp som redan har en kommun.toml")
    args = ap.parse_args(argv)

    if (args.out / "kommun.toml").exists() and not args.force:
        print(f"FEL: {args.out} har redan en kommun.toml. Använd --force för att skriva över "
              "kommun.toml, parameters_library.md, KALLOR.md och de två datafilerna.", file=sys.stderr)
        return 1
    try:
        if args.offline:
            raw = read_offline(args.offline)
        else:
            regions = fetch_regions()
            code, _ = resolve(args.kommun, regions)
            raw = fetch(code, regions)
        out = make_profile(raw, args.kommun, args.out, namn=args.namn, plan=args.plan, slug=args.slug)
    except NyKommunError as e:
        print(f"FEL: {e}", file=sys.stderr)
        return 1
    except OSError as e:  # network, disk
        print(f"FEL: {e}", file=sys.stderr)
        return 2
    except (zipfile.BadZipFile, ElementTree.ParseError, json.JSONDecodeError, KeyError,
            IndexError, ValueError, OverflowError) as e:
        # An answer SCB or SMHI gave in another shape than expected (an error
        # page instead of the export, a renamed dimension). Raised before any
        # file is written: make_profile builds everything first.
        print(f"FEL: SCB eller SMHI svarade i en form verktyget inte känner igen "
              f"({type(e).__name__}: {e}). Ingen profil skrevs.", file=sys.stderr)
        return 2
    try:
        print(check(out))
    except NyKommunError as e:
        print(f"FEL: {e}", file=sys.stderr)
        return 1
    print(f"\nProfilen ligger i {out}. Läs KALLOR.md där för vad som saknas.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
