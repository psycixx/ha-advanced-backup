""""Serialized and conservative Supervisor backup execution."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from aiohasupervisor.exceptions import SupervisorBadRequestError
import logging
from typing import Any
from uuid import uuid4

from aiohasupervisor.models.backups import (
    FullBackupOptions,
    PartialBackupOptions,
    RemoveBackupOptions,
)
from homeassistant.components import persistent_notification
from homeassistant.components.backup import async_get_manager
from homeassistant.components.hassio.handler import get_supervisor_client
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import *
from .filenames import backup_filename
from .schedule import is_due

_LOGGER = logging.getLogger(__name__)


class BackupRunner:
    """One runner, one global lock, persisted intent before every API call."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.client = get_supervisor_client(hass)
        self.store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.state: dict[str, Any] = {"profiles": {}, "intent": None}
        self.entries: dict[str, Any] = {}
        self.lock = asyncio.Lock()
        self._unsub = None
        self.listeners: list[callback] = []
        self._reload_entry_ids: set[str] = set()

    async def async_load(self) -> None:
        self.state = await self.store.async_load() or {"profiles": {}, "intent": None}
        self.state.setdefault("profiles", {})
        self.state.setdefault("intent", None)

    async def async_add_entry(self, entry: Any) -> None:
        self.entries[entry.entry_id] = entry
        is_new_profile = entry.entry_id not in self.state["profiles"]
        is_config_reload = entry.entry_id in self._reload_entry_ids
        self._reload_entry_ids.discard(entry.entry_id)
        profile = self.state["profiles"].setdefault(
            entry.entry_id,
            {"records": [], "last_scheduled_date": None, "last_result": None},
        )
        if not self._encryption_key() and not self.state.get("intent"):
            profile["last_result"] = {
                "status": "configuration_error",
                "error": (
                    "Configure the Home Assistant backup encryption key before "
                    "running an Advanced Backup Manager plan"
                ),
                "at": dt_util.utcnow().isoformat(),
            }
        # Plans are calendar anchored. A new profile or an explicit
        # configuration reload never catches up a newly elapsed slot.
        now = dt_util.now()
        if (is_new_profile or is_config_reload) and is_due(
            self._profile_data(entry), now, profile.get("last_scheduled_date")
        ):
            profile["last_scheduled_date"] = now.date().isoformat()
        await self._save()
        if self._unsub is None:
            self._unsub = async_track_time_change(
                self.hass, self._async_time_tick, second=0
            )

    def mark_entry_for_reload(self, entry_id: str) -> None:
        """Distinguish an options reload from a normal integration startup."""
        self._reload_entry_ids.add(entry_id)

    async def async_remove_entry(self, entry_id: str) -> None:
        self.entries.pop(entry_id, None)
        if not self.entries and self._unsub:
            self._unsub()
            self._unsub = None

    @callback
    def add_listener(self, listener) -> callback:
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def profile_state(self, entry_id: str) -> dict[str, Any]:
        return self.state["profiles"].get(entry_id, {})

    def _encryption_key(self) -> str | None:
        """Return Home Assistant's central backup encryption key, if configured."""
        return async_get_manager(self.hass).config.data.create_backup.password or None

    async def _record_encryption_configuration_error(
        self, entry: Any, scheduled_date: str | None, *, notify: bool
    ) -> None:
        """Expose a missing central key without treating a backup as uncertain."""
        profile = self.profile_state(entry.entry_id)
        message = (
            "Configure the Home Assistant backup encryption key before "
            "running an Advanced Backup Manager plan"
        )
        profile["last_result"] = {
            "status": "configuration_error",
            "error": message,
            "at": dt_util.utcnow().isoformat(),
        }
        if scheduled_date:
            profile["last_scheduled_date"] = scheduled_date
        await self._save()
        if notify:
            self._send_notification(profile_data := self._profile_data(entry), entry.title, message, success=False)
        self._notify()

    async def _save(self) -> None:
        await self.store.async_save(self.state)

    async def _async_time_tick(self, now: datetime) -> None:
        if self.lock.locked():
            return
        if self.state.get("intent"):
            async with self.lock:
                try:
                    await self._async_reconcile()
                except Exception:
                    _LOGGER.debug("Could not reconcile pending backup", exc_info=True)
            if self.state.get("intent"):
                return
        for entry_id, entry in tuple(self.entries.items()):
            state = self.profile_state(entry_id)
            if is_due(
                self._profile_data(entry), now, state.get("last_scheduled_date")
            ):
                if not self._encryption_key():
                    await self._record_encryption_configuration_error(
                        entry, now.date().isoformat(), notify=True
                    )
                    continue
                retry = state.get("freeze_retry", {})
                if retry.get("date") == now.date().isoformat():
                    if dt_util.utcnow() < datetime.fromisoformat(retry["next_at"]):
                        continue
                if self.lock.locked() or self.state.get("intent"):
                    return
                try:
                    await self.async_run(
                        entry_id, manual=False, scheduled_date=now.date().isoformat()
                    )
                except Exception as err:
                    _LOGGER.warning("Scheduled backup %s did not complete: %s", entry.title, err)
                # At most one execution per tick; other due plans are reconsidered next minute.
                return

    async def async_run(
        self, entry_id: str, *, manual: bool, scheduled_date: str | None = None
    ) -> str:
        """Make and verify a backup. An API error leaves the intent as uncertain."""
        trigger = "manual" if manual else "scheduled"
        if self.lock.locked():
            raise HomeAssistantError(
                "Another Advanced Backup Manager backup is running; no queue is used"
            )
        if self.state.get("intent"):
            raise HomeAssistantError(
                "An earlier backup has an uncertain result; resolve it first"
            )
        entry = self.entries.get(entry_id)
        if entry is None:
            raise HomeAssistantError("Unknown backup profile")

        async with self.lock:
            profile = self.profile_state(entry_id)
            profile_data = self._profile_data(entry)
            if scheduled_date and profile.get("last_scheduled_date") == scheduled_date:
                raise HomeAssistantError("Scheduled backup already handled")
            if not self._encryption_key():
                await self._record_encryption_configuration_error(
                    entry, scheduled_date, notify=True
                )
                raise HomeAssistantError(
                    "Configure the Home Assistant backup encryption key before "
                    "running an Advanced Backup Manager plan"
                )
            backup_options = await self._async_build_options(profile_data)
            _LOGGER.info("Starting %s backup for profile %s", trigger, entry.title)
            self.state["intent"] = {
                "entry_id": entry_id,
                "started_at": dt_util.utcnow().isoformat(),
                "scheduled_date": scheduled_date,
                "trigger": trigger,
                "name": backup_options.name,
                "filename": str(backup_options.filename),
                "location": profile_data[CONF_LOCATION],
            }
            await self._save()
            try:
                try:
                    backup = await self._async_create(backup_options)
                except SupervisorBadRequestError as err:
                    if "blocked from execution, system is not running - freeze" not in str(err):
                        raise
                    # This request was explicitly refused before execution. An
                    # unrelated backup may still be running in Supervisor.
                    self.state["intent"] = None
                    if scheduled_date:
                        retry = profile.get("freeze_retry", {})
                        attempts = (retry.get("attempts", 0)
                                    if retry.get("date") == scheduled_date else 0) + 1
                        profile["freeze_retry"] = {
                            "date": scheduled_date,
                            "attempts": attempts,
                            "next_at": (dt_util.utcnow() + timedelta(minutes=5)).isoformat(),
                        }
                        if attempts >= 3:
                            profile["last_scheduled_date"] = scheduled_date
                    profile["last_result"] = {
                        "status": "deferred" if scheduled_date and attempts < 3 else "failed",
                        "error": str(err),
                        "at": dt_util.utcnow().isoformat(),
                    }
                    await self._save()
                    self._notify()
                    if not scheduled_date or attempts >= 3:
                        self._send_notification(profile_data, entry.title, str(err), success=False)
                    raise
                if not backup.slug:
                    raise HomeAssistantError(
                        "Supervisor returned no completed backup ID"
                    )
                details = await self.client.backups.backup_info(backup.slug)
                if profile_data[CONF_LOCATION] not in details.location_attributes:
                    raise HomeAssistantError(
                        "Supervisor did not create the backup in the configured "
                        f"location: {profile_data[CONF_LOCATION]}"
                    )
                record = {
                    "slug": details.slug,
                    "created_at": details.date.isoformat(),
                    "type": str(details.type),
                    "location": profile_data[CONF_LOCATION],
                }
                profile.pop("freeze_retry", None)
                profile["records"].append(record)
                profile["last_result"] = {
                    "status": "success",
                    "backup_id": details.slug,
                    "trigger": trigger,
                    "at": dt_util.utcnow().isoformat(),
                }
                if scheduled_date:
                    profile["last_scheduled_date"] = scheduled_date
                elif manual and is_due(
                    profile_data, dt_util.now(), profile.get("last_scheduled_date")
                ):
                    # A successful manual run satisfies today's already-due
                    # calendar slot for this exact profile.
                    profile["last_scheduled_date"] = dt_util.now().date().isoformat()
                self.state["intent"] = None
                await self._save()
            except Exception as err:
                if self.state.get("intent") is None:
                    raise
                # Intent stays durable: request may have reached Supervisor even when response failed.
                profile["last_result"] = {
                    "status": "uncertain",
                    "error": str(err),
                    "at": dt_util.utcnow().isoformat(),
                }
                await self._save()
                self.hass.bus.async_fire(
                    EVENT_BACKUP_FAILED,
                    {
                        ATTR_ENTRY_ID: entry_id,
                        ATTR_PROFILE_NAME: entry.title,
                        "error": str(err),
                        "uncertain": True,
                    },
                )
                self._send_notification(
                    profile_data,
                    entry.title,
                    f"Backup needs review: {err}",
                    success=False,
                )
                self._notify()
                raise

            # Everything below is post-processing. It must never turn a verified
            # Supervisor backup into an uncertain run.
            _LOGGER.info(
                "Completed %s backup %s for profile %s", trigger, details.slug, entry.title
            )
            await self._async_apply_retention(entry_id, profile_data[CONF_RETENTION])
            self.hass.bus.async_fire(
                EVENT_BACKUP_COMPLETED,
                {
                    ATTR_ENTRY_ID: entry_id,
                    ATTR_PROFILE_NAME: entry.title,
                    ATTR_BACKUP_ID: details.slug,
                    "manual": manual,
                },
            )
            self._send_notification(
                profile_data,
                entry.title,
                f"Backup {details.slug} completed",
                success=True,
            )
            self._notify()
            return details.slug

    async def _async_build_options(
        self, data: dict[str, Any]
    ) -> FullBackupOptions | PartialBackupOptions:
        """Build validated options without making a side-effecting API call."""
        now = dt_util.now()
        run_id = uuid4().hex
        name = (
            f"ABM {data[CONF_PROFILE_NAME]} "
            f"{now.strftime('%Y-%m-%d %H:%M')} {run_id[:12]}"
        )
        common = {
            "name": name,
            "filename": backup_filename(data[CONF_PROFILE_NAME], now, run_id),
            "location": data[CONF_LOCATION],
            "background": False,
        }
        # Use Home Assistant's central backup encryption key. It is managed
        # exclusively by the native Backup integration and its emergency kit.
        password = self._encryption_key()
        if not password:
            raise HomeAssistantError(
                "Configure the Home Assistant backup encryption key before "
                "running an Advanced Backup Manager plan"
            )
        common["password"] = password
        if data[CONF_BACKUP_TYPE] == BACKUP_FULL:
            return FullBackupOptions(
                **common, homeassistant_exclude_database=False
            )

        installed = {addon.slug for addon in await self.client.addons.list()}
        chosen = set(data[CONF_ADDONS])
        addons = (
            chosen
            if data[CONF_ADDON_MODE] == ADDON_INCLUDE
            else installed - chosen
        )
        if not addons and not data[CONF_INCLUDE_HOMEASSISTANT]:
            raise HomeAssistantError(
                "Partial backup has neither Home Assistant nor an installed add-on to include"
            )
        return PartialBackupOptions(
            **common,
            addons=addons or None,
            homeassistant=data[CONF_INCLUDE_HOMEASSISTANT],
            homeassistant_exclude_database=data[CONF_EXCLUDE_DATABASE],
        )

    async def _async_create(
        self, options: FullBackupOptions | PartialBackupOptions
    ):
        """Start the backup only after its durable intent has been saved."""
        if isinstance(options, PartialBackupOptions):
            return await self.client.backups.partial_backup(options)
        return await self.client.backups.full_backup(options)

    @staticmethod
    def _profile_data(entry: Any) -> dict[str, Any]:
        """Options override entry data after native options-flow edits."""
        return dict(entry.data) | dict(entry.options)

    @staticmethod
    def _is_confirmed_missing_backup(error: Exception) -> bool:
        """Only accept Supervisor's explicit missing-backup response as deletion."""
        return "backup does not exist" in str(error).casefold()

    async def _async_apply_retention(self, entry_id: str, retention: int) -> None:
        records = self.profile_state(entry_id)["records"]
        try:
            available = await self.client.backups.list()
        except Exception as err:
            _LOGGER.warning("Retention skipped: could not list backups: %s", err)
            return
        available_slugs = {backup.slug for backup in available}
        records.sort(key=lambda item: item["created_at"], reverse=True)
        changed = False
        for record in tuple(records[max(1, retention):]):
            try:
                await self.client.backups.backup_info(record["slug"])
            except Exception as err:
                # Do not infer deletion from a failed detail request.  Prune only
                # when both a complete listing omits the slug and Supervisor
                # explicitly says that the backup does not exist.  NAS/network
                # failures therefore retain their record for a later retry.
                if (
                    record["slug"] not in available_slugs
                    and self._is_confirmed_missing_backup(err)
                ):
                    records.remove(record)
                    changed = True
                    _LOGGER.info(
                        "Retention removed stale record for missing backup %s",
                        record["slug"],
                    )
                    continue
                _LOGGER.warning(
                    "Retention left backup %s untouched: %s", record["slug"], err
                )
                continue
            try:
                await self.client.backups.remove_backup(
                    record["slug"],
                    options=RemoveBackupOptions(
                        location={record.get("location", ".local")}
                    ),
                )
            except Exception as err:
                _LOGGER.warning(
                    "Retention left backup %s untouched: %s", record["slug"], err
                )
                continue
            records.remove(record)
            changed = True
        if changed:
            await self._save()

    async def _async_reconcile(self) -> bool:
        """Recover only an exact, uniquely named backup from a durable intent."""
        intent = self.state.get("intent")
        if not intent or not intent.get("name") or not intent.get("location"):
            return False  # Legacy intents require explicit confirmation.
        entry_id = intent["entry_id"]
        if entry_id not in self.state["profiles"]:
            return False
        backups = await self.client.backups.list()
        matches = [backup for backup in backups if backup.name == intent["name"]]
        if len(matches) != 1:
            return False
        details = await self.client.backups.backup_info(matches[0].slug)
        if details.name != intent["name"] or intent["location"] not in details.location_attributes:
            return False
        profile = self.profile_state(entry_id)
        if not any(record["slug"] == details.slug for record in profile["records"]):
            profile["records"].append({
                "slug": details.slug,
                "created_at": details.date.isoformat(),
                "type": str(details.type),
                "location": intent["location"],
            })
        if intent.get("scheduled_date"):
            profile["last_scheduled_date"] = intent["scheduled_date"]
        profile.pop("freeze_retry", None)
        profile["last_result"] = {
            "status": "success",
            "backup_id": details.slug,
            "trigger": intent.get("trigger", "reconciled"),
            "at": dt_util.utcnow().isoformat(),
        }
        self.state["intent"] = None
        await self._save()
        self._notify()
        return True

    async def async_resolve_uncertain(self, entry_id: str, outcome: str) -> None:
        if self.lock.locked():
            raise HomeAssistantError("A backup execution is still running")
        async with self.lock:
            intent = self.state.get("intent")
            if not intent or intent["entry_id"] != entry_id:
                raise HomeAssistantError("No uncertain execution exists for this profile")
            profile = self.profile_state(entry_id)
            if outcome == "backup_exists" and intent.get("scheduled_date"):
                profile["last_scheduled_date"] = intent["scheduled_date"]
            self.state["intent"] = None
            profile["last_result"] = {
                "status": "resolved",
                "outcome": outcome,
                "at": dt_util.utcnow().isoformat(),
            }
            await self._save()
            self._notify()

    def _send_notification(
        self, data: dict[str, Any], title: str, message: str, *, success: bool
    ) -> None:
        """Create an optional local notification without exposing secrets."""
        if data.get(CONF_NOTIFY_SUCCESS if success else CONF_NOTIFY_FAILURE):
            persistent_notification.async_create(
                self.hass, message, title=f"Advanced Backup: {title}"
            )

    def _notify(self) -> None:
        """Refresh listeners without allowing UI failures to affect backups."""
        for listener in tuple(self.listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("Could not update an Advanced Backup Manager entity")
