"""The user's corrections at the gates, as the last section of the report.

At each gate (profile, EMAP, baslinje, evidens) the user can write in the
chat instead of approving, and the step runs again with the comment. After
the report, the user can ask for the calculation to be redone with the
review's remarks. Until 1.2 none of that survived the tab: the report showed
the approved versions, and nobody could see what the user had to correct to
get there. Henric 2026-11-11: every report gets a section at the end that
says how the user corrected the tool, so the saved reports can be read
together and the method improved where many users correct the same thing.
Accounting only: nothing here changes a prompt or the parameter library.

Three parts:

- `change_lines` compares the version on screen with the new one and says
  which values changed: numbers and short choices in the labelled fields the
  steps write ("A0: 3,0e6", "Vald kategori: Shift", "Antagande_med: 0,50").
  Prose is not compared: a re-run words everything anew.
- `render` writes the section from what the page collected. The program
  writes it, never the model, so it says exactly what happened.
- `parse` reads the section back out of a saved report, for the analysis
  that reads many reports at once.

Everything the user and the model wrote goes in as quoted lines ("> "), so a
line in a comment cannot become a heading of the report: the report view,
the portfolio's appendix reader and `parse` all read headings.
"""
from __future__ import annotations

import math
import re

from caia.profiles import parse_profiles

HEADING = "## Användarens korrigeringar"
NONE_LINE = "Användaren godkände varje steg utan att skriva någon rättelse."
INTRO = ("Programmet skriver det här avsnittet, inte språkmodellen. Det redovisar vad användaren "
         "skrev när ett steg inte godkändes direkt, vad verktyget svarade och vilka värden som "
         "ändrades. Texten under *Användaren skrev* är användarens egen.")

# The steps a correction can be about, in pipeline order, and how the report
# names them. kalkyl is the recalculation after the review's remarks.
STEP_TITLES = {
    "intake": "Profilen",
    "emap": "Utsläppskällor (EMAP)",
    "baslinje": "Baslinje",
    "evidens": "Evidens och antaganden",
    "kalkyl": "Kalkylen: omräkning efter anmärkningar",
}
OUTCOMES = ("ny version", "oförändrad")

# What one report may carry. A real analysis has had at most a handful of
# corrections; the caps keep one request from growing the report by much.
# Past MAX_ENTRIES the report shows the first ones and says how many there
# were: a report must never fail because its user corrected a lot. Past
# MAX_SENT the request is refused as not coming from the page.
MAX_ENTRIES = 40
MAX_SENT = 200
MAX_TEXT = 4000
MAX_REPLY = 3000
MAX_CHANGE = 400
# How many changed values one correction lists before "och N till". There is no
# cap on how many the page may send: a re-run that rewords every parameter name
# gives over 200, and refusing them left the user without a report (2026-12-24).
SHOWN_CHANGES = 15

LABEL_WROTE = "Användaren skrev:"
LABEL_RECALC = "Användaren bad om en omräkning med de här anmärkningarna:"
LABEL_REPLY = "Verktyget svarade:"
LABEL_CHANGED = "Det här ändrades:"
NO_REPLY = "Verktyget svarade inte i chatten. Steget räknades om med kommentaren."
KEPT = "Verktyget behöll versionen som den var."
NO_VALUES = ("Inga tal eller val i stegets fält ändrades. Texten kan ha formulerats om.")


class CorrectionError(ValueError):
    """A correction the page sent that cannot go into a report."""


# ---------- what changed ----------

# "Drivare 2: Namn", "**Åtgärd 1: Namn**", "Delåtgärd 1 - Namn".
_TOP = re.compile(r'^(Drivare|Delåtgärd|Åtgärd)\s+(\d+)\b\s*[:.–-]?\s*(.*)$', re.IGNORECASE)
# "Label: value", the label a field name the steps write, at most a few words.
_FIELD = re.compile(r'^([A-Za-zÅÄÖåäöΔ][\wÅÄÖåäöΔ/().%,+ -]{0,59}?)\s*:\s*(.*)$')
_NUMBER = re.compile(r'[-+−]?\d[\d  ]*(?:[.,]\d+)?(?:[eE][-+]?\d+)?')
# Where a short value ends and its explanation begins.
_VALUE_END = re.compile(r'\s\(|\.\s|;\s|\s[–—-]\s|,\s(?=[a-zåäö])')
SHORT_VALUE = 40


def _plain(line: str) -> str:
    return line.replace('**', '').replace('__', '').strip()


