# Živý hovor — Gemini 4 Live + DeepSeek worker

Stav: **živý hovor jde z okna i z terminálu**. Hlasová vrstva, worker,
tlačítko **Živý hovor** a nastavení Gemini Live jsou hotové a testované.
Z terminálu se pořád dá použít `run.py --live`.

## Proč jiný režim

Dnešní diktování je dávkové:

```
mikrofon → Whisper → UI Automation → DeepSeek → edge-tts
```

Jedno kolo trvá ~4,5 s a nedá se do něj mluvit. Živý hovor potřebuje
plný duplex, přerušování a odpověď do půl sekundy. To umí nativní
audio model, ne Whisper + TTS.

## Architektura

```
mikrofon ──16 kHz PCM──► Gemini 4 Live
                              │
                              │ delegate_task (NON_BLOCKING)
                              ▼
                    Worker: OpenCode + DeepSeek
                    UI Automation, klikání, potvrzení
                              │
                              │ výsledek
                              ▼
                    Gemini 4 Live ──► reproduktory
```

Hlasový model **nikdy nekliká sám**. Dostane jen tři vysoké nástroje:

| Nástroj | Význam |
|---|---|
| `delegate_task` | Předá úkol workerovi. Běží asynchronně, výsledek přijde později. |
| `get_task_status` | Co worker právě dělá. |
| `cancel_task` | Zruší běžící úkol. |

Worker používá stávající `Brain.next_step` a `actions.execute`, takže
platí všechny pojistky: prvky mají čísla, nevratné akce čekají na
potvrzení a kliknutí na posunuté souřadnice se neprovede.

## Nastavení

1. Získej Gemini API klíč na <https://aistudio.google.com/apikey>.
2. Nastav ho jednou z cest:

   ```bash
   # Windows (Git Bash)
   export GEMINI_API_KEY="..."
   ```

   nebo do `config.json` vedle aplikace:

   ```json
   {
     "live_api_key_file": "C:\\Users\\eriki\\.config\\voice-pilot\\gemini.key"
   }
   ```

   Soubor s klíčem drž mimo repo.

3. Ověř nastavení:

   ```bash
   .venv\Scripts\python.exe run.py --live-check
   ```

4. Spusť hovor:

   ```bash
   .venv\Scripts\python.exe run.py --live
   ```

## Co uvidíš a uslyšíš

V okně se po zapnutí **Živý hovor** objeví karta se stavem (poslouchám /
přemýšlím / mluvím), průběžným přepisem tvé řeči a odpovědi a stavem
workeru. V terminálu platí:

- `ty: …` — průběžný přepis tvé řeči.
- `pilot: …` — průběžný přepis odpovědi.
- `→ delegate [id]: …` — co dostal worker.
- `[worker] …` — důležité stavy workeru.

Mluv česky. Gemini má `language_code: cs-CZ` a český přepis.

## Cena

Gemini 4 Live se platí za audio tokeny:

| | Cena |
|---|---|
| Vstup (poslouchání) | $0,005 / min |
| Výstup (mluvení) | $0,018 / min |

Při 30 minutách aktivního hovoru denně to je řádově **$8–10 měsíčně**.
Když mikrofon streamuje i ticho, platíš i ticho — proto se vyplatí
hovor ukončit, když ho nepotřebuješ.

## Omezení prvního slice

- **15minutový limit** audio session. `LiveSession` se umí připojit znovu
  a použít `session_resumption` handle, ale kontext po delším výpadku
  nemusí být úplný.
- **Ozvěna.** Bez sluchátek může model slyšet sám sebe a přerušit se.
  AEC (echo cancellation) zatím není.
- **Potvrzení.** V okně ho řeší `ConfirmBar` (Ctrl+Alt+Enter provede,
  Ctrl+Alt+Esc zruší), v terminálu `a/N`.
- **Jeden úkol najednou.** Když worker běží, druhý `delegate_task`
  vrátí `busy`.
- **Jedna akce na krok.** Worker provede první akci z plánu, podívá se
  znovu a nechá model naplánovat zbytek. Je to pomalejší než dávka, ale
  bezpečnější, když se obrazovka mezi rozhodnutím a kliknutím změní.
- **Model nevidí obrazovku.** Vidí ji worker přes UI Automation.
  Obrazovka se dá doplnit později přes `send_realtime_input(video=…)`.

## Přepnutí zpět

Normální `run.py` bez přepínače používá dál Whisper + edge-tts. `F9`
zůstává diktování; když zrovna běží živý hovor, F9 ho ukončí a přepne na
diktování. `Ctrl+Alt+Esc` zruší běžící úkol workeru. Změny modelu, hlasu,
jazyka a cesty ke klíči se dělají v **Nastavení → Živý hovor**.

## Testy

```bash
.venv\Scripts\python.exe -m pytest tests/test_live.py tests/test_live_gui.py -q
```

Pokrývají tvar nástrojů, přepis tool callu, doručení výsledku, worker
loop, odmítnutí nevratné akce bez potvrzení a limit kroků. GUI testy
navíc ověří zapnutí/vypnutí hovoru, úklid zvuku a vláken, chybějící klíč
s přechodem na diktování, události okna, `Ctrl+Alt+Esc` a čekání na
ConfirmBar. Skutečné připojení k Gemini a mikrofon se testují ručně přes
`run.py --live`.
