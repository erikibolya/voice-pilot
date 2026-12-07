"""Živý hlasový režim: Gemini 4 Live jako uši a hlas, worker jako ruce.

Architektura:

    mikrofon → Gemini 4 Live ── delegate_task ──→ Worker (OpenCode/DeepSeek)
                    ↑                                      │
                    └────────── výsledek ◄─────────────────┘

Hlasový model nikdy nekliká sám. Dostane jen tři vysoké nástroje:
`delegate_task`, `get_task_status` a `cancel_task`. Skutečné ovládání
obrazovky zůstává v `Worker`u a v `actions.py`, včetně potvrzení u
nevratných akcí.
"""

from __future__ import annotations

import asyncio
import base64
import os
import threading
from pathlib import Path
from typing import Callable, Protocol

import sounddevice as sd
from google import genai
from google.genai import types

from .worker import TaskHandle, WorkerBusy

SAMPLE_RATE_IN = 16000
SAMPLE_RATE_OUT = 24000
CHUNK_MS = 20
FRAMES_IN = SAMPLE_RATE_IN * CHUNK_MS // 1000
FRAMES_OUT = SAMPLE_RATE_OUT * CHUNK_MS // 1000

SYSTEM_PROMPT = """\
Jsi Pilot, hlasový asistent běžící na českém Windows. Uživatel na tebe mluví
a ty mu odpovídáš nahlas. Mluv česky, krátce a přirozeně.

Nikdy sám neklikej, nepiš do aplikací ani neotvírej okna. Na každou akci na
počítači použij nástroj `delegate_task`. Ten úkol provede samostatný agent,
který vidí obrazovku a umí ovládat myš a klávesnici.

Pravidla:
- Když je úkol nejasný, zeptej se jednou krátkou otázkou.
- Když agent pracuje, řekni jen „Dělám na tom.“ a nech ho dokončit.
  Neopakuj, co dělá, a nevymýšlej si výsledek.
- Až přijde výsledek, sděl ho jednou větou. Když je to jen kliknutí nebo
  přepnutí okna, můžeš mlčet.
- U nevratných akcí (smazat, odeslat, zaplatit) řekni, že je potřeba
  potvrzení, a počkej. Potvrzení dělá uživatel klávesou, ne ty.
- Když uživatel řekne „stůj“, „zruš to“ nebo „přestaň“, zavolej
  `cancel_task`.
- Když se ptá, co se děje, zavolej `get_task_status`.
- Nevymýšlej si, že je něco hotové, dokud nepřijde výsledek.
"""


class LiveError(RuntimeError):
    pass


class Delegate(Protocol):
    def start(
        self, instruction: str, on_done: Callable[[TaskHandle], None] | None = None
    ) -> TaskHandle: ...

    def status(self, task_id: str | None = None) -> dict: ...

    def cancel(self, task_id: str | None = None) -> bool: ...


# ------------------------------------------------------------------ klíč


def resolve_api_key(cfg) -> str | None:
    """Najde Gemini klíč. Nikdy ho nevrací do logu ani do chybové hlášky."""
    key_file = str(getattr(cfg, "live_api_key_file", "") or "").strip()
    if key_file:
        path = Path(key_file).expanduser()
        if path.exists():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value

    names = [
        str(getattr(cfg, "live_api_key_env", "") or "").strip(),
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ]
    for name in names:
        if name and os.environ.get(name):
            return os.environ[name]
    return None


def preflight(cfg) -> tuple[bool, str]:
    if not resolve_api_key(cfg):
        return False, (
            "Chybí Gemini API klíč.\n"
            "  Nastav proměnnou GEMINI_API_KEY, nebo cestu k souboru s klíčem\n"
            "  do `live_api_key_file` v config.json.\n"
            "  Klíč získáš na https://aistudio.google.com/apikey"
        )
    model = str(getattr(cfg, "live_model", "") or "").strip()
    if not model:
        return False, "V config.json chybí `live_model` (např. gemini-4-live)."
    return True, f"Gemini Live: {model}"


