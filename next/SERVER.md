# CAIA för flera kommuner på en server

För den som ska köra CAIA åt en eller flera kommuner, till exempel en kommuns IT-avdelning eller en gemensam förvaltare. Allt körs i Docker på en vanlig Linuxserver. Ett kommando lägger upp en kommun ur öppna data, ett startar allt och ett säger hur det mår och vad det har kostat.

Varje kommun får en egen installation: egen adress, egen inloggning, egen AI-nyckel och egna data. Koden och servern delar de på. Vill ni hellre installera för hand, utan Docker, finns [INSTALL.md](INSTALL.md). Där står också vad varje inställning betyder.

## Vad ni behöver

- En Linuxserver med [Docker Engine](https://docs.docker.com/engine/install/) (Compose 2.30 eller senare), git och Python 3.11 eller senare. En kommun tar ungefär 100 MB minne när ingen räknar.
- Port 80 och 443 öppna in till servern, och inget annat som lyssnar på dem.
- Ett domännamn per kommun som pekar på servern med en A-post (IPv4). Lägg ingen AAAA-post: CAIA svarar bara på IPv4 här, se sist i guiden. Certifikaten för HTTPS hämtas och förnyas automatiskt, från Let's Encrypt.
- En nyckel från [openrouter.ai](https://openrouter.ai) per kommun. Se [INSTALL.md, steg 3](INSTALL.md#3-openrouter) för kreditgräns, datalagring och EU.
- Utgående trafik till GitHub, Docker Hub, PyPI, Let's Encrypt, OpenRouter, SCB och SMHI, och till Supabase om ni använder det.

## Kom igång

```
sudo git clone https://github.com/karlstadskommun/caia.git /opt/caia
cd /opt/caia/next/deploy/server
sudo python3 caia_server.py ny Eskilstuna --adress caia.eskilstuna.se --plan "Klimatplan för Eskilstuna"
```

Det bygger CAIA och gör en kommunprofil ur SCB:s och SMHI:s öppna data: utsläpp per sektor och år, energi i bostäder och folkmängd. Den ligger sedan i `/srv/caia/kommuner/eskilstuna/`. Filen `kommun/KALLOR.md` där säger vad profilen bygger på och vad som saknas.

Skriv in kommunens nyckel på raden `OPENROUTER_API_KEY` i `/srv/caia/kommuner/eskilstuna/caia.env`. Lösenordet till sidan står i samma fil. Starta sedan:

```
sudo python3 caia_server.py start
```

Nästa kommun läggs upp likadant, med ett nytt `ny` och ett nytt `start`.

**Prova utan domän:** skriv `--adress localhost:8091`. Då svarar CAIA bara på samma dator, på `http://localhost:8091`. Använd Chrome eller Firefox: Safari sparar inte inloggningen över http.

## Hur mår det, och vad kostar det

```
sudo python3 caia_server.py status
```

Per kommun står det om sidan svarar, om en analys kräver inloggning, och vad kommunens AI-nyckel har förbrukat den här månaden, totalt och hur mycket som är kvar till gränsen. Kommandot avslutas med felkod om något är fel, så det går att köra från en övervakning. Så här kan det se ut:

```
OK  eskilstuna  https://caia.eskilstuna.se
      i gång, inloggning med lösenord
      AI-nyckel: 12,40 USD den här månaden, 31,05 totalt, 87,60 av 100,00 kvar
```

## Inloggning och sparade analyser

En ny kommun har ett gemensamt lösenord, och då sparas inga analyser i CAIA. Användaren laddar ner rapporten i stället. Vill kommunen ha personliga konton och sparade analyser: följ [INSTALL.md, steg 4 A](INSTALL.md#4-inloggning), fyll i de tre sista raderna i `caia.env` och kör `start`. Ett eget Supabase-projekt per kommun håller konton och rapporter åtskilda.

## Ändra, uppdatera, ta bort

| Vad | Gör så här |
|---|---|
| Ändra en inställning eller profilen | Ändra i `/srv/caia/kommuner/<kommun>/` och kör `start`. Bara den kommunen startas om. |
| Ny version av CAIA | `sudo git -C /opt/caia pull` och sedan `start --uppdatera`. Alla startas om. Kommunernas filer rörs inte. Läs ändringsloggen först. |
| Säkerhetsuppdateringar | `start --uppdatera` en gång i månaden, även utan ny version av CAIA. Det hämtar nya versioner av Python- och Caddy-avbilderna. Servern själv uppdaterar ni som vanligt. |
| Ta bort en kommun | Flytta ut mappen `/srv/caia/kommuner/<kommun>` och kör `start`. Var det den sista: stäng av allt i stället. |
| Stänga av allt | `cd /srv/caia && sudo docker compose down` |
| Egen profil i stället för öppna data | `ny --profil <mapp> --adress <domän>`. Formatet står i [docs/DATAFORMAT.md](../docs/DATAFORMAT.md). |

En omstart avbryter de analyser som pågår. Det gör också en ny kommun, eftersom proxyn framför alla startas om då. Gör det när ingen räknar.

**Säkerhetskopiera `/srv/caia/kommuner`.** Där finns allt som är kommunernas eget, även nycklar och lösenord, så kopian ska skyddas därefter. Sparade analyser ligger i Supabase och kopieras där.

## Om något är fel

`status` säger vilken kommun det gäller och varför den inte startar. En trasig profil fäller bara sin egen kommun. Saknas en fil i en kommuns mapp, eller har mappen fel namn, stannar `start` innan något ändras, och det som kör fortsätter köra. Hela loggen:

```
cd /srv/caia && sudo docker compose logs --tail 50 caia-eskilstuna
```

- **Webbläsaren varnar för certifikatet:** domänen pekar inte på servern, eller så är port 80 eller 443 stängd. `docker compose logs caddy` säger vilket.
- **`permission denied` när CAIA läser profilen:** filer ni lagt till ska kunna läsas av alla, `sudo chmod -R a+rX /srv/caia/kommuner/<kommun>/kommun`. Låt `caia.env` vara som den är.

## Bra att veta

- Varje kommun körs i en egen container, som en användare utan rättigheter, med skrivskyddat filsystem och på ett eget nät. Kommunerna når inte varandra, bara proxyn når dem.
- Loggen per kommun är högst 50 MB, sedan skrivs det äldsta över. Den kan innehålla stycken ur en analys (INSTALL.md, steg 6). Proxyn för ingen besökslogg.
- Använd vanliga Docker, inte *rootless*. Med rootless ser proxyn samma adress för alla besökare, och då kan en person som skriver fel lösenord fem gånger stänga ute alla i tio minuter.
- CAIA lyssnar bara på IPv4. Med IPv6 ser proxyn samma adress för alla besökare, med samma följd som ovan.
- Står det en annan proxy framför servern, till exempel en lastbalanserare, gäller samma sak: CAIA ser bara den proxyns adress. Den uppsättningen stöds inte här än.
- `compose.yaml` och `caddy/Caddyfile` skrivs om vid varje `start`. Ändra inte i dem.
