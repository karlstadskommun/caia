"""deploy/server runs CAIA for several municipalities on one server, by someone
who is not us. These tests need no Docker: they hold the generated files, the
image and the guide to what the code and INSTALL.md say. CI also builds the
image and starts two municipalities (.github/workflows/tests.yml)."""
from __future__ import annotations

import io
import json
import re
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

NEXT = Path(__file__).resolve().parents[1]
SERVER = NEXT / 'deploy' / 'server'
sys.path.insert(0, str(SERVER))
import caia_server as cs  # noqa: E402
import kontroll  # noqa: E402

DOCKERFILE = (SERVER / 'Dockerfile').read_text(encoding='utf-8')
INSTALL = (NEXT / 'INSTALL.md').read_text(encoding='utf-8')
GUIDE = (NEXT / 'SERVER.md').read_text(encoding='utf-8')


def _kommun(mapp: Path, slug: str, adress: str) -> Path:
    d = mapp / 'kommuner' / slug
    (d / 'kommun' / 'data').mkdir(parents=True)
    (d / 'kommun' / 'kommun.toml').write_text(f'slug = "{slug}"\n')
    (d / 'adress').write_text(adress + '\n')
    (d / 'caia.env').write_text(cs.env_text('losen', 'nyckel'))
    return d


def _service(text: str, name: str) -> str:
    """One service's lines in the generated compose file."""
    return re.search(rf'^  {name}:\n((?:    .*\n)+)', text, re.MULTILINE).group(1)


# -------------------------------------------------- same app as INSTALL.md

def test_the_image_starts_the_app_as_the_install_guide_does():
    cmd = json.loads(re.search(r'^CMD (\[.*\])$', DOCKERFILE, re.MULTILINE).group(1))
    guide = re.search(r'ExecStart=\S*/(gunicorn .*)', INSTALL).group(1).split()
    i = guide.index('--bind') + 1
    assert guide[i] == '127.0.0.1:8000'
    guide[i] = '0.0.0.0:8000'  # the proxy is in another container
    assert cmd == guide


def test_the_proxy_outlasts_the_model_call():
    from caia.api_client import REQUEST_TIMEOUT_S
    text = cs.caddyfile([cs.Instans('a', 'caia.a.se', Path('/x'))])
    seconds = int(re.search(r'response_header_timeout (\d+)s', text).group(1))
    assert seconds > REQUEST_TIMEOUT_S


def test_karlstads_profile_never_enters_the_image():
    """Its folder holds files that may not be spread (docs/DATAFORMAT.md)."""
    rules = [r for r in (NEXT / '.dockerignore').read_text().splitlines() if r and r[0] != '#']
    assert rules[0] == '*', 'the list must start from nothing'
    assert rules.index('!src') < rules.index('src/caia/kommuner/*')
    assert [r for r in rules if r.startswith('!src/caia/kommuner')] == ['!src/caia/kommuner/exempel']


def test_the_settings_file_names_only_settings_the_code_reads():
    known = set(re.findall(r'^([A-Z_]+)=', (NEXT / '.env.example').read_text(), re.MULTILINE))
    names = re.findall(r'^([A-Z_]+)=', cs.env_text('a', 'b'), re.MULTILINE)
    assert names and set(names) <= known


# --------------------------------------------------------------- addresses

@pytest.mark.parametrize('given,want', [
    ('caia.eskilstuna.se', 'caia.eskilstuna.se'),
    (' CAIA.Eskilstuna.SE ', 'caia.eskilstuna.se'),
    ('caia.håbo.se', 'caia.xn--hbo-ula.se'),
    ('localhost:8091', 'localhost:8091'),
])
def test_addresses_that_work(given, want):
    assert cs.kolla_adress(given) == want


@pytest.mark.parametrize('bad', [
    'https://caia.se', 'caia.se/x', 'caia', 'caia.se:8443', 'localhost', 'localhost:80', 'localhost:99999',
    '10.0.0.1', 'a.se {\n respond x\n}', 'a.se\nb.se', '*.se', '', '..', '-a.se', 'a b.se', '$HOME.se',
])
def test_addresses_that_are_refused(bad):
    with pytest.raises(cs.ServerError):
        cs.kolla_adress(bad)


