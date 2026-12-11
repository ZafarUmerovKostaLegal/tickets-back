

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SERVICE_DIR_NAMES = (
    "gateway",
    "auth",
    "time_tracking",
    "expenses",
    "legal_hub",
    "file_manager",
    "file_guard",
    "correspondence",
    "kosta_daily",
)
# Modules of the office container: imported as office.<name>.presentation... from the repository root.
_OFFICE_MODULES = (
    "tickets",
    "notifications",
    "inventory",
    "attendance",
    "todos",
    "vacation",
    "call_schedule",
    "contacts",
    "hr",
)


def package_prefix(service: str) -> str:
    """Prefix of a service's packages: "" for a standalone service, "office.<name>." for an office module."""
    return f"office.{service}." if service in _OFFICE_MODULES else ""


def ensure_service_in_path(service: str) -> None:

    service_paths = {str((_ROOT / s).resolve()) for s in _SERVICE_DIR_NAMES if (_ROOT / s).is_dir()}
    for p in list(sys.path):
        try:
            if Path(p).resolve() in {Path(x).resolve() for x in service_paths}:
                sys.path.remove(p)
        except (OSError, ValueError):
            pass
    office = f"office.{service}"
    if service in _OFFICE_MODULES:
        if str(_ROOT.resolve()) not in sys.path:
            sys.path.insert(0, str(_ROOT.resolve()))
    else:
        target = _ROOT / service
        if target.is_dir():
            sys.path.insert(0, str(target.resolve()))
    # Fresh imports per call, as each service used to get: its settings are read again from the environment.
    to_remove = [
        k
        for k in sys.modules
        if k in ("presentation", "infrastructure", "application", "domain")
        or k.startswith(("presentation.", "infrastructure.", "application.", "domain."))
        or (service in _OFFICE_MODULES and (k == office or k.startswith(office + ".")))
    ]
    for k in to_remove:
        del sys.modules[k]


_ensure_service_in_path = ensure_service_in_path
