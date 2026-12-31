"""tools/ny_kommun.py: a kommunprofil for any municipality from SCB and SMHI.

No network here: the three answers are small hand-made copies of what the
two APIs return (json-stat2 from SCB's API v2, an .xlsx from SMHI's
Nationella emissionsdatabasen), written to a folder and read with --offline.
The profile the tool writes is then loaded the way the app loads one.
"""
from __future__ import annotations

import json
import sys
import zipfile
from datetime import date
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
from caia import kommun
from caia.data import parameters

NEXT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(NEXT / 'tools'))

import ny_kommun  # noqa: E402

YEARS = [1990, 2022, 2023, 2024]


def _regions() -> dict:
    labels = {'00': 'Riket', '04': 'Södermanlands län', '0484': 'Eskilstuna',
              '17': 'Värmlands län', '1780': 'Karlstad', '1785': 'Säffle'}
    return {'dimension': {'Region': {'category': {
        'index': {c: i for i, c in enumerate(labels)}, 'label': labels}}}}


def _jsonstat(dims: list[tuple[str, list[str]]], values: list) -> dict:
    return {
        'id': [d for d, _ in dims],
        'size': [len(c) for _, c in dims],
        'dimension': {d: {'category': {'index': {c: i for i, c in enumerate(codes)}}}
                      for d, codes in dims},
        'value': values,
    }


def _energy(values: list | None = None) -> dict:
    # Tid varies fastest: (98, 2022), (98, 2023), (98, 2024), (97, 2022) ...
    dims = [('Region', ['0484']), ('Forbrukningskategri', ['98', '97', '964']),
            ('Bransle', ['955']), ('ContentsCode', ['EN0203AE']), ('Tid', ['2022', '2023', '2024'])]
    if values is None:
        # 2024 has småhus blanked by SCB (".."), so 2023 is the latest complete year.
        values = [299167, 301350, None, 364019, 385746, 370394, 19255, 19150, 27535]
    return _jsonstat(dims, values)


def _population() -> dict:
    return _jsonstat([('Region', ['0484']), ('ContentsCode', ['BE0101N1']),
                      ('Tid', ['2022', '2023', '2024'])], [106000, 107500, 107203])


def _xlsx(rows: list[list]) -> bytes:
    """A minimal .xlsx: strings shared, as SMHI writes them, numbers inline."""
    shared: list[str] = []
    cells_xml = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, v in enumerate(row):
            ref = f'{chr(65 + c) if c < 26 else "A" + chr(65 + c - 26)}{r}'
            if v == '' or v is None:
                continue
            if isinstance(v, str):
                shared.append(v)
                cells.append(f'<c r="{ref}" t="s"><v>{len(shared) - 1}</v></c>')
            else:
                cells.append(f'<c r="{ref}"><v>{v}</v></c>')
        cells_xml.append(f'<row r="{r}">{"".join(cells)}</row>')
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    sheet = f'<worksheet xmlns="{ns}"><sheetData>{"".join(cells_xml)}</sheetData></worksheet>'
    sst = (f'<sst xmlns="{ns}">' + ''.join(f'<si><t>{escape(s)}</t></si>' for s in shared) + '</sst>')
    buf = BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('xl/worksheets/sheet1.xml', sheet)
        z.writestr('xl/sharedStrings.xml', sst)
    return buf.getvalue()


def _smhi_rows(kommun_namn: str = 'Eskilstuna') -> list[list]:
    lan = 'Södermanlands län'
    return [
        ['Rapportnamn:', 'Länsrapport, 2026-05-12'],
        ['Emissioner av Växthusgaser totalt'],
        ['Enhet: ton/år'],
        ['CO2-ekv. efter ämnesnamn innebär att emissionen är uttryckt i CO2-ekvivalenter'],
        [],
        ['', '', '', ''] + YEARS,
        ['Huvudsektor', 'Undersektor', 'Län', 'Kommun'] + ['Växthusgaser totalt, CO2-ekv'] * len(YEARS),
        ['Alla', 'Alla', lan, kommun_namn, 457287.427634, 232665.648195, 224147.102282, 252199.575177],
        ['Transporter', 'Alla', lan, kommun_namn, 150019.29, 100299.98, 99003.18, 126260.91],
        ['Transporter', 'Personbilar', lan, kommun_namn, 107065.57, 65998.85, 64610.11, 80357.39],
        ['Jordbruk', 'Alla', lan, kommun_namn, 20000, 19000, 18500, 18000],
    ]


def _offline(folder: Path, *, energy: dict | None = None, kommun_namn: str = 'Eskilstuna') -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'regions.json').write_text(json.dumps(_regions()), encoding='utf-8')
    (folder / 'energy.json').write_text(json.dumps(energy or _energy()), encoding='utf-8')
    (folder / 'population.json').write_text(json.dumps(_population()), encoding='utf-8')
    (folder / 'emissions.xlsx').write_bytes(_xlsx(_smhi_rows(kommun_namn)))
    return folder