def test_two_municipalities_may_not_share_an_address(tmp_path):
    _kommun(tmp_path, 'a', 'caia.a.se')
    _kommun(tmp_path, 'b', 'CAIA.a.se')
    with pytest.raises(cs.ServerError, match='samma adress'):
        cs.instanser(tmp_path)


def test_a_half_made_municipality_is_not_picked_up(tmp_path):
    _kommun(tmp_path, 'a', 'caia.a.se')
    (tmp_path / 'kommuner' / '.ny-x1').mkdir()
    assert [i.slug for i in cs.instanser(tmp_path)] == ['a']
    (tmp_path / 'kommuner' / 'lost+found').mkdir()
    assert [i.slug for i in cs.instanser(tmp_path)] == ['a'], 'not a municipality at all'


@pytest.mark.parametrize('gor_fel', [
    lambda d: (d / 'adress').unlink(),
    lambda d: (d / 'caia.env').unlink(),
    lambda d: (d / 'adress').write_text('https://b'),
    lambda d: d.rename(d.with_name('B.bak')),
])
def test_a_faulty_municipality_stops_start_but_not_status(tmp_path, gor_fel):
    """Left out of the compose file it would be shut down without a word, so
    `start` refuses; `status` still shows the others."""
    _kommun(tmp_path, 'a', 'caia.a.se')
    gor_fel(_kommun(tmp_path, 'b', 'caia.b.se'))
    with pytest.raises(cs.ServerError):
        cs.instanser(tmp_path)
    fel = []
    assert [i.slug for i in cs.instanser(tmp_path, fel)] == ['a']
    assert len(fel) == 1


def test_the_last_municipality_removed_says_how_to_stop(tmp_path, capsys):
    (tmp_path / 'kommuner').mkdir()
    assert cs.main(['--mapp', str(tmp_path), 'start']) == 1
    assert 'compose down' not in capsys.readouterr().err
    (tmp_path / 'compose.yaml').write_text('')
    assert cs.main(['--mapp', str(tmp_path), 'start']) == 1
    assert 'docker compose down' in capsys.readouterr().err


def test_a_taken_name_is_refused_before_anything_is_built(tmp_path, monkeypatch, capsys):
    _kommun(tmp_path, 'a', 'caia.a.se')
    monkeypatch.setattr(cs, 'kor', lambda *a, **k: pytest.fail('docker was called'))
    assert cs.main(['--mapp', str(tmp_path), 'ny', 'Aneby', '--slug', 'a', '--adress', 'caia.b.se']) == 1
    assert 'finns redan' in capsys.readouterr().err


# --------------------------------------------------------- generated files

def test_each_municipality_is_walled_off(tmp_path):
    for slug in ('a', 'b'):
        _kommun(tmp_path, slug, f'caia.{slug}.se')
    inst = cs.instanser(tmp_path)
    text = cs.compose(inst, 'caia', cs.caddyfile(inst))
    for slug, other in (('a', 'b'), ('b', 'a')):
        s = _service(text, f'caia-{slug}')
        assert f'networks: [caia-{slug}]' in s
        assert f'./kommuner/{slug}/caia.env' in s and f'./kommuner/{slug}/kommun:/kommun:ro' in s
        assert f'kommuner/{other}/' not in s
        assert 'ports:' not in s, 'only the proxy is reachable from outside'
        for line in ('read_only: true', 'cap_drop: [ALL]', "'no-new-privileges:true'", 'format: raw'):
            assert line in s
    assert 'networks: [caia-a, caia-b]' in _service(text, 'caddy')


def test_a_trial_on_localhost_opens_nothing_to_the_outside(tmp_path):
    _kommun(tmp_path, 'a', 'localhost:8091')
    inst = cs.instanser(tmp_path)
    caddy = cs.caddyfile(inst)
    assert "ports: ['127.0.0.1:8091:8091']\n" in _service(cs.compose(inst, 'p', caddy), 'caddy')
    assert 'http://localhost:8091 {' in caddy and 'Strict-Transport-Security' not in caddy


def test_a_domain_is_served_over_https_only(tmp_path):
    _kommun(tmp_path, 'a', 'caia.a.se')
    inst = cs.instanser(tmp_path)
    caddy = cs.caddyfile(inst)
    assert 'https://caia.a.se {' in caddy and 'Strict-Transport-Security' in caddy
    # Not on IPv6, where every visitor would share one address and one lockout.
    ports = re.search(r'ports: \[(.*)\]', _service(cs.compose(inst, 'p', caddy), 'caddy')).group(1)
    assert ports.split(', ') == ["'0.0.0.0:80:80'", "'0.0.0.0:443:443'", "'0.0.0.0:443:443/udp'"]


