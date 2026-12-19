"""Private, bounded route-failure history and offline reporting."""

import argparse
import csv
import json
import logging
import math
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


LOGGER = logging.getLogger(__name__)
DEFAULT_PATH = Path("cache/route-failures.sqlite3")


class RouteFailureLog:
    def __init__(self, path: Path = DEFAULT_PATH, retention_days: int = 30,
                 max_records: int = 10000, history_limit: int = 50) -> None:
        if min(retention_days, max_records, history_limit) < 1:
            raise ValueError("Route failure retention and limits must be positive")
        self.path = Path(path)
        self.retention_days = retention_days
        self.max_records = max_records
        self.history_limit = history_limit
        self._lock = threading.Lock()
        self._last_error_at = -math.inf

    def _connect(self, read_only: bool = False) -> sqlite3.Connection:
        if read_only:
            connection = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
            connection.row_factory = sqlite3.Row
            return connection
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=2)
        try:
            self.path.chmod(0o600)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA auto_vacuum = FULL")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS flights (
                    flight_key TEXT PRIMARY KEY, operating_date TEXT NOT NULL,
                    callsign TEXT, registration TEXT, icao_hex TEXT,
                    first_failure_utc TEXT, last_seen_utc TEXT, last_seen_epoch REAL,
                    classification TEXT, status TEXT, resolved_utc TEXT,
                    origin TEXT, destination TEXT, provider TEXT,
                    failed_attempts INTEGER DEFAULT 0, provider_requests INTEGER DEFAULT 0,
                    fallback_attempts INTEGER DEFAULT 0, fallback_successes INTEGER DEFAULT 0
                )
            """)
            flight_columns = {row["name"] for row in connection.execute("PRAGMA table_info(flights)")}
            for name in ("resolution_started_utc", "last_observed_utc", "final_outcome"):
                if name not in flight_columns:
                    connection.execute(f"ALTER TABLE flights ADD COLUMN {name} TEXT")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS attempts (
                    flight_key TEXT NOT NULL, lookup_id TEXT NOT NULL,
                    timestamp_utc TEXT, failed INTEGER, details TEXT,
                    PRIMARY KEY (flight_key, lookup_id)
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS diagnostics (
                    flight_key TEXT NOT NULL, event_id TEXT NOT NULL,
                    timestamp_utc TEXT NOT NULL, event TEXT NOT NULL,
                    details TEXT NOT NULL,
                    PRIMARY KEY (flight_key, event_id)
                )
            """)
            return connection
        except (OSError, sqlite3.Error):
            connection.close()
            raise

    @staticmethod
    def _identifier(value: Any) -> str:
        return "".join(character for character in str(value or "").upper()
                       if character in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")[:32]

    @staticmethod
    def _text(value: Any) -> str:
        return str(value or "")[:256]

    @classmethod
    def _airport(cls, value: Any) -> str:
        code = cls._identifier(value)
        return "" if code in ("NA", "UNKNOWN", "NONE") else code

    @classmethod
    def _attempts(cls, debug: dict[str, Any]) -> list[dict[str, Any]]:
        attempts = []
        for candidate in debug.get("attempts", [])[:48]:
            if not isinstance(candidate, dict):
                continue
            attempt = {
                key: candidate[key] for key in (
                    "requested", "accepted", "skipped", "airport_information_returned",
                    "geographical_validation_passed",
                ) if key in candidate and isinstance(candidate[key], (bool, type(None)))
            }
            for key in ("source", "reason", "error", "route"):
                if key in candidate:
                    attempt[key] = cls._text(candidate[key])
            for key in (
                "endpoint", "method", "started_at_utc", "completed_at_utc",
                    "endpoint_parameters", "cache_decision", "raw", "alternative_identifier_decision",
                    "event",
            ):
                if key in candidate:
                    attempt[key] = cls._safe_details(candidate[key])
            value = candidate.get("duration_seconds")
            if isinstance(value, (int, float)) and math.isfinite(float(value)) and value >= 0:
                attempt["duration_seconds"] = round(float(value), 3)
            if isinstance(candidate.get("response_summary"), (str, dict, list)):
                attempt["response_summary"] = cls._safe_details(candidate["response_summary"])
            if isinstance(candidate.get("retry_decision"), dict):
                attempt["retry_decision"] = cls._safe_details(candidate["retry_decision"])
            if isinstance(candidate.get("airports"), dict):
                attempt["airports"] = cls._safe_details(candidate["airports"])
            for key in ("retry_in_seconds", "retry_delay_seconds", "cooldown_seconds", "retry_eligible_at", "retry_at_epoch", "failure_count"):
                value = candidate.get(key)
                if isinstance(value, (int, float)) and math.isfinite(float(value)) and value >= 0:
                    attempt[key] = float(value) if isinstance(value, float) else int(value)
            if "geographical_validation_passed" in candidate and isinstance(
                candidate["geographical_validation_passed"], bool,
            ):
                attempt["geographical_validation_passed"] = candidate["geographical_validation_passed"]
            if isinstance(candidate.get("validation"), dict):
                attempt["validation"] = {
                    key: cls._text(candidate["validation"].get(key))
                    for key in ("reason", "basis")
                    if key in candidate["validation"]
                }
                for key in ("direct_nm", "from_origin_nm", "to_destination_nm", "nearest_endpoint_nm", "route_excess_nm", "allowed_excess_nm"):
                    value = candidate["validation"].get(key)
                    if isinstance(value, (int, float)) and math.isfinite(float(value)):
                        attempt["validation"][key] = round(float(value), 1)
            attempt["callsign"] = cls._identifier(candidate.get("callsign"))
            status = candidate.get("http_status")
            if isinstance(status, int):
                attempt["http_status"] = status
            count = candidate.get("request_count")
            if isinstance(count, int) and count >= 0:
                attempt["request_count"] = count
            attempt["requests"] = [
                {"callsign": cls._identifier(request.get("callsign")),
                 "http_status": request.get("http_status") if isinstance(request.get("http_status"), int) else None,
                 **({"error": cls._text(request["error"])} if request.get("error") else {})}
                for request in candidate.get("requests", [])[:16] if isinstance(request, dict)
            ] if isinstance(candidate.get("requests"), list) else []
            attempt["requested"] = bool(candidate.get("requested"))
            attempt["skipped"] = bool(candidate.get("skipped"))
            raw = candidate.get("raw")
            if isinstance(raw, dict):
                attempt["airports"] = {
                    key: cls._text(raw[key]) for key in ("airport_codes", "airport_codes_iata")
                    if key in raw
                }
                if "airport_codes" in raw or "airport_codes_iata" in raw:
                    attempt["airports"]["returned"] = []
                attempt["airports"]["returned"] = [
                    {field: cls._airport(airport.get(field)) for field in ("iata", "icao")}
                    for airport in raw.get("airports", [])[:16] if isinstance(airport, dict)
                ] if isinstance(raw.get("airports"), list) else []
                provider_plausible = raw.get("provider_plausible")
                if isinstance(provider_plausible, bool):
                    attempt["provider_plausible"] = provider_plausible
            validation = candidate.get("validation")
            if isinstance(validation, dict):
                attempt["validation_reason"] = cls._text(validation.get("reason"))
            attempts.append(attempt)
        return attempts

    def _prune(self, connection: sqlite3.Connection, now: float) -> None:
        connection.execute("DELETE FROM flights WHERE last_seen_epoch < ?",
                           (now - self.retention_days * 86400,))
        connection.execute("""
            DELETE FROM flights WHERE flight_key IN (
                SELECT flight_key FROM flights ORDER BY last_seen_epoch DESC, flight_key
                LIMIT -1 OFFSET ?
            )
        """, (self.max_records,))
        connection.execute("DELETE FROM attempts WHERE flight_key NOT IN (SELECT flight_key FROM flights)")
        connection.execute("DELETE FROM diagnostics WHERE flight_key NOT IN (SELECT flight_key FROM flights)")

    def observe(self, plane: dict[str, Any], route: dict[str, Any],
                debug: dict[str, Any], now: float | None = None) -> None:
        """Observe only a published visitor aircraft; never initiate a lookup."""
        with self._lock:
            try:
                self._observe(plane, route, debug, time.time() if now is None else now)
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                # Do not include paths, payloads, session data or configuration.
                current = time.monotonic()
                if current - self._last_error_at >= 60:
                    LOGGER.error("Route failure history unavailable (%s)", type(exc).__name__)
                    self._last_error_at = current

    def record_event(self, plane: dict[str, Any], event: str, details: dict[str, Any] | None = None,
                     now: float | None = None) -> None:
        """Persist a bounded retry/decision diagnostic without counting a provider request."""
        with self._lock:
            try:
                self._record_event(plane, event, details or {}, time.time() if now is None else now)
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                current = time.monotonic()
                if current - self._last_error_at >= 60:
                    LOGGER.error("Route failure history unavailable (%s)", type(exc).__name__)
                    self._last_error_at = current

    def _record_event(self, plane: dict[str, Any], event: str,
                      details: dict[str, Any], now: float) -> None:
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
        operating_date = stamp[:10]
        callsign = self._identifier(plane.get("flight"))
        registration = "".join(character for character in str(plane.get("r") or "").upper()
                               if character in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")[:32]
        icao_hex = self._identifier(plane.get("hex"))
        if not (callsign or registration or icao_hex):
            return
        key = f"{operating_date}|{callsign}|{icao_hex or registration}"
        safe_event = self._text(event) or "decision"
        safe_details = self._safe_details(details)
        encoded = json.dumps(safe_details, separators=(",", ":"), sort_keys=True)
        if len(encoded.encode("utf-8")) > 8192:
            safe_details = {"truncated": True, "summary": self._text(details.get("decision") or event)}
            encoded = json.dumps(safe_details, separators=(",", ":"), sort_keys=True)
        event_id = uuid.uuid4().hex
        connection = self._connect()
        try:
            with connection:
                self._prune(connection, now)
                existing = connection.execute("SELECT 1 FROM flights WHERE flight_key=?", (key,)).fetchone()
                resolved = bool(details.get("resolved"))
                if existing is None and resolved:
                    return
                if safe_event not in ("lookup_completed", "background_lookup_completed"):
                    recent = connection.execute(
                        "SELECT timestamp_utc FROM diagnostics WHERE flight_key=? AND event=? "
                        "ORDER BY timestamp_utc DESC,rowid DESC LIMIT 1",
                        (key, safe_event),
                    ).fetchone()
                    if recent is not None:
                        last_event_at = datetime.fromisoformat(recent["timestamp_utc"]).timestamp()
                        if 0 <= now - last_event_at < 30:
                            return
                if existing is None:
                    connection.execute("""
                        INSERT INTO flights (flight_key, operating_date, callsign, registration,
                            icao_hex, first_failure_utc, last_seen_utc, last_seen_epoch,
                            classification, status)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'missing_both', 'unresolved')
                    """, (key, operating_date, callsign, registration, icao_hex, stamp, stamp, now))
                else:
                    connection.execute("""UPDATE flights SET last_seen_utc=?,last_seen_epoch=? WHERE flight_key=?""",
                                       (stamp, now, key))
                connection.execute("INSERT OR IGNORE INTO diagnostics VALUES (?, ?, ?, ?, ?)",
                                   (key, event_id, stamp, safe_event, encoded))
                connection.execute("""
                    DELETE FROM diagnostics WHERE flight_key=? AND event_id NOT IN (
                        SELECT event_id FROM diagnostics WHERE flight_key=?
                        ORDER BY timestamp_utc DESC, rowid DESC LIMIT ?
                    )
                """, (key, key, self.history_limit * 4))
                self._prune(connection, now)
        finally:
            connection.close()

    @classmethod
    def _safe_details(cls, value: Any, depth: int = 0) -> Any:
        """Keep diagnostic JSON bounded and omit coordinates/session-like fields."""
        if depth >= 5:
            return "[truncated]"
        if isinstance(value, dict):
            result = {}
            for key, item in list(value.items())[:12]:
                name = str(key)[:64]
                if any(token in name.casefold() for token in (
                    "latitude", "longitude", "coordinates", "session", "visitor", "location",
                    "aircraft_position", "plane_position", "position", "private_ip",
                )) or name.casefold() in {"lat", "lon", "lng", "client_ip", "remote_addr"}:
                    continue
                result[name] = cls._safe_details(item, depth + 1)
            return result
        if isinstance(value, list):
            return [cls._safe_details(item, depth + 1) for item in value[:12]]
        if isinstance(value, str):
            return cls._text(value)
        if isinstance(value, (bool, int)) or value is None:
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        return cls._text(value)

    def _observe(self, plane: dict[str, Any], route: dict[str, Any],
                 debug: dict[str, Any], now: float) -> None:
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
        operating_date = stamp[:10]
        callsign = self._identifier(plane.get("flight"))
        registration = "".join(character for character in str(plane.get("r") or "").upper()
                               if character in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")[:32]
        icao_hex = self._identifier(plane.get("hex"))
        if not (callsign or registration or icao_hex):
            return
        key = f"{operating_date}|{callsign}|{icao_hex or registration}"
        origin, destination = self._airport(route.get("origin")), self._airport(route.get("destination"))
        observed_age = plane.get("seen_pos", plane.get("seen"))
        try:
            observed_age = float(observed_age)
        except (TypeError, ValueError):
            observed_age = None
        last_observed = (
            datetime.fromtimestamp(now - observed_age, timezone.utc).isoformat()
            if observed_age is not None and math.isfinite(observed_age) and 0 <= observed_age <= 86400
            else ""
        )
        resolution_started = self._text(debug.get("resolution_started_at_utc")) or stamp
        classification = ("missing_both" if not origin and not destination else
                          "missing_origin" if not origin else "missing_destination" if not destination else "")
        attempts = self._attempts(debug)
        diagnostics = self._attempts({"attempts": debug.get("diagnostic_attempts", [])})
        request_events = [
            item for item in debug.get("request_events", []) if isinstance(item, dict)
        ]
        requested = [attempt for attempt in attempts if attempt.get("requested")]
        alternative = self._identifier(debug.get("alternative_callsign"))
        fallback = bool(alternative and any(attempt["callsign"] == alternative for attempt in requested))
        fallback_success = fallback and any(
            attempt["callsign"] == alternative and attempt.get("accepted") for attempt in requested
        )
        connection = self._connect()
        try:
            with connection:
                self._prune(connection, now)
                existing = connection.execute("SELECT * FROM flights WHERE flight_key = ?", (key,)).fetchone()
                if existing is None:
                    if not classification:
                        return
                    connection.execute("""
                        INSERT INTO flights (
                            flight_key, operating_date, callsign, registration, icao_hex,
                            first_failure_utc, last_seen_utc, last_seen_epoch, classification, status,
                            resolution_started_utc, last_observed_utc, final_outcome
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'unresolved', ?, ?, ?)
                    """, (key, operating_date, callsign, registration, icao_hex,
                          stamp, stamp, now, classification, resolution_started, last_observed,
                          self._text(debug.get("decision"))))
                connection.execute("""
                    UPDATE flights SET registration = ?, icao_hex = ?, last_seen_utc = ?,
                        last_seen_epoch = ?, origin = ?, destination = ?, provider = ?,
                        status = ?, resolved_utc = ?, classification = CASE WHEN ? = ''
                            THEN classification ELSE ? END,
                        resolution_started_utc = COALESCE(resolution_started_utc, ?),
                        last_observed_utc = CASE WHEN ? = '' THEN last_observed_utc ELSE ? END,
                        final_outcome = ?
                    WHERE flight_key = ?
                """, (registration, icao_hex, stamp, now, origin, destination,
                      self._text(route.get("route_source")), "unresolved" if classification else "resolved",
                      None if classification else (existing["resolved_utc"] or stamp),
                      classification, classification, resolution_started, last_observed, last_observed,
                      "" if not classification else self._text(debug.get("decision")), key))
                lookup_id = self._identifier(debug.get("lookup_id"))
                if lookup_id and (requested or request_events):
                    request_details = [
                        {key: value for key, value in item.items() if key != "_started_monotonic"}
                        for item in request_events[:32]
                    ]
                    request_count = int(debug.get("provider_request_count", 0) or 0)
                    if not request_count:
                        request_count = (
                            len(request_events) if request_events
                            else sum(attempt.get("request_count", 0) for attempt in requested)
                        )
                    cursor = connection.execute("""
                        INSERT OR IGNORE INTO attempts VALUES (?, ?, ?, ?, ?)
                    """, (key, lookup_id, stamp, bool(classification), json.dumps({
                        "original_callsign": callsign, "alternative_callsign": alternative,
                        "alternative_identifier_decision": self._text(debug.get("alternative_identifier_decision")),
                        "alternative_identifier_considered": bool(alternative),
                        "alternative_identifier_attempted": bool(alternative and any(
                            attempt.get("callsign") == alternative and attempt.get("requested")
                            for attempt in attempts
                        )),
                        "cache_decision": self._text(debug.get("cache_decision")),
                        "retry_decision": self._safe_details(debug.get("retry_decision", {})),
                        "fallback_attempted": fallback, "fallback_succeeded": fallback_success,
                        "resolution_elapsed_seconds": (
                            max(0.0, float(debug["elapsed_seconds"]))
                            if isinstance(debug.get("elapsed_seconds"), (int, float))
                            and math.isfinite(float(debug["elapsed_seconds"])) else None
                        ),
                        "origin": origin, "destination": destination,
                        "classification": classification, "decision": self._text(debug.get("decision")),
                        "retry_in_seconds": (
                            max(0, int(debug["retry_in_seconds"]))
                            if isinstance(debug.get("retry_in_seconds"), (int, float))
                            and math.isfinite(float(debug["retry_in_seconds"])) else None
                        ),
                        "retry_delay_seconds": (
                            max(0, int(debug["retry_delay_seconds"]))
                            if isinstance(debug.get("retry_delay_seconds"), (int, float))
                            and math.isfinite(float(debug["retry_delay_seconds"])) else None
                        ),
                        "resolution_started_at_utc": self._text(debug.get("resolution_started_at_utc")) or stamp,
                        "resolution_completed_at_utc": self._text(debug.get("resolution_completed_at_utc")) or stamp,
                        "resolution_duration_seconds": (
                            max(0.0, float(debug["resolution_duration_seconds"]))
                            if isinstance(debug.get("resolution_duration_seconds"), (int, float))
                            and math.isfinite(float(debug["resolution_duration_seconds"])) else None
                        ),
                        "request_events": self._safe_details(request_details),
                        "provider_request_count": request_count,
                        "alternative_callsign": alternative,
                        "alternative_identifier_considered": bool(alternative),
                        "alternative_identifier_attempted": bool(alternative and any(
                            attempt.get("callsign") == alternative and attempt.get("requested")
                            for attempt in attempts
                        )),
                        "attempts": attempts,
                        "diagnostic_attempts": diagnostics,
                    })))
                    if cursor.rowcount:
                        connection.execute("""
                            UPDATE flights SET failed_attempts = failed_attempts + ?,
                                provider_requests = provider_requests + ?,
                                fallback_attempts = fallback_attempts + ?,
                                fallback_successes = fallback_successes + ? WHERE flight_key = ?
                        """, (bool(classification), request_count or sum(attempt.get("request_count", 1) for attempt in requested),
                              fallback, fallback_success, key))
                        connection.execute("""
                            DELETE FROM attempts WHERE flight_key = ? AND lookup_id NOT IN (
                                SELECT lookup_id FROM attempts WHERE flight_key = ?
                                ORDER BY timestamp_utc DESC, rowid DESC LIMIT ?
                            )
                        """, (key, key, self.history_limit))
                self._prune(connection, now)
        finally:
            connection.close()

    @staticmethod
    def _event_details(event: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in event.items() if key not in ("timestamp_utc", "event")}

    @staticmethod
    def _attempt_summary(attempt: dict[str, Any]) -> str:
        source = attempt.get("source") or "unknown provider"
        callsign = attempt.get("callsign")
        identifier = f" using identifier {callsign}" if callsign else ""
        endpoint = attempt.get("endpoint")
        method = attempt.get("method")
        access = f" ({method} {endpoint})" if method or endpoint else ""
        parameters = attempt.get("endpoint_parameters")
        if isinstance(parameters, dict):
            safe_parameters = ", ".join(f"{key}={value}" for key, value in parameters.items()
                                         if key not in ("position", "latitude", "longitude"))
            if safe_parameters:
                access += f" [{safe_parameters}]"
        if attempt.get("skipped"):
            result = attempt.get("reason") or "skipped"
            if attempt.get("cooldown_seconds") is not None:
                result += f"; cooldown {attempt['cooldown_seconds']}s"
        elif attempt.get("http_status") is not None:
            result = f"HTTP {attempt['http_status']}"
            if attempt.get("error"):
                result += f" ({attempt['error']})"
            elif attempt.get("reason"):
                result += f"; {attempt['reason']}"
        else:
            result = attempt.get("reason") or "no provider result recorded"
        cache_decision = attempt.get("cache_decision")
        if cache_decision:
            result = f"cache decision: {cache_decision}; {result}"
        retry_at = attempt.get("retry_eligible_at", attempt.get("retry_at_epoch"))
        if retry_at is not None:
            result += f"; retry eligible at {retry_at}"
        if attempt.get("failure_count") is not None:
            result += f"; consecutive failures {attempt['failure_count']}"
        codes = attempt.get("airports")
        if isinstance(codes, dict):
            returned = [codes.get(key) for key in ("airport_codes", "airport_codes_iata") if codes.get(key)]
            returned.extend(
                "/".join(code for code in (airport.get("iata"), airport.get("icao")) if code)
                for airport in codes.get("returned", []) if isinstance(airport, dict)
            )
            if returned:
                result += "; airport codes returned: " + ", ".join(map(str, returned))
        response_summary = attempt.get("response_summary")
        if response_summary:
            if isinstance(response_summary, dict):
                summary = ", ".join(f"{key}={value}" for key, value in response_summary.items()
                                    if value not in (None, "", [], {}))
            else:
                summary = str(response_summary)
            if summary and summary not in result:
                result += "; response summary: " + summary
        if attempt.get("geographical_validation_passed") is True:
            result += "; geographical validation passed"
        elif attempt.get("geographical_validation_passed") is False:
            validation = attempt.get("validation") if isinstance(attempt.get("validation"), dict) else {}
            reason = attempt.get("validation_reason") or validation.get("reason") or attempt.get("reason") or "no reason recorded"
            measurements = ", ".join(
                f"{key}={value} nm" for key, value in validation.items()
                if key in ("direct_nm", "from_origin_nm", "to_destination_nm", "nearest_endpoint_nm",
                           "route_excess_nm", "allowed_excess_nm")
            )
            result += "; geographical validation rejected: " + str(reason)
            if measurements:
                result += f" ({measurements})"
        elif attempt.get("airport_information_returned") is False and attempt.get("requested"):
            result += "; no airport pair was available for geographical validation"
        duration = attempt.get("duration_seconds")
        if isinstance(duration, (int, float)):
            result += f"; duration {duration:.3f}s"
        return f"{source}{identifier}{access}: {result}."

    @classmethod
    def _render_flight_report(cls, record: dict[str, Any]) -> str:
        """Render a bounded chronological investigation for one retained flight."""
        lines = [
            f"Route investigation: {record.get('callsign') or 'unknown callsign'} / "
            f"{record.get('registration') or 'unknown registration'} / "
            f"{record.get('icao_hex') or 'unknown ICAO hex'}",
            f"Operating date (UTC): {record.get('operating_date') or 'unknown'}",
            f"Status: {record.get('status') or 'unknown'}; "
            f"route: {record.get('origin') or 'N/A'} to {record.get('destination') or 'N/A'}",
            f"Resolution began: {record.get('resolution_started_utc') or record.get('first_failure_utc') or 'not recorded'}",
            f"Aircraft last observed: {record.get('last_observed_utc') or 'not recorded'}",
        ]
        histories = record.get("history", [])
        events = record.get("diagnostics", [])
        timeline: list[tuple[str, int, str, Any]] = []
        for index, item in enumerate(histories):
            stamp = str(item.get("timestamp_utc") or "")
            timeline.append((stamp, index, "lookup", item))
        for index, event in enumerate(events):
            stamp = str(event.get("timestamp_utc") or "")
            timeline.append((stamp, len(histories) + index, "event", event))
        history_lookup_ids = {
            cls._identifier(item.get("lookup_id")) for item in histories if item.get("lookup_id")
        }
        timeline.sort(key=lambda item: (item[0], item[1]))
        lines.append("Chronological history:")
        if not timeline:
            lines.append("  No lookup or scheduling events were retained.")
        for stamp, _, kind, item in timeline:
            if kind == "lookup":
                lines.append(f"  {stamp or 'time unknown'} — resolution attempt")
                duration = item.get("resolution_duration_seconds", item.get("resolution_elapsed_seconds"))
                duration_text = f"{duration:.3f}s" if isinstance(duration, (int, float)) else "not recorded"
                if "provider_request_count" in item:
                    request_count = item["provider_request_count"]
                else:
                    request_count = sum(
                        attempt.get("request_count", 0)
                        for attempt in item.get("attempts", [])
                        if attempt.get("requested")
                    )
                lines.append(f"    Began: {item.get('resolution_started_at_utc') or stamp or 'not recorded'}; "
                             f"completed: {item.get('resolution_completed_at_utc') or stamp or 'not recorded'}; "
                             f"duration: {duration_text}")
                lines.append(f"    Identifiers: original {item.get('original_callsign') or 'none'}; "
                             f"alternative {item.get('alternative_callsign') or 'none'} "
                             f"(considered: {'yes' if item.get('alternative_identifier_considered') else 'no'}, "
                             f"attempted: {'yes' if item.get('alternative_identifier_attempted') else 'no'}). "
                             f"{item.get('alternative_identifier_decision') or ''}")
                lines.append(f"    Actual provider requests: {request_count}; local/cache/cooldown checks are not requests.")
                lines.append(f"    Negative/cache decision: {item.get('cache_decision') or item.get('retry_decision') or 'not applicable or not recorded'}.")
                displayed_attempts = item.get("attempts", [])
                requests = item.get("request_events", [])
                matched_attempts: set[int] = set()
                for request in requests:
                    if isinstance(request, dict):
                        match = next((
                            index for index, attempt in enumerate(displayed_attempts)
                            if index not in matched_attempts
                            and isinstance(attempt, dict)
                            and request.get("source") == attempt.get("source")
                            and request.get("callsign") == attempt.get("callsign")
                        ), None)
                        if match is None:
                            summary = request
                        else:
                            matched_attempts.add(match)
                            summary = {**displayed_attempts[match], **request}
                        lines.append("    " + cls._attempt_summary(summary))
                for index, attempt in enumerate(displayed_attempts):
                    if index not in matched_attempts:
                        lines.append("    " + cls._attempt_summary(attempt))
                lines.append(f"    Outcome: {item.get('decision') or 'not recorded'}")
            else:
                event_name = item.get("event") or "diagnostic event"
                details = cls._event_details(item)
                # Lookup snapshots are kept in the attempt section to avoid rendering them twice.
                event_attempts = details.pop("attempts", [])
                event_lookup_id = details.pop("lookup_id", None)
                event_requests = details.pop("requested_provider_calls", None)
                details.pop("attempts", None)
                details.pop("diagnostic_attempts", None)
                details.pop("request_events", None)
                compact = ", ".join(f"{key}={value}" for key, value in details.items() if value not in (None, "", []))
                lines.append(f"  {stamp or 'time unknown'} — {event_name}" + (f": {compact}" if compact else "."))
                if (event_name in ("lookup_completed", "background_lookup_completed")
                    and cls._identifier(event_lookup_id) not in history_lookup_ids):
                    lines.append(f"    Actual provider requests: {event_requests if event_requests is not None else 'not recorded'}; this is a completed route-resolution check.")
                    for attempt in event_attempts if isinstance(event_attempts, list) else []:
                        if isinstance(attempt, dict):
                            lines.append("    " + cls._attempt_summary(attempt))
        final_outcome = record.get("final_outcome")
        if record.get("status") == "resolved":
            final_outcome = (
                f"Route resolved as {record.get('origin') or 'unknown'} to {record.get('destination') or 'unknown'} "
                f"using {record.get('provider') or 'a validated provider'}."
            )
        if not final_outcome:
            attempts = [attempt for item in histories for attempt in item.get("attempts", [])]
            geo_rejected = any(attempt.get("geographical_validation_passed") is False for attempt in attempts)
            pair_returned = any(attempt.get("airport_information_returned") for attempt in attempts)
            unknown_codes = any(
                "unknown" in json.dumps(attempt.get("airports", {})).casefold()
                for attempt in attempts
            )
            final_outcome = (
                "Airport data was returned but rejected by geographical validation."
                if geo_rejected else
                "Providers returned unknown airport codes; no airport pair was available for geographical validation."
                if unknown_codes else
                "No provider returned an airport pair; no geographical validation was possible."
                if not pair_returned else "Provider data did not yield an accepted airport pair."
            )
        conclusions = []
        for item in histories:
            for attempt in item.get("attempts", []):
                if attempt.get("skipped") and attempt.get("source") == "FlightAware AeroAPI":
                    conclusions.append("FlightAware AeroAPI was unavailable without configured credentials.")
                elif attempt.get("source") == "ADSB.lol standing route" and attempt.get("http_status") == 404:
                    conclusions.append("ADSB.lol standing-route lookup returned HTTP 404 (no route record).")
                elif attempt.get("source") == "ADSB.lol routeset" and attempt.get("requested") and (
                    "no route data" in str(attempt.get("reason", "")).casefold()
                ):
                    conclusions.append("ADSB.lol routeset returned no route data.")
                elif attempt.get("source") == "ADSB.lol position-aware route":
                    codes = attempt.get("airports", {})
                    returned = [codes.get(key) for key in ("airport_codes", "airport_codes_iata") if key in codes]
                    if returned and all(str(value).casefold() == "unknown" for value in returned):
                        conclusions.append("ADSB.lol position-aware route returned unknown airport codes.")
        if conclusions and record.get("status") == "unresolved":
            unique = list(dict.fromkeys(conclusions))
            final_outcome += " Investigation: " + " ".join(unique)
        lines.append(f"Final outcome: {final_outcome}")
        unrecorded_completed = [
            event for event in events
            if event.get("event") in ("lookup_completed", "background_lookup_completed")
            and cls._identifier(event.get("lookup_id")) not in history_lookup_ids
        ]
        provider_requests = record.get("provider_requests", 0) + sum(
            int(event.get("requested_provider_calls") or 0) for event in unrecorded_completed
        )
        lines.append(f"Resolution attempts: {len(histories) + len(unrecorded_completed)}; provider requests: {provider_requests}; "
                     f"failed attempts: {record.get('failed_attempts', 0)}.")
        return "\n".join(lines)

    def records(self, now: float | None = None, read_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if read_only and not self.path.is_file():
                return []
            connection = self._connect(read_only=read_only)
            try:
                tables = {row["name"] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )}
                if not read_only:
                    with connection:
                        self._prune(connection, time.time() if now is None else now)
                records = []
                for row in connection.execute("SELECT * FROM flights ORDER BY operating_date, callsign"):
                    record = dict(row)
                    record["history"] = [
                        {"timestamp_utc": attempt["timestamp_utc"], "lookup_id": attempt["lookup_id"],
                         "failed": bool(attempt["failed"]),
                         **json.loads(attempt["details"]),
                         "diagnostic_attempts": json.loads(attempt["details"]).get("diagnostic_attempts", [])}
                        for attempt in connection.execute(
                            "SELECT * FROM attempts WHERE flight_key = ? ORDER BY timestamp_utc, rowid",
                            (row["flight_key"],),
                        )
                    ]
                    record["diagnostics"] = [
                        {"timestamp_utc": event["timestamp_utc"], "event": event["event"],
                         **json.loads(event["details"])}
                        for event in (
                            connection.execute(
                                "SELECT * FROM diagnostics WHERE flight_key=? ORDER BY timestamp_utc,rowid",
                                (row["flight_key"],),
                            ) if "diagnostics" in tables else ()
                        )
                    ]
                    records.append(record)
                return records
            finally:
                connection.close()

    def flight_record(self, callsign: str = "", operating_date: str | None = None,
                      registration: str = "", icao_hex: str = "") -> dict[str, Any] | None:
        """Read one flight record, including its full retained diagnostics, without mutating the database."""
        selected_date = operating_date or datetime.now(timezone.utc).date().isoformat()
        target_callsign = self._identifier(callsign)
        target_registration = self._identifier(registration)
        target_hex = self._identifier(icao_hex)
        if not any((target_callsign, target_registration, target_hex)):
            raise ValueError("At least one of callsign, registration, or ICAO hex is required")
        for record in self.records(read_only=True):
            if record["operating_date"] != selected_date:
                continue
            if target_callsign and record["callsign"] != target_callsign:
                continue
            if target_registration and self._identifier(record["registration"]) != target_registration:
                continue
            if target_hex and record["icao_hex"] != target_hex:
                continue
            return record
        return None

    def flight_report(self, callsign: str = "", operating_date: str | None = None,
                      registration: str = "", icao_hex: str = "") -> str | None:
        record = self.flight_record(callsign, operating_date, registration, icao_hex)
        return self._render_flight_report(record) if record is not None else None


def configured_log(config_path: Path) -> RouteFailureLog:
    raw = json.loads(config_path.read_text()) if config_path.is_file() else {}
    options = raw.get("route_failure_logging", {})
    if not isinstance(options, dict):
        raise ValueError("route_failure_logging must be an object")
    return RouteFailureLog(
        Path(options.get("path", str(DEFAULT_PATH))),
        int(options.get("retention_days", 30)), int(options.get("max_records", 10000)),
        int(options.get("history_limit", 50)),
    )


def report(records: list[dict[str, Any]], detailed: bool = False) -> str:
    unresolved = [record for record in records if record["status"] == "unresolved"]
    recovered = [record for record in records if record["status"] == "resolved"]
    fallback_attempts = sum(record["fallback_attempts"] for record in records)
    successes = sum(record["fallback_successes"] for record in records)
    lines = [
        f"Unresolved flights: {len(unresolved)}",
        f"Recovered flights: {len(recovered)}",
        f"Missing origin: {sum(not record['origin'] for record in unresolved)}",
        f"Missing destination: {sum(not record['destination'] for record in unresolved)}",
        f"Unresolved with provider attempts: {sum(record['failed_attempts'] > 0 for record in unresolved)}",
        f"Leading-zero fallback successes: {successes}/{fallback_attempts}"
        + (f" ({successes / fallback_attempts:.1%})" if fallback_attempts else " (no attempts)"),
    ]
    if detailed:
        return "\n\n".join(["\n".join(lines)] + [RouteFailureLog._render_flight_report(record) for record in records])
    for record in records:
        outcome = record.get("final_outcome") or (
            "airports unresolved" if record["status"] == "unresolved" else "resolved"
        )
        lines.append(f"{record['operating_date']} {record['callsign']} {record['registration']} "
                     f"{record['icao_hex']} {record['status']} "
                     f"{record['origin'] or 'N/A'} -> {record['destination'] or 'N/A'} "
                     f"attempts={record['failed_attempts']} requests={record['provider_requests']} "
                     f"outcome={outcome}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--csv", type=Path, help="Export records including bounded attempt history")
    parser.add_argument("--flight", help="Filter a detailed report by callsign (read-only)")
    parser.add_argument("--date", help="UTC operating date for a flight filter (YYYY-MM-DD)")
    parser.add_argument("--registration", default="", help="Disambiguate a flight report by registration")
    parser.add_argument("--icao-hex", default="", help="Disambiguate a flight report by ICAO hex")
    parser.add_argument("--detailed", action="store_true", help="Print complete chronological reports for retained flights")
    args = parser.parse_args()
    try:
        log = configured_log(args.config)
        records = log.records(read_only=True)
        if args.flight or args.registration or args.icao_hex:
            flight_report = log.flight_report(args.flight, args.date, args.registration, args.icao_hex)
            if flight_report is None:
                LOGGER.error("No retained route investigation matches the requested flight")
                return 1
            print(flight_report)
        else:
            print(report(records, detailed=args.detailed))
        if args.csv:
            fields = ["operating_date", "callsign", "registration", "icao_hex", "first_failure_utc",
                      "last_seen_utc", "classification", "status", "resolved_utc", "origin",
                      "destination", "provider", "failed_attempts", "provider_requests",
                      "fallback_attempts", "fallback_successes", "history"]
            with args.csv.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fields, extrasaction="ignore")
                writer.writeheader()
                for record in records:
                    writer.writerow({**record, "history": json.dumps(record["history"])})
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        LOGGER.error("Route failure report unavailable (%s)", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