@pytest.fixture
def profile(tmp_path):
    raw = ny_kommun.read_offline(_offline(tmp_path / 'raw'))
    out = ny_kommun.make_profile(raw, 'eskilstuna', tmp_path / 'eskilstuna', today=date(2026, 11, 26))
    yield out
    kommun.set_active(None)


def test_profile_loads_as_the_app_loads_it(profile):
    k = kommun.load(profile)
    assert (k.slug, k.namn, k.ort, k.lan) == ('eskilstuna', 'Eskilstuna kommun', 'Eskilstuna',
                                              'Södermanlands län')
    assert 'Eskilstuna kommun har 107 203 invånare' in k.lokal_kontext
    assert 'Karlstad' not in (profile / 'kommun.toml').read_text(encoding='utf-8')


def test_lookups_read_the_written_files(profile):
    kommun.set_active(kommun.load(profile))
    rows = {r['id']: r for s in parameters.parameter_view() for r in s['rows']}
    assert rows['BASE_pop']['value_display'] == '107 203'
    assert rows['BASE_pop']['ar'] == '2024'
    assert rows['BASE_co2_total_territorial']['value_display'] == '252 200'
    assert '2024' in rows['BASE_co2_total_territorial']['lokalt']
    assert rows['BASE_co2_percap_territorial']['value_display'] == '2,35'
    assert rows['BASE_share_transport_in_territorial']['value_display'] == '50 %'
    # 2023 energy over 2023 population: 706 246 / 107 500 = 6.57 MWh
    assert rows['HEAT_energy_use_percap_res']['value_display'] == '6 570'
    assert rows['HEAT_energy_use_percap_res']['ar'] == '2023'


def test_emissions_reach_the_agents_with_every_sector(profile):
    kommun.set_active(kommun.load(profile))
    text = parameters.load_emissions_data()
    assert 'Territoriella växthusgasutsläpp Eskilstuna' in text
    assert '- Alla sektorer (totalt): 2022: 232 666, 2023: 224 147, 2024: 252 200' in text
    assert 'Transporter / Personbilar' in text and 'Jordbruk' in text


def test_energy_takes_the_latest_year_with_all_three_categories():
    year, cats = ny_kommun.energy(_energy())
    assert year == 2023
    assert cats == {'Småhus': 301350, 'Flerbostadshus': 385746, 'Fritidshus': 19150}


def test_energy_without_a_complete_year_is_refused():
    with pytest.raises(ny_kommun.NyKommunError, match='inget år'):
        ny_kommun.energy(_energy([None] * 9))


def test_jsonstat_order_follows_the_dimension_index_not_the_request():
    # SCB answers in its own order; an index that lists 97 before 98 must
    # still put each number on its own category.
    ds = _energy()
    cat = ds['dimension']['Forbrukningskategri']['category']
    cat['index'] = {'97': 0, '98': 1, '964': 2}
    _, cats = ny_kommun.energy(ds)
    assert cats['Flerbostadshus'] == 301350 and cats['Småhus'] == 385746


def test_resolve_by_name_or_code():
    assert ny_kommun.resolve('Eskilstuna', _regions()) == ('0484', 'Eskilstuna')
    assert ny_kommun.resolve('1780', _regions()) == ('1780', 'Karlstad')
    with pytest.raises(ny_kommun.NyKommunError, match='Menade du: Säffle'):
        ny_kommun.resolve('Säf', _regions())
    with pytest.raises(ny_kommun.NyKommunError):
        ny_kommun.resolve('04', _regions())  # a county, not a municipality