def test_names_that_yaml_reads_as_something_else(tmp_path):
    """A folder called 0484 or null: no name in the file stands alone, where
    YAML would read a number or nothing. CI starts one called 0484."""
    _kommun(tmp_path, '0484', 'caia.a.se')
    inst = cs.instanser(tmp_path)
    text = cs.compose(inst, '0484', cs.caddyfile(inst))
    assert "name: '0484'\n" in text
    assert not re.search(r"^\s*0484:|[\[ ]0484[\],\n]", text, re.MULTILINE)


def test_no_secret_is_written_to_the_generated_files(tmp_path):
    d = _kommun(tmp_path, 'a', 'caia.a.se')
    (d / 'caia.env').write_text(cs.env_text('hemligt', 'hemlig-nyckel'))
    inst = cs.instanser(tmp_path)
    assert 'hemlig' not in cs.compose(inst, 'p', cs.caddyfile(inst)) + cs.caddyfile(inst)


def test_only_a_changed_profile_replaces_its_container(tmp_path):
    for slug in ('a', 'b'):
        _kommun(tmp_path, slug, f'caia.{slug}.se')

    def labels():
        inst = cs.instanser(tmp_path)
        text = cs.compose(inst, 'p', cs.caddyfile(inst))
        return [re.search(r"caia.profil: '(\w+)'", _service(text, f'caia-{s}')).group(1) for s in 'ab']
    before = labels()
    assert labels() == before
    (tmp_path / 'kommuner' / 'a' / 'kommun' / 'data' / 'x.csv').write_text('1')
    after = labels()
    assert after[0] != before[0] and after[1] == before[1]


def test_secrets_are_readable_by_the_owner_only(tmp_path):
    f = tmp_path / 'caia.env'
    f.write_text('gammal')
    f.chmod(0o644)
    cs.skriv(f, 'ny', 0o600)
    assert f.stat().st_mode & 0o777 == 0o600 and f.read_text() == 'ny'
    assert not list(tmp_path.glob('*.tmp'))


# ----------------------------------------------------------------- unpacking

def _tar(*members) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w') as t:
        for name, kind, link in members:
            m = tarfile.TarInfo(name)
            m.type, m.linkname = kind, link
            data = b'x' if kind == tarfile.REGTYPE else b''
            m.size = len(data)
            t.addfile(m, io.BytesIO(data))
    return buf.getvalue()


def test_the_profile_is_unpacked_as_plain_files(tmp_path):
    cs.packa_upp(_tar(('./data', tarfile.DIRTYPE, ''), ('./data/a.csv', tarfile.REGTYPE, '')), tmp_path)
    assert (tmp_path / 'data' / 'a.csv').read_bytes() == b'x'


@pytest.mark.parametrize('member', [
    ('../ute', tarfile.REGTYPE, ''), ('/etc/ute', tarfile.REGTYPE, ''), ('a/../../ute', tarfile.REGTYPE, ''),
    ('lank', tarfile.SYMTYPE, '/etc/passwd'), ('lank', tarfile.LNKTYPE, 'x'),
])
def test_nothing_lands_outside_the_profile(tmp_path, member):
    d = tmp_path / 'in'
    d.mkdir()
    with pytest.raises(cs.ServerError):
        cs.packa_upp(_tar(member), d)
    assert not list(d.iterdir()) and not (tmp_path / 'ute').exists()


# -------------------------------------------------------------------- status

def _svar(**andra):
    return {'sida': 302, 'utan_inloggning': 401, 'inloggning': 'lösenord',
            'nyckel': {'lage': 'ok', 'anvant': 31.054, 'manad': 12.4, 'tak': 100, 'kvar': 87.6}, **andra}


def test_status_of_a_working_municipality():
    ok, lines = cs.bedom(_svar())
    assert ok
    assert lines[-1] == 'AI-nyckel: 12,40 USD den här månaden, 31,05 totalt, 87,60 av 100,00 kvar'
    assert lines[-1] in GUIDE, 'the guide shows this line'


