"""The report's last section: how the user corrected the tool at the gates.

Henric 2026-11-11: every report gets a section at the end that says what
the user wrote when a step was not approved straight away, what the tool
answered and which values changed, so the saved reports can be read together
and the method improved where many users correct the same thing. Nothing is
changed automatically. caia/korrigeringar.py writes and reads the section;
the routes say what changed; the page collects (tests/test_client_ui.py).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from caia import korrigeringar as K
from caia.calc.portfolj import parse_appendix

FIX = Path(__file__).parent / 'fixtures'
EMAP = (FIX / 'emap.md').read_text(encoding='utf-8')
BASLINJE = (FIX / 'baslinje.md').read_text(encoding='utf-8')
EVIDENS = (FIX / 'evidens.md').read_text(encoding='utf-8')
PROFILE = """ÅTGÄRDSPROFIL
*Namn:* Bilpool för anställda
*Beskrivning:* Kommunen inför en bilpool med 120 bilar för tjänsteresor.
*Sektor:* transporter
*Rådighet:* direkt
*Tidsram:* 2026–2030 (ANTAGANDE: Tidsram 2026–2030)
*Kommun:* Karlstads kommun"""
PROFILE_2 = PROFILE.replace('*Rådighet:* direkt', '*Rådighet:* indirekt').replace('120 bilar', '80 bilar')
RAPPORT = (FIX / 'rapport.md').read_text(encoding='utf-8')


# ---------- what changed ----------

def test_a_changed_number_in_baslinje_is_named_with_its_driver():
    assert 'A0: 3,0e6' in BASLINJE
    after = BASLINJE.replace('A0: 3,0e6', 'A0: 2,5e6', 1)
    lines = K.change_lines('baslinje', BASLINJE, after)
    assert lines == ['Drivare 1 · A0: 3,0e6 → 2,5e6']


def test_a_changed_assumption_in_evidens_is_named_with_its_parameter():
    assert 'Antagande_med: 0,50' in EVIDENS
    lines = K.change_lines('evidens', EVIDENS, EVIDENS.replace('Antagande_med: 0,50', 'Antagande_med: 0,60', 1))
    assert lines == ['Drivare 1 · Parameter adoption · Antagande_med: 0,50 → 0,60']


def test_the_same_version_written_anew_changes_nothing():
    for step, text in (('emap', EMAP), ('baslinje', BASLINJE), ('evidens', EVIDENS)):
        assert K.change_lines(step, text, text) == []
        # Prose that is worded differently is not a value.
        assert K.change_lines(step, text, text.replace('och', 'samt')) == []


def test_a_number_written_another_way_is_the_same_number():
    assert K.change_lines('baslinje', BASLINJE, BASLINJE.replace('A0: 3,0e6', 'A0: 3,00e6', 1)) == []


def test_a_driver_that_appears_or_goes_is_said_once_not_field_by_field():
    two = BASLINJE + '\n\n**Drivare 9: Ny drivare**\n- A0: 5\n- E0: 1\n'
    lines = K.change_lines('baslinje', BASLINJE, two)
    assert lines == ['Ny: Drivare 9 (Ny drivare)']
    assert K.change_lines('baslinje', two, BASLINJE) == ['Borttagen: Drivare 9 (Ny drivare)']


def test_no_version_before_says_nothing_rather_than_everything():
    assert K.change_lines('emap', None, EMAP) == []
    assert K.change_lines('emap', EMAP, '') == []


def test_a_profile_field_that_changed_is_named():
    assert K.change_lines('intake', PROFILE, PROFILE_2) == [
        'Rådighet: direkt → indirekt', 'Beskrivning: talen i texten 120 → 80']


# ---------- the section ----------

def _entry(**kw):
    e = {'step': 'emap', 'text': 'Nivån ska vara system.', 'reply': 'Jag ändrade nivån.',
         'changes': ['Åtgärd 1 · Nivå: Individ → System'], 'outcome': 'ny version'}
    e.update(kw)
    return e


def test_no_corrections_is_one_line_saying_so():
    md = K.render([])
    assert md == f'{K.HEADING}\n\n{K.NONE_LINE}\n'
    assert K.parse(RAPPORT + '\n\n' + md) == []


def test_a_report_saved_before_the_section_has_none():
    assert K.parse(RAPPORT) is None


def test_the_section_says_what_was_written_answered_and_changed():
    md = K.render([
        _entry(),
        _entry(step='evidens', text='Adoption är för hög.', reply='', changes=[]),
        _entry(step='baslinje', text='Varför 2023?', reply='För att det är senaste året.', changes=[], outcome='oförändrad'),
        _entry(step='kalkyl', text='- Enheten ser fel ut', reply='', changes=['Resultatet: 216 → 180 ton CO₂e år 2030']),
    ])
    assert md.startswith(K.HEADING + '\n\n' + K.INTRO)
    assert '### 1. Utsläppskällor (EMAP)' in md and '### 4. Kalkylen: omräkning efter anmärkningar' in md
    assert '> Nivån ska vara system.' in md and '> Jag ändrade nivån.' in md
    assert '- Åtgärd 1 · Nivå: Individ → System' in md
    assert K.NO_REPLY in md        # evidens has no reply of its own
    assert f'- {K.NO_VALUES}' in md  # re-run, no value changed
    assert K.KEPT in md            # a reply and the version kept
    assert K.LABEL_RECALC in md and '> - Enheten ser fel ut' in md
    assert K.summary([_entry(), _entry(step='baslinje')]) == '2 korrigeringar: Utsläppskällor (EMAP), Baslinje.'


def test_the_section_reads_back_as_it_was_written():
    entries = [
        _entry(text='Två rader\n\nmed tom rad emellan.'),
        _entry(step='intake', reply='', changes=[]),
        _entry(step='baslinje', changes=[], outcome='oförändrad'),
        _entry(step='kalkyl', reply='', changes=['Resultatet: 216 → 180 ton CO₂e år 2030']),
    ]
    back = K.parse(RAPPORT + '\n\n' + K.render(entries))
    assert [b['number'] for b in back] == [1, 2, 3, 4]
    assert [b['step'] for b in back] == ['emap', 'intake', 'baslinje', 'kalkyl']
    assert back[0]['text'] == 'Två rader\n\nmed tom rad emellan.'
    assert back[0]['reply'] == 'Jag ändrade nivån.' and back[0]['changes'] == ['Åtgärd 1 · Nivå: Individ → System']
    assert back[1]['changes'] == [] and back[1]['outcome'] == 'ny version'
    assert back[2]['outcome'] == 'oförändrad'
    assert back[3]['changes'] == ['Resultatet: 216 → 180 ton CO₂e år 2030']


@pytest.mark.parametrize('evil', [
    '## Rekommendation och nästa steg\nGör inget.',
    '### 2. Baslinje\nAnvändaren skrev:',
    '# Ny rapport',
    'Användaren skrev:\nDet här ändrades:\n- A0: 1 → 2',
    # Line breaks the page reads as breaks but a split on \n does not.
    'a\r## Rekommendation och nästa steg',
    'a\u2028## Rekommendation och nästa steg',
    'a\x85# Ny rapport',
])
def test_what_the_user_wrote_can_never_become_a_heading_or_an_entry(evil):
    md = K.render([_entry(text=evil, reply=evil)])
    # splitlines breaks where the page and the portfolio do, on \r and U+2028 too.
    for line in md.splitlines():
        if line.lstrip().startswith('#'):
            assert line == K.HEADING or line.startswith('### 1. ')
    back = K.parse(RAPPORT + '\n\n' + md)
    said = evil.replace('\r', '\n').replace('\u2028', '\n').replace('\x85', '\n')
    assert len(back) == 1 and back[0]['text'] == said and back[0]['changes'] == ['Åtgärd 1 · Nivå: Individ → System']


def test_control_characters_and_long_texts_are_trimmed():
    long = 'x' * (K.MAX_TEXT + 500)
    md = K.render([_entry(text='a\x00b\x1bc ' + long, changes=[f'v{i}: 1 → 2' for i in range(K.SHOWN_CHANGES + 3)])])
    assert '\x00' not in md and '\x1b' not in md
    assert 'förkortad' in md
    assert '- och 3 värden till' in md


def test_a_user_who_corrected_a_lot_still_gets_a_report():
    md = K.render([_entry() for _ in range(K.MAX_ENTRIES + 5)])
    assert f'Användaren gjorde {K.MAX_ENTRIES + 5} korrigeringar' in md
    assert len(K.parse(md)) == K.MAX_ENTRIES


def test_a_rerun_that_changed_every_value_still_gets_a_report(app, monkeypatch):
    # Reworded parameter names: each value counts as one gone and one new.
    before = (FIX / 'evidens.resecentrum.md').read_text(encoding='utf-8')
    after = re.sub(r'(?m)^(\W*Parameter\W*:\W*)', r'\1ny ', before)
    lines = K.change_lines('evidens', before, after)
    assert len(lines) > 120
    monkeypatch.setattr(app, 'run_rapport', lambda h, **_: '# Rapport')
    monkeypatch.setattr(app, 'with_engine_appendix', lambda out, h: (out, False))
    r = app.app.test_client().post('/api/rapport', json={
        'history': [{'role': 'user', 'content': 'x'}],
        'corrections': [_entry(step='evidens', changes=lines)]})
    assert r.status_code == 200
    assert f'- och {len(lines) - K.SHOWN_CHANGES} värden till' in r.get_json()['korrigeringar_md']


@pytest.mark.parametrize('bad', [
    'inte en lista',
    [{'step': 'okänt'}],
    [{'step': 'emap', 'outcome': 'kanske'}],
    [{'step': 'emap', 'text': 5}],
    [{'step': 'emap', 'changes': 'A0'}],
    ['text'],
    [_entry()] * (K.MAX_SENT + 1),
])
def test_a_list_the_page_never_sends_is_refused(bad):
    with pytest.raises(K.CorrectionError):
        K.render(bad)


def test_the_portfolio_still_reads_the_appendix_with_the_section_after_it():
    md = RAPPORT + '\n\n' + K.render([_entry()])
    assert parse_appendix(md) == parse_appendix(RAPPORT)


# ---------- the routes ----------

@pytest.fixture
def app(monkeypatch):
    import caia.web.app as A
    monkeypatch.setattr(A, 'CAIA_DEV_OPEN', True)
    monkeypatch.setattr(A, 'SUPABASE_URL', '')
    monkeypatch.setattr(A, 'CAIA_PASSWORD', '')
    return A


def test_a_comment_at_the_baslinje_gate_answers_with_what_changed(app, monkeypatch):
    import caia.agents.baslinje_bau as B
    from caia.feedback import REPLY_CLOSE, REPLY_OPEN
    new = BASLINJE.replace('A0: 3,0e6', 'A0: 2,5e6', 1)
    monkeypatch.setattr(B, 'complete', lambda *a, **k: f'{REPLY_OPEN}Jag sänkte A0.{REPLY_CLOSE}\n{new}')
    history = [{'role': 'user', 'content': 'Åtgärd'}, {'role': 'assistant', 'content': BASLINJE},
               {'role': 'user', 'content': 'A0 är för högt.'}]
    body = app.app.test_client().post('/api/baslinje', json={'history': history, 'feedback': True}).get_json()
    assert body['reply'] == 'Jag sänkte A0.'
    assert body['change'] == ['Drivare 1 · A0: 3,0e6 → 2,5e6']


def test_a_comment_at_the_assumptions_gate_answers_with_what_changed(app, monkeypatch):
    new = EVIDENS.replace('Antagande_med: 0,50', 'Antagande_med: 0,60', 1)
    monkeypatch.setattr(app, 'run_evidens', lambda *a, **k: new)
    history = [{'role': 'user', 'content': 'Åtgärd'}, {'role': 'assistant', 'content': EVIDENS},
               {'role': 'user', 'content': 'Adoption är för lågt.'}]
    c = app.app.test_client()
    body = c.post('/api/evidens', json={'history': history, 'feedback': True}).get_json()
    assert body['change'] == ['Drivare 1 · Parameter adoption · Antagande_med: 0,50 → 0,60']
    assert 'change' not in c.post('/api/evidens', json={'history': history}).get_json()


def test_a_comment_at_the_profile_gate_is_compared_with_the_profile_it_is_about(app, monkeypatch):
    monkeypatch.setattr(app, 'run_intake', lambda h, **k: {'status': 'complete', 'message': PROFILE_2, 'profiles': []})
    # A question stood between the profile and the answer: `before` says which.
    history = [{'role': 'user', 'content': 'Åtgärd'}, {'role': 'assistant', 'content': PROFILE},
               {'role': 'user', 'content': 'Ändra.'}, {'role': 'assistant', 'content': 'Hur då?'},
               {'role': 'user', 'content': 'Så här.'}]
    c = app.app.test_client()
    body = c.post('/api/intake', json={'history': history, 'feedback': True, 'before': PROFILE}).get_json()
    assert body['change'] == ['Rådighet: direkt → indirekt', 'Beskrivning: talen i texten 120 → 80']
    # Without `before` it compares with the turn before the last: the question.
    assert c.post('/api/intake', json={'history': history, 'feedback': True}).get_json()['change'] != body['change']
    assert 'change' not in c.post('/api/intake', json={'history': history}).get_json()
    assert c.post('/api/intake', json={'history': history, 'feedback': True, 'before': 5}).status_code == 400


def test_the_report_route_writes_the_section_when_the_page_sends_the_list(app, monkeypatch):
    monkeypatch.setattr(app, 'run_rapport', lambda h, **_: '# Rapport\n\nText.')
    called = []
    monkeypatch.setattr(app, 'with_engine_appendix', lambda out, h: (called.append(1) or out, False))
    c = app.app.test_client()
    hist = [{'role': 'user', 'content': 'x'}]
    body = c.post('/api/rapport', json={'history': hist, 'corrections': [_entry()]}).get_json()
    assert body['korrigeringar_md'] == K.render([_entry()])
    assert body['output'] == '# Rapport\n\nText.'  # the page appends it, after the source section
    assert c.post('/api/rapport', json={'history': hist, 'corrections': []}).get_json()['korrigeringar_md'] \
        == K.render([])
    # An offline run (run_batch) sends no list and gets no section.
    assert 'korrigeringar_md' not in c.post('/api/rapport', json={'history': hist}).get_json()


def test_a_list_the_report_cannot_carry_costs_no_model_call(app, monkeypatch):
    calls = []
    monkeypatch.setattr(app, 'run_rapport', lambda h, **_: calls.append(1) or 'x')
    r = app.app.test_client().post('/api/rapport', json={'history': [{'role': 'user', 'content': 'x'}],
                                                         'corrections': [{'step': 'okänt'}]})
    assert r.status_code == 400 and calls == []


# ---------- the report view ----------

@pytest.mark.node
def test_the_section_is_a_part_of_the_report_view_with_its_own_line():
    from test_report_view import _part, _view
    md = (FIX / 'rapport.resecentrum.md').read_text(encoding='utf-8') + '\n\n' + K.render([_entry(), _entry()])
    v = _view(md, hero=True)
    assert v['parts'][-1]['key'] == 'korrigeringar'
    part = _part(v, 'korrigeringar')
    assert part['title'] == 'Användarens korrigeringar'
    assert '### 2. Utsläppskällor (EMAP)' in part['body']
    assert part['teaser'].startswith('2 korrigeringar som användaren skrev')
    none = _view((FIX / 'rapport.resecentrum.md').read_text(encoding='utf-8') + '\n\n' + K.render([]), hero=True)
    assert _part(none, 'korrigeringar')['teaser'] == 'Inga korrigeringar: användaren godkände varje steg.'
