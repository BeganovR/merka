import json
import sqlite3
import tarfile

import pytest

from foodbot.accounts import Accounts
from foodbot.storage import Store
from tools.backup import bundle_backup


def backup_source(tmp_path):
    owner = Store(tmp_path / "foodbot.sqlite3")
    try:
        accounts = Accounts(owner)
        assert accounts.redeem(accounts.issue(), 100)
        copy = tmp_path / "backups" / "foodbot-offsite-2026-11-23.sqlite3"
        owner.backup(copy)
        return copy
    finally:
        owner.close()


def test_registered_account_backed_up_with_its_committed_wal(tmp_path):
    copy = backup_source(tmp_path)
    guest_path = tmp_path / "accounts" / "100" / "foodbot.sqlite3"
    guest = Store(guest_path)
    other = Store(tmp_path / "accounts" / "101" / "foodbot.sqlite3")
    try:
        guest.set_state("test", "guest data")
        assert guest_path.with_name("foodbot.sqlite3-wal").stat().st_size > 0
        scale = guest_path.parent / "scale"
        scale.mkdir()
        (scale / "xiaomi-cloud.json").write_text('{"session":"private"}')
        (scale / "bridge.env").write_text("unrelated")

        archive = bundle_backup(copy, tmp_path)
        assert archive.stat().st_mode & 0o777 == 0o600
        with tarfile.open(archive) as bundle:
            assert set(bundle.getnames()) == {
                "foodbot.sqlite3",
                "accounts/100/foodbot.sqlite3",
                "accounts/100/scale/xiaomi-cloud.json",
            }
            assert all(member.mode == 0o600 for member in bundle.getmembers())
            restored = tmp_path / "restored.sqlite3"
            restored.write_bytes(bundle.extractfile("accounts/100/foodbot.sqlite3").read())
            with sqlite3.connect(restored) as database:
                value = database.execute("SELECT value FROM state WHERE key='test'").fetchone()[0]
                assert json.loads(value) == "guest data"
        assert not list(archive.parent.glob("foodbot-snapshot-*"))
    finally:
        guest.close()
        other.close()


@pytest.mark.parametrize("path", ["accounts", "accounts/100", "accounts/100/foodbot.sqlite3",
                                  "accounts/100/foodbot.sqlite3-wal", "accounts/100/scale",
                                  "accounts/100/scale/xiaomi-cloud.json"])
def test_guest_backup_rejects_symlinks(tmp_path, path):
    copy = backup_source(tmp_path)
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if path.endswith("xiaomi-cloud.json"):
        Store(target.parent.parent / "foodbot.sqlite3").close()
    target.symlink_to(tmp_path / "foodbot.sqlite3")
    with pytest.raises(ValueError):
        bundle_backup(copy, tmp_path)
    assert not copy.with_suffix(".tar.gz").exists()
    assert not list(copy.parent.glob("foodbot-snapshot-*"))
