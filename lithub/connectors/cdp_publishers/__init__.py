"""Publisher strategy package.

Adding a publisher = drop one module in this package. A module defines:

    NAME = "iop"
    DOMAINS = ("iopscience.iop.org",)
    def run(dl, ws, ctx) -> dict: ...

`run` returns the same contract as CdpDownloader.download_via_doi:
{status, reason?, pdf_path?, via?} with status in
downloaded | verification_required | no_pdf_link | error | cancelled
("unhandled" hands control back to the generic fallback flow).

ctx keys: download_dir, page_timeout, verify_timeout, domain_gate,
download_timeout, pre_existing, doi.

Modules are auto-discovered by collect(); every strategy file states its
battle-tested provenance in a VERIFIED constant.
"""
from __future__ import annotations

from ._base import PublisherRegistry, make_strategy

registry = PublisherRegistry()
_collected = False


def collect() -> PublisherRegistry:
    """Import every sibling module and register its strategy (idempotent)."""
    global _collected
    if not _collected:
        import importlib
        import pkgutil

        for m in pkgutil.iter_modules(__path__):
            if m.name.startswith("_"):
                continue
            mod = importlib.import_module(f"{__name__}.{m.name}")
            if hasattr(mod, "DOMAINS"):
                registry.register(make_strategy(
                    mod.NAME, tuple(mod.DOMAINS), mod.run))
        _collected = True
    return registry
