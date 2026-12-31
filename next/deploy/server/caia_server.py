#!/usr/bin/env python3
"""Run CAIA for one or several municipalities on one server, with Docker.

    python3 caia_server.py ny Eskilstuna --adress caia.eskilstuna.se
    python3 caia_server.py start
    python3 caia_server.py status

`ny` builds the municipality's profile from SCB's and SMHI's open data (the
same tool as tools/ny_kommun.py) and makes a settings file with a generated
password. `start` runs one container per municipality behind one Caddy, which
fetches and renews the HTTPS certificates. `status` says, per municipality,
whether the page answers, whether an analysis needs a login, and what the AI
key has cost. The guide is next/SERVER.md.

Everything that belongs to the municipalities is in one folder outside the
repository (--mapp, default /srv/caia):

    kommuner/<slug>/adress      the address it answers on
    kommuner/<slug>/caia.env    settings and secrets, readable by the owner only
    kommuner/<slug>/kommun/     the profile (kommun.toml, data/, ...)
    compose.yaml, caddy/        written by `start`; edits there are lost

Only Python's standard library, so the server needs Docker and python3.
Messages to the person running it are in Swedish, like the rest of CAIA.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

NEXT = Path(__file__).resolve().parents[2]
DOCKERFILE = Path(__file__).resolve().parent / "Dockerfile"
IMAGE = "caia-server:lokal"
# Not under a home folder: with sudo, that would be another folder than without.
FORVALD_MAPP = Path("/srv/caia")
CADDY_IMAGE = "caddy:2.11-alpine"
# `format: raw` for env_file: a "$" in a key or a password is read as it
# stands. Older versions read it as a variable and change the value silently.
COMPOSE_MIN = (2, 30)
# A step's model call may take 280 s (REQUEST_TIMEOUT_S) and gunicorn allows
# 310 s; the proxy must not give up before them (a test holds them together).
PROXY_TIMEOUT_S = 310

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = re.compile(rf"(?:{_LABEL}\.)+{_LABEL}")
LOCAL = re.compile(r"localhost:(\d{2,5})")


class ServerError(RuntimeError):
    """Something the person running it must fix. The message says what."""


# ------------------------------------------------------------------- instances

@dataclass(frozen=True)
class Instans:
    slug: str
    adress: str
    mapp: Path

    @property
    def tjanst(self) -> str:
        return f"caia-{self.slug}"

    @property
    def lokal_port(self) -> int | None:
        m = LOCAL.fullmatch(self.adress)
        return int(m.group(1)) if m else None

    @property
    def url(self) -> str:
        return f"http://{self.adress}" if self.lokal_port else f"https://{self.adress}"


def kolla_adress(adress: str) -> str:
    """The address as it goes into the Caddyfile, or an error saying why not."""
    a = adress.strip().lower()
    m = LOCAL.fullmatch(a)
    if m:
        if not 1024 <= int(m.group(1)) <= 65535:
            raise ServerError(f"{adress}: porten ska vara mellan 1024 och 65535.")
        return a
    try:
        a = a.encode("idna").decode("ascii")
    except UnicodeError as e:
        raise ServerError(f"{adress!r} går inte att skriva som ett domännamn: {e}") from e
    if len(a) > 253 or not DOMAIN.fullmatch(a) or a.rsplit(".", 1)[1].isdigit():
        raise ServerError(f"{adress!r} är ingen adress. Skriv ett domännamn utan https:// "
                          "(caia.kommun.se), eller localhost:8091 för att prova på samma dator.")
    return a


FILER = ("adress", "caia.env", "kommun/kommun.toml")


def _instans(d: Path) -> Instans:
    if not SLUG.fullmatch(d.name):
        raise ServerError(f"Mappen {d} ska heta något med bara små bokstäver a-z, siffror och "
                          "bindestreck. Är den en kopia: flytta ut den ur kommuner/.")
    for fil in FILER:
        if not (d / fil).is_file():
            raise ServerError(f"{d / fil} saknas.")
    return Instans(d.name, kolla_adress((d / "adress").read_text(encoding="utf-8")), d)


def instanser(mapp: Path, fel: list[str] | None = None) -> list[Instans]:
    """Every municipality in the folder. A faulty one stops `start` before
    anything is touched: leaving it out would shut it down, since `up` removes
    what the compose file no longer names. `status` passes a list for the
    faults and goes on with the others."""
    ut: list[Instans] = []
    for d in sorted((mapp / "kommuner").glob("*")):
        # A folder with none of the files is something else (lost+found, notes).
        if not d.is_dir() or d.name.startswith(".") or not any((d / f).exists() for f in FILER):
            continue
        try:
            ut.append(_instans(d))
        except ServerError as e:
            if fel is None:
                raise
            fel.append(str(e))
    sedda: dict[str, str] = {}
    for i in ut:
        if i.adress in sedda:
            raise ServerError(f"{sedda[i.adress]} och {i.slug} har samma adress, {i.adress}.")
        sedda[i.adress] = i.slug
    return ut


def env_text(losenord: str, nyckel: str) -> str:
    return f"""# Inställningar för den här kommunens CAIA. Alla som finns står i next/INSTALL.md,
