"""
Alertle-V2 — Scheduler.

Manages precise per-game alert triggers with restart-safe SQLite persistence.
Groups games within the bundle window before firing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from models import (
    Endpoint, ESPNGame, ESPNTeam,
    GameMatch, ScheduledAlert, Subscription
)
import config as cfg_module

log = logging.getLogger(__name__)

DB_PATH = Path("alertle_state.db")

# Estimated game durations in minutes per sport — used for summary trigger
GAME_DURATIONS: dict[str, int] = {
    "hockey":     150,
    "basketball": 150,
    "football":   210,
    "baseball":   180,
    "soccer":     120,
}

MAX_SUMMARY_RETRIES = 12   # 12 × 10 min = 2 hours past estimated end


# ── SQLite state ──────────────────────────────────────────────────────────────

def _init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scheduled_alerts (
            id TEXT PRIMARY KEY,
            game_id TEXT NOT NULL,
            endpoint_id TEXT NOT NULL,
            mode TEXT NOT NULL,
            fire_at TEXT NOT NULL,
            game_match_json TEXT NOT NULL,
            sent INTEGER NOT NULL DEFAULT 0,
            retry_count INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.commit()
    return conn


def _upsert_alert(conn: sqlite3.Connection, alert: ScheduledAlert) -> None:
    conn.execute("""
        INSERT OR REPLACE INTO scheduled_alerts
        (id, game_id, endpoint_id, mode, fire_at, game_match_json, sent, retry_count)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        alert.id, alert.game_id, alert.endpoint_id, alert.mode,
        alert.fire_at.isoformat(), alert.game_match_json,
        int(alert.sent), alert.retry_count,
    ))
    conn.commit()


def _mark_sent(conn: sqlite3.Connection, alert_id: str) -> None:
    conn.execute("UPDATE scheduled_alerts SET sent=1 WHERE id=?", (alert_id,))
    conn.commit()


def _get_pending(conn: sqlite3.Connection) -> list[ScheduledAlert]:
    rows = conn.execute(
        "SELECT id,game_id,endpoint_id,mode,fire_at,game_match_json,retry_count "
        "FROM scheduled_alerts WHERE sent=0"
    ).fetchall()
    alerts = []
    for row in rows:
        alerts.append(ScheduledAlert(
            id=row[0], game_id=row[1], endpoint_id=row[2],
            mode=row[3],
            fire_at=datetime.fromisoformat(row[4]).replace(tzinfo=timezone.utc),
            game_match_json=row[5],
            sent=False, retry_count=row[6],
        ))
    return alerts


# ── Fire time calculation ─────────────────────────────────────────────────────

def _jitter(precision_minutes: int) -> timedelta:
    if precision_minutes <= 0:
        return timedelta(0)
    seconds = random.randint(-precision_minutes * 60, precision_minutes * 60)
    return timedelta(seconds=seconds)


def _fire_time_for_mode(game: ESPNGame, endpoint: Endpoint, mode: str) -> datetime | None:
    if mode == "lead_time":
        base = game.start_time - timedelta(minutes=endpoint.lead_time_minutes)
        return base + _jitter(endpoint.precision_minutes)
    if mode == "game_start":
        return game.start_time + _jitter(endpoint.precision_minutes)
    if mode == "game_summary":
        duration = GAME_DURATIONS.get(game.sport, 180)
        return game.start_time + timedelta(minutes=duration)
    return None


# ── Notifier dispatch ─────────────────────────────────────────────────────────

async def _dispatch(
    endpoint: Endpoint,
    mode: str,
    matches_subs: list[tuple[GameMatch, Subscription]],
    tz_name: str,
    winner_abbrev: str = "",
) -> None:
    from notifiers import discord, fluxer, telegram, pushover, ntfy
    notifier_map = {"discord": discord, "fluxer": fluxer, "telegram": telegram,
                    "pushover": pushover, "ntfy": ntfy}
    mod = notifier_map.get(endpoint.type)
    if not mod:
        log.error("Unknown endpoint type: %s", endpoint.type)
        return
    if mode in ("digest", "weekly_digest"):
        show_ch = endpoint.digest_show_channels if mode == "digest" else endpoint.weekly_digest_show_channels
        await mod.send_digest(matches_subs, endpoint, tz_name, show_channels=show_ch, mode=mode)
    elif len(matches_subs) == 1:
        match, sub = matches_subs[0]
        await mod.send_single(match, endpoint, sub, tz_name, mode=mode,
                              winner_abbrev=winner_abbrev)
    else:
        await mod.send_bundled(matches_subs, endpoint, tz_name, mode=mode)


