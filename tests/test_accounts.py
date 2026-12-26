from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from foodbot.accounts import INVITE_STATE, INVITE_TTL_SECONDS, Accounts
from foodbot.storage import Store


@pytest.fixture
def accounts(tmp_path):
    store = Store(tmp_path / "owner.sqlite3")
    try:
        yield Accounts(store)
    finally:
        store.close()


def test_invite_and_membership_survive_reopening(accounts):
    token = accounts.issue()
    assert token not in str(accounts.store.get_state(INVITE_STATE))
    second = Store(accounts.store.path)
    try:
        assert Accounts(second).redeem(token, 1001)
        assert accounts.ids() == (1001,)
        assert not accounts.redeem(token, 1002)
        assert accounts.store.get_state(INVITE_STATE) is None
    finally:
        second.close()


def test_invalid_and_already_enrolled_users_do_not_consume_invite(accounts):
    assert accounts.redeem(accounts.issue(), 1001)
    token = accounts.issue()
    assert not accounts.redeem(token, 1001)
    assert not accounts.redeem(token, 0)
    assert not accounts.redeem(token, True)
    assert not accounts.redeem(token, -1002)
    assert not accounts.redeem("💡" * 32, 1002)
    wrong = token[:-1] + ("B" if token[-1] == "A" else "A")
    assert not accounts.redeem(wrong, 1002)
    assert accounts.redeem(token, 1002)
    assert accounts.ids() == (1001, 1002)


def test_expiry_rotation_and_revocation(accounts, monkeypatch):
    monkeypatch.setattr("foodbot.accounts.time.time", lambda: 100)
    expired = accounts.issue()
    monkeypatch.setattr("foodbot.accounts.time.time", lambda: 100 + INVITE_TTL_SECONDS)
    assert not accounts.redeem(expired, 1001)
    rotated = accounts.issue()
    revoked = accounts.issue()
    assert not accounts.redeem(rotated, 1001)
    accounts.revoke_invite()
    assert not accounts.redeem(revoked, 1001)
    assert accounts.ids() == ()


def test_invite_can_only_be_claimed_once_across_connections(accounts):
    token = accounts.issue()
    barrier = Barrier(2, timeout=5)

    def redeem(user_id):
        store = Store(accounts.store.path)
        try:
            barrier.wait()
            return Accounts(store).redeem(token, user_id)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        users = (1001, 1002)
        accepted = tuple(user for user, result in zip(users, executor.map(redeem, users), strict=True) if result)
    assert len(accepted) == 1
    assert accounts.ids() == accepted
