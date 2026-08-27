# End-user tangibles: co ukázat, co opravit, co nestavět

**Datum:** 2026-08-27 · Syntéza tří výzkumů: trh (primární zdroje, ceny,
SEC/Sacra), inventura repa (268 šablon, viditelnost, tření), ekonomika
template marketplaces. Plné reporty v transkriptech; tohle je akční destilát.

---

## 1. Diagnóza vlastního stavu (ověřeno v kódu)

- **71 z 268 šablon je end-user hmatatelných, jen 5 vyrábí soubor, na který
  se dá podívat** — a všechny 4 `creative` šablony jsou registry sirotci.
  Hub search `ugc` → 0 výsledků; kategorie creative → 0 záznamů.
- **Landing page neukazuje jediný artefakt**; všech 31 screenshotů fotí
  dashboard. „Start here" nabízí marketérovi TAM kalkulačku.
- **Doporučený Docker image nemá node** → všech 67 konektorů v něm mrtvých,
  a `on_failure: skip` z toho dělá zelený běh s nula obrázky.
- `ugc_studio` závisí na nezdokumentované `nano-banana` binárce; `--local`
  únikovka je zmíněná jednou, na řádku 1740 README.
- **`video_to_shorts` a `podcast_to_empire` fabrikují** — 0 ne-LLM kroků,
  LLM „vybírá virální momenty" videa, které nikdy nevidělo.
- Dobrá zpráva: 60/71 hmatatelných běží na samotný Anthropic klíč, vše
  parsuje, a **cassette replay ($0, podepsané) je hotový demo mechanismus,
  který nikdo nepoužívá.**

## 2. Co říká trh (jen tvrdá čísla)

