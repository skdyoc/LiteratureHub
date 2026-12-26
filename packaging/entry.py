"""Shared entry point for the console and windowed executables."""
import io
import os
import sys
from pathlib import Path


def run():
    desktop = Path(sys.executable).stem.lower() == "literaturehub"
    if desktop:
        # A windowed bootloader has no streams. Uvicorn and argparse still
        # inspect these objects. Keep errors in memory for a visible dialog.
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        if sys.stderr is None:
            sys.stderr = io.StringIO()
    try:
        from lithub.cli import main
        code = main()
    except Exception as exc:
        if not desktop:
            raise
        print(str(exc), file=sys.stderr)
        code = 1
    if code and desktop and "--selftest" not in sys.argv:
        import ctypes
        message = getattr(sys.stderr, "getvalue", lambda: "")()[-1400:]
        ctypes.windll.user32.MessageBoxW(None, message or f"启动失败（{code}）",
                                         "LiteratureHub", 0x10)
    return code


if __name__ == "__main__":
    raise SystemExit(run())