@pytest.mark.parametrize('svar,word', [
    (None, 'STÅR STILL'),
    (_svar(sida=500), 'SVARAR MED FEL (500)'),
    (_svar(sida=None), 'SVARAR INTE'),
    (_svar(utan_inloggning=None), 'gick inte att kontrollera'),
    (_svar(utan_inloggning=200), 'INLOGGNINGEN ÄR FEL'),
    (_svar(inloggning='ingen'), 'INLOGGNINGEN ÄR FEL'),
    (_svar(nyckel={'lage': 'saknas'}), 'SAKNAS'),
    (_svar(nyckel={'lage': 'nekad', 'kod': 401}), 'NEKAD'),
])
def test_status_says_what_is_wrong(svar, word):
    ok, lines = cs.bedom(svar)
    assert not ok and word in ' '.join(lines)


def test_a_key_that_cannot_be_checked_is_not_called_broken():
    ok, lines = cs.bedom(_svar(nyckel={'lage': 'okänt'}))
    assert ok and 'går inte att kontrollera' in lines[-1]


def test_a_key_without_a_limit_is_pointed_out():
    n = {'lage': 'ok', 'anvant': 1, 'manad': 1, 'tak': None, 'kvar': None}
    assert 'INGEN KREDITGRÄNS' in cs.nyckeltext(n)


def test_the_check_never_prints_the_key(monkeypatch, capsys):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'sk-or-hemlig')
    monkeypatch.setattr(kontroll, '_answer', lambda *a: 401)
    monkeypatch.setattr(kontroll.urllib.request, 'urlopen',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('sk-or-hemlig')))
    assert kontroll.main([]) == 0
    ut = capsys.readouterr()
    assert json.loads(ut.out)['nyckel'] == {'lage': 'okänt'}
    assert 'hemlig' not in ut.out + ut.err


# --------------------------------------------------------------------- docker

@pytest.mark.parametrize('version,ok', [('2.30.0', True), ('v2.31.0-desktop.2', True), ('5.7.0', True),
                                        ('2.29.7', False), ('1.29.2', False), ('', False)])
def test_an_old_compose_is_refused(monkeypatch, version, ok):
    """Before 2.30 a "$" in a key was read as a variable, silently."""
    monkeypatch.setattr(cs, 'kor', lambda *a, **k: SimpleNamespace(returncode=0, stdout=version.encode()))
    if ok:
        cs.kolla_docker()
    else:
        with pytest.raises(cs.ServerError):
            cs.kolla_docker()


def test_another_folder_with_the_same_name_is_not_taken_over(monkeypatch):
    ls = json.dumps([{'Name': 'caia', 'ConfigFiles': '/srv/annan/caia/compose.yaml'}]).encode()
    monkeypatch.setattr(cs, 'kor', lambda *a, **k: SimpleNamespace(returncode=0, stdout=ls))
    assert cs._annan_mapp('caia', Path('/srv/caia')) == '/srv/annan/caia/compose.yaml'
    assert cs._annan_mapp('caia', Path('/srv/annan/caia')) is None
    assert cs._annan_mapp('annat', Path('/srv/caia')) is None


def test_the_same_folder_through_a_symlink_is_not_another(monkeypatch, tmp_path):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'lank').symlink_to(tmp_path / 'data')
    ls = json.dumps([{'Name': 'data', 'ConfigFiles': str(tmp_path / 'lank' / 'compose.yaml')}]).encode()
    monkeypatch.setattr(cs, 'kor', lambda *a, **k: SimpleNamespace(returncode=0, stdout=ls))
    assert cs._annan_mapp('data', tmp_path / 'data') is None


# ---------------------------------------------------------------------- guide

def test_the_guide_uses_the_tool_as_it_is():
    commands = re.findall(r'caia_server\.py (.+)', GUIDE)
    assert {c.split()[0] for c in commands} == {'ny', 'start', 'status'}
    assert str(cs.FORVALD_MAPP) == '/srv/caia' and '/srv/caia/kommuner/eskilstuna/' in GUIDE
    assert f'Compose {cs.COMPOSE_MIN[0]}.{cs.COMPOSE_MIN[1]} eller senare' in GUIDE
    for flag in ('--adress', '--plan', '--profil', '--uppdatera'):
        assert flag in GUIDE and f'"{flag}"' in (SERVER / 'caia_server.py').read_text()
    assert 'SERVER.md' in INSTALL
