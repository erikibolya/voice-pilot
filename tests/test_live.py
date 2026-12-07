"""Testy živého režimu: Gemini Live nástroje a worker loop.

Skutečné připojení k Gemini se netestuje — na to je `run.py --live`.
Tady jde o to, že hlasový model dostane správné nástroje, že delegate
skončí ve workeru a že worker nezavolá nevratnou akci bez potvrzení.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace

import pytest
from google.genai import types

from pilot.actions import Action, Plan
from pilot.config import Config
from pilot.live import LiveSession, _append_transcript, delegate_tool, resolve_api_key
from pilot.worker import TaskHandle, Worker, WorkerBusy, WorkerResult


# ------------------------------------------------------------ nastavení


def test_live_defaults_sedí():
    cfg = Config()

    assert cfg.voice_mode == "dictation"
    assert cfg.live_model == "gemini-4-live"
    assert cfg.live_language == "cs-CZ"
    assert cfg.live_api_key_file == ""


def test_append_transcript_umi_kousky_i_celou_vetu():
    assert _append_transcript("", "Ahoj") == ("Ahoj", "Ahoj")
    assert _append_transcript("Ahoj", " světe") == ("Ahoj světe", " světe")
    assert _append_transcript("Ahoj", "Ahoj světe") == ("Ahoj světe", " světe")


def test_connect_config_ma_hlasy_a_nastroje():
    live = LiveSession(Config(), delegate=FakeDelegate(), api_key="test")
    config = live._connect_config()

    assert config.response_modalities == [types.Modality.AUDIO]
    assert config.speech_config.language_code == "cs-CZ"
    assert config.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    declarations = config.tools[0].function_declarations
    assert [d.name for d in declarations] == [
        "delegate_task",
        "get_task_status",
        "cancel_task",
    ]


# ------------------------------------------------------------ nástroje


def test_delegate_je_necakajici_a_chce_instrukci():
    tool = delegate_tool()

    assert tool.name == "delegate_task"
    assert tool.behavior == types.Behavior.NON_BLOCKING
    assert tool.parameters.required == ["instruction"]
    assert "instruction" in tool.parameters.properties


def test_live_session_umi_odpovedet_na_tool_call():
    cfg = Config()
    delegate = FakeDelegate()
    live = LiveSession(cfg, delegate=delegate, api_key="test")

    call = types.FunctionCall(
        id="fc-1",
        name="delegate_task",
        args={"instruction": "Otevři Discord", "destructive": False},
    )

    asyncio.run(live._handle_tool_call(None, types.LiveServerToolCall(function_calls=[call])))

    assert delegate.started == ["Otevři Discord"]
    assert live._inflight == {delegate.task.id: "fc-1"}


def test_live_session_odmitne_prazdnou_instrukci():
    cfg = Config()
    delegate = FakeDelegate()
    live = LiveSession(cfg, delegate=delegate, api_key="test")
    session = FakeSession()
    live._session = session

    call = types.FunctionCall(id="fc-2", name="delegate_task", args={})
    asyncio.run(live._handle_tool_call(None, types.LiveServerToolCall(function_calls=[call])))

    assert delegate.started == []
    assert session.responses[0].response["ok"] is False


def test_live_session_vysledek_workeru_posle_zpet():
    cfg = Config()
    live = LiveSession(cfg, delegate=FakeDelegate(), api_key="test")

    caught: list[types.FunctionResponse] = []

    async def fake_send(response):
        caught.append(response)

    live._send_response = fake_send
    loop = asyncio.new_event_loop()
    live._loop = loop
    live._inflight = {"t1": "fc-1"}

    task = TaskHandle(id="t1", instruction="x")
    task.result = WorkerResult(ok=True, summary="Hotovo.")
    live._on_worker_done(task)

    loop.run_until_complete(asyncio.sleep(0))
    loop.close()

    assert len(caught) == 1
    assert caught[0].id == "fc-1"
    assert caught[0].response["result"] == "Hotovo."


def test_live_session_vysledek_ma_spravny_tvar():
    cfg = Config()
    live = LiveSession(cfg, delegate=FakeDelegate(), api_key="test")

    response = live._result_response("fc-9", {"ok": True, "result": "Hotovo"})

    assert response.id == "fc-9"
    assert response.name == "delegate_task"
    assert response.response["ok"] is True
    assert response.scheduling == types.FunctionResponseScheduling.WHEN_IDLE


def test_klic_jde_z_env_i_ze_souboru(tmp_path, monkeypatch):
    cfg = replace(Config(), live_api_key_env="VOICE_PILOT_TEST_KEY", live_api_key_file="")

    monkeypatch.delenv("VOICE_PILOT_TEST_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("VOICE_PILOT_TEST_KEY", "z-env")
    assert resolve_api_key(cfg) == "z-env"

    key_file = tmp_path / "gemini.key"
    key_file.write_text("ze-souboru\n", encoding="utf-8")
    cfg = replace(cfg, live_api_key_file=str(key_file))
    assert resolve_api_key(cfg) == "ze-souboru"


# ------------------------------------------------------------- worker


class FakeSnapshot:
    pass


class FakeBrain:
    def __init__(self, plans: list[Plan]):
        self.plans = list(plans)
        self.calls: list[tuple[str, list[str]]] = []

    def next_step(self, goal: str, provedene: list[str], snap) -> Plan:
        self.calls.append((goal, list(provedene)))
        return self.plans.pop(0)


class FakeDelegate:
    def __init__(self):
        self.task = TaskHandle(id="task-1", instruction="x")
        self.started: list[str] = []
        self.cancelled: list[str] = []

    def start(self, instruction, on_done=None):
        self.started.append(instruction)
        return self.task

    def status(self, task_id=None):
        return {"ok": True, "status": "running"}

    def cancel(self, task_id=None):
        self.cancelled.append(task_id or "")
        return True


class FakeSession:
    def __init__(self):
        self.responses: list[types.FunctionResponse] = []

    async def send_tool_response(self, function_responses):
        self.responses.extend(function_responses)


def _wait(task: TaskHandle, timeout: float = 3.0) -> TaskHandle:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task.result is not None:
            return task
        time.sleep(0.01)
    raise AssertionError("worker nedoběhl")


def _worker(cfg, plans, *, confirmer=None, dangerous=None, executed=None):
    provedene: list[str] = []

    def execute(action, snap):
        provedene.append(action.type)
        return f"provedeno:{action.type}"

    worker = Worker(
        cfg,
        brain_factory=lambda: FakeBrain(plans),
        confirmer=confirmer or (lambda _popis, _nebezpecna: False),
        snapshot=lambda _cfg: FakeSnapshot(),
        release=lambda _snap: None,
        execute=execute,
        describe=lambda _plan, _snap: "popis akce",
        dangerous=dangerous or (lambda _plan, _snap: False),
    )
    return worker, provedene


def test_worker_projde_plan_az_do_hotova():
    cfg = replace(Config(), max_steps=4)
    plans = [
        Plan(actions=[Action(type="click", target=1)]),
        Plan(done=True, say="Otevřeno."),
    ]
    worker, provedene = _worker(cfg, plans)

    task = _wait(worker.start("Otevři Discord"))

    assert task.result is not None
    assert task.result.ok is True
    assert task.result.summary == "Otevřeno."
    assert provedene == ["click"]


def test_worker_provede_jen_jednu_akci_na_krok():
    cfg = replace(Config(), max_steps=4)
    plans = [
        Plan(
            actions=[Action(type="click", target=1), Action(type="click", target=2)],
            done=True,
        ),
        Plan(actions=[Action(type="click", target=2)], done=True, say="Hotovo."),
    ]
    worker, provedene = _worker(cfg, plans)

    task = _wait(worker.start("Dvě kliknutí"))

    assert task.result is not None
    assert task.result.ok is True
    assert provedene == ["click", "click"]


def test_worker_nevrate_akci_bez_potvrzeni_neudela():
    cfg = replace(Config(), max_steps=4)
    plans = [Plan(actions=[Action(type="key", keys="delete")])]
    worker, provedene = _worker(
        cfg,
        plans,
        confirmer=lambda _popis, _nebezpecna: False,
        dangerous=lambda _plan, _snap: True,
    )

    task = _wait(worker.start("Smaž to"))

    assert task.result is not None
    assert task.result.ok is False
    assert task.result.cancelled is True
    assert provedene == []


def test_worker_se_zastavi_po_rozpoctu_kroku():
    cfg = replace(Config(), max_steps=2)
    plans = [
        Plan(actions=[Action(type="click", target=1)]),
        Plan(actions=[Action(type="click", target=2)]),
    ]
    worker, provedene = _worker(cfg, plans)

    task = _wait(worker.start("Něco složitého"))

    assert task.result is not None
    assert task.result.ok is False
    assert len(provedene) == 2


def test_worker_odmitne_druhy_ukol_soucasne():
    cfg = replace(Config(), max_steps=4)
    gate = threading.Event()

    class SlowBrain(FakeBrain):
        def next_step(self, goal, provedene, snap):
            gate.wait(2.0)
            return super().next_step(goal, provedene, snap)

    plans = [Plan(done=True, say="Hotovo.")]
    worker = Worker(
        cfg,
        brain_factory=lambda: SlowBrain(plans),
        confirmer=lambda _popis, _nebezpecna: False,
        snapshot=lambda _cfg: FakeSnapshot(),
        release=lambda _snap: None,
        execute=lambda _action, _snap: "ok",
        describe=lambda _plan, _snap: "popis",
        dangerous=lambda _plan, _snap: False,
    )

    first = worker.start("První")
    with pytest.raises(WorkerBusy):
        worker.start("Druhý")
    gate.set()
    _wait(first)


def test_worker_status_a_cancel():
    cfg = replace(Config(), max_steps=4)
    plans = [Plan(actions=[Action(type="click", target=1)]), Plan(done=True, say="Hotovo.")]
    worker, _ = _worker(cfg, plans)

    task = worker.start("Něco")
    status = worker.status(task.id)
    assert status["ok"] is True
    assert status["task_id"] == task.id

    assert worker.cancel(task.id) is True
    _wait(task)