def _append_transcript(buffer: str, chunk: str) -> tuple[str, str]:
    """Přidá přepis a vrátí (nový stav, nový kus).

    Gemini posílá transcription buď po kouscích, nebo celou rostoucí větu.
    Umíme obojí, aby se text v UI nezdvojoval.
    """
    if not chunk:
        return buffer, ""
    if chunk.startswith(buffer):
        return chunk, chunk[len(buffer) :]
    return buffer + chunk, chunk


# ------------------------------------------------------------- nástroje


def delegate_tool() -> types.FunctionDeclaration:
    return types.FunctionDeclaration(
        name="delegate_task",
        description=(
            "Předá úkol ovládacímu agentovi, který vidí obrazovku a umí klikat, "
            "psát a ovládat okna. Použij pro každou akci na počítači. Agent běží "
            "asynchronně; výsledek přijde později."
        ),
        behavior=types.Behavior.NON_BLOCKING,
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "instruction": types.Schema(
                    type=types.Type.STRING,
                    description=(
                        "Co má agent udělat. Česky, konkrétně, včetně názvů "
                        "aplikací, oken a textů, které má použít."
                    ),
                ),
                "destructive": types.Schema(
                    type=types.Type.BOOLEAN,
                    description=(
                        "True, pokud může dojít ke smazání, odeslání, platbě nebo "
                        "jiné nevratné akci."
                    ),
                ),
            },
            required=["instruction"],
        ),
    )


def status_tool() -> types.FunctionDeclaration:
    return types.FunctionDeclaration(
        name="get_task_status",
        description="Vrátí, co právě dělá ovládací agent. Použij, když se uživatel ptá, jak to jde.",
        behavior=types.Behavior.BLOCKING,
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "task_id": types.Schema(
                    type=types.Type.STRING,
                    description="Id úkolu. Když chybí, vrátí se poslední úkol.",
                )
            },
        ),
    )


def cancel_tool() -> types.FunctionDeclaration:
    return types.FunctionDeclaration(
        name="cancel_task",
        description="Zruší běžící úkol ovládacího agenta.",
        behavior=types.Behavior.BLOCKING,
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "task_id": types.Schema(
                    type=types.Type.STRING,
                    description="Id úkolu. Když chybí, zruší se poslední úkol.",
                )
            },
        ),
    )


# ------------------------------------------------------------- session