async def _dispatch_standings(endpoint: Endpoint, event_name: str, body: str) -> None:
    from notifiers import discord, fluxer, telegram, pushover, ntfy
    notifier_map = {"discord": discord, "fluxer": fluxer, "telegram": telegram,
                    "pushover": pushover, "ntfy": ntfy}
    mod = notifier_map.get(endpoint.type)
    if not mod:
        log.error("Unknown endpoint type: %s", endpoint.type)
        return
    await mod.send_standings(event_name, body, endpoint)


# ── Public API ────────────────────────────────────────────────────────────────

class AlertScheduler:
    def __init__(self):
        self._conn = _init_db()
        self._tasks: dict[str, asyncio.Task] = {}

    def schedule_game(
        self,
        match: GameMatch,
        sub: Subscription,
        endpoint: Endpoint,
    ) -> None:
        """Calculate trigger times for all enabled modes and persist them."""
        game = match.game
        match_json = _serialise_match(match)
        is_event = game.id.startswith("event:")

        for mode in endpoint.modes:
            if mode == "digest":
                continue  # digest is handled by the daily digest task
            if mode == "game_summary" and is_event:
                continue  # final-score summary doesn't apply to event-series

            fire_at = _fire_time_for_mode(game, endpoint, mode)
            if fire_at is None:
                continue

            now = datetime.now(timezone.utc)
            if fire_at < now - timedelta(minutes=5):
                log.debug("Skipping past alert %s/%s/%s", game.id, endpoint.id, mode)
                continue

            alert_id = f"{game.id}:{endpoint.id}:{mode}"
            alert = ScheduledAlert(
                id=alert_id,
                game_id=game.id,
                endpoint_id=endpoint.id,
                mode=mode,
                fire_at=fire_at,
                game_match_json=match_json,
            )
            _upsert_alert(self._conn, alert)
            label = (
                game.home_team.name if game.id.startswith("event:")
                else f"{game.away_team.name} vs {game.home_team.name}"
            )
            log.info("Scheduled %s for %s at %s", mode, label, fire_at)

    async def run(self) -> None:
        """
        Main loop. Replays any pending alerts from DB on startup,
        then fires scheduled tasks as their time comes.
        """
        log.info("Scheduler starting — replaying pending alerts from DB")
        raw = cfg_module.load_config()
        active = {
            (s.espn_sport, s.espn_league)
            for s in cfg_module.get_subscriptions(raw)
            if s.scope == "event_series"
        }
        self.prune_orphaned_event_series_alerts(active)
        pending = _get_pending(self._conn)
        log.info("%d pending alerts found", len(pending))

        for alert in pending:
            self._arm_task(alert)

        # Keep the loop alive — new alerts are armed as they're scheduled
        while True:
            await asyncio.sleep(30)

    def _arm_task(self, alert: ScheduledAlert) -> None:
        if alert.id in self._tasks:
            return
        task = asyncio.create_task(self._fire_when_ready(alert))
        self._tasks[alert.id] = task

    async def _fire_when_ready(self, alert: ScheduledAlert) -> None:
        now = datetime.now(timezone.utc)
        delay = (alert.fire_at - now).total_seconds()
        if delay > 0:
            await asyncio.sleep(delay)

        # Guard: alert may have been pruned from the DB while we were sleeping.
        # Also refresh game_match_json from DB — a later scan may have updated it
        # with new content (e.g. corrected digest game list).
        row = self._conn.execute(
            "SELECT sent, game_match_json FROM scheduled_alerts WHERE id=?", (alert.id,)
        ).fetchone()
        if not row or row[0]:
            self._tasks.pop(alert.id, None)
            return
        if row[1] and row[1] != alert.game_match_json:
            alert = ScheduledAlert(
                id=alert.id, game_id=alert.game_id, endpoint_id=alert.endpoint_id,
                mode=alert.mode, fire_at=alert.fire_at, game_match_json=row[1],
            )

        raw = cfg_module.load_config()
        tz_name = cfg_module.get_timezone(raw)
        endpoint = cfg_module.get_endpoint_by_id(alert.endpoint_id, raw)
        if not endpoint:
            log.warning("Endpoint %s not found — skipping alert %s", alert.endpoint_id, alert.id)
            _mark_sent(self._conn, alert.id)
            return

        if alert.mode == "standings":
            await self._fire_standings(alert, endpoint, tz_name)
            _mark_sent(self._conn, alert.id)
            self._tasks.pop(alert.id, None)
            return

        if alert.mode in ("digest", "weekly_digest"):
            await self._fire_digest(alert, endpoint, tz_name)
            _mark_sent(self._conn, alert.id)
            self._tasks.pop(alert.id, None)
            return

        match = _deserialise_match(alert.game_match_json)
        sub = _find_sub_for_game(match.game, cfg_module.get_subscriptions(raw), alert.endpoint_id)

        if alert.mode == "game_summary":
            await self._fire_summary_with_retry(alert, match, sub, endpoint, tz_name)
        else:
            await _dispatch(endpoint, alert.mode, [(match, sub)], tz_name)
            _mark_sent(self._conn, alert.id)
            self._tasks.pop(alert.id, None)

    async def _fire_digest(
        self,
        alert: ScheduledAlert,
        endpoint: Endpoint,
        tz_name: str,
    ) -> None:
        raw = cfg_module.load_config()
        subs = cfg_module.get_subscriptions(raw)
        try:
            matches_data = json.loads(alert.game_match_json)
        except Exception:
            log.error("Failed to parse digest game_match_json for alert %s", alert.id)
            return
        # For daily digests, filter to the digest's own date — not "now".
        # The alert ID encodes the date: "digest:{endpoint_id}:{YYYY-MM-DD}".
        # Using the alert's date (not fire time) means the correct games are kept
        # even when the scan ran after the digest time and fire_at is tomorrow.
        filter_date: date | None = None
        if alert.mode == "digest":
            try:
                filter_date = date.fromisoformat(alert.id.rsplit(":", 1)[-1])
            except ValueError:
                filter_date = datetime.now(timezone.utc).date()
        matches_subs = []
        for match_dict in matches_data:
            try:
                match = _deserialise_match(json.dumps(match_dict))
                if filter_date is not None and match.game.start_time.date() != filter_date:
                    log.debug("Digest %s: skipping %s (starts %s, not digest date %s)",
                              alert.id, match.game.id, match.game.start_time.date(), filter_date)
                    continue
                sub = _find_sub_for_game(match.game, subs, alert.endpoint_id)
                matches_subs.append((match, sub))
            except Exception as e:
                log.warning("Skipping invalid match in digest %s: %s", alert.id, e)
        if not matches_subs:
            log.info("Digest %s: no games for %s — skipping notification", alert.id, filter_date)
            return
        await _dispatch(endpoint, alert.mode, matches_subs, tz_name)

    async def _fire_standings(
        self,
        alert: ScheduledAlert,
        endpoint: Endpoint,
        tz_name: str,
    ) -> None:
        from espn.client import get_standings_summary
        event_data = json.loads(alert.game_match_json)
        sport = event_data.get("sport", "")
        league = event_data.get("league", "")
        event_name = event_data.get("event_name", "")
        body = await get_standings_summary(sport, league)
        await _dispatch_standings(endpoint, event_name, body)

    def schedule_standings(
        self,
        sub: Subscription,
        endpoint: Endpoint,
        tz_name: str,
        event_info: dict,
    ) -> None:
        """Schedule a daily standings alert for an event-series event."""
        from zoneinfo import ZoneInfo
        raw = cfg_module.load_config()
        standings_time_str = cfg_module.get_standings_time(raw)
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc

        now_local = datetime.now(tz)
        h, m = (int(x) for x in standings_time_str.split(":"))
        fire_local = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
        if fire_local <= now_local:
            log.debug("Standings time already past today for %s — skipping", event_info.get("event_name"))
            return
        fire_at = fire_local.astimezone(timezone.utc)

        today = datetime.now(timezone.utc).date().isoformat()
        alert_id = f"standings:{event_info['sport']}:{event_info['league']}:{today}:{endpoint.id}"

        alert = ScheduledAlert(
            id=alert_id,
            game_id=event_info.get("event_id", ""),
            endpoint_id=endpoint.id,
            mode="standings",
            fire_at=fire_at,
            game_match_json=json.dumps({
                "type": "standings",
                "sport": event_info["sport"],
                "league": event_info["league"],
                "label": event_info["label"],
                "event_name": event_info["event_name"],
            }),
        )
        _upsert_alert(self._conn, alert)
        log.info("Scheduled standings alert for %s at %s", event_info["event_name"], fire_at)

    def schedule_digest(
        self,
        endpoint: Endpoint,
        matches_subs: list[tuple[GameMatch, Subscription]],
        tz_name: str,
    ) -> None:
        """Schedule a digest alert for endpoint.digest_time containing all supplied games."""
        from zoneinfo import ZoneInfo
        if not matches_subs:
            return
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc

        now_local = datetime.now(tz)
        try:
            h, m = (int(x) for x in endpoint.digest_time.split(":"))
        except Exception:
            h, m = 8, 0
        fire_local = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
        if fire_local <= now_local:
            fire_local += timedelta(days=1)
        fire_at = fire_local.astimezone(timezone.utc)

        today = now_local.date().isoformat()
        alert_id = f"digest:{endpoint.id}:{today}"

        matches_json = json.dumps([json.loads(_serialise_match(m)) for m, _ in matches_subs])

        alert = ScheduledAlert(
            id=alert_id,
            game_id=f"digest:{endpoint.id}",
            endpoint_id=endpoint.id,
            mode="digest",
            fire_at=fire_at,
            game_match_json=matches_json,
        )
        _upsert_alert(self._conn, alert)
        log.info("Scheduled digest for %s at %s (%d games)", endpoint.id, fire_at, len(matches_subs))

    def schedule_weekly_digest(
        self,
        endpoint: Endpoint,
        matches_subs: list[tuple[GameMatch, Subscription]],
        tz_name: str,
    ) -> None:
        """Schedule a weekly digest alert for the configured day/time containing all supplied games."""
        from zoneinfo import ZoneInfo
        if not matches_subs:
            return
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc

        now_local = datetime.now(tz)
        try:
            h, m = (int(x) for x in endpoint.weekly_digest_time.split(":"))
        except Exception:
            h, m = 8, 0

        day_map = {
            "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6,
        }
        target_dow = day_map.get(endpoint.weekly_digest_day.lower(), 0)
        days_until = (target_dow - now_local.weekday()) % 7
        candidate = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
        if days_until == 0 and candidate <= now_local:
            days_until = 7
        fire_local = (now_local + timedelta(days=days_until)).replace(
            hour=h, minute=m, second=0, microsecond=0
        )
        fire_at = fire_local.astimezone(timezone.utc)

        yr, wk, _ = fire_local.isocalendar()
        alert_id = f"weekly_digest:{endpoint.id}:{yr}:W{wk:02d}"

        matches_json = json.dumps([json.loads(_serialise_match(m)) for m, _ in matches_subs])

        alert = ScheduledAlert(
            id=alert_id,
            game_id=f"weekly_digest:{endpoint.id}",
            endpoint_id=endpoint.id,
            mode="weekly_digest",
            fire_at=fire_at,
            game_match_json=matches_json,
        )
        _upsert_alert(self._conn, alert)
        log.info("Scheduled weekly digest for %s at %s (%d games)", endpoint.id, fire_at, len(matches_subs))

    async def test_fire_digest(self, endpoint_id: str) -> bool:
        """Fire a digest immediately for an endpoint without marking it sent."""
        raw = cfg_module.load_config()
        endpoint = cfg_module.get_endpoint_by_id(endpoint_id, raw)
        if not endpoint:
            log.warning("Endpoint %s not found for digest test", endpoint_id)
            return False

        tz_name = cfg_module.get_timezone(raw)
        subs = cfg_module.get_subscriptions(raw)

        # Prefer the scheduled digest alert if one exists
        row = self._conn.execute(
            "SELECT id, game_match_json FROM scheduled_alerts "
            "WHERE endpoint_id=? AND mode='digest' AND sent=0 "
            "ORDER BY fire_at DESC LIMIT 1",
            (endpoint_id,)
        ).fetchone()

        if row:
            try:
                alert_id, game_match_json = row
                # Filter to the digest's own date (encoded in the alert ID) so
                # the test shows the same games the real digest will show, even
                # when the scan ran after the digest time (fire_at = tomorrow).
                try:
                    filter_date = date.fromisoformat(alert_id.rsplit(":", 1)[-1])
                except ValueError:
                    filter_date = datetime.now(timezone.utc).date()
                matches_data = json.loads(game_match_json)
                matches_subs = []
                for match_dict in matches_data:
                    match = _deserialise_match(json.dumps(match_dict))
                    if match.game.start_time.date() != filter_date:
                        continue  # skip games not belonging to this digest's date
                    sub = _find_sub_for_game(match.game, subs, endpoint_id)
                    matches_subs.append((match, sub))
                if matches_subs:
                    await _dispatch(endpoint, "digest", matches_subs, tz_name)
                    return True
            except Exception as e:
                log.warning("Digest alert load failed, falling back to pending alerts: %s", e)

        # Fallback: build from all pending non-digest game alerts for this endpoint
        rows = self._conn.execute(
            "SELECT DISTINCT game_match_json FROM scheduled_alerts "
            "WHERE endpoint_id=? AND sent=0 AND mode NOT IN ('standings','digest','weekly_digest')",
            (endpoint_id,)
        ).fetchall()

        if not rows:
            log.info("No pending alerts found for digest test of endpoint %s", endpoint_id)
            return False

        matches_subs = []
        seen_game_ids: set[str] = set()
        today = datetime.now(timezone.utc).date()
        for (match_json,) in rows:
            try:
                match = _deserialise_match(match_json)
                if match.game.id in seen_game_ids:
                    continue
                if match.game.start_time.date() != today:
                    continue  # skip future/past games — daily digest is today only
                seen_game_ids.add(match.game.id)
                sub = _find_sub_for_game(match.game, subs, endpoint_id)
                matches_subs.append((match, sub))
            except Exception as e:
                log.warning("Skipping invalid match in digest test: %s", e)

        if not matches_subs:
            return False

        await _dispatch(endpoint, "digest", matches_subs, tz_name)
        return True

    async def test_fire_weekly_digest(self, endpoint_id: str) -> bool:
        """Fire a weekly digest immediately for an endpoint without marking it sent."""
        raw = cfg_module.load_config()
        endpoint = cfg_module.get_endpoint_by_id(endpoint_id, raw)
        if not endpoint:
            log.warning("Endpoint %s not found for weekly digest test", endpoint_id)
            return False

        tz_name = cfg_module.get_timezone(raw)
        subs = cfg_module.get_subscriptions(raw)

        row = self._conn.execute(
            "SELECT game_match_json FROM scheduled_alerts "
            "WHERE endpoint_id=? AND mode='weekly_digest' AND sent=0 "
            "ORDER BY fire_at DESC LIMIT 1",
            (endpoint_id,)
        ).fetchone()

        if not row:
            log.info("No pending weekly_digest alert for endpoint %s", endpoint_id)
            return False

        try:
            matches_data = json.loads(row[0])
            matches_subs = []
            for match_dict in matches_data:
                match = _deserialise_match(json.dumps(match_dict))
                sub = _find_sub_for_game(match.game, subs, endpoint_id)
                matches_subs.append((match, sub))
            if not matches_subs:
                return False
            await _dispatch(endpoint, "weekly_digest", matches_subs, tz_name)
            return True
        except Exception as e:
            log.error("Weekly digest test failed for %s: %s", endpoint_id, e)
            return False

    async def _fire_summary_with_retry(
        self,
        alert: ScheduledAlert,
        match: GameMatch,
        sub: Subscription,
        endpoint: Endpoint,
        tz_name: str,
    ) -> None:
        from espn.client import get_game_status

        game = match.game
        game_date = game.start_time.strftime("%Y%m%d")
        for attempt in range(MAX_SUMMARY_RETRIES):
            fresh = await get_game_status(game.sport, game.league, game.id, game_date=game_date)
            if fresh and fresh.status == "final":
                match.game = fresh
                await _dispatch(endpoint, "game_summary", [(match, sub)], tz_name,
                                winner_abbrev=fresh.winner_abbrev)
                _mark_sent(self._conn, alert.id)
                return
            log.debug("Game %s not final yet (attempt %d), retrying in 10 min", game.id, attempt + 1)
            await asyncio.sleep(600)

        log.warning("Game %s never went final after %d retries", game.id, MAX_SUMMARY_RETRIES)
        _mark_sent(self._conn, alert.id)
        self._tasks.pop(alert.id, None)

    def arm_all_pending(self) -> None:
        """Called after new games are scheduled to arm any unarmed tasks."""
        for alert in _get_pending(self._conn):
            self._arm_task(alert)

    def cleanup_stale_event_series_alerts(self) -> None:
        """Delete ALL unsent event-series and standings alerts (full reset)."""
        cur = self._conn.execute(
            "DELETE FROM scheduled_alerts WHERE sent=0 "
            "AND (game_id LIKE 'event:%' OR id LIKE 'standings:%')"
        )
        self._conn.commit()
        if cur.rowcount:
            log.info("Cleaned up %d event series alerts", cur.rowcount)

    def cleanup_alerts_for_sport_league(self, sport: str, league: str) -> None:
        """Delete unsent future alerts for a specific event-series sport/league.
        Preserves today's alerts so same-day notifications still fire even after
        a daily rescan (which rebuilds from day_offset=1 / tomorrow onward).
        """
        pattern = f"event:{sport}:{league}:%"
        standings_pattern = f"standings:{sport}:{league}:%"
        cur = self._conn.execute(
            "DELETE FROM scheduled_alerts WHERE sent=0 "
            "AND (game_id LIKE ? OR id LIKE ?) "
            "AND DATE(fire_at) > DATE('now')",
            (pattern, standings_pattern)
        )
        self._conn.commit()
        if cur.rowcount:
            log.info("Removed %d future alerts for %s/%s", cur.rowcount, sport, league)

    def prune_orphaned_event_series_alerts(self, active_sport_leagues: set[tuple[str, str]]) -> None:
        """Remove unsent event series alerts for sport/league combos not in active subscriptions."""
        rows = self._conn.execute(
            "SELECT DISTINCT game_id FROM scheduled_alerts "
            "WHERE sent=0 AND game_id LIKE 'event:%'"
        ).fetchall()
        for (game_id,) in rows:
            parts = game_id.split(":")
            if len(parts) < 3:
                continue
            sport, league = parts[1], parts[2]
            if (sport, league) not in active_sport_leagues:
                self.cleanup_alerts_for_sport_league(sport, league)

        # Also prune orphaned standings alerts
        rows = self._conn.execute(
            "SELECT DISTINCT id FROM scheduled_alerts "
            "WHERE sent=0 AND id LIKE 'standings:%'"
        ).fetchall()
        for (alert_id,) in rows:
            parts = alert_id.split(":")
            if len(parts) < 3:
                continue
            sport, league = parts[1], parts[2]
            if (sport, league) not in active_sport_leagues:
                self._conn.execute(
                    "DELETE FROM scheduled_alerts WHERE sent=0 AND id LIKE ?",
                    (f"standings:{sport}:{league}:%",)
                )
        self._conn.commit()

    def prune_orphaned_team_alerts(
        self,
        scheduled_pairs: set[tuple[str, str]],  # (game_id, endpoint_id)
    ) -> None:
        """Remove unsent regular-game alerts whose (game_id, endpoint_id) was not
        produced by the current scan. Only prunes alerts for endpoints that
        participated in the scan, so endpoints with no subscriptions are untouched.
        """
        if not scheduled_pairs:
            return

        active_endpoints = {ep_id for _, ep_id in scheduled_pairs}

        rows = self._conn.execute(
            "SELECT id, game_id, endpoint_id FROM scheduled_alerts "
            "WHERE sent=0 AND game_id NOT LIKE 'event:%' "
            "AND mode NOT IN ('digest', 'standings')"
        ).fetchall()

        to_delete = []
        for alert_id, game_id, endpoint_id in rows:
            if endpoint_id not in active_endpoints:
                continue  # endpoint wasn't part of this scan — leave it alone
            if (game_id, endpoint_id) not in scheduled_pairs:
                to_delete.append(alert_id)

        if not to_delete:
            return

        self._conn.executemany(
            "DELETE FROM scheduled_alerts WHERE id=?",
            [(aid,) for aid in to_delete],
        )
        self._conn.commit()

        # Cancel in-memory tasks so sleeping tasks don't fire after being pruned
        for alert_id in to_delete:
            task = self._tasks.pop(alert_id, None)
            if task:
                task.cancel()

        log.info("Pruned %d orphaned team game alerts", len(to_delete))

    def list_pending(self) -> list[dict]:
        """Return serializable pending alerts sorted by fire time — used by the dashboard."""
        result = []
        for alert in _get_pending(self._conn):
            try:
                if alert.mode == "standings":
                    data = json.loads(alert.game_match_json)
                    result.append({
                        "id": alert.id,
                        "endpoint_id": alert.endpoint_id,
                        "mode": "standings",
                        "fire_at": alert.fire_at.isoformat(),
                        "game_id": alert.game_id,
                        "away_team": "",
                        "home_team": data.get("event_name", ""),
                        "sport": data.get("sport", ""),
                        "league": data.get("league", "").upper(),
                        "channels": [],
                        "game_start": alert.fire_at.isoformat(),
                    })
                elif alert.mode in ("digest", "weekly_digest"):
                    matches_data = json.loads(alert.game_match_json)
                    game_count = len(matches_data) if isinstance(matches_data, list) else 0
                    label = "DIGEST" if alert.mode == "digest" else "WEEKLY DIGEST"
                    result.append({
                        "id": alert.id,
                        "endpoint_id": alert.endpoint_id,
                        "mode": alert.mode,
                        "fire_at": alert.fire_at.isoformat(),
                        "game_id": alert.game_id,
                        "away_team": "",
                        "home_team": f"{game_count} game{'s' if game_count != 1 else ''}",
                        "sport": "",
                        "league": label,
                        "channels": [],
                        "game_start": alert.fire_at.isoformat(),
                    })
                else:
                    match = _deserialise_match(alert.game_match_json)
                    g = match.game
                    result.append({
                        "id": alert.id,
                        "endpoint_id": alert.endpoint_id,
                        "mode": alert.mode,
                        "fire_at": alert.fire_at.isoformat(),
                        "game_id": alert.game_id,
                        "away_team": g.away_team.name,
                        "home_team": g.home_team.name,
                        "sport": g.sport,
                        "league": g.league.upper(),
                        "channels": match.channels,
                        "game_start": g.start_time.isoformat(),
                    })
            except Exception as e:
                log.warning("Failed to deserialise alert %s: %s", alert.id, e)
        return sorted(result, key=lambda x: x["fire_at"])

    async def test_fire(self, alert_id: str) -> bool:
        """Dispatch an alert immediately without marking it sent (test mode)."""
        row = self._conn.execute(
            "SELECT endpoint_id, mode, game_match_json FROM scheduled_alerts WHERE id=?",
            (alert_id,)
        ).fetchone()
        if not row:
            return False
        endpoint_id, mode, match_json = row

        raw = cfg_module.load_config()
        endpoint = cfg_module.get_endpoint_by_id(endpoint_id, raw)
        if not endpoint:
            log.warning("Endpoint %s not found — cannot test alert %s", endpoint_id, alert_id)
            return False

        tz_name = cfg_module.get_timezone(raw)

        if mode == "standings":
            temp_alert = ScheduledAlert(
                id=alert_id, game_id="", endpoint_id=endpoint_id,
                mode="standings", fire_at=datetime.now(timezone.utc),
                game_match_json=match_json,
            )
            await self._fire_standings(temp_alert, endpoint, tz_name)
            return True

        if mode in ("digest", "weekly_digest"):
            temp_alert = ScheduledAlert(
                id=alert_id, game_id="", endpoint_id=endpoint_id,
                mode=mode, fire_at=datetime.now(timezone.utc),
                game_match_json=match_json,
            )
            await self._fire_digest(temp_alert, endpoint, tz_name)
            return True

        match = _deserialise_match(match_json)
        sub = _find_sub_for_game(match.game, cfg_module.get_subscriptions(raw), endpoint_id)
        await _dispatch(endpoint, mode, [(match, sub)], tz_name)
        return True


