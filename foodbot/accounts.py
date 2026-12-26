import hashlib
import re
import secrets
import time

from foodbot.storage import Store

INVITE_TTL_SECONDS = 24 * 60 * 60
INVITE_STATE = "accounts:invite"
MEMBERS_STATE = "accounts:members"


class Accounts:
    def __init__(self, store: Store):
        self.store = store

    def ids(self) -> tuple[int, ...]:
        return tuple(self.store.get_state(MEMBERS_STATE, []))

    def issue(self) -> str:
        token = secrets.token_urlsafe(24)
        self.store.set_state(INVITE_STATE, {
            "digest": hashlib.sha256(token.encode("ascii")).hexdigest(),
            "expires_at": time.time() + INVITE_TTL_SECONDS,
        })
        return token

    def revoke_invite(self) -> None:
        self.store.delete_state(INVITE_STATE)

    def redeem(self, token: str, user_id: int) -> bool:
        if type(user_id) is not int or user_id <= 0:
            return False
        if not isinstance(token, str) or re.fullmatch(r"[A-Za-z0-9_-]{32}", token) is None:
            return False
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        with self.store.transaction():
            invite = self.store.get_state(INVITE_STATE)
            if not invite or invite["expires_at"] <= time.time() or not secrets.compare_digest(invite["digest"], digest):
                return False
            members = self.ids()
            if user_id in members:
                return False
            self.store.set_state(MEMBERS_STATE, [*members, user_id])
            self.revoke_invite()
        return True
