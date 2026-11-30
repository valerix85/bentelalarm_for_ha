"""Sensors: last event, last problem and active problems of the panel."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import BentelConfigEntry
from .const import CONF_LAST_EVENT_IGNORE, DEFAULT_LAST_EVENT_IGNORE
from .entity import BentelEntity
from .itv2.troubles import describe_trouble


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BentelConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    italian = hass.config.language.startswith("it")
    async_add_entities(
        [
            BentelLastEvent(entry, italian),
            BentelLastProblem(entry, italian),
            BentelActiveProblems(entry, italian),
        ]
    )


# Event classes of the panel log that are problems: 1 alarm, 2 tamper, 3 fault.
PROBLEM_CLASSES = (1, 2, 3)
PROBLEM_HISTORY = 10


class BentelLastEvent(BentelEntity, SensorEntity):
    """Most recent record of the panel event log (e.g. "Inser. eseguito")."""

    _attr_translation_key = "last_event"
    _attr_icon = "mdi:history"

    def __init__(self, entry: BentelConfigEntry, italian: bool) -> None:
        super().__init__(entry, "last_event")
        self._italian = italian
        self._ignore = tuple(entry.options.get(CONF_LAST_EVENT_IGNORE, DEFAULT_LAST_EVENT_IGNORE))
        self._last_documented = None

    def _describe(self, event) -> str:
        text = event.text(self._italian)
        if event.zone:
            text += f" – {self.client.zone_labels.get(event.zone, event.zone)}"
        elif event.partition:
            text += f" – {self.client.partition_labels.get(event.partition, event.partition)}"
        return text[:255]

    def _latest(self):
        """Most recent documented event. Undocumented codes and the categories chosen
        in the options (default: delivery receipts, push / SMS sent OK) are skipped,
        also when they fill the whole window of recent records: the previous event is
        kept instead (only shown as a last resort)."""
        events = self.client.last_events
        latest = next((e for e in events if e.documented and not e.ignored_by(self._ignore)), None)
        if latest is not None:
            self._last_documented = latest
            return latest
        return self._last_documented or (events[0] if events else None)

    @property
    def native_value(self) -> str | None:
        event = self._latest()
        return self._describe(event) if event else None

    @property
    def extra_state_attributes(self) -> dict:
        event = self._latest()
        if event is None:
            return {}
        ts = (
            event.timestamp.replace(tzinfo=dt_util.get_default_time_zone()).isoformat()
            if event.timestamp
            else None
        )
        return {
            "timestamp": ts,
            "event_id": f"0x{event.event_id:04X}",
            "class": event.cls,
            "restore": event.restore,
            "zone": event.zone,
            "partitions": [self.client.partition_labels.get(p, str(p)) for p in event.partitions],
            "where": event.where,
            "who": event.who,
            "recent": [self._describe(e) for e in self.client.last_events],
        }


class BentelLastProblem(BentelEntity, SensorEntity, RestoreEntity):
    """Last alarm, tamper or fault of the panel event log (restores included).

    Normal events (arming, receipts, date/time...) never replace it, and it is
    remembered across Home Assistant restarts. The newest problems are kept in the
    `recent` attribute (state of the entity, saved by RestoreEntity).
    """

    _attr_translation_key = "last_problem"
    _attr_icon = "mdi:alert-circle-outline"

    def __init__(self, entry: BentelConfigEntry, italian: bool) -> None:
        super().__init__(entry, "last_problem")
        self._italian = italian
        self._history: list[dict] = []  # newest first

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        recent = last.attributes.get("recent") if last else None
        if isinstance(recent, list):
            self._history = [
                dict(item) for item in recent if isinstance(item, dict) and item.get("text")
            ][:PROBLEM_HISTORY]

    @staticmethod
    def _ident(item: dict) -> tuple:
        return (item.get("event_id"), item.get("timestamp"), item.get("where"), item.get("who"))

    def _item(self, event) -> dict:
        text = event.text(self._italian)
        if event.zone:
            text += f" – {self.client.zone_labels.get(event.zone, event.zone)}"
        elif event.partition:
            text += f" – {self.client.partition_labels.get(event.partition, event.partition)}"
        ts = (
            event.timestamp.replace(tzinfo=dt_util.get_default_time_zone()).isoformat()
            if event.timestamp
            else None
        )
        return {
            "text": text[:255],
            "timestamp": ts,
            "event_id": f"0x{event.event_id:04X}",
            "class": event.cls,
            "restore": event.restore,
            "zone": event.zone,
            "partitions": [self.client.partition_labels.get(p, str(p)) for p in event.partitions],
            "where": event.where,
            "who": event.who,
        }

    def _refresh(self) -> None:
        """Add the problems of the latest log records that are not known yet."""
        known = {self._ident(item) for item in self._history}
        new = []
        for event in self.client.last_events:  # newest first
            if not event.documented or event.cls not in PROBLEM_CLASSES:
                continue
            item = self._item(event)
            if self._ident(item) not in known:
                known.add(self._ident(item))
                new.append(item)
        if new:
            self._history = (new + self._history)[:PROBLEM_HISTORY]

    @property
    def native_value(self) -> str | None:
        self._refresh()
        return self._history[0]["text"] if self._history else None

    @property
    def extra_state_attributes(self) -> dict:
        self._refresh()
        if not self._history:
            return {}
        attrs = {k: v for k, v in self._history[0].items() if k != "text"}
        attrs["recent"] = [dict(item) for item in self._history]
        return attrs


class BentelActiveProblems(BentelEntity, SensorEntity):
    """Troubles the panel reports right now (0823 Trouble Detail notifications).

    "OK" when there are none. A restore (also the one the panel sends after a reset
    of alarms / faults / tampers) removes the trouble. Troubles of this kind are not
    in the partition status bits, so the "Troubles" binary sensor does not see them.
    """

    _attr_translation_key = "active_problems"
    _attr_icon = "mdi:alert-outline"

    def __init__(self, entry: BentelConfigEntry, italian: bool) -> None:
        super().__init__(entry, "active_problems")
        self._italian = italian

    def _items(self) -> list[dict]:
        items = []
        for (dev, trouble, number), status in sorted(self.client.active_troubles.items()):
            text = describe_trouble(dev, trouble, number, self._italian)
            if status == "memory":
                text += " (in memoria)" if self._italian else " (in memory)"
            items.append(
                {
                    "text": text,
                    "device_type": dev,
                    "trouble_type": trouble,
                    "device_number": number or None,
                    "status": status,
                }
            )
        return items

    @property
    def native_value(self) -> str:
        items = self._items()
        return "; ".join(i["text"] for i in items)[:255] if items else "OK"

    @property
    def extra_state_attributes(self) -> dict:
        items = self._items()
        return {"count": len(items), "problems": items}
