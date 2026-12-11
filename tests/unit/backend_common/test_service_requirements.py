"""Every service image installs only its own requirements.txt; shared code it imports must be covered there."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SERVICES = sorted(p.parent.name for p in ROOT.glob("*/Dockerfile") if (p.parent / "requirements.txt").exists())


def _packages(service: str) -> set[str]:
    names: set[str] = set()
    for line in (ROOT / service / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            names.add(re.split(r"[\[=<>~!; ]", line, maxsplit=1)[0].lower())
    return names


def _source(service: str) -> str:
    return "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in (ROOT / service).rglob("*.py"))


@pytest.mark.parametrize("service", SERVICES)
def test_shared_modules_have_their_packages(service):
    code = _source(service)
    have = _packages(service)
    if "backend_common.http_pool" in code:
        assert {"httpx", "redis"} <= have, f"{service}: http_pool needs httpx and redis"
    if "backend_common.jobs" in code or "backend_common.redis_conn" in code:
        assert "redis" in have, f"{service}: jobs need redis"
    if re.search(r"backend_common\.(blob_store|blob_crypto|blob_response)", code):
        assert "cryptography" in have, f"{service}: blob encryption needs cryptography"
    if "celery[redis]" in (ROOT / service / "requirements.txt").read_text(encoding="utf-8"):
        assert "packaging" in have, f"{service}: kombu's redis transport imports packaging"


def test_every_service_is_checked():
    # 18 before tickets, notifications, inventory, attendance, todos, vacation, call_schedule, contacts, hr became office.
    assert len(SERVICES) >= 10
    assert "office" in SERVICES
