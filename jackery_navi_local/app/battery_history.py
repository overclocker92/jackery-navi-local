"""Rolling 15-day battery charge/discharge energy history tracker.

Tracks daily charge (register 37848065) and discharge (register 37849089)
deltas directly from the Jackery Navi 2000 BMS hardware Wh counters and
persists daily buckets to disk so history survives restarts and requires
no cloud connection.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("jackery.battery_history")

BMS_CHARGE_ENERGY_REG = "37848065"
BMS_DISCHARGE_ENERGY_REG = "37849089"
DEFAULT_HISTORY_DAYS = 15
DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_STEP_WH = 20000.0
DEFAULT_SAVE_INTERVAL_S = 60.0


class BatteryHistoryTracker:
    """Persists daily Wh charge/discharge totals derived from monotonic BMS registers."""

    def __init__(
        self,
        storage_path: Optional[str] = None,
        days: int = DEFAULT_HISTORY_DAYS,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        max_step_wh: float = DEFAULT_MAX_STEP_WH,
        save_interval_s: float = DEFAULT_SAVE_INTERVAL_S,
    ) -> None:
        self.storage_path = storage_path
        self.days = max(1, int(days))
        self.retention_days = max(self.days, int(retention_days))
        self.max_step_wh = float(max_step_wh)
        self.save_interval_s = float(save_interval_s)

        self._buckets: Dict[str, Dict[str, float]] = {}
        self._last_charge_total_wh: Optional[float] = None
        self._last_discharge_total_wh: Optional[float] = None
        self._last_save_ts: float = 0.0
        self._last_date_key: str = ""
        self._dirty: bool = False

        if self.storage_path:
            self._load()

    @staticmethod
    def _now_local(now: Optional[datetime] = None) -> datetime:
        if now is None:
            return datetime.now().astimezone()
        if now.tzinfo is None:
            return now.astimezone()
        return now

    def _load(self) -> None:
        if not self.storage_path or not os.path.isfile(self.storage_path):
            return
        try:
            with open(self.storage_path, encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return
            buckets = raw.get("days", {})
            if isinstance(buckets, dict):
                for day_key, vals in buckets.items():
                    if not isinstance(day_key, str) or not isinstance(vals, dict):
                        continue
                    try:
                        c_wh = max(0.0, float(vals.get("charge_wh", 0.0)))
                        d_wh = max(0.0, float(vals.get("discharge_wh", 0.0)))
                    except (TypeError, ValueError):
                        continue
                    self._buckets[day_key] = {"charge_wh": c_wh, "discharge_wh": d_wh}
            lc = raw.get("last_charge_total_wh")
            ld = raw.get("last_discharge_total_wh")
            if lc is not None:
                self._last_charge_total_wh = float(lc)
            if ld is not None:
                self._last_discharge_total_wh = float(ld)
            logger.info(
                "Loaded %d battery history day buckets from %s",
                len(self._buckets),
                self.storage_path,
            )
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Could not load battery history from %s: %s", self.storage_path, exc)

    def _prune(self, today: datetime) -> None:
        cutoff = (today.date() - timedelta(days=self.retention_days - 1)).isoformat()
        stale = [k for k in self._buckets if k < cutoff]
        for k in stale:
            del self._buckets[k]

    def save(self, force: bool = False) -> None:
        if not self.storage_path or not self._dirty:
            return
        now_m = time.monotonic()
        if not force and (now_m - self._last_save_ts) < self.save_interval_s:
            return
        try:
            parent = os.path.dirname(self.storage_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            payload = {
                "last_charge_total_wh": self._last_charge_total_wh,
                "last_discharge_total_wh": self._last_discharge_total_wh,
                "days": {
                    k: {
                        "charge_wh": round(v["charge_wh"], 2),
                        "discharge_wh": round(v["discharge_wh"], 2),
                    }
                    for k, v in sorted(self._buckets.items())
                },
            }
            tmp_path = f"{self.storage_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, separators=(",", ":"))
            os.replace(tmp_path, self.storage_path)
            self._last_save_ts = now_m
            self._dirty = False
        except OSError as exc:
            logger.warning("Could not save battery history to %s: %s", self.storage_path, exc)

    def _record_counter(
        self,
        register_id: str,
        total_wh: float,
        now: Optional[datetime] = None,
    ) -> bool:
        """Update daily charge/discharge bucket from a cumulative Wh register.

        Returns True when a day bucket changed or rolled over and warrants publishing.
        """
        if total_wh < 0:
            return False
        local_now = self._now_local(now)
        day_key = local_now.date().isoformat()
        rolled_over = bool(self._last_date_key and day_key != self._last_date_key)
        self._last_date_key = day_key
        if day_key not in self._buckets:
            self._buckets[day_key] = {"charge_wh": 0.0, "discharge_wh": 0.0}
            self._prune(local_now)
            self._dirty = True
            rolled_over = True

        if register_id == BMS_CHARGE_ENERGY_REG:
            prev = self._last_charge_total_wh
            field = "charge_wh"
            self._last_charge_total_wh = total_wh
        elif register_id == BMS_DISCHARGE_ENERGY_REG:
            prev = self._last_discharge_total_wh
            field = "discharge_wh"
            self._last_discharge_total_wh = total_wh
        else:
            return False

        if prev is None:
            # First sample establishes the baseline without inventing a spike
            self._dirty = True
            self.save(force=True)
            return True

        delta = total_wh - prev
        if delta < 0:
            logger.warning(
                "BMS counter %s decreased (%.1f -> %.1f Wh); resetting baseline",
                register_id,
                prev,
                total_wh,
            )
            self._dirty = True
            self.save(force=True)
            return rolled_over

        if delta > self.max_step_wh:
            logger.warning(
                "Ignoring implausible BMS counter jump for %s (+%.1f Wh); resetting baseline",
                register_id,
                delta,
            )
            self._dirty = True
            self.save(force=True)
            return rolled_over

        changed = rolled_over
        if delta > 0:
            self._buckets[day_key][field] += delta
            self._dirty = True
            changed = True

        self.save(force=rolled_over)
        return changed

    def update(
        self,
        register_id: str,
        total_wh: float,
        now: Optional[datetime] = None,
    ) -> bool:
        """Ingest a BMS lifetime energy register reading (Wh)."""
        return self._record_counter(str(register_id), float(total_wh), now=now)

    def has_date_changed(self, now: Optional[datetime] = None) -> bool:
        """Return True if local date rolled over since the last build/update."""
        day_key = self._now_local(now).date().isoformat()
        return bool(self._last_date_key and day_key != self._last_date_key)

    def build_payload(self, now: Optional[datetime] = None) -> Tuple[str, Dict[str, Any]]:
        """Build MQTT state string and JSON attributes matching HA's 15-day schema."""
        local_now = self._now_local(now)
        today = local_now.date()
        self._last_date_key = today.isoformat()
        self._prune(local_now)

        day_entries: List[Dict[str, Any]] = []
        sum_charge_wh = 0.0
        sum_discharge_wh = 0.0
        active_days = 0

        for days_ago in range(self.days - 1, -1, -1):
            d = today - timedelta(days=days_ago)
            key = d.isoformat()
            bucket = self._buckets.get(key, {})
            c_wh = max(0.0, float(bucket.get("charge_wh", 0.0)))
            d_wh = max(0.0, float(bucket.get("discharge_wh", 0.0)))
            sum_charge_wh += c_wh
            sum_discharge_wh += d_wh
            if c_wh > 0 or d_wh > 0:
                active_days += 1
            day_entries.append(
                {
                    "date": key,
                    "label": d.strftime("%d.%m."),
                    "days_ago": days_ago,
                    "charge_wh": int(round(c_wh)),
                    "discharge_wh": int(round(d_wh)),
                    "charge_kwh": round(c_wh / 1000.0, 3),
                    "discharge_kwh": round(d_wh / 1000.0, 3),
                }
            )

        sum_charge_kwh = round(sum_charge_wh / 1000.0, 2)
        sum_discharge_kwh = round(sum_discharge_wh / 1000.0, 2)
        denom_days = active_days if active_days > 0 else 1
        efficiency_pct = round((sum_discharge_wh / sum_charge_wh) * 100.0, 1) if sum_charge_wh > 0 else 0.0
        today_entry = day_entries[-1]

        attrs: Dict[str, Any] = {
            "days": day_entries,
            "sum_charge_kwh": sum_charge_kwh,
            "sum_discharge_kwh": sum_discharge_kwh,
            "avg_charge_kwh": round(sum_charge_kwh / denom_days, 2),
            "avg_discharge_kwh": round(sum_discharge_kwh / denom_days, 2),
            "efficiency_pct": efficiency_pct,
            "today_charge_kwh": today_entry["charge_kwh"],
            "today_discharge_kwh": today_entry["discharge_kwh"],
            "active_days": active_days,
            "updated": local_now.isoformat(timespec="seconds"),
        }
        return f"{sum_discharge_kwh:.2f}", attrs