class LiveSession:
    """Jeden živý hovor s Gemini 4 Live.

    Běží ve vlastním vlákně s vlastním asyncio loopem. Veřejné metody jsou
    bezpečné volat z vlákna UI.
    """

    def __init__(
        self,
        cfg,
        delegate: Delegate,
        on_event: Callable[[dict], None] | None = None,
        api_key: str | None = None,
    ):
        self.cfg = cfg
        self.delegate = delegate
        self.on_event = on_event or (lambda _payload: None)
        self.api_key = api_key or resolve_api_key(cfg)

        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._main_task: asyncio.Task | None = None
        self._session = None
        self._queue: asyncio.Queue | None = None
        self._stop = threading.Event()

        self._in_stream = None
        self._out_stream = None
        self._play_buf = bytearray()
        self._play_lock = threading.Lock()

        self._session_handle: str | None = None
        self._inflight: dict[str, str] = {}  # worker task id -> function call id
        self._inflight_lock = threading.Lock()

        self._heard_buf = ""
        self._answer_buf = ""
        self._state = "idle"

    # ------------------------------------------------------------- API

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def start(self) -> None:
        if self.running:
            return
        self.api_key = self.api_key or resolve_api_key(self.cfg)
        if not self.api_key:
            raise LiveError(
                "Chybí Gemini API klíč. Nastav GEMINI_API_KEY nebo "
                "`live_api_key_file` v config.json."
            )
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._thread_main, daemon=True, name="gemini-live"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        loop = self._loop
        if loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=6)
            self._thread = None
        self._close_audio()
        self._set_state("idle")

    def send_text(self, text: str) -> None:
        """Vloží textový vstup do hovoru (např. z klávesnice)."""
        text = (text or "").strip()
        if not text or self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._send_text(text), self._loop)

    # --------------------------------------------------------- vlákno

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception as exc:  # pragma: no cover - pojistka proti pádu vlákna
            self._emit({"type": "live_state", "value": "error", "detail": str(exc)})
        finally:
            self._close_audio()

    async def _run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._main_task = asyncio.current_task()
        self._queue = asyncio.Queue(maxsize=100)

        client = genai.Client(
            api_key=self.api_key, http_options={"api_version": "v1beta"}
        )
        errors = 0

        while not self._stop.is_set():
            try:
                async with client.aio.live.connect(
                    model=self.cfg.live_model, config=self._connect_config()
                ) as session:
                    self._session = session
                    errors = 0
                    self._open_audio()
                    self._set_state("listening")
                    self._emit({"type": "live_connected", "model": self.cfg.live_model})

                    sender = asyncio.create_task(self._send_loop(session))
                    receiver = asyncio.create_task(self._receive_loop(session))
                    try:
                        done, pending = await asyncio.wait(
                            [sender, receiver], return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in pending:
                            task.cancel()
                        for task in done:
                            exc = task.exception()
                            if exc is not None and not self._stop.is_set():
                                raise exc
                    finally:
                        for task in (sender, receiver):
                            task.cancel()
                        self._session = None
                        self._close_audio()

            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stop.is_set():
                    break
                errors += 1
                self._emit(
                    {"type": "live_state", "value": "error", "detail": str(exc)}
                )
                if errors >= 3:
                    self._emit(
                        {
                            "type": "live_state",
                            "value": "fatal",
                            "detail": f"Opakovaná chyba Gemini Live: {exc}",
                        }
                    )
                    break
                await asyncio.sleep(2.0)

            if self._stop.is_set():
                break
            self._set_state("connecting")
            self._clear_audio_queue()
            await asyncio.sleep(0.5)

    def _clear_audio_queue(self) -> None:
        queue = self._queue
        if queue is None:
            return
        while not queue.empty():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _shutdown(self) -> None:
        task = self._main_task
        if task is not None and not task.done():
            task.cancel()

    async def _send_text(self, text: str) -> None:
        session = self._session
        if session is not None:
            try:
                await session.send_realtime_input(text=text)
            except Exception as exc:
                self._emit({"type": "live_state", "value": "error", "detail": str(exc)})

    # ---------------------------------------------------------- audio

    def _open_audio(self) -> None:
        self._close_audio()
        try:
            self._in_stream = sd.InputStream(
                samplerate=SAMPLE_RATE_IN,
                channels=1,
                dtype="int16",
                blocksize=FRAMES_IN,
                device=getattr(self.cfg, "live_input_device", None),
                callback=self._mic_callback,
            )
            self._in_stream.start()

            self._out_stream = sd.RawOutputStream(
                samplerate=SAMPLE_RATE_OUT,
                channels=1,
                dtype="int16",
                blocksize=FRAMES_OUT,
                device=getattr(self.cfg, "live_output_device", None),
                callback=self._speaker_callback,
            )
            self._out_stream.start()
        except Exception as exc:
            self._close_audio()
            raise LiveError(f"Zvukové zařízení se nepodařilo otevřít: {exc}") from exc

    def _close_audio(self) -> None:
        for name in ("_in_stream", "_out_stream"):
            stream = getattr(self, name, None)
            setattr(self, name, None)
            if stream is not None:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
        self._clear_playback()

    def _mic_callback(self, indata, _frames, _time_info, status) -> None:
        if status:
            return
        loop = self._loop
        if loop is None or self._stop.is_set():
            return
        data = bytes(indata)
        try:
            loop.call_soon_threadsafe(self._enqueue_audio, data)
        except RuntimeError:
            pass

    def _enqueue_audio(self, data: bytes) -> None:
        queue = self._queue
        if queue is None:
            return
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:
                pass

    def _speaker_callback(self, outdata, _frames, _time_info, _status) -> None:
        need = len(outdata)
        with self._play_lock:
            chunk = bytes(self._play_buf[:need])
            del self._play_buf[:need]
        if len(chunk) < need:
            chunk += b"\x00" * (need - len(chunk))
        outdata[:] = chunk

    def _play(self, data: bytes) -> None:
        if not data:
            return
        with self._play_lock:
            self._play_buf.extend(data)
            cap = SAMPLE_RATE_OUT * 2 * 30  # 30 s
            if len(self._play_buf) > cap:
                del self._play_buf[: len(self._play_buf) - cap]

    def _clear_playback(self) -> None:
        with self._play_lock:
            self._play_buf.clear()

    # -------------------------------------------------------- příjem

    async def _send_loop(self, session) -> None:
        queue = self._queue
        if queue is None:
            return
        while not self._stop.is_set():
            chunk = await queue.get()
            if chunk is None:
                break
            await session.send_realtime_input(
                audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
            )

    async def _receive_loop(self, session) -> None:
        async for message in session.receive():
            if self._stop.is_set():
                break

            update = message.session_resumption_update
            if update is not None and update.new_handle:
                self._session_handle = update.new_handle

            if message.go_away is not None:
                self._emit(
                    {
                        "type": "live_state",
                        "value": "reconnecting",
                        "detail": "Session se blíží ke konci, připojuji znovu.",
                    }
                )
                break

            if message.server_content is not None:
                await self._handle_server_content(message.server_content)

            if message.tool_call is not None:
                await self._handle_tool_call(session, message.tool_call)

            if message.tool_call_cancellation is not None:
                self._cancel_function_calls(message.tool_call_cancellation.ids or [])

    async def _handle_server_content(self, content) -> None:
        if content.interrupted:
            self._clear_playback()
            self._answer_buf = ""
            self._set_state("listening")

        if content.input_transcription and content.input_transcription.text:
            self._heard_buf, delta = _append_transcript(
                self._heard_buf, content.input_transcription.text
            )
            if delta:
                self._emit({"type": "heard_delta", "text": delta})

        if content.output_transcription and content.output_transcription.text:
            self._answer_buf, delta = _append_transcript(
                self._answer_buf, content.output_transcription.text
            )
            if delta:
                self._emit({"type": "answer_delta", "text": delta})

        if content.model_turn is not None:
            for part in content.model_turn.parts or []:
                blob = part.inline_data
                if blob is None or not blob.data:
                    continue
                data = blob.data
                if isinstance(data, str):
                    data = base64.b64decode(data)
                self._play(data)
                self._set_state("speaking")

        if content.turn_complete:
            if self._heard_buf.strip():
                self._emit({"type": "heard", "text": self._heard_buf.strip()})
            if self._answer_buf.strip():
                self._emit({"type": "answer", "text": self._answer_buf.strip()})
            self._heard_buf = ""
            self._answer_buf = ""
            self._set_state("listening")
            self._emit({"type": "live_turn_complete"})

    # -------------------------------------------------------- nástroje

    async def _handle_tool_call(self, session, tool_call) -> None:
        responses: list[types.FunctionResponse] = []

        for call in tool_call.function_calls or []:
            name = call.name or ""
            args = call.args or {}

            if name == "delegate_task":
                instruction = str(args.get("instruction") or "").strip()
                if not instruction:
                    responses.append(
                        self._response(call, {"ok": False, "error": "chybí instrukce"})
                    )
                    continue
                try:
                    handle = self.delegate.start(
                        instruction, on_done=self._on_worker_done
                    )
                except WorkerBusy:
                    responses.append(
                        self._response(
                            call,
                            {
                                "ok": False,
                                "error": "busy",
                                "message": "Agent ještě dokončuje předchozí úkol.",
                            },
                        )
                    )
                    continue
                except Exception as exc:
                    responses.append(
                        self._response(call, {"ok": False, "error": str(exc)})
                    )
                    continue

                with self._inflight_lock:
                    self._inflight[handle.id] = call.id
                self._emit(
                    {
                        "type": "tool",
                        "name": name,
                        "instruction": instruction,
                        "task_id": handle.id,
                        "destructive": bool(args.get("destructive", False)),
                    }
                )
                # NON_BLOCKING: odpověď pošleme, až worker skončí.

            elif name == "get_task_status":
                task_id = str(args.get("task_id") or "").strip() or None
                responses.append(self._response(call, self.delegate.status(task_id)))

            elif name == "cancel_task":
                task_id = str(args.get("task_id") or "").strip() or None
                responses.append(
                    self._response(call, {"ok": self.delegate.cancel(task_id)})
                )

            else:
                responses.append(
                    self._response(
                        call, {"ok": False, "error": f"neznámý nástroj {name}"}
                    )
                )

        if responses and self._session is not None:
            await self._session.send_tool_response(function_responses=responses)

    def _response(
        self,
        call,
        payload: dict,
        scheduling: types.FunctionResponseScheduling = (
            types.FunctionResponseScheduling.INTERRUPT
        ),
    ) -> types.FunctionResponse:
        return types.FunctionResponse(
            id=call.id,
            name=call.name,
            response=payload,
            scheduling=scheduling,
        )

    def _cancel_function_calls(self, ids: list[str]) -> None:
        with self._inflight_lock:
            task_ids = [task_id for task_id, fc_id in self._inflight.items() if fc_id in ids]
            for task_id in task_ids:
                self._inflight.pop(task_id, None)
        for task_id in task_ids:
            self.delegate.cancel(task_id)

    def _on_worker_done(self, task: TaskHandle) -> None:
        with self._inflight_lock:
            fc_id = self._inflight.pop(task.id, None)
        if not fc_id or self._loop is None:
            return

        result = task.result
        payload = {
            "ok": bool(result.ok) if result else False,
            "result": result.summary if result else "",
            "cancelled": bool(task.cancelled),
            "status": task.status,
        }
        self._emit(
            {
                "type": "worker_result",
                "task_id": task.id,
                "ok": payload["ok"],
                "text": payload["result"],
                "cancelled": payload["cancelled"],
            }
        )
        response = self._result_response(fc_id, payload)
        try:
            asyncio.run_coroutine_threadsafe(
                self._send_response(response), self._loop
            )
        except RuntimeError:
            pass

    def _result_response(
        self, fc_id: str, payload: dict
    ) -> types.FunctionResponse:
        return types.FunctionResponse(
            id=fc_id,
            name="delegate_task",
            response=payload,
            scheduling=types.FunctionResponseScheduling.WHEN_IDLE,
        )

    async def _send_response(self, response: types.FunctionResponse) -> None:
        session = self._session
        if session is not None:
            try:
                await session.send_tool_response(function_responses=[response])
            except Exception as exc:
                self._emit(
                    {"type": "live_state", "value": "error", "detail": str(exc)}
                )

    # ------------------------------------------------------ nastavení

    def _connect_config(self) -> types.LiveConnectConfig:
        tools = [
            types.Tool(
                function_declarations=[delegate_tool(), status_tool(), cancel_tool()]
            )
        ]
        resumption = None
        if self._session_handle:
            resumption = types.SessionResumptionConfig(handle=self._session_handle)

        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=types.Content(parts=[types.Part(text=SYSTEM_PROMPT)]),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.cfg.live_voice
                    )
                ),
                language_code=self.cfg.live_language,
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(
                language_codes=[self.cfg.live_language]
            ),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            tools=tools,
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.MINIMAL
            ),
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    silence_duration_ms=500,
                    prefix_padding_ms=20,
                )
            ),
            session_resumption=resumption,
        )

    # -------------------------------------------------------- události

    def _set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        self._emit({"type": "live_state", "value": state})

    def _emit(self, payload: dict) -> None:
        try:
            self.on_event(payload)
        except Exception:
            pass
