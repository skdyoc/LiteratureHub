"""PyInstaller entry script: the exe IS `python -m lithub.desktop`.

It lives outside the package on purpose - PyInstaller runs its entry script
as __main__, where the relative imports inside lithub.desktop would not work.
"""
from lithub.desktop import run

raise SystemExit(run())
