"""Per-monitor DPI awareness.

Bez tohoto volání Windows virtuální souřadnice škáluje: UI Automation hlásí
fyzické pixely, ale `SetCursorPos` očekává virtualizované. Na displeji se
škálováním 125 % pak klik na prvek sedne o pár desítek pixelů vedle — přesně
ten druh chyby, který vypadá jako „občas to netrefí".

Volá se jednou na začátku `run.py`, dřív než se cokoli zeptá na souřadnice.
"""

from __future__ import annotations

import ctypes

_uz_zapnuto = False


def enable() -> bool:
    """Zapne co nejlepší dostupný režim. Vrací True, když se to povedlo."""
    global _uz_zapnuto
    if _uz_zapnuto:
        return True

    user32 = getattr(ctypes, "windll", None)
    if user32 is None:
        return False

    # Windows 10 1703+: DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
    try:
        if user32.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            _uz_zapnuto = True
            return True
    except Exception:
        pass

    # Windows 8.1+: PROCESS_PER_MONITOR_DPI_AWARE = 2
    try:
        user32.shcore.SetProcessDpiAwareness(2)
        _uz_zapnuto = True
        return True
    except Exception:
        pass

    # Windows Vista+: systémové DPI
    try:
        user32.user32.SetProcessDPIAware()
        _uz_zapnuto = True
        return True
    except Exception:
        return False
