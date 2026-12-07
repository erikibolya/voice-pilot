# Živý hovor — Gemini 4 Live + DeepSeek worker

Stav: **živý hovor s potlačením ozvěny a obnovitelnou session**. Hlasová
vrstva a worker jsou hotové a testované; napojení do okna a přepínač
v nastavení přijdou v dalším kroku. Zatím se spouští z terminálu přes
`run.py --live`.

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
      ▲   (echo gate)          │
      │                        │ delegate_task (NON_BLOCKING)
      │                        ▼
      │              Worker: OpenCode + DeepSeek
      │              UI Automation, klikání, potvrzení
      │                        │
      │                        │ výsledek
      │                        ▼
reproduktory ◄──── Gemini 4 Live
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

## Ozvěna a sluchátka

Gemini Live slyší i vlastní hlas z reproduktorů. Bez ošetření se může
přerušit, protože si myslí, že mluví uživatel. `LiveSession` proto zná
**playback-aware echo gate**: dokud má ve výstupním bufferu zvuk (plus
krátký dozvuk zařízení a místnosti), posílá do Gemini ticho místo
mikrofonu. Mikrofon se otevře, jakmile přehrávání dohraje.

Chování se nastavuje v `config.json`:

```json
{
  "live_echo_suppression": "auto",
  "live_echo_guard_ms": 350
}
```

| Hodnota | Kdy použít |
|---|---|
| `"auto"` (výchozí) | Podle názvu výstupního zařízení pozná sluchátka a tam gate vypne. Reproduktory nechá chráněné. |
| `"gate"` | Vždy ztlumit mikrofon během přehrávání. Vhodné pro reproduktory a sdílené místnosti. |
| `"off"` | Mikrofon jde vždy dál. Vhodné pro sluchátka s vlastním AEC, kde má fungovat barge-in (přerušení řečí). |

`live_echo_guard_ms` je dozvuk po konci přehrávání. Když model na
reproduktorech stále slyší sám sebe, zvyš ho (např. na `500`). Když je
naopak mikrofon zbytečně dlouho zavřený, sniž ho.

## Dlouhý hovor a obnovení

Audio session Gemini má přibližně **15minutový limit**. Živý hovor to
řeší sám:

- `LiveSession` drží nejnovější `session_resumption` handle a při
  `go_away` se okamžitě připojí znovu se stejným kontextem.
- Když se během reconnectu dokončí worker, jeho `FunctionResponse`
  zůstane ve frontě a pošle se, jakmile je nová session připravená.
  Mapování task → function call se do té doby nezahazuje.
- Každé dokončené kolo se ukládá i lokálně (`ConversationMemory`).
  Když server handle odmítne, nová session dostane krátký přehled
  dosavadního hovoru, takže ani 20+ minutový hovor neztratí téma.

## Co uslyšíš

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

## Omezení

- **Echo gate není WebRTC AEC.** Ztlumí mikrofon během přehrávání, takže
  na reproduktorech nefunguje barge-in (přerušení řečí) uprostřed
  odpovědi. Pro barge-in použij sluchátka a `live_echo_suppression:
  "off"`; skutečný AEC (adaptivní filtr) je možné doplnit později.
- **Handle může vypršet.** Když Google resumption handle odmítne,
  navážeme novou session z lokálního přehledu. Ten drží jen posledních
  40 kol / 8000 znaků, ne celou historii.
- **Potvrzení** běží v terminálu (`a/N`). V okně ho nahradí stávající
  Ctrl+Alt+Enter panel.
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
loop, odmítnutí nevratné akce bez potvrzení, limit kroků, playback
gating, reconnect na `go_away` s resumption handlem, doručení pending
výsledků po reconnectu (právě jednou i při souběhu s dokončeným
workerem) a kontext 20+ minutového hovoru. Skutečné
připojení k Gemini a mikrofon se testují ručně přes `run.py --live`.