Vzory vítězů: **výstup = soubor, který jde postnout dnes** (nikdy „run");
**vstup = něco, co už mají** (fotka, URL, podcast, meeting — prompt-first
konvertuje 0,86 %, input-first 11,7 %); free tier mrzačí artefakt
(watermark), ne engine; **normální uživatel se nikdy nedotkne platform API**;
kreditový meter. Distribution > capability (Photoroom: $94M ARR, 26 Shopify
recenzí).

Tři kategorie, kde výstup je soubor, vstup mají, nikdo to nerozdává zdarma
a mezi uživatelem a výsledkem nestojí app-review:

1. **Product-photo batch** (Photoroom $94M ARR; ale jeho síla je mobil —
   náš úhel je **dávka přes celý katalog s undo**, tvar, za který merchanti
   prokazatelně platí roky: Hextom 1 035 recenzí, bez slova „AI")
2. **Shorts/klipy** (OpusClip $20M ARR; open source tu CHYBÍ — nejlepší
   repo opuštěné 1/2024; DIY $0.25/klip vs SaaS $0.58–1.24 — „přesně klín
   orchestrátoru"; končit MP4 ke stažení, ne slibem postování)
3. **Meeting notes → akce** (Otter $100M ARR; jediné publikované retention
   číslo v celé studii je odsud; free-bundling teze vyvrácena)

**Oprava z n8n telemetrie (jediný marketplace se skutečnými per-item čísly):**
creator-tangible cluster (AI video generace + auto-publish) je **~26 % živé
poptávky n8n** — šest z top 12 šablon, 280–430k zobrazení — a běží na
**surových HTTP Request nodech** proti Seedance/Veo3/Kling, protože
first-class integrace neexistují. U Zapieru/Make creator media chybí
doopravdy; n8n je jiný trh. Shorts/video studio tedy není jen obhajitelné —
je to **identifikovaná volná dráha**. A největší jednotlivý cluster vůbec:
**Telegram/WhatsApp asistenti** (18,2 % head views, 24,8 % momenta,
nejsilnější důkaz reálné platby v celém korpusu: „$2 500 na Fiverru za
WhatsApp boty") — poptávka převážně mimo US (Indie, Brazílie, MENA); zvážit
jako čtvrté studio.

Buy-vs-build inverze (Reddit 108k postů): meeting notes má nejnižší objem
postů a nejvyšší engagement/post + 5 z top 10 Zapier AI apps = **kupuje se
jako produkt**; lead scrapery se staví a přeprodávají. Pravidlo: pro šablony
následuj Reddit ranking, pro produkt je Reddit tail kontrariánský indikátor.

Marketplace ekonomika: **nikdo nikdy neúspěšně nezaplatil tvůrce šablon**
(GPT Store potichu zavřen 7–8/2026, revenue-share nikdy nespuštěn; 49 % n8n
šablon 0 zobrazení; Gumroad medián 27 prodejů). **Galerie = onboarding
plocha, ne obchod.** Hranice: jednorázové/konverzační patří chatu;
**opakované/triggerované/vícekrokové patří workflow** — to je náš terén.

## 2b. Nejdůležitější zjištění: trh křičí po tom, co jsme právě postavili

Nejvýše hodnocený post celého korpusu (3 277 upvotů): *„AI Agents truth no
one talks about"* — POC→production propast. Dále: „Everything worked in dev.
Nothing worked in production" (851u), reliability/breaks-silently 822 postů.
**Hlasitější poptávka než po jakékoli schopnosti je poptávka po
spolehlivosti a viditelném selhávání.**

To je přesně 0.45–0.48: effect ledger, crash-resume, accept, silent-success,
child scopes. Výzkum to ještě považoval za naši slabinu (stará honest-limits
poznámka) — **už není; je nevyslovená.** Studia dostanou lidi do dveří;
„nerozbije se to v produkci, a když ano, uvidíš to" je důvod zůstat — a
patří to na landing page vedle hero obrázků, formulované jazykem té bolesti.

Vedlejší: HTTP Request je v 53 % top-300 n8n šablon — víc než kterákoli
integrace; HubSpot/Salesforce/Shopify v top 300 **nula**. Šířka konektorů
je slabší příkop, než tvrdí marketing — optimalizovat cestu „prázdné plátno
→ spolehlivý 10-node agent".

## 3. Právní čáry (přesně)

- **16 CFR §465.2**: AI herec vydávající se za zákazníka („koupil jsem a
  změnilo mi to život") je nezákonný — UGC studio smí brand-voice a zjevně
  fiktivního moderátora, **nikdy simulované zákaznické svědectví**. Pokuta
  $53 088/porušení. Naopak §465.1(d): AI-draftované ODPOVĚDI na skutečné
  recenze jsou legální a bez disclosure povinnosti (US federal; EU
  nezkoumáno).
- **YouTube 16. 7. 2026**: „AI obsah z generických šablon budících dojem
  masové produkce" = demonetizace celého kanálu. Faceless-factory šablony
  nestavět.
- Auto-posting ve velkém neslibovat: TikTok/YouTube/IG API bez auditu =
  private-only obsah. Studia končí souborem.

## 4. Akční plán

### A. Do 0.49 („otevři obchod" dostává výlohu) — workstream 6: The Storefront
1. **Tři hero studia s $0 cassette demy na landing page**:
   `glow_up_restore` (before/after — nejsrozumitelnější obrázek v softwaru),
   `action_figure_me` (viralita/pixel), `ugc_studio` (strip 3 produktovek +
   vision-judge skóre = „kontroluje si práci" beze slov). Nahrát kazetu
   jednou, replay navždy, obrázky na web.
2. **Zeď po zdi**: node do runtime Docker stage; nano-banana zdokumentovat
   NEBO nahradit přímým Gemini image API voláním (konektor `gemini` už
   existuje); `--local` do Quickstartu jako PRVNÍ cesta; výstupy do
   `./sandcastle-output/<template>/` místo /tmp; `on_failure: skip` pryč z
   generátorových kroků (tichá zelená s nula obrázky je přesně anti-vzor
   0.47).
3. **Hub**: kategorie **Studios** (creative se konečně použije), featured
   přepnout z market-sizingu na studia, dashboard pack `creative`.
4. **Poctivost**: `video_to_shorts` + `podcast_to_empire` stáhnout nebo
   přejmenovat na plan-only, dokud nejsou skutečné (viz B2).
   `content_calendar` označit „unsourced" nebo dát web tool.

### B. 0.50+ (nová studia podle poptávky)
1. **Catalog Studio** — product-photo BATCH s undo: CSV/Shopify custom-app
   token (bez app review!) → N fotek → dávka → manifest s undo. Tvar,
   za který se platí roky; Photoroom API $0.02/obrázek jako reference ceny.
2. **Clips Studio** — skutečný shorts pipeline: yt-dlp/upload → Whisper
   ($0.006/min) → LLM výběr → ffmpeg střih + titulky → MP4 balík.
   Open-source mezera je tady; končí souborem.
3. **Meeting Studio** — transcript in → recap + akce + follow-up mail out;
   `meeting_recap` (3 kroky, běží dnes) je zárodek.
4. BYO-key zůstává (náš poctivý diferenciátor pro technické), ale **není
   on-ramp** — demo cesta musí fungovat bez zadání klíče (cassette), první
   reálný běh s JEDNÍM klíčem.

### C. Nestavět (s důvody v §2–3 a plných reportech)
Titulky jako produkt · thumbnail A/B · GBP posty · invoice chasing ·
trip planning · AI copywriting/imagery jako merchant-plugin · review
generace · faceless factory · auto-apply na joby · simulovaná testimonia.

## 5. Blokátor, který teď bolí dvojnásob

**Registry intake** (build_registry.py nevidí built-iny; 63 duplikátů pod
vymyšlenými autory; 83 sirotků) byl dosud kosmetický dluh. Teď blokuje
výlohu: studia nejde zviditelnit v hubu, dokud registry neumí přijmout
built-in šablonu. Mechanická oprava (seed manifest) je navržená od 0.47;
čeká na rozhodnutí vlastníka o autorství.
