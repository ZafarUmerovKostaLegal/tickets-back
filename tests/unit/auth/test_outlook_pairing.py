import asyncio
import os
from datetime import datetime, timedelta

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")


def _run(fn):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from infrastructure.database import Base

    async def main():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await fn(session)
        await engine.dispose()

    asyncio.run(main())


def test_hub_approval_alone_never_releases_a_token():
    from application.outlook_pairing import OutlookPairingService, PairingNotFound

    async def flow(session):
        service = OutlookPairingService(session)
        started = await service.start("Outlook iOS", "203.0.113.5")
        assert len(started.code) == 9 and started.code[4] == "-"
        assert await service.poll(started.pair_id, started.secret) == "pending"

        info = await service.info(started.code.lower().replace("-", " "))
        assert (info.device, info.confirmed, info.requester_ip) == ("Outlook iOS", False, "203.0.113.5")

        with pytest.raises(PairingNotFound):
            await service.poll(started.pair_id, "wrong-secret-value")

        confirmed = await service.confirm(started.code, 7)
        assert len(confirmed.number) == 6 and confirmed.number.isdigit()
        assert confirmed.expires_in <= 180
        with pytest.raises(PairingNotFound):
            await service.confirm(started.code, 8)
        # Polling after approval only says "type the number" — it has no user to hand out.
        assert await service.poll(started.pair_id, started.secret) == "number_required"
        assert await service.complete(started.pair_id, started.secret, confirmed.number) == 7
        with pytest.raises(PairingNotFound):
            await service.poll(started.pair_id, started.secret)

    _run(flow)


def test_wrong_numbers_burn_the_code():
    from application.outlook_pairing import OutlookPairingService, PairingNotFound, WrongPairingNumber

    async def flow(session):
        service = OutlookPairingService(session)
        started = await service.start()
        confirmed = await service.confirm(started.code, 7)
        wrong = "000000" if confirmed.number != "000000" else "111111"
        for left in (2, 1):
            with pytest.raises(WrongPairingNumber) as exc:
                await service.complete(started.pair_id, started.secret, wrong)
            assert exc.value.attempts_left == left
        with pytest.raises(PairingNotFound):
            await service.complete(started.pair_id, started.secret, wrong)
        with pytest.raises(PairingNotFound):
            await service.complete(started.pair_id, started.secret, confirmed.number)

    _run(flow)


def test_complete_before_approval_and_deny():
    from application.outlook_pairing import OutlookPairingService, PairingNotFound

    async def flow(session):
        service = OutlookPairingService(session)
        started = await service.start()
        with pytest.raises(PairingNotFound):
            await service.complete(started.pair_id, started.secret, "123456")
        await service.deny(started.code, 7)
        with pytest.raises(PairingNotFound):
            await service.poll(started.pair_id, started.secret)

    _run(flow)


def test_number_stage_is_short_lived():
    from application.outlook_pairing import OutlookPairingService, PairingNotFound

    async def flow(session):
        clock = {"now": datetime(2026, 11, 28, 12, 0)}
        service = OutlookPairingService(session, now=lambda: clock["now"])
        started = await service.start()
        confirmed = await service.confirm(started.code, 7)
        clock["now"] += timedelta(minutes=4)
        with pytest.raises(PairingNotFound):
            await service.complete(started.pair_id, started.secret, confirmed.number)

    _run(flow)


def test_expired_code_cannot_be_used():
    from application.outlook_pairing import OutlookPairingService, PairingNotFound

    async def flow(session):
        clock = {"now": datetime(2026, 11, 28, 12, 0)}
        service = OutlookPairingService(session, now=lambda: clock["now"])
        started = await service.start()
        clock["now"] += timedelta(minutes=11)
        with pytest.raises(PairingNotFound):
            await service.confirm(started.code, 7)
        with pytest.raises(PairingNotFound):
            await service.poll(started.pair_id, started.secret)
        with pytest.raises(PairingNotFound):
            await service.info("ZZZZ")

    _run(flow)