def _short(value: str) -> str | None:
    """The value of a field, or None when it is prose.

    A value is the whole field when that is short ("Kvalitet: medel"), or
    the front of it when the front is a number ("0,50 (50 % av ...)") or set
    in bold ("**Medel sikt (3–10 år)**"). A field that only opens with a few
    words ("Kommentar: Datakvalitet låg. Alla tre ...") is prose."""
    bold = value.strip().startswith(('**', '__'))
    v = _plain(value).strip('*_ ')
    m = _VALUE_END.search(v)
    cut = bool(m)
    if m:
        v = v[:m.start()]
    v = v.rstrip('.').strip()
    if not v or len(v) > SHORT_VALUE:
        return None
    if cut and not bold and not _NUMBER.match(v):
        return None
    return v


def _same(a: str, b: str) -> bool:
    """Two values that mean the same: equal as text, or as numbers ("0,5" and
    "0,50", "3 000" and "3000")."""
    if ' '.join(a.split()).lower() == ' '.join(b.split()).lower():
        return True
    na, nb = _as_number(a), _as_number(b)
    return na is not None and nb is not None and math.isclose(na, nb, rel_tol=1e-9, abs_tol=1e-12) \
        and _NUMBER.sub('', a).strip() == _NUMBER.sub('', b).strip()


def _as_number(v: str) -> float | None:
    m = _NUMBER.search(v)
    if not m:
        return None
    raw = m.group().replace(' ', '').replace(' ', '').replace('−', '-').replace(',', '.')
    try:
        return float(raw)
    except ValueError:
        return None