def test_an_smhi_answer_for_another_municipality_writes_nothing(tmp_path):
    raw = ny_kommun.read_offline(_offline(tmp_path / 'raw', kommun_namn='Strängnäs'))
    with pytest.raises(ny_kommun.NyKommunError, match='Strängnäs'):
        ny_kommun.make_profile(raw, 'Eskilstuna', tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('ort,namn', [('Karlstad', 'Karlstads kommun'),
                                      ('Eskilstuna', 'Eskilstuna kommun'),
                                      ('Borås', 'Borås kommun'),
                                      ('Ale', 'Ale kommun')])
def test_default_namn(ort, namn):
    assert ny_kommun.default_namn(ort) == namn


def test_cli_offline_and_refuses_to_overwrite(tmp_path, capsys):
    raw = _offline(tmp_path / 'raw')
    out = tmp_path / 'prof'
    assert ny_kommun.main(['Eskilstuna', '--out', str(out), '--offline', str(raw),
                           '--plan', 'Klimatplan för Eskilstuna']) == 0
    assert 'Kommunprofil: eskilstuna' in capsys.readouterr().out
    assert kommun.load(out).plan == 'Klimatplan för Eskilstuna'
    assert 'platshållare' not in (out / 'KALLOR.md').read_text(encoding='utf-8')
    assert ny_kommun.main(['Eskilstuna', '--out', str(out), '--offline', str(raw)]) == 1
    assert '--force' in capsys.readouterr().err
    kommun.set_active(None)


def test_placeholder_plan_is_named_in_the_sources(profile):
    assert kommun.load(profile).plan == 'Eskilstuna kommuns klimatarbete'
    assert 'platshållare' in (profile / 'KALLOR.md').read_text(encoding='utf-8')


def test_library_carries_this_municipalitys_figures_not_karlstads(profile):
    lib = (profile / 'parameters_library.md').read_text(encoding='utf-8')
    assert '6,67' not in lib and 'Karlstad' not in lib
    assert '(6,57 MWh/år 2023, SCB)' in lib


@pytest.mark.parametrize('namn', ['Back\\slash kommun', 'Citat """ kommun', 'Tecken "x" kommun'])
def test_odd_characters_in_namn_and_plan_survive_the_toml(tmp_path, namn):
    raw = ny_kommun.read_offline(_offline(tmp_path / 'raw'))
    out = ny_kommun.make_profile(raw, 'Eskilstuna', tmp_path / 'p', namn=namn, plan=f'Plan för {namn}')
    k = kommun.load(out)
    assert k.namn == namn and k.plan == f'Plan för {namn}'
    assert k.lokal_kontext.startswith(f'{namn} har 107 203 invånare')


@pytest.mark.parametrize('bad', ['två\nrader', 'tab\there', 'del\x7f'])
def test_control_characters_are_refused_before_anything_is_written(tmp_path, bad):
    raw = ny_kommun.read_offline(_offline(tmp_path / 'raw'))
    with pytest.raises(ny_kommun.NyKommunError, match='styrtecken'):
        ny_kommun.make_profile(raw, 'Eskilstuna', tmp_path / 'p', namn=bad)
    assert not (tmp_path / 'p').exists()


def test_a_broken_smhi_answer_leaves_the_old_profile_whole(tmp_path, capsys):
    raw = _offline(tmp_path / 'raw')
    out = tmp_path / 'prof'
    assert ny_kommun.main(['Eskilstuna', '--out', str(out), '--offline', str(raw)]) == 0
    before = {p.name: p.read_bytes() for p in out.rglob('*') if p.is_file()}
    (raw / 'emissions.xlsx').write_bytes(b'<html>Server Error (500)</html>')
    capsys.readouterr()
    assert ny_kommun.main(['Eskilstuna', '--out', str(out), '--offline', str(raw), '--force']) == 2
    assert 'Ingen profil skrevs' in capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in out.rglob('*') if p.is_file()} == before
    kommun.set_active(None)


def test_a_year_header_that_is_not_a_year_is_refused():
    rows = _smhi_rows()
    rows[5] = ['', '', '', '', 1990, '2022*', 2023, 2024]
    with pytest.raises(ny_kommun.NyKommunError, match='årtal'):
        ny_kommun.emissions(rows)


def test_population_with_an_unsummed_dimension_is_refused():
    ds = _jsonstat([('Region', ['0484']), ('Kon', ['1', '2']), ('Tid', ['2024'])], [53000, 54203])
    with pytest.raises(ny_kommun.NyKommunError, match='Kon'):
        ny_kommun.population(ds)


def test_check_restores_the_profile_that_was_active(profile):
    kommun.set_active(None)
    before = kommun.active()
    ny_kommun.check(profile)
    assert kommun.active() is before


def test_every_template_row_the_tool_fills_still_exists():
    # The tool writes into the exempel library by Parameter_ID. A renamed row
    # in the template must fail here, not in a municipality's first run.
    text = (ny_kommun.TEMPLATE / 'parameters_library.md').read_text(encoding='utf-8')
    for pid in ('BASE_pop', 'BASE_co2_total_territorial', 'BASE_co2_percap_territorial',
                'BASE_share_transport_in_territorial', 'HEAT_energy_use_percap_res'):
        assert f'| {pid} |' in text
    assert ('I den här mallen är alla lokala värden tomma, så varje parameter använder sitt '
            'standardvärde (nationell schablon) tills kommunen fyller i sina egna.') in text
    assert f'`{ny_kommun.EMISSIONS_FILE}`' in text and f'`{ny_kommun.ENERGY_FILE}`' in text


@pytest.mark.parametrize('field', ['namn', 'plan'])
def test_a_blank_namn_or_plan_is_refused_before_anything_is_written(tmp_path, field):
    raw = ny_kommun.read_offline(_offline(tmp_path / 'raw'))
    with pytest.raises(ny_kommun.NyKommunError, match='tomt'):
        ny_kommun.make_profile(raw, 'Eskilstuna', tmp_path / 'p', **{field: '   '})
    assert not (tmp_path / 'p').exists()


def test_a_blank_last_year_is_dropped_so_the_lookup_still_reads(tmp_path):
    rows = _smhi_rows()
    for r in rows[7:]:
        r[-1] = ''  # SMHI has the year in the header but no numbers yet
    em = ny_kommun.emissions(rows)
    assert em.years == [1990, 2022, 2023] and max(em.total) == 2023
    path = tmp_path / 'u.csv'
    path.write_text(em.csv, encoding='utf-8')
    value, _ = parameters._cell_emissions(path, ['Totala utsläpp', '2023'])
    assert round(value) == 224147