# steg 5. Värdena läses som de står: inga citattecken, inga mellanslag runt =.
# Kör `caia_server.py start` efter en ändring.

# Kommunens egen nyckel från openrouter.ai, med en kreditgräns. Krävs för att
# analyserna ska gå. En nyckel per kommun gör att var och en ser sin kostnad.
OPENROUTER_API_KEY=
# eu: anropen stannar i EU hos OpenRouter (kräver deras Business-plan).
CAIA_OPENROUTER_REGION=

# Ett gemensamt lösenord för alla användare. Analyser sparas inte i det läget.
CAIA_PASSWORD={losenord}
CAIA_SECRET_KEY={nyckel}

# Personliga konton och sparade analyser: följ INSTALL.md steg 4 A och fyll i
# de tre raderna. Då används inte lösenordet ovanför.
SUPABASE_URL=
SUPABASE_ANON_KEY=
CAIA_ALLOWED_EMAILS=
"""


# ------------------------------------------------------------- generated files

def _avtryck(root: Path) -> str:
    """Changes when a file in the profile does. CAIA reads the profile when it
    starts, so the container must be replaced then, and only then."""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(root)).encode() + b"\0")
            h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()[:16]


def caddyfile(inst: list[Instans]) -> str:
    delar = ["# Skriven av caia_server.py. Ändringar här försvinner vid nästa start.\n"
             "{\n\tadmin off\n}\n"]
    for i in inst:
        hsts = "" if i.lokal_port else '\theader Strict-Transport-Security "max-age=31536000"\n'
        delar.append(f"""
{i.url} {{
{hsts}\trequest_body {{
\t\tmax_size 5MB
\t}}
\treverse_proxy {i.tjanst}:8000 {{
\t\ttransport http {{
\t\t\tdial_timeout 10s
\t\t\tresponse_header_timeout {PROXY_TIMEOUT_S}s
\t\t}}
\t}}
}}
""")
    return "".join(delar)


def compose(inst: list[Instans], projekt: str, caddy: str) -> str:
    """One service per municipality, each on a network of its own: Caddy
    reaches them all, they do not reach each other."""
    rader = ["# Skriven av caia_server.py. Ändringar här försvinner vid nästa start.",
             f"name: '{projekt}'", "",
             "x-logg: &logg", "  driver: json-file", "  options: {max-size: 10m, max-file: '5'}",
             "", "services:"]
    for i in inst:
        rader += [
            f"  {i.tjanst}:",
            f"    image: {IMAGE}",
            "    pull_policy: never",
            "    restart: unless-stopped",
            "    env_file:",
            f"      - path: ./kommuner/{i.slug}/caia.env",
            "        format: raw",
            "    environment:",
            "      CAIA_KOMMUN_DIR: /kommun",
            "      CAIA_TRUSTED_PROXIES: '1'",
            "    volumes:",
            f"      - ./kommuner/{i.slug}/kommun:/kommun:ro",
            "    labels:",
            f"      caia.profil: '{_avtryck(i.mapp / 'kommun')}'",
            "    read_only: true",
            "    tmpfs: [/tmp]",
            "    cap_drop: [ALL]",
            "    security_opt: ['no-new-privileges:true']",
            "    logging: *logg",
            f"    networks: [{i.tjanst}]",
        ]
    publika = any(not i.lokal_port for i in inst)
    # IPv4 only. Over IPv6 Docker hands Caddy its own address instead of the
    # visitor's, and then five wrong passwords from one lock out everybody.
    portar = ([f"'0.0.0.0:{p}'" for p in ("80:80", "443:443", "443:443/udp")] if publika else [])
    portar += [f"'127.0.0.1:{i.lokal_port}:{i.lokal_port}'" for i in inst if i.lokal_port]
    rader += [
        "  caddy:",
        f"    image: {CADDY_IMAGE}",
        "    restart: unless-stopped",
        f"    ports: [{', '.join(portar)}]",
        "    volumes:",
        "      - ./caddy:/etc/caddy:ro",
        "      - caddy-data:/data",
        "      - caddy-config:/config",
        "    labels:",
        f"      caia.caddyfile: '{hashlib.sha256(caddy.encode()).hexdigest()[:16]}'",
        "    read_only: true",
        "    cap_drop: [ALL]",
        "    cap_add: [NET_BIND_SERVICE]",
        "    security_opt: ['no-new-privileges:true']",
        "    logging: *logg",
        f"    networks: [{', '.join(i.tjanst for i in inst)}]",
        "",
        "networks:",
        *[f"  {i.tjanst}: {{}}" for i in inst],
        "",
        "volumes:",
        "  caddy-data: {}",
        "  caddy-config: {}",
    ]
    return "\n".join(rader) + "\n"


def projektnamn(mapp: Path) -> str:
    namn = re.sub(r"[^a-z0-9_-]+", "-", mapp.name.lower()).strip("-_")
    return namn or "caia-server"


def skriv(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    # Created with its final rights: a secret is never readable in between.
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w",
                   encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, mode)
    tmp.replace(path)


# ---------------------------------------------------------------------- docker

def kor(*arg: str, cwd: Path | None = None, fanga: bool = False, fanga_fel: bool = False,
        kolla: bool = True) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(arg, cwd=cwd, stdout=subprocess.PIPE if fanga else None,
                           stderr=subprocess.PIPE if fanga_fel else None, check=False)
    except FileNotFoundError as e:
        raise ServerError(f"{arg[0]} finns inte på servern. Installera Docker Engine: "
                          "https://docs.docker.com/engine/install/") from e
    if kolla and r.returncode:
        raise ServerError(f"`{' '.join(arg[:3])} ...` misslyckades (se ovan).")
    return r


def kolla_docker() -> None:
    svar = kor("docker", "compose", "version", "--short", fanga=True, kolla=False)
    m = re.match(r"v?(\d+)\.(\d+)", svar.stdout.decode(errors="replace").strip())
    if svar.returncode or not m:
        raise ServerError("`docker compose` svarar inte. Installera Docker Engine med "
                          "Compose-tillägget: https://docs.docker.com/engine/install/")
    if (int(m.group(1)), int(m.group(2))) < COMPOSE_MIN:
        raise ServerError(f"Docker Compose {m.group(0)} är för gammal, "
                          f"{COMPOSE_MIN[0]}.{COMPOSE_MIN[1]} eller nyare behövs.")


def bygg(uppdatera: bool = False) -> None:
    print("Bygger CAIA ...", file=sys.stderr, flush=True)
    kor("docker", "build", "--quiet", *(["--pull"] if uppdatera else []),
        "-t", IMAGE, "-f", str(DOCKERFILE), str(NEXT), fanga=True)


def packa_upp(tar: bytes, dit: Path) -> None:
    """Plain files and folders only, and only below `dit`."""
    with tarfile.open(fileobj=io.BytesIO(tar)) as t:
        for m in t:
            rel = Path(m.name)
            if rel.is_absolute() or ".." in rel.parts or not (m.isfile() or m.isdir()):
                raise ServerError(f"Oväntad fil i profilen: {m.name!r}. Inget skrevs.")
            if m.isdir():
                (dit / rel).mkdir(parents=True, exist_ok=True)
            else:
                (dit / rel).parent.mkdir(parents=True, exist_ok=True)
                (dit / rel).write_bytes(t.extractfile(m).read())


def oppna_for_lasning(root: Path) -> None:
    """The app runs as another user in the container and must read the profile.
    Nothing in it is secret; the secrets are in caia.env."""
    for p in [root, *root.rglob("*")]:
        p.chmod(0o755 if p.is_dir() else 0o644)


def hamta_profil(args: argparse.Namespace, dit: Path) -> None:
    """The profile from open data, made inside the image so that the server
    needs neither the app's Python nor its packages."""
    val = [f"--{n}={v}" for n in ("namn", "plan", "slug") if (v := getattr(args, n)) is not None]
    r = kor("docker", "run", "--rm", "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL",
            "--entrypoint", "sh", IMAGE, "-c",
            'python tools/ny_kommun.py --out /tmp/profil "$@" >&2 && tar -cf - -C /tmp/profil .',
            "sh", *val, "--", args.kommun, fanga=True, fanga_fel=True, kolla=False)
    # The tool talks about its folder inside the container; ours is elsewhere.
    for rad in r.stderr.decode(errors="replace").splitlines():
        if not rad.startswith("Profilen ligger i "):
            print(rad.replace("/tmp/profil", "kommun"), file=sys.stderr)
    if r.returncode:
        raise ServerError("Profilen blev inte av (se ovan). Inget skrevs.")
    packa_upp(r.stdout, dit)


