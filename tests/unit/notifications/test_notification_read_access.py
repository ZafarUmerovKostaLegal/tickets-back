from types import SimpleNamespace

from office.notifications.presentation.routes.notifications_rest import _can_read


def test_recipient_reads_own_notification():
    assert _can_read(SimpleNamespace(recipient_user_id=5), {"id": 5, "role": "Сотрудник"})


def test_other_employee_cannot_read_personal_notification():
    assert not _can_read(SimpleNamespace(recipient_user_id=5), {"id": 6, "role": "Сотрудник"})


def test_broadcast_is_readable_and_writers_read_everything():
    assert _can_read(SimpleNamespace(recipient_user_id=None), {"id": 6, "role": "Сотрудник"})
    assert _can_read(SimpleNamespace(recipient_user_id=5), {"id": 6, "role": "IT отдел"})
