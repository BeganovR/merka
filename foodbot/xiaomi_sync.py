from __future__ import annotations

import asyncio
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from foodbot.xiaomi import XiaomiAuthError, XiaomiError, XiaomiPairing
from foodbot.xiaomi_history import XiaomiHistory, import_records


class XiaomiHistorySync:
    def __init__(self, store, data_dir):
        self.store, self.data_dir = store, data_dir
        self.lock = asyncio.Lock()

    def select_profile(self, nonce, index, now=None):
        now = now or datetime.now(timezone.utc)
        pending = self.store.get_state("xiaomi_cloud:profiles", {})
        if (pending.get("nonce") != nonce or not 0 <= index < len(pending.get("profiles", []))
                or datetime.fromisoformat(pending["expires_at"]) < now):
            raise ValueError("Выбор профиля устарел. Нажми «Проверить историю»")
        profile = pending["profiles"][index]
        self.store.set_state("xiaomi_cloud:selected", {"id": profile["id"], "name": profile["name"],
                                                      "uid": pending["uid"], "did": pending["did"]})
        self.store.delete_state("xiaomi_cloud:profiles")
        self.store.delete_state("xiaomi_cloud:retry_at")
        return profile

    async def run(self, *, force=False, now=None):
        async with self.lock:
            now = now or datetime.now(timezone.utc)
            retry = self.store.get_state("xiaomi_cloud:retry_at")
            if not force and retry and datetime.fromisoformat(retry) > now:
                return {"status": "waiting"}
            path = self.data_dir / "scale/xiaomi-cloud.json"
            if not path.exists():
                return {"status": "not_configured"}
            client = None
            try:
                client = XiaomiPairing.from_history_session(self.data_dir)
                device = client.history_device
                zone = self.store.profile().get("timezone", "Europe/Moscow")
                history = XiaomiHistory(client, timezone=zone)
                profiles = await history.profiles()
                selected = self.store.get_state("xiaomi_cloud:selected", {})
                if (selected.get("uid") != device["uid"] or selected.get("did") != device["did"]
                        or not any(row["id"] == selected.get("id") for row in profiles)):
                    pending = self.store.get_state("xiaomi_cloud:profiles", {})
                    if (pending.get("uid") != device["uid"] or pending.get("did") != device["did"]
                            or pending.get("profiles") != profiles
                            or datetime.fromisoformat(pending.get("expires_at", "2000-01-01T00:00:00+00:00")) < now):
                        pending = {"nonce": secrets.token_hex(5), "uid": device["uid"], "did": device["did"],
                                   "profiles": profiles, "expires_at": (now + timedelta(hours=24)).isoformat()}
                        self.store.set_state("xiaomi_cloud:profiles", pending)
                    return {"status": "needs_profile", **pending}
                result = await history.fetch(selected["id"], since=now - timedelta(days=90), until=now)
                from foodbot.scale_records import migrate_measurement_times
                migrate_measurement_times(self.store)
                today = now.astimezone(ZoneInfo(zone)).date().isoformat()
                imported = import_records(self.store, result["records"], profile_id=selected["id"],
                                          timezone=zone, received_day=today)
                status = "ok" if result["complete"] else "partial"
                self.store.set_state("xiaomi_cloud:status", {"status": status, "checked_at": now.isoformat(),
                                                            "profile": selected["name"], **imported,
                                                            "rejected": result["rejected"]})
                if result["complete"]:
                    self.store.set_state("xiaomi_cloud:last_success", now.isoformat())
                self.store.set_state("xiaomi_cloud:failures", 0)
                has_today = any(row["day"] == today for row in self.store.weights(limit=1))
                self.store.set_state("xiaomi_cloud:retry_at", (now + timedelta(minutes=5 if has_today else 2)).isoformat())
                return {"status": status, **imported}
            except XiaomiAuthError:
                status = "auth_required"
            except (XiaomiError, httpx.HTTPError, OSError, ValueError, TypeError, KeyError):
                status = "unavailable"
            finally:
                if client is not None:
                    await client.aclose()
            failures = self.store.get_state("xiaomi_cloud:failures", 0) + 1
            self.store.set_state("xiaomi_cloud:failures", failures)
            self.store.set_state("xiaomi_cloud:retry_at", (now + timedelta(seconds=min(3600, 60 * 2 ** min(failures - 1, 6)))).isoformat())
            self.store.set_state("xiaomi_cloud:status", {"status": status, "checked_at": now.isoformat()})
            return {"status": status}