# -------------------------------------------------------------------- commands

def kommandot(mapp: Path, *arg: str) -> str:
    """The line to paste, with --mapp when the folder is not the default."""
    del_ = [] if mapp == FORVALD_MAPP.resolve() else ["--mapp", str(mapp)]
    return shlex.join(["python3", str(Path(__file__).resolve()), *del_, *arg])


def cmd_ny(args: argparse.Namespace) -> int:
    adress = kolla_adress(args.adress)
    if bool(args.kommun) == bool(args.profil):
        raise ServerError("Ange antingen en kommun (öppna data hämtas) eller --profil.")
    for i in instanser(args.mapp):
        if i.adress == adress:
            raise ServerError(f"{i.slug} har redan adressen {adress}.")
    if args.slug and (args.mapp / "kommuner" / args.slug).exists():
        raise ServerError(f"{args.mapp / 'kommuner' / args.slug} finns redan.")
    if args.profil and not (args.profil / "kommun.toml").is_file():
        raise ServerError(f"{args.profil} har ingen kommun.toml.")
    kolla_docker()
    (args.mapp / "kommuner").mkdir(parents=True, exist_ok=True)
    bygg()
    # Built beside its final place and moved in whole, so a run that stops
    # halfway never leaves half a municipality for `start` to pick up.
    arbete = Path(tempfile.mkdtemp(prefix=".ny-", dir=args.mapp / "kommuner"))
    try:
        profil = arbete / "kommun"
        if args.profil:
            shutil.copytree(args.profil, profil)
        else:
            profil.mkdir()
            hamta_profil(args, profil)
        oppna_for_lasning(profil)
        try:
            toml = tomllib.loads((profil / "kommun.toml").read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
            raise ServerError(f"kommun.toml går inte att läsa: {e}") from e
        slug = str(args.slug or toml.get("slug") or "")
        if not SLUG.fullmatch(slug):
            raise ServerError(f"slug {slug!r} duger inte som namn på instansen: bara a-z, 0-9 "
                              "och bindestreck. Välj ett med --slug.")
        mal = args.mapp / "kommuner" / slug
        if mal.exists():
            raise ServerError(f"{mal} finns redan. Välj ett annat namn med --slug, eller ändra "
                              "i den mappen.")
        if args.profil:
            kor("docker", "run", "--rm", "--read-only", "--cap-drop", "ALL", "--network", "none",
                "--mount", f"type=bind,src={profil.resolve()},dst=/kommun,readonly",
                "--workdir", "/app/src", "--entrypoint", "python", IMAGE, "-m", "caia.kommun")
        skriv(arbete / "adress", adress + "\n")
        skriv(arbete / "caia.env", env_text(secrets.token_urlsafe(15), secrets.token_hex(32)), 0o600)
        arbete.chmod(0o755)
        arbete.rename(mal)
    finally:
        shutil.rmtree(arbete, ignore_errors=True)
    print(f"""
{toml.get('namn', slug)} ligger i {mal}

Kvar att göra:
  1. Skriv in kommunens OpenRouter-nyckel på raden OPENROUTER_API_KEY i
     {mal / 'caia.env'}
     Lösenordet till sidan står på raden CAIA_PASSWORD i samma fil.""")
    if not LOCAL.fullmatch(adress):
        print(f"  2. Peka {adress} i DNS till den här servern, och släpp in port 80 och 443.")
        print(f"  3. Kör: {kommandot(args.mapp, 'start')}")
    else:
        print(f"  2. Kör: {kommandot(args.mapp, 'start')}")
    if (mal / "kommun" / "KALLOR.md").is_file():
        print(f"\nVad profilen bygger på och vad som saknas: {mal / 'kommun' / 'KALLOR.md'}")
    return 0


def _annan_mapp(projekt: str, mapp: Path) -> str | None:
    """Another folder already running under the same project name. `up` with
    --remove-orphans would stop its municipalities."""
    svar = kor("docker", "compose", "ls", "--all", "--format", "json", fanga=True)
    for p in json.loads(svar.stdout or b"[]"):
        if p.get("Name") == projekt:
            filer = str(p.get("ConfigFiles", "")).split(",")
            if (mapp / "compose.yaml").resolve() not in [Path(f).resolve() for f in filer]:
                return filer[0]
    return None


def cmd_start(args: argparse.Namespace) -> int:
    inst = instanser(args.mapp)
    if not inst:
        raise ServerError(f"Inga kommuner i {args.mapp}. Lägg upp en med: "
                          "caia_server.py ny <kommun> --adress <domän>"
                          + (f"\nStänga av det som kör: cd {shlex.quote(str(args.mapp))} && docker "
                             "compose down" if (args.mapp / "compose.yaml").is_file() else ""))
    kolla_docker()
    projekt = projektnamn(args.mapp)
    if annan := _annan_mapp(projekt, args.mapp):
        raise ServerError(f"En annan installation kör redan under namnet {projekt}: {annan}. "
                          "Byt namn på den ena mappen.")
    bygg(args.uppdatera)
    caddy = caddyfile(inst)
    skriv(args.mapp / "caddy" / "Caddyfile", caddy)
    (args.mapp / "caddy").chmod(0o755)
    skriv(args.mapp / "compose.yaml", compose(inst, projekt, caddy))
    if args.uppdatera:
        kor("docker", "compose", "pull", "--quiet", "caddy", cwd=args.mapp)
    upp = kor("docker", "compose", "--progress", "quiet", "up", "-d", "--remove-orphans", "--wait",
              "--wait-timeout", "120", cwd=args.mapp, kolla=False)
    ok = visa_status(args.mapp, inst)
    return 0 if ok and not upp.returncode else 1


def _kr(x: object) -> str:
    return f"{float(x):.2f}".replace(".", ",") if isinstance(x, (int, float)) else "?"


def nyckeltext(n: dict) -> str:
    lage = n.get("lage")
    if lage == "saknas":
        return "SAKNAS, inga analyser går (OPENROUTER_API_KEY i caia.env)"
    if lage == "nekad":
        return "NEKAD av OpenRouter, inga analyser går"
    if lage != "ok":
        return "går inte att kontrollera just nu"
    text = f"{_kr(n.get('manad'))} USD den här månaden, {_kr(n.get('anvant'))} totalt"
    if n.get("tak") is None:
        return text + ", INGEN KREDITGRÄNS"
    return text + f", {_kr(n.get('kvar'))} av {_kr(n.get('tak'))} kvar"


def bedom(svar: dict | None) -> tuple[bool, list[str]]:
    """What status prints for one municipality, and whether it can be used."""
    if svar is None:
        return False, ["STÅR STILL"]
    ok, rader = True, []
    if svar["sida"] not in (200, 302):
        ok = False
        rader.append("SIDAN SVARAR INTE" if svar["sida"] is None
                     else f"SIDAN SVARAR MED FEL ({svar['sida']})")
    if svar["utan_inloggning"] is None:
        ok = False
        rader.append("inloggningen gick inte att kontrollera, sidan svarade inte")
    elif svar["inloggning"] == "ingen" or svar["utan_inloggning"] != 401:
        ok = False
        rader.append(f"INLOGGNINGEN ÄR FEL: en analys utan inloggning gav "
                     f"{svar['utan_inloggning']}, ska vara 401")
    if ok:
        rader.append(f"i gång, inloggning med {svar['inloggning']}")
    if svar["nyckel"].get("lage") in ("saknas", "nekad"):
        ok = False
    rader.append(f"AI-nyckel: {nyckeltext(svar['nyckel'])}")
    return ok, rader


def sista_felet(mapp: Path, tjanst: str) -> str | None:
    """Why it stopped, in the app's own words: the last error line in its log."""
    r = subprocess.run(["docker", "compose", "logs", "--no-log-prefix", "--no-color", "--tail", "200",
                        tjanst], cwd=mapp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    fel = [rad for rad in r.stdout.decode(errors="replace").splitlines()
           if re.match(r"[\w.]*(Error|Exception): ", rad)]
    return fel[-1].split(": ", 1)[1][:300] if fel else None


def visa_status(mapp: Path, inst: list[Instans]) -> bool:
    alla_ok = True
    for i in inst:
        r = subprocess.run(["docker", "compose", "exec", "-T", i.tjanst, "python", "/app/kontroll.py"],
                           cwd=mapp, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
        try:
            svar = json.loads(r.stdout) if r.returncode == 0 else None
        except json.JSONDecodeError:
            svar = None
        ok, rader = bedom(svar)
        if svar is None:
            if fel := sista_felet(mapp, i.tjanst):
                rader.append(fel)
            rader.append(f"hela loggen: cd {shlex.quote(str(mapp))} && docker compose logs "
                         f"--tail 50 {i.tjanst}")
        alla_ok = alla_ok and ok
        print(f"\n{'OK ' if ok else 'FEL'} {i.slug}  {i.url}")
        for rad in rader:
            print(f"      {rad}")
    ps = subprocess.run(["docker", "compose", "ps", "--status", "running", "--services"],
                        cwd=mapp, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    if "caddy" not in ps.stdout.decode().split():
        alla_ok = False
        print(f"\nFEL caddy står still, så ingen adress svarar. Se: cd {mapp} && "
              "docker compose logs --tail 20 caddy")
    print()
    return alla_ok


def cmd_status(args: argparse.Namespace) -> int:
    fel: list[str] = []
    inst = instanser(args.mapp, fel)
    if not (inst or fel) or not (args.mapp / "compose.yaml").is_file():
        raise ServerError(f"Inget är startat i {args.mapp}.")
    kolla_docker()
    ok = visa_status(args.mapp, inst)
    for rad in fel:
        print(f"FEL {rad} `start` stannar tills det är rättat.\n")
    return 0 if ok and not fel else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Kör CAIA för en eller flera kommuner på en server. "
                                             "Guide: next/SERVER.md.")
    ap.add_argument("--mapp", type=Path, default=FORVALD_MAPP,
                    help=f"mappen med kommunerna (förval {FORVALD_MAPP})")
    sub = ap.add_subparsers(dest="kommando", required=True)
    ny = sub.add_parser("ny", help="lägg upp en kommun")
    ny.add_argument("kommun", nargs="?",
                    help="kommunens namn (Eskilstuna) eller kommunkod (0484); behövs inte med --profil")
    ny.add_argument("--adress", required=True, help="domännamn (caia.kommun.se), eller "
                    "localhost:8091 för att prova på samma dator")
    ny.add_argument("--plan", help="namnet på kommunens klimatplan")
    ny.add_argument("--namn", help='namnet i löptext, om regeln gissar fel ("Göteborgs Stad")')
    ny.add_argument("--slug", help="instansens korta namn, annars ur ortnamnet")
    ny.add_argument("--profil", type=Path, help="en färdig kommunprofil i stället för öppna data")
    ny.set_defaults(gor=cmd_ny)
    start = sub.add_parser("start", help="starta, eller ta in ändringar")
    start.add_argument("--uppdatera", action="store_true",
                       help="hämta också nya versioner av Python- och Caddy-avbilderna")
    start.set_defaults(gor=cmd_start)
    sub.add_parser("status", help="hur mår varje kommun, och vad har den kostat"
                   ).set_defaults(gor=cmd_status)
    args = ap.parse_args(argv)
    args.mapp = args.mapp.expanduser().resolve()
    try:
        return args.gor(args)
    except ServerError as e:
        print(f"FEL: {e}", file=sys.stderr)
        return 1
    except PermissionError as e:
        print(f"FEL: {e.filename} går inte att läsa eller skriva. Kör kommandot med sudo.",
              file=sys.stderr)
        return 2
    except OSError as e:
        print(f"FEL: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