# ── Serialisation helpers ─────────────────────────────────────────────────────

def _serialise_match(match: GameMatch) -> str:
    g = match.game
    data = {
        "game": {
            "id": g.id, "sport": g.sport, "league": g.league,
            "start_time": g.start_time.isoformat(),
            "venue": g.venue, "venue_city": g.venue_city,
            "status": g.status,
            "home_score": g.home_score, "away_score": g.away_score,
            "broadcast_networks": g.broadcast_networks,
            "odds_spread": g.odds_spread,
            "odds_home_spread": g.odds_home_spread, "odds_away_spread": g.odds_away_spread,
            "odds_over_under": g.odds_over_under,
            "odds_home_ml": g.odds_home_ml, "odds_away_ml": g.odds_away_ml,
            "series_summary": g.series_summary, "season_context": g.season_context,
            "winner_abbrev": g.winner_abbrev,
            "home_team": _team_dict(g.home_team),
            "away_team": _team_dict(g.away_team),
        },
        "channels": match.channels,
        "program_description": match.program_description,
        "schedule": match.schedule,
        "coverage_starts": match.coverage_starts,
    }
    return json.dumps(data)


def _team_dict(t: ESPNTeam) -> dict:
    return {"id": t.id, "name": t.name, "abbreviation": t.abbreviation,
            "short_name": t.short_name, "location": t.location, "logo_url": t.logo_url}


