"""Instalátor a čistý Windows — statické pojistky zapojení.

Že instalátor opravdu projde na stroji bez Pythonu, ověřuje release
workflow (skrytý Python v PATH, tichá instalace, `--live-check`). Tady
hlídáme, aby se při úpravách neztratilo napojení, které to umožňuje:
kolo google-genai, `vendor\\wheels` v .iss, instalace z místních kol
a živý smoke check v release pipeline.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _text(cesta: str) -> str:
    return (ROOT / cesta).read_text(encoding="utf-8")


def test_pozadavky_obsahuji_google_genai():
    radky = {
        radek.strip().lower()
        for radek in _text("requirements.txt").splitlines()
        if radek.strip() and not radek.strip().startswith("#")
    }

    assert "google-genai" in radky


def test_vendor_deps_kontroluje_google_genai():
    skript = _text("tools/vendor_deps.ps1")

    # Stahuje z requirements.txt do installer\vendor\wheels.
    assert "pip download -r requirements.txt" in skript
    assert "wheelsDir" in skript
    # A ověří, že živý režim i celý strom jdou z místních kol.
    assert "google_genai-*" in skript
    assert "pip install --dry-run --no-index" in skript


def test_instalator_pribaluje_python_a_kola():
    iss = _text("installer/voice-pilot.iss")

    assert r"vendor\python\*" in iss
    assert r"vendor\wheels\*.whl" in iss
    # Bootstrap se pouští po instalaci souborů.
    assert "bootstrap.ps1" in iss
    assert "ssPostInstall" in iss


def test_bootstrap_instaluje_jen_z_mistnich_kol():
    skript = _text("installer/bootstrap.ps1")

    assert '"--no-index", "--find-links", $wheels' in skript
    assert '"pip", "install"' in skript
    # Bez přibaleného Pythonu se instalace nesmí pokoušet o systémový.
    assert r"python\python.exe" in skript


def test_bootstrap_overi_import_google_genai():
    skript = _text("installer/bootstrap.ps1")

    assert "import google.genai" in skript
    assert "import pilot.live" in skript


def test_build_installer_overi_google_genai():
    skript = _text("tools/build_installer.ps1")

    assert r"installer\vendor\wheels\google_genai-*.whl" in skript
    assert "chybí google-genai" in skript


def test_launch_predava_argumenty():
    skript = _text("launch.cmd")

    # Aby šlo `launch.cmd --live-check` i z nainstalované zkratky.
    assert skript.count("run.py %*") == 3


def test_release_workflow_ma_cistou_instalaci():
    workflow = _text(".github/workflows/release.yml")

    assert "VERYSILENT" in workflow
    assert "install.log" in workflow
    assert "sys.prefix" in workflow
    # Skrytí systémového Pythonu, aby test nebyl falešně zelený.
    assert '-notmatch "python"' in workflow
    # Import pilot.live musí běžet z $app, ne z checkoutu.
    assert "Push-Location $app" in workflow
    assert "pilot.live se nenačetl z instalace" in workflow


def test_release_workflow_ma_live_smoke():
    workflow = _text(".github/workflows/release.yml")

    assert "vendor_deps.ps1" in workflow
    assert "import google.genai" in workflow
    assert "--live-check" in workflow
    assert "--live" in workflow
    assert "GEMINI_API_KEY" in workflow
    # Klíč se nikam necommituje, bere se jen z prostředí runneru.
    assert "ci-placeholder" in workflow
    # --live se startuje s limitem; jinak by reconnect loop mohl viset.
    assert "WaitForExit(45000)" in workflow
    assert "Stop-Process" in workflow


def test_release_checklist_obsahuje_live_smoke():
    checklist = _text("docs/RELEASE.md")

    assert "bez systémového Pythonu" in checklist
    assert "run.py" in checklist
    assert "--live-check" in checklist
    assert "--live" in checklist
    assert "GEMINI_API_KEY" in checklist


def test_zadny_klic_ani_vendor_v_gitu():
    gitignore = _text(".gitignore")

    assert "installer/vendor/" in gitignore
    assert "config.json" in gitignore
    assert ".env" in gitignore or "*key*" in gitignore