def fields(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """({place: value}, {driver: name}) for the labelled fields of a step's
    output. A place is "Drivare 1 · Parameter adoption · Antagande_med", made
    of the driver or measure the field stands under, the heading or parameter
    above it, and its label. Values that are prose are left out."""
    out: dict[str, str] = {}
    tops: dict[str, str] = {}
    top = sub = param = parent = None
    for raw in (text or '').splitlines():
        stripped = raw.strip()
        if not stripped or set(stripped) <= set('-*_= '):
            continue
        is_heading = stripped.startswith('#')
        is_bullet = bool(re.match(r'^[-*•]\s', stripped))
        line = _plain(re.sub(r'^(?:#{1,6}\s*|[-*•]\s+)', '', stripped))
        t = _TOP.match(line)
        if t:
            top = f'{t.group(1).capitalize()} {t.group(2)}'
            name = t.group(3).strip().strip('*_ ')
            # The first name that reads as one; "Drivare 1 (x): Påverkas av
            # ..." in prose is longer than any name and names nothing.
            if not tops.get(top) and len(name) <= 100:
                tops[top] = name
            else:
                tops.setdefault(top, '')
            sub = param = parent = None
            continue
        bold_only = stripped.startswith('**') and stripped.rstrip(':').endswith('**') \
            and stripped.count('**') == 2
        if is_heading or bold_only:
            if is_heading and stripped.startswith('##'):
                top = None
            sub = line.rstrip(':').strip()[:60]
            param = parent = None
            continue
        f = _FIELD.match(line)
        if not f:
            continue
        label, value = f.group(1).strip(), f.group(2).strip()
        if label.lower() == 'parameter':
            param = (_short(value) or _plain(value).split('(')[0].strip()[:SHORT_VALUE]) or None
            parent = None
            continue
        if not value:
            parent = label
            continue
        indented = raw[:len(raw) - len(raw.lstrip())] != ''
        if parent and (is_bullet or indented) and len(label) <= 12:
            label = f'{parent} {label}'
        elif not is_bullet:
            parent = None
        short = _short(_raw_value(stripped) or value)
        if short is None:
            continue
        place = ' · '.join(p for p in (top, sub if not param else None,
                                       f'Parameter {param}' if param else None, label) if p)
        out.setdefault(place, short)
    return out, tops


def _raw_value(line: str) -> str:
    """The value of a field line with its emphasis kept, so _short can see a
    value set in bold. The bold that closes a label ("**Namn:** x") is the
    label's, not the value's."""
    rest = re.sub(r'^(?:#{1,6}\s*|[-*•]\s+)', '', line)
    if ':' not in rest:
        return ''
    value = rest.split(':', 1)[1]
    m = re.match(r'^\s*(\*\*|__)(\s|$)', value)
    if m:
        value = value[m.end(1):]
    return value.strip()


def _profile_fields(text: str) -> tuple[dict[str, str], dict[str, str], dict[str, list[str]]]:
    """The intake profile's fields, per profile: short values, profile names,
    and the numbers in the prose fields (a description that says "120
    tjänstebilar" holds a number the user may have corrected)."""
    short: dict[str, str] = {}
    names: dict[str, str] = {}
    numbers: dict[str, list[str]] = {}
    profiles = parse_profiles(text).get('profiles') or []
    many = len(profiles) > 1
    for p in profiles:
        top = f"Åtgärd {p.get('position', 1)}" if many else ''
        names[top or 'Åtgärd 1'] = p.get('name') or ''
        for fld in p.get('fields') or []:
            place = ' · '.join(x for x in (top, fld.get('label', '').strip()) if x)
            value = fld.get('value') or ''
            s = _short(value)
            if s is not None:
                short.setdefault(place, s)
            else:
                numbers.setdefault(place, [n.strip() for n in _NUMBER.findall(_plain(value))])
    return short, names, numbers


def change_lines(step: str, before: str | None, after: str | None) -> list[str]:
    """What changed from the version on screen to the new one, in lines the
    report can show. Empty when nothing the program can read changed, or
    when there is no earlier version to compare with."""
    if not before or not after or before.strip() == after.strip():
        return []
    lines: list[str] = []
    if step == 'intake':
        b_short, b_names, b_nums = _profile_fields(before)
        a_short, a_names, a_nums = _profile_fields(after)
        if not b_names and not a_names:
            return []
        lines += _tops(b_names, a_names)
        lines += _values(b_short, a_short)
        for place in sorted(set(b_nums) & set(a_nums)):
            if b_nums[place] != a_nums[place]:
                lines.append(f"{place}: talen i texten {_list(b_nums[place])} → {_list(a_nums[place])}")
        return lines
    b_fields, b_tops = fields(before)
    a_fields, a_tops = fields(after)
    lines += _tops(b_tops, a_tops)
    lines += _values(b_fields, a_fields, gone=set(b_tops) - set(a_tops), new=set(a_tops) - set(b_tops))
    return lines


def _list(nums: list[str]) -> str:
    return ', '.join(nums) if nums else '(inga)'


def _tops(before: dict[str, str], after: dict[str, str]) -> list[str]:
    out = []
    for key in sorted(set(after) - set(before), key=_order):
        out.append(f"Ny: {key}" + (f" ({after[key]})" if after[key] else ''))
    for key in sorted(set(before) - set(after), key=_order):
        out.append(f"Borttagen: {key}" + (f" ({before[key]})" if before[key] else ''))
    for key in sorted(set(before) & set(after), key=_order):
        if before[key] and after[key] and before[key].strip() != after[key].strip():
            out.append(f"{key}: namnet {before[key]} → {after[key]}")
    return out


def _order(key: str):
    m = re.search(r'(\d+)$', key)
    return (key.split()[0], int(m.group(1)) if m else 0)


def _values(before: dict[str, str], after: dict[str, str], gone: set[str] = frozenset(),
            new: set[str] = frozenset()) -> list[str]:
    """Changed values first, then values that appeared or went away. Fields
    under a driver that itself appeared or went away are said by that line."""
    under = lambda place, tops: any(place.startswith(t + ' · ') for t in tops)  # noqa: E731
    changed = [f"{p}: {before[p]} → {after[p]}" for p in before
               if p in after and not _same(before[p], after[p])]
    added = [f"{p}: {after[p]} (ny uppgift)" for p in after if p not in before and not under(p, new)]
    removed = [f"{p}: {before[p]} (togs bort)" for p in before if p not in after and not under(p, gone)]
    return changed + added + removed


# ---------- the section ----------

def _text(value, cap: int, what: str) -> str:
    if value is None:
        return ''
    if not isinstance(value, str):
        raise CorrectionError(f'{what} ska vara text.')
    # Every kind of line break becomes \n first: _quote splits on \n only,
    # and a lone \r (or U+2028) would otherwise end the quote in the page,
    # which reads it as a break, and let the rest open a heading. Control
    # characters other than line breaks and tabs have no place in a report
    # and can hide text in a terminal or an export.
    value = re.sub(r'\r\n?|[\x85\u2028\u2029]', '\n', value)
    value = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', value).strip()
    if len(value) > cap:
        value = value[:cap].rstrip() + f' […] (förkortad, {len(value)} tecken)'
    return value


def clean(corrections) -> list[dict]:
    """The corrections the page sent, checked and trimmed. Raises
    CorrectionError on a shape that is not a list of corrections."""
    if corrections is None:
        return []
    if not isinstance(corrections, list):
        raise CorrectionError('corrections ska vara en lista.')
    if len(corrections) > MAX_SENT:
        raise CorrectionError(f'Högst {MAX_SENT} korrigeringar per rapport.')
    out = []
    for c in corrections:
        if not isinstance(c, dict):
            raise CorrectionError('En korrigering ska vara ett objekt.')
        step = c.get('step')
        if step not in STEP_TITLES:
            raise CorrectionError(f'Okänt steg i en korrigering: {step!r}.')
        changes = c.get('changes') or []
        if not isinstance(changes, list):
            raise CorrectionError('changes ska vara en lista med text.')
        outcome = c.get('outcome') or 'ny version'
        if outcome not in OUTCOMES:
            raise CorrectionError(f'Okänt utfall i en korrigering: {outcome!r}.')
        out.append({
            'step': step,
            'text': _text(c.get('text'), MAX_TEXT, 'text'),
            'reply': _text(c.get('reply'), MAX_REPLY, 'reply'),
            'changes': [_text(x, MAX_CHANGE, 'En ändring').replace('\n', ' ') for x in changes if x],
            'outcome': outcome,
        })
    return out


def _quote(text: str) -> list[str]:
    return ['> ' + line if line.strip() else '>' for line in text.split('\n')]


def render(corrections) -> str:
    """The section, from what the page collected (see clean). With no
    corrections, the heading and one line saying so."""
    entries = clean(corrections)
    if not entries:
        return f"{HEADING}\n\n{NONE_LINE}\n"
    out = [HEADING, '', INTRO]
    if len(entries) > MAX_ENTRIES:
        out += ['', f"Användaren gjorde {len(entries)} korrigeringar. Rapporten visar de {MAX_ENTRIES} första."]
        entries = entries[:MAX_ENTRIES]
    for i, c in enumerate(entries, 1):
        out += ['', f"### {i}. {STEP_TITLES[c['step']]}", '']
        recalc = c['step'] == 'kalkyl'
        out += [LABEL_RECALC if recalc else LABEL_WROTE, '']
        out += _quote(c['text'] or '(tomt)')
        if not recalc:
            out += ['']
            if c['reply']:
                out += [LABEL_REPLY, ''] + _quote(c['reply'])
            else:
                out += [NO_REPLY]
        out += ['']
        if c['outcome'] == 'oförändrad':
            out += [KEPT]
            continue
        out += [LABEL_CHANGED, '']
        shown = c['changes'][:SHOWN_CHANGES]
        out += [f"- {x}" for x in shown] or [f"- {NO_VALUES}"]
        if len(c['changes']) > SHOWN_CHANGES:
            out += [f"- och {len(c['changes']) - SHOWN_CHANGES} värden till"]
    return '\n'.join(out) + '\n'


def summary(corrections) -> str:
    """A short line for the report view: how many, and in which steps."""
    entries = clean(corrections)
    if not entries:
        return 'Inga korrigeringar.'
    steps = []
    for c in entries:
        if STEP_TITLES[c['step']] not in steps:
            steps.append(STEP_TITLES[c['step']])
    return f"{len(entries)} {'korrigering' if len(entries) == 1 else 'korrigeringar'}: {', '.join(steps)}."


# ---------- reading it back ----------

_ENTRY = re.compile(r'^### (\d+)\. (.+?)\s*$')
_TITLE_TO_STEP = {v: k for k, v in STEP_TITLES.items()}


# "och 3 värden till", which render writes past SHOWN_CHANGES.
_MORE = re.compile(r'^och \d+ värden till$')


def parse(markdown: str) -> list[dict] | None:
    """The corrections in a saved report: a list of {number, step, title,
    text, reply, changes, outcome}, [] for a report whose section says there
    were none, and None for a report without the section (saved before 1.2).

    Reads the last section of that name, which is the one the program
    appended; quoted lines never start a heading, so a comment cannot open
    an entry of its own."""
    if not markdown:
        return None
    start = markdown.rfind('\n' + HEADING + '\n') + 1
    if start == 0 and not markdown.startswith(HEADING + '\n'):
        return None
    body = markdown[start:].split('\n')[1:]
    entries: list[dict] = []
    cur = None
    part = None
    for line in body:
        if line.startswith('## ') and not line.startswith('### '):
            break
        m = _ENTRY.match(line)
        if m:
            cur = {'number': int(m.group(1)), 'title': m.group(2),
                   'step': _TITLE_TO_STEP.get(m.group(2)), 'text': [], 'reply': [],
                   'changes': [], 'outcome': 'ny version'}
            entries.append(cur)
            part = None
            continue
        if cur is None:
            continue
        s = line.strip()
        if s in (LABEL_WROTE, LABEL_RECALC):
            part = 'text'
        elif s == LABEL_REPLY:
            part = 'reply'
        elif s == LABEL_CHANGED:
            part = 'changes'
        elif s == KEPT:
            cur['outcome'] = 'oförändrad'
            part = None
        elif s == NO_REPLY:
            part = None
        elif part in ('text', 'reply') and (line.startswith('>')):
            cur[part].append(line[2:] if line.startswith('> ') else '')
        elif part == 'changes' and line.startswith('- '):
            item = line[2:].strip()
            if item != NO_VALUES and not _MORE.match(item):
                cur['changes'].append(item)
    for c in entries:
        c['text'] = '\n'.join(c['text']).strip()
        c['reply'] = '\n'.join(c['reply']).strip()
    return entries