def _deserialise_match(json_str: str) -> GameMatch:
    data = json.loads(json_str)
    g = data["game"]

    def make_team(d: dict) -> ESPNTeam:
        return ESPNTeam(id=d["id"], name=d["name"], abbreviation=d["abbreviation"],
                        short_name=d["short_name"], location=d["location"], logo_url=d["logo_url"])

    game = ESPNGame(
        id=g["id"], sport=g["sport"], league=g["league"],
        start_time=datetime.fromisoformat(g["start_time"]).replace(tzinfo=timezone.utc),
        home_team=make_team(g["home_team"]),
        away_team=make_team(g["away_team"]),
        venue=g.get("venue", ""), venue_city=g.get("venue_city", ""),
        status=g.get("status", "scheduled"),
        home_score=g.get("home_score"), away_score=g.get("away_score"),
        broadcast_networks=g.get("broadcast_networks", []),
        odds_spread=g.get("odds_spread", ""),
        odds_home_spread=g.get("odds_home_spread", ""),
        odds_away_spread=g.get("odds_away_spread", ""),
        odds_over_under=g.get("odds_over_under", ""),
        odds_home_ml=g.get("odds_home_ml", g.get("odds_moneyline", "")),
        odds_away_ml=g.get("odds_away_ml", ""),
        series_summary=g.get("series_summary", ""), season_context=g.get("season_context", ""),
        winner_abbrev=g.get("winner_abbrev", ""),
    )
    return GameMatch(
        game=game,
        channels=data.get("channels", []),
        program_description=data.get("program_description", ""),
        schedule=data.get("schedule", []),
        coverage_starts=data.get("coverage_starts", {}),
    )


def _find_sub_for_game(game: ESPNGame, subs: list[Subscription], endpoint_id: str) -> Subscription:
    """Find the best matching subscription for a game + endpoint combo."""
    for sub in subs:
        if endpoint_id not in sub.endpoints:
            continue
        if sub.espn_sport != game.sport or sub.espn_league != game.league:
            continue
        if sub.scope == "team":
            if sub.espn_team_id in (game.home_team.id, game.away_team.id):
                return sub
        else:
            return sub
    # Fallback — return first matching league sub
    for sub in subs:
        if sub.espn_sport == game.sport and sub.espn_league == game.league:
            return sub
    return Subscription(label="Unknown", espn_sport=game.sport, espn_league=game.league, scope="league")
