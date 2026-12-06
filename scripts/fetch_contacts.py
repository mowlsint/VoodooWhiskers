#!/usr/bin/env python3
"""Fetch AISstream contacts with a time-bounded certificate-pinned emergency mode.

Normal behavior remains strict TLS verification. If, and only if, strict TLS fails
because the server certificate is expired, the client may reconnect with CA/date
verification disabled and then authenticate the peer by an exact SHA-256 leaf
certificate pin before sending the AISstream API key.

The emergency mode has three independent kill switches:
- an exact certificate fingerprint must match AISSTREAM_PINNED_CERT_SHA256;
- the certificate must still identify stream.aisstream.io;
- AISSTREAM_EMERGENCY_PIN_UNTIL must not have passed.

No output file is replaced unless at least one valid AIS message and at least one
kept contact were collected.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import socket
import ssl
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import websockets
from cryptography import x509
from cryptography.x509.oid import NameOID

from vessel_dimensions import length_meters

DATA_DIR = Path("data")
WATCHLIST_PATH = DATA_DIR / "watchlist_master.csv"
FLAG_RISK_PATH = DATA_DIR / "flag_risk_reference.csv"
PORTS_RU_PATH = DATA_DIR / "ports_ru.csv"
PORTS_RU_ALIASES_PATH = DATA_DIR / "ports_ru_enhanced_aliases.csv"
OUTPUT_PATH = DATA_DIR / "ais_contacts_aisstream_latest.json"
RUSSIAN_ROUTE_STATE_PATH = DATA_DIR / "russian_route_state.json"
RUSSIAN_PORTCALL_HISTORY_PATH = DATA_DIR / "russian_portcall_history.jsonl"
RECENT_RUSSIAN_PORTCALL_DAYS = 10
RUSSIAN_ROUTE_STATE_RETENTION_DAYS = 120

# Context-only tanker retention zones. These mirror build_layers.py and allow
# neutral tankers to be visible as a grey, non-VOI context layer.
TANKER_CONTEXT_ZONES = [
    {"id": "kaliningrad_baltiysk_approaches", "min_lat": 54.15, "max_lat": 56.20, "min_lon": 18.20, "max_lon": 22.90},
    {"id": "gulf_of_gdansk", "min_lat": 53.95, "max_lat": 55.85, "min_lon": 17.35, "max_lon": 20.80},
    {"id": "gulf_of_finland_ru_approaches", "min_lat": 58.40, "max_lat": 60.85, "min_lon": 23.40, "max_lon": 30.70},
    {"id": "danish_straits_kattegat", "min_lat": 54.30, "max_lat": 58.50, "min_lon": 8.00, "max_lon": 13.10},
    {"id": "skagen_waiting_area", "min_lat": 56.80, "max_lat": 58.50, "min_lon": 8.10, "max_lon": 12.30},
    {"id": "german_bight", "min_lat": 53.00, "max_lat": 56.25, "min_lon": 4.70, "max_lon": 9.40},
    {"id": "dover_channel_gateway", "min_lat": 50.70, "max_lat": 51.75, "min_lon": -0.60, "max_lon": 2.30},
    {"id": "gibraltar_west_med_gateway", "min_lat": 35.10, "max_lat": 37.30, "min_lon": -6.20, "max_lon": -2.50},
]

AISSTREAM_URL = os.getenv("AISSTREAM_URL", "wss://stream.aisstream.io/v0/stream").strip()

MESSAGE_TYPES = [
    "PositionReport",
    "StandardClassBPositionReport",
    "ExtendedClassBPositionReport",
    "ShipStaticData",
    "StaticDataReport",
]

BOUNDING_BOXES = [
    [[53.0, 3.0], [60.8, 30.5]],    # North Sea + Baltic + Danish Straits
    [[49.5, -6.5], [53.5, 3.5]],    # English Channel / Dover / Western approaches gateway
    [[35.0, -6.5], [38.8, 16.5]],   # Gibraltar / western Mediterranean shadow-fleet gateway
    [[41.0, 26.0], [47.5, 42.5]],   # Black Sea
]

FALLBACK_FLAG_RISK_MIDS = {
    "306", "307", "312", "314", "341", "351", "352", "353", "354", "355", "356", "357",
    "370", "371", "372", "373", "511", "518", "538", "570", "607", "613", "616", "621",
    "626", "632", "636", "647", "650", "660", "667", "668", "669", "671", "676", "677", "679", "750",
}

RUSSIAN_PORT_ALLOWLIST = {"RUKGD", "RUBLT", "RUULU", "RUUST"}
RUSSIAN_PORT_NAME_ALIASES = {
    "USTLUGA", "STPETERSBURG", "SAINTPETERSBURG", "KALININGRAD", "BALTIYSK", "BALTISK",
    "PRIMORSK", "VYSOTSK", "VYBORG", "MURMANSK", "ARKHANGELSK", "NOVOROSSIYSK",
    "NOVOROSSIISK", "TUAPSE", "TAMAN", "KAVKAZ", "ROSTOV", "ROSTOVONDON", "AZOV",
    "TAGANROG", "MAKHACHKALA", "VLADIVOSTOK", "NAKHODKA", "KOZMINO", "VANINO",
    "DEKASTRI", "KORSAKOV", "SEVASTOPOL", "KERCH", "FEODOSIA",
}


def clean_str(v: Any) -> str:
    return "" if v is None else str(v).strip()


def norm_text(v: Any) -> str:
    s = clean_str(v).upper()
    return re.sub(r"\s+", " ", s)


def norm_key(v: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", norm_text(v))


def digits(v: Any) -> str:
    return re.sub(r"\D", "", clean_str(v))


def merge_contact(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for k, v in src.items():
        if v in ("", None, [], {}):
            continue
        dst[k] = v


def contact_key(d: dict[str, Any]) -> str:
    return digits(d.get("mmsi")) or digits(d.get("imo")) or norm_text(d.get("callsign")) or norm_text(d.get("name"))


def is_russian_mmsi_prefix(d: dict[str, Any]) -> bool:
    return digits(d.get("mmsi")).startswith("273")


def load_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def load_watchlist_index() -> dict[str, set[str]]:
    idx = {"mmsi": set(), "imo": set(), "callsign": set(), "name": set()}
    for row in load_csv_rows(WATCHLIST_PATH):
        mmsi = digits(row.get("mmsi"))
        imo = digits(row.get("imo"))
        callsign = norm_text(row.get("callsign"))
        name = norm_text(row.get("name"))
        if mmsi:
            idx["mmsi"].add(mmsi)
        if imo:
            idx["imo"].add(imo)
        if callsign:
            idx["callsign"].add(callsign)
        if name:
            idx["name"].add(name)
    return idx


def load_flag_risk_mids() -> set[str]:
    mids = set(FALLBACK_FLAG_RISK_MIDS)
    for row in load_csv_rows(FLAG_RISK_PATH):
        if str(row.get("active", "true")).strip().lower() not in {"1", "true", "yes", "y"}:
            continue
        for token in re.split(r"[;,|]", clean_str(row.get("mmsi_mid_prefixes"))):
            mid = digits(token)[:3]
            if mid:
                mids.add(mid)
    return mids


def load_russian_port_terms() -> tuple[set[str], set[str]]:
    codes = set(RUSSIAN_PORT_ALLOWLIST)
    names = set(RUSSIAN_PORT_NAME_ALIASES)
    for path in (PORTS_RU_PATH, PORTS_RU_ALIASES_PATH):
        for row in load_csv_rows(path):
            code = norm_key(row.get("unlocode"))
            name = norm_key(row.get("port_name"))
            if code:
                codes.add(code)
            if name:
                names.add(name)
            for alias in re.split(r"[;,|]", clean_str(row.get("aliases"))):
                normalized = norm_key(alias)
                if not normalized:
                    continue
                if len(normalized) == 5 and normalized.startswith("RU"):
                    codes.add(normalized)
                names.add(normalized)
    return codes, names


def is_flag_risk_mid(d: dict[str, Any], risk_mids: set[str]) -> bool:
    mmsi = digits(d.get("mmsi"))
    return len(mmsi) >= 3 and mmsi[:3] in risk_mids


def russian_port_hits(values: list[Any], ru_codes: set[str], ru_names: set[str]) -> list[str]:
    hits: set[str] = set()
    for value in values:
        compact = norm_key(value)
        if not compact:
            continue
        hits.update(code for code in ru_codes if code and code in compact)
        hits.update(name for name in ru_names if len(name) >= 4 and name in compact)
    return sorted(hits)


def destination_value(d: dict[str, Any]) -> str:
    for key in ("destination", "Destination", "destination_unlocode", "next_port"):
        value = clean_str(d.get(key))
        if value:
            return value
    return ""


def destination_russian_port_hits(d: dict[str, Any], ru_codes: set[str], ru_names: set[str]) -> list[str]:
    return russian_port_hits(
        [d.get(k) for k in ("destination", "Destination", "destination_unlocode", "next_port")],
        ru_codes,
        ru_names,
    )


def observed_russian_port_hits(d: dict[str, Any], ru_codes: set[str], ru_names: set[str]) -> list[str]:
    """Use only port-observation fields, never an intended AIS destination."""
    return russian_port_hits(
        [
            d.get(k)
            for k in (
                "last_port_name",
                "last_port_unlocode",
                "port_name",
                "port_unlocode",
                "port_code",
                "last_ru_port",
                "last_ru_port_unlocode",
            )
        ],
        ru_codes,
        ru_names,
    )


def has_russian_destination_or_port(d: dict[str, Any], ru_codes: set[str], ru_names: set[str]) -> bool:
    return bool(
        destination_russian_port_hits(d, ru_codes, ru_names)
        or observed_russian_port_hits(d, ru_codes, ru_names)
        or d.get("to_russia_declared") is True
        or d.get("recent_russian_portcall_unconfirmed_10d") is True
        or d.get("recent_russian_portcall_confirmed_10d") is True
    )


def parse_optional_datetime(value: Any) -> datetime | None:
    raw = clean_str(value)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def route_identity_alias(value: Any) -> str:
    raw = clean_str(value)
    kind, separator, identifier = raw.partition(":")
    if not separator:
        return ""
    identifier = digits(identifier)
    if kind == "imo" and len(identifier) == 7:
        return f"imo:{identifier}"
    if kind == "mmsi" and len(identifier) == 9 and identifier != "000000000":
        return f"mmsi:{identifier}"
    return ""


def route_identity_candidates(contact: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    imo = digits(contact.get("imo"))
    mmsi = digits(contact.get("mmsi"))
    if len(imo) == 7:
        candidates.append(f"imo:{imo}")
    if len(mmsi) == 9 and mmsi != "000000000":
        candidates.append(f"mmsi:{mmsi}")
    return candidates


def load_russian_route_state() -> dict[str, Any]:
    empty = {"schema_version": "2.0.0", "vessels": {}}
    if not RUSSIAN_ROUTE_STATE_PATH.exists():
        return empty
    try:
        payload = json.loads(RUSSIAN_ROUTE_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(payload, dict) or not isinstance(payload.get("vessels"), dict):
        return empty

    # Migrate legacy state without allowing names/callsigns to join vessels.
    # Entries with multiple IMO or MMSI identities are ambiguous and cannot be
    # safely carried forward from the old alias-based matching policy.
    candidates: list[tuple[str, dict[str, Any], set[str]]] = []
    for old_key, raw_entry in payload["vessels"].items():
        if not isinstance(raw_entry, dict):
            continue
        raw_aliases = raw_entry.get("identity_aliases")
        if not isinstance(raw_aliases, list):
            raw_aliases = []
        identity_aliases = {
            alias
            for alias in (
                route_identity_alias(old_key),
                *(route_identity_alias(value) for value in raw_aliases),
            )
            if alias
        }
        imo = digits(raw_entry.get("imo"))
        mmsi = digits(raw_entry.get("mmsi"))
        if len(imo) == 7:
            identity_aliases.add(f"imo:{imo}")
        if len(mmsi) == 9 and mmsi != "000000000":
            identity_aliases.add(f"mmsi:{mmsi}")

        imo_aliases = {alias for alias in identity_aliases if alias.startswith("imo:")}
        mmsi_aliases = {alias for alias in identity_aliases if alias.startswith("mmsi:")}
        if len(imo_aliases) > 1 or len(mmsi_aliases) > 1:
            continue
        canonical = next(iter(imo_aliases or mmsi_aliases), "")
        if not canonical:
            continue
        entry = dict(raw_entry)
        entry["identity_key"] = canonical
        entry["identity_aliases"] = sorted(identity_aliases)
        candidates.append((canonical, entry, identity_aliases))

    owners: dict[str, set[str]] = {}
    canonical_counts: dict[str, int] = {}
    for canonical, _, identity_aliases in candidates:
        canonical_counts[canonical] = canonical_counts.get(canonical, 0) + 1
        for alias in identity_aliases:
            owners.setdefault(alias, set()).add(canonical)
    ambiguous = {canonical for canonical, count in canonical_counts.items() if count > 1}
    for keys in owners.values():
        if len(keys) > 1:
            ambiguous.update(keys)

    payload["vessels"] = {
        canonical: entry
        for canonical, entry, _ in candidates
        if canonical not in ambiguous
    }
    payload["schema_version"] = "2.0.0"
    return payload


RUSSIAN_PORTCALL_HISTORY_RETENTION_DAYS = 14
RUSSIAN_PORTCALL_HISTORY_MAX_BYTES = 4 * 1024 * 1024


def append_russian_route_events(events: list[dict[str, Any]], now: datetime | None = None) -> None:
    """Keep a bounded, deduplicated event log, including on runs without new events."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = now - timedelta(days=RUSSIAN_PORTCALL_HISTORY_RETENTION_DAYS)
    path = RUSSIAN_PORTCALL_HISTORY_PATH
    retained = {}
    expired = invalid = duplicate = dropped_size = 0

    def accept(event):
        nonlocal expired, invalid, duplicate
        if not isinstance(event, dict):
            invalid += 1
            return
        event_id = clean_str(event.get("event_id"))
        stamp = parse_optional_datetime(event.get("event_at"))
        if not event_id or stamp is None or stamp > now + timedelta(days=1):
            invalid += 1
            return
        if stamp < cutoff:
            expired += 1
            return
        if event_id in retained:
            duplicate += 1
            return
        retained[event_id] = (stamp, event)

    if path.exists():
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    accept(json.loads(line))
                except json.JSONDecodeError:
                    invalid += 1
    for event in events:
        accept(event)

    # Preserve the newest events first; never alter event evidence or confidence.
    selected = []
    total = 0
    for stamp, event in sorted(retained.values(), key=lambda item: (item[0], item[1]["event_id"]), reverse=True):
        encoded = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if total + len(encoded) > RUSSIAN_PORTCALL_HISTORY_MAX_BYTES:
            dropped_size += 1
            continue
        selected.append(encoded)
        total += len(encoded)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
        for encoded in reversed(selected):
            handle.write(encoded)
        temp_name = handle.name
    Path(temp_name).replace(path)
    print(json.dumps({"russian_portcall_history_retention": {
        "retention_days": RUSSIAN_PORTCALL_HISTORY_RETENTION_DAYS,
        "max_bytes": RUSSIAN_PORTCALL_HISTORY_MAX_BYTES,
        "retained": len(selected), "bytes": total, "expired": expired,
        "invalid": invalid, "duplicates": duplicate, "dropped_for_size": dropped_size,
        "complete_within_retention": dropped_size == 0 and invalid == 0
    }}))



RUSSIAN_ROUTE_STATE_MAX_BYTES = 8 * 1024 * 1024


def bound_russian_route_state(state: dict[str, Any], now: datetime,
                              max_bytes: int = RUSSIAN_ROUTE_STATE_MAX_BYTES) -> dict[str, Any]:
    """Retain relevant route evidence intact; shed neutral state before active state."""
    cutoff = now - timedelta(days=RUSSIAN_ROUTE_STATE_RETENTION_DAYS)
    original = state["vessels"]
    result = {**state, "vessels": {}}
    kept = result["vessels"]
    neutral = []
    expired = 0

    def encoded(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def active(entry):
        return bool(entry.get("to_russia_declared")) or any(
            (parse_optional_datetime(entry.get(field)) or datetime.min.replace(tzinfo=timezone.utc)) >= now
            for field in ("recent_confirmed_until", "recent_unconfirmed_until")
        )

    for key, entry in original.items():
        updated = parse_optional_datetime(entry.get("updated_at"))
        if active(entry):
            # Preserve the existing expiry for old declarations, but never drop
            # an unexpired confirmed/unconfirmed window because of storage pressure.
            window_active = any(
                (parse_optional_datetime(entry.get(field)) or datetime.min.replace(tzinfo=timezone.utc)) >= now
                for field in ("recent_confirmed_until", "recent_unconfirmed_until")
            )
            if window_active or updated is None or updated >= cutoff:
                kept[key] = entry
            else:
                expired += 1
        elif updated is None or updated >= cutoff:
            neutral.append((updated or now, key, entry))
        else:
            expired += 1

    total = len(encoded(result)) + 1
    if total > max_bytes:
        raise ValueError("Active Russian route evidence exceeds storage budget; refusing silent evidence loss")
    protected = len(kept)
    dropped = 0
    for _, key, entry in sorted(neutral, key=lambda item: (item[0], item[1]), reverse=True):
        extra = len(encoded(key)) + 1 + len(encoded(entry)) + bool(kept)
        if total + extra > max_bytes:
            dropped += 1
            continue
        kept[key] = entry
        total += extra
    print(json.dumps({"russian_route_state_retention": {
        "max_bytes": max_bytes, "bytes": total, "protected": protected,
        "retained": len(kept), "expired": expired, "neutral_dropped_for_size": dropped
    }}))
    return result


def apply_russian_route_state(
    contacts: list[dict[str, Any]],
    ru_codes: set[str],
    ru_names: set[str],
    provider: str,
    observed_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Track Russian destination declarations using IMO or MMSI identity only.

    A Russian AIS destination is an intention only and never confirms a portcall.
    A non-empty later destination change starts a 10-day unconfirmed context lead.
    Explicit port fields create the separate confirmed state.
    """
    now = (observed_at or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    now_iso = now.isoformat()
    state = load_russian_route_state()
    vessels = state.setdefault("vessels", {})
    aliases: dict[str, str] = {}
    for key, entry in vessels.items():
        key_alias = route_identity_alias(key)
        if key_alias:
            aliases[key_alias] = key
        for raw_alias in entry.get("identity_aliases") or []:
            alias = route_identity_alias(raw_alias)
            if alias:
                aliases[alias] = key

    events: list[dict[str, Any]] = []
    annotated: list[dict[str, Any]] = []
    for raw_contact in contacts:
        contact = dict(raw_contact)
        candidates = route_identity_candidates(contact)
        if not candidates:
            annotated.append(contact)
            continue

        incoming_imo = digits(contact.get("imo"))
        identity_conflict = False
        state_key = None
        for candidate in candidates:
            matched_key = aliases.get(candidate)
            if not matched_key:
                continue
            matched_entry = vessels.get(matched_key) or {}
            stored_imo = digits(matched_entry.get("imo"))
            if len(incoming_imo) == 7 and len(stored_imo) == 7 and incoming_imo != stored_imo:
                identity_conflict = True
                continue
            state_key = matched_key
            break
        if state_key is None:
            # Candidates are ordered by IMO, then MMSI; no name/callsign fallback.
            state_key = candidates[0]

        entry = dict(vessels.get(state_key) or {})
        current_imo = digits(contact.get("imo"))
        current_mmsi = digits(contact.get("mmsi"))
        stored_imo = digits(entry.get("imo"))
        stored_mmsi = digits(entry.get("mmsi"))
        resolved_imo = current_imo if len(current_imo) == 7 else stored_imo if len(stored_imo) == 7 else ""
        resolved_mmsi = current_mmsi if len(current_mmsi) == 9 and current_mmsi != "000000000" else stored_mmsi if len(stored_mmsi) == 9 and stored_mmsi != "000000000" else ""

        if resolved_mmsi:
            mmsi_alias = f"mmsi:{resolved_mmsi}"
            mmsi_owner = aliases.get(mmsi_alias)
            if mmsi_owner and mmsi_owner != state_key:
                identity_conflict = True
                resolved_mmsi = stored_mmsi if aliases.get(f"mmsi:{stored_mmsi}") == state_key else ""

        identity_aliases = []
        if resolved_imo:
            identity_aliases.append(f"imo:{resolved_imo}")
        if resolved_mmsi:
            identity_aliases.append(f"mmsi:{resolved_mmsi}")
        identity_aliases = sorted(set(identity_aliases))
        if identity_conflict:
            contact["russian_route_identity_conflict"] = True

        entry.update({
            "identity_key": state_key,
            "identity_aliases": identity_aliases,
            "imo": resolved_imo,
            "mmsi": resolved_mmsi,
            "callsign": clean_str(contact.get("callsign")) or entry.get("callsign") or "",
            "name": clean_str(contact.get("name")) or entry.get("name") or "",
            "last_seen_at": clean_str(contact.get("last_seen_utc")) or now_iso,
            "last_provider": provider,
        })
        destination = destination_value(contact)
        destination_hits = destination_russian_port_hits(contact, ru_codes, ru_names)
        port_hits = observed_russian_port_hits(contact, ru_codes, ru_names)

        def add_event(event_type: str, confidence: str, basis: str, hits: list[str]) -> None:
            event_time = clean_str(contact.get("last_seen_utc")) or now_iso
            event_id = hashlib.sha256(
                f"{state_key}|{event_type}|{event_time}|{destination}|{','.join(hits)}".encode("utf-8")
            ).hexdigest()[:24]
            events.append({
                "event_id": event_id,
                "event_type": event_type,
                "event_at": event_time,
                "identity_key": state_key,
                "identity_aliases": identity_aliases,
                "imo": entry.get("imo"),
                "mmsi": entry.get("mmsi"),
                "callsign": entry.get("callsign"),
                "name": entry.get("name"),
                "destination": destination,
                "russian_port_hits": hits,
                "confidence": confidence,
                "basis": basis,
                "provider": provider,
                "latitude": contact.get("latitude"),
                "longitude": contact.get("longitude"),
            })

        previous_declared = bool(entry.get("to_russia_declared"))
        previous_destination = clean_str(entry.get("declared_destination"))
        if destination_hits:
            entry["to_russia_declared"] = True
            entry["declared_destination"] = destination
            entry["declared_port_hits"] = destination_hits
            entry.setdefault("declaration_first_seen_at", now_iso)
            entry["declaration_last_seen_at"] = now_iso
            entry.pop("recent_unconfirmed_until", None)
            entry.pop("recent_unconfirmed_started_at", None)
            contact.update({
                "to_russia_declared": True,
                "to_russia_declared_basis": "current_ais_destination",
                "to_russia_declared_port_hits": destination_hits,
                "from_russia_confirmed": False,
            })
            if not previous_declared or norm_key(previous_destination) != norm_key(destination):
                add_event("to_russia_declared", "declared", "current_ais_destination", destination_hits)
        elif destination and previous_declared:
            until = now + timedelta(days=RECENT_RUSSIAN_PORTCALL_DAYS)
            entry["to_russia_declared"] = False
            entry["recent_unconfirmed_started_at"] = now_iso
            entry["recent_unconfirmed_until"] = until.isoformat()
            entry["destination_after_declaration"] = destination
            contact.update({
                "to_russia_declared": False,
                "recent_russian_portcall_unconfirmed_10d": True,
                "recent_ru_portcall_confidence": "unconfirmed",
                "recent_ru_portcall_basis": "destination_changed_after_russian_destination",
                "recent_ru_portcall_started_at": now_iso,
                "recent_ru_portcall_until": until.isoformat(),
                "from_russia_confirmed": False,
            })
            add_event(
                "recent_russian_portcall_unconfirmed",
                "unconfirmed",
                "destination_changed_after_russian_destination",
                list(entry.get("declared_port_hits") or []),
            )
        elif previous_declared:
            # A short AIS sample often contains a position report without fresh
            # static voyage data. Missing destination data must not fabricate a
            # route change or drop an active declaration.
            contact.update({
                "to_russia_declared": True,
                "to_russia_declared_basis": "last_observed_russian_destination",
                "to_russia_declared_port_hits": list(entry.get("declared_port_hits") or []),
                "from_russia_confirmed": False,
            })
        else:
            recent_until = parse_optional_datetime(entry.get("recent_unconfirmed_until"))
            if recent_until and recent_until >= now:
                contact.update({
                    "to_russia_declared": False,
                    "recent_russian_portcall_unconfirmed_10d": True,
                    "recent_ru_portcall_confidence": "unconfirmed",
                    "recent_ru_portcall_basis": "destination_changed_after_russian_destination",
                    "recent_ru_portcall_started_at": entry.get("recent_unconfirmed_started_at"),
                    "recent_ru_portcall_until": entry.get("recent_unconfirmed_until"),
                    "from_russia_confirmed": False,
                })

        if port_hits:
            confirmed_until = now + timedelta(days=RECENT_RUSSIAN_PORTCALL_DAYS)
            was_confirmed = (parse_optional_datetime(entry.get("recent_confirmed_until")) or datetime.min.replace(tzinfo=timezone.utc)) >= now
            entry["recent_confirmed_started_at"] = entry.get("recent_confirmed_started_at") or now_iso
            entry["recent_confirmed_until"] = confirmed_until.isoformat()
            entry["confirmed_port_hits"] = port_hits
            contact.update({
                "recent_russian_portcall_confirmed_10d": True,
                "recent_ru_portcall_confidence": "confirmed",
                "recent_ru_portcall_basis": "observed_port_field",
                "recent_ru_portcall_started_at": entry.get("recent_confirmed_started_at"),
                "recent_ru_portcall_until": entry.get("recent_confirmed_until"),
                "from_russia_confirmed": True,
            })
            if not was_confirmed:
                add_event("recent_russian_portcall_confirmed", "confirmed", "observed_port_field", port_hits)
        else:
            confirmed_until = parse_optional_datetime(entry.get("recent_confirmed_until"))
            if confirmed_until and confirmed_until >= now:
                contact.update({
                    "recent_russian_portcall_confirmed_10d": True,
                    "recent_russian_portcall_unconfirmed_10d": False,
                    "recent_ru_portcall_confidence": "confirmed",
                    "recent_ru_portcall_basis": "persisted_observed_port_field",
                    "recent_ru_portcall_started_at": entry.get("recent_confirmed_started_at"),
                    "recent_ru_portcall_until": entry.get("recent_confirmed_until"),
                    "from_russia_confirmed": True,
                })

        entry["last_destination_observed"] = destination or entry.get("last_destination_observed") or ""
        entry["updated_at"] = now_iso
        vessels[state_key] = entry
        for alias in identity_aliases:
            aliases[alias] = state_key
        annotated.append(contact)

    state.update({
        "schema_version": "2.0.0",
        "updated_at": now_iso,
        "policy": {
            "identity": "Exact IMO, or exact MMSI when IMO is unavailable; name and callsign are never identity keys.",
            "to_russia_declared": "Current AIS destination declaration only; excluded from map unless another VOI category applies.",
            "recent_russian_portcall_unconfirmed_10d": "A later non-empty destination after a Russian declaration; unconfirmed context only, not evidence of a port call.",
            "recent_russian_portcall_confirmed_10d": "Explicit observed port field or later manual evidence; 10-day confirmed context.",
        },
    })
    state = bound_russian_route_state(state, now)
    atomic_json_write(RUSSIAN_ROUTE_STATE_PATH, state)
    append_russian_route_events(events, now=now)
    return annotated


def parse_float(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def is_tanker_contact(d: dict[str, Any]) -> bool:
    raw_type = clean_str(d.get("ship_type") or d.get("ShipType") or d.get("type") or d.get("Type"))
    try:
        ship_type = int(float(raw_type))
        if 80 <= ship_type <= 89:
            return True
    except (TypeError, ValueError):
        pass
    txt = norm_text(
        " ".join(
            clean_str(d.get(k))
            for k in ["ship_type_text", "vessel_type", "destination", "Destination"]
            if clean_str(d.get(k))
        )
    )
    return bool(re.search(r"\b(TANKER|OIL\s*TANKER|PRODUCT\s*TANKER|CHEMICAL\s*TANKER|CRUDE\s*TANKER|LNG\s*CARRIER|LPG\s*CARRIER|VLCC|SUEZMAX|AFRAMAX)\b", txt))


def tanker_context_zone_ids(d: dict[str, Any]) -> list[str]:
    if not is_tanker_contact(d):
        return []
    lat = parse_float(d.get("latitude") or d.get("Latitude"))
    lon = parse_float(d.get("longitude") or d.get("Longitude"))
    if lat is None or lon is None:
        return []
    return [
        z["id"]
        for z in TANKER_CONTEXT_ZONES
        if z["min_lat"] <= lat <= z["max_lat"] and z["min_lon"] <= lon <= z["max_lon"]
    ]


def is_neutral_tanker_context_candidate(d: dict[str, Any]) -> bool:
    return bool(tanker_context_zone_ids(d))


def is_watchlist_match(d: dict[str, Any], idx: dict[str, set[str]]) -> bool:
    mmsi = digits(d.get("mmsi"))
    imo = digits(d.get("imo"))
    callsign = norm_text(d.get("callsign"))
    # Deliberately no pure-name match: common AIS names create false positives.
    return bool(
        (mmsi and mmsi in idx["mmsi"])
        or (imo and imo in idx["imo"])
        or (callsign and callsign in idx["callsign"])
    )


def keep_contact(
    d: dict[str, Any],
    idx: dict[str, set[str]],
    risk_mids: set[str],
    ru_codes: set[str],
    ru_names: set[str],
) -> bool:
    return (
        is_russian_mmsi_prefix(d)
        or is_watchlist_match(d, idx)
        or is_flag_risk_mid(d, risk_mids)
        or has_russian_destination_or_port(d, ru_codes, ru_names)
        or d.get("recent_russian_portcall_unconfirmed_10d") is True
        or d.get("recent_russian_portcall_confirmed_10d") is True
        or is_neutral_tanker_context_candidate(d)
    )


def extract_contact(msg: dict[str, Any]) -> dict[str, Any]:
    md = msg.get("MetaData") or msg.get("Metadata") or {}
    mt = msg.get("MessageType", "")
    body = (msg.get("Message") or {}).get(mt, {}) if mt else {}
    out: dict[str, Any] = {
        "mmsi": "",
        "imo": "",
        "callsign": "",
        "name": "",
        "latitude": "",
        "longitude": "",
        "destination": "",
        "ship_type": "",
        "length_m": "",
        "navigational_status": "",
        "sog": "",
        "cog": "",
        "true_heading": "",
        "source": "AISStream",
        "message_type_last": mt,
        "last_seen_utc": md.get("time_utc") or datetime.now(timezone.utc).isoformat(),
    }
    if md:
        if md.get("MMSI") is not None:
            out["mmsi"] = str(md.get("MMSI"))
        if md.get("ShipName"):
            out["name"] = clean_str(md.get("ShipName"))
        if md.get("latitude") is not None:
            out["latitude"] = md.get("latitude")
        if md.get("longitude") is not None:
            out["longitude"] = md.get("longitude")
        if md.get("Latitude") is not None and out["latitude"] == "":
            out["latitude"] = md.get("Latitude")
        if md.get("Longitude") is not None and out["longitude"] == "":
            out["longitude"] = md.get("Longitude")
    if mt in {"PositionReport", "StandardClassBPositionReport", "ExtendedClassBPositionReport"}:
        if body.get("UserID") is not None:
            out["mmsi"] = str(body.get("UserID"))
        if body.get("Latitude") is not None:
            out["latitude"] = body.get("Latitude")
        if body.get("Longitude") is not None:
            out["longitude"] = body.get("Longitude")
        out["navigational_status"] = body.get("NavigationalStatus", "")
        out["sog"] = body.get("Sog", "")
        out["cog"] = body.get("Cog", "")
        out["true_heading"] = body.get("TrueHeading", "")
        if body.get("Name") and not out["name"]:
            out["name"] = clean_str(body.get("Name"))
    elif mt == "ShipStaticData":
        if body.get("UserID") is not None:
            out["mmsi"] = str(body.get("UserID"))
        if body.get("ImoNumber") is not None:
            out["imo"] = str(body.get("ImoNumber"))
        if body.get("CallSign"):
            out["callsign"] = clean_str(body.get("CallSign"))
        if body.get("Name"):
            out["name"] = clean_str(body.get("Name"))
        if body.get("Destination"):
            out["destination"] = clean_str(body.get("Destination"))
        if body.get("Type") is not None:
            out["ship_type"] = body.get("Type")
    elif mt == "StaticDataReport":
        if body.get("UserID") is not None:
            out["mmsi"] = str(body.get("UserID"))
        report_a = body.get("ReportA") or {}
        report_b = body.get("ReportB") or {}
        if report_a.get("Name"):
            out["name"] = clean_str(report_a.get("Name"))
        if report_b.get("CallSign"):
            out["callsign"] = clean_str(report_b.get("CallSign"))
        if report_b.get("ShipType") is not None:
            out["ship_type"] = report_b.get("ShipType")
    length = length_meters(body, body.get("ReportA"), body.get("ReportB"))
    if length is not None:
        out["length_m"] = length
    return out


def parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_fingerprint(value: str) -> str:
    return re.sub(r"[^0-9A-Fa-f]", "", value).lower()


def configured_pins() -> set[str]:
    raw = clean_str(os.getenv("AISSTREAM_PINNED_CERT_SHA256"))
    pins = {
        normalize_fingerprint(token)
        for token in re.split(r"[,;\s]+", raw)
        if normalize_fingerprint(token)
    }
    invalid = [pin for pin in pins if len(pin) != 64]
    if invalid:
        raise RuntimeError("AISSTREAM_PINNED_CERT_SHA256 contains a value that isn't a 64-character SHA-256 fingerprint")
    return pins


def cert_datetime(cert: x509.Certificate, attr: str) -> datetime:
    utc_attr = f"{attr}_utc"
    value = getattr(cert, utc_attr, None)
    if value is not None:
        return value.astimezone(timezone.utc)
    legacy = getattr(cert, attr)
    if legacy.tzinfo is None:
        legacy = legacy.replace(tzinfo=timezone.utc)
    return legacy.astimezone(timezone.utc)


def certificate_metadata(der: bytes) -> dict[str, Any]:
    cert = x509.load_der_x509_certificate(der)
    fingerprint = hashlib.sha256(der).hexdigest().lower()
    try:
        san_names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound:
        san_names = []
    common_names = [attr.value for attr in cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
    return {
        "fingerprint_sha256": fingerprint,
        "fingerprint_sha256_display": ":".join(fingerprint[i:i + 2] for i in range(0, 64, 2)).upper(),
        "subject": cert.subject.rfc4514_string(),
        "issuer": cert.issuer.rfc4514_string(),
        "serial_number_hex": format(cert.serial_number, "X"),
        "not_before": cert_datetime(cert, "not_valid_before").replace(microsecond=0).isoformat(),
        "not_after": cert_datetime(cert, "not_valid_after").replace(microsecond=0).isoformat(),
        "dns_names": san_names,
        "common_names": common_names,
    }


def dns_pattern_matches(pattern: str, hostname: str) -> bool:
    pattern = pattern.rstrip(".").lower()
    hostname = hostname.rstrip(".").lower()
    if pattern == hostname:
        return True
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return hostname.endswith(suffix) and hostname.count(".") == pattern.count(".")
    return False


def validate_pinned_certificate(der: bytes, hostname: str) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    pins = configured_pins()
    if not pins:
        raise RuntimeError(
            "Pinned emergency mode was required, but AISSTREAM_PINNED_CERT_SHA256 is missing. "
            "Run this workflow with certificate_probe_only=true, verify the reported fingerprint, "
            "store it as a repository secret, and rerun."
        )

    pin_until_raw = clean_str(os.getenv("AISSTREAM_EMERGENCY_PIN_UNTIL"))
    if not pin_until_raw:
        raise RuntimeError("AISSTREAM_EMERGENCY_PIN_UNTIL is required for pinned emergency mode")
    pin_until = parse_datetime(pin_until_raw)
    if now > pin_until:
        raise RuntimeError(f"Pinned emergency mode expired at {pin_until.isoformat()}")

    metadata = certificate_metadata(der)
    actual = metadata["fingerprint_sha256"]
    if actual not in pins:
        raise RuntimeError(
            "AISstream certificate pin mismatch. "
            f"Presented SHA-256: {metadata['fingerprint_sha256_display']}"
        )

    names = list(metadata["dns_names"]) or list(metadata["common_names"])
    if not any(dns_pattern_matches(name, hostname) for name in names):
        raise RuntimeError(f"Pinned certificate doesn't identify {hostname}; names={names}")

    not_before = parse_datetime(metadata["not_before"])
    not_after = parse_datetime(metadata["not_after"])
    if not_before > now + timedelta(minutes=5):
        raise RuntimeError(f"Pinned certificate isn't valid yet: {not_before.isoformat()}")

    max_expired_days = float(os.getenv("AISSTREAM_PIN_MAX_EXPIRED_DAYS", "60"))
    expired_days = max(0.0, (now - not_after).total_seconds() / 86400.0)
    if expired_days > max_expired_days:
        raise RuntimeError(
            f"Pinned certificate expired {expired_days:.1f} days ago, beyond the allowed {max_expired_days:.1f} days"
        )

    metadata.update({
        "mode": "pinned_leaf_certificate_expiry_ignored",
        "pin_verified": True,
        "hostname_verified_against_certificate": True,
        "certificate_expired": now > not_after,
        "certificate_expired_days": round(expired_days, 2),
        "emergency_pin_until": pin_until.replace(microsecond=0).isoformat(),
    })
    return metadata


def peer_certificate_der(websocket: Any) -> bytes:
    transport = getattr(websocket, "transport", None)
    if transport is None:
        raise RuntimeError("WebSocket transport is unavailable; cannot verify certificate pin")
    ssl_object = transport.get_extra_info("ssl_object")
    if ssl_object is None:
        raise RuntimeError("TLS object is unavailable; refusing to send API key")
    der = ssl_object.getpeercert(binary_form=True)
    if not der:
        raise RuntimeError("Peer certificate is unavailable; refusing to send API key")
    return der


def expired_certificate_error(exc: BaseException) -> bool:
    if isinstance(exc, ssl.SSLCertVerificationError):
        detail = " ".join(
            clean_str(value)
            for value in [getattr(exc, "verify_message", ""), str(exc)]
        ).lower()
        return "expired" in detail
    return False


def strict_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def emergency_ssl_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def open_websocket_with_verified_transport() -> tuple[Any, dict[str, Any]]:
    parsed = urlparse(AISSTREAM_URL)
    hostname = parsed.hostname
    if not hostname:
        raise RuntimeError(f"Invalid AISSTREAM_URL: {AISSTREAM_URL}")

    common_kwargs = {
        "ping_interval": 20,
        "ping_timeout": 20,
        "max_size": 2 ** 22,
        "close_timeout": 5,
        "open_timeout": float(os.getenv("AISSTREAM_OPEN_TIMEOUT_SECONDS", "25")),
    }

    try:
        websocket = await websockets.connect(AISSTREAM_URL, ssl=strict_ssl_context(), **common_kwargs)
        metadata = certificate_metadata(peer_certificate_der(websocket))
        metadata.update({
            "mode": "strict_ca_and_hostname_verification",
            "pin_verified": False,
            "hostname_verified_against_certificate": True,
            "certificate_expired": False,
        })
        return websocket, metadata
    except ssl.SSLCertVerificationError as exc:
        if not expired_certificate_error(exc):
            raise RuntimeError(f"Strict TLS failed for a reason other than certificate expiry: {exc}") from exc
        if os.getenv("AISSTREAM_TLS_MODE", "strict").strip().lower() not in {"auto_pinned_emergency", "pinned_emergency"}:
            raise
        print(f"WARNING: strict TLS rejected an expired AISstream certificate: {exc}")

    websocket = await websockets.connect(AISSTREAM_URL, ssl=emergency_ssl_context(), **common_kwargs)
    try:
        metadata = validate_pinned_certificate(peer_certificate_der(websocket), hostname)
    except Exception:
        await websocket.close()
        raise
    print(
        "WARNING: AISstream emergency transport active; exact leaf certificate pin verified, "
        "certificate date validity intentionally ignored."
    )
    return websocket, metadata


async def collect_stream(subscription: dict[str, Any], duration_seconds: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    contacts: dict[str, dict[str, Any]] = {}
    accepted_messages = 0
    invalid_json_messages = 0
    connection_attempts = 0
    connection_errors: list[str] = []
    transport_modes: set[str] = set()
    last_security: dict[str, Any] = {}
    deadline = time.monotonic() + duration_seconds
    max_attempts = max(1, int(os.getenv("AISSTREAM_MAX_CONNECTION_ATTEMPTS", "3")))

    while time.monotonic() < deadline and connection_attempts < max_attempts:
        connection_attempts += 1
        websocket = None
        try:
            websocket, security = await open_websocket_with_verified_transport()
            last_security = security
            transport_modes.add(str(security.get("mode")))
            # The API key is sent only after strict TLS verification or exact pin validation.
            await websocket.send(json.dumps(subscription))

            while time.monotonic() < deadline:
                remaining = max(0.1, deadline - time.monotonic())
                try:
                    raw = await asyncio.wait_for(websocket.recv(), timeout=min(5.0, remaining))
                except asyncio.TimeoutError:
                    continue

                try:
                    msg = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    invalid_json_messages += 1
                    continue

                if isinstance(msg, dict) and msg.get("error"):
                    raise RuntimeError(f"AISstream API error: {msg['error']}")
                if not isinstance(msg, dict) or not msg.get("MessageType"):
                    continue

                accepted_messages += 1
                contact = extract_contact(msg)
                key = contact_key(contact)
                if not key:
                    continue
                if key not in contacts:
                    contacts[key] = {}
                merge_contact(contacts[key], contact)

            break
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}"
            connection_errors.append(error_text)
            print(f"AISstream connection attempt {connection_attempts}/{max_attempts} failed: {error_text}")
            if connection_attempts >= max_attempts or time.monotonic() >= deadline:
                break
            backoff = min(30, 10 * connection_attempts)
            await asyncio.sleep(min(backoff, max(0.0, deadline - time.monotonic())))
        finally:
            if websocket is not None:
                try:
                    await websocket.close()
                except Exception:
                    pass

    if accepted_messages < int(os.getenv("AISSTREAM_MIN_MESSAGES", "1")):
        raise RuntimeError(
            "AISstream delivered no usable AIS messages; preserving the previous provider snapshot. "
            f"Connection errors: {connection_errors or ['none; stream remained silent']}"
        )

    stats = {
        "requested_duration_seconds": duration_seconds,
        "connection_attempts": connection_attempts,
        "accepted_ais_messages": accepted_messages,
        "invalid_json_messages": invalid_json_messages,
        "unique_contacts_before_filter": len(contacts),
        "transport_modes_seen": sorted(transport_modes),
        "transport_security": last_security,
        "connection_errors": connection_errors,
    }
    return list(contacts.values()), stats


def atomic_json_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        json.dump(payload, tmp, ensure_ascii=False, separators=(",", ":"))
        tmp.write("\n")
        temp_name = tmp.name
    Path(temp_name).replace(path)


async def probe_one_address(hostname: str, address: str, family: int, port: int) -> dict[str, Any]:
    context = emergency_ssl_context()
    started = time.monotonic()
    writer = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                host=address,
                port=port,
                family=family,
                ssl=context,
                server_hostname=hostname,
            ),
            timeout=float(os.getenv("AISSTREAM_OPEN_TIMEOUT_SECONDS", "25")),
        )
        ssl_object = writer.get_extra_info("ssl_object")
        if ssl_object is None:
            raise RuntimeError("No TLS object returned")
        der = ssl_object.getpeercert(binary_form=True)
        if not der:
            raise RuntimeError("No peer certificate returned")
        result = certificate_metadata(der)
        result.update({
            "address": address,
            "family": "IPv6" if family == socket.AF_INET6 else "IPv4",
            "tls_version": ssl_object.version(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "ok": True,
        })
        return result
    except Exception as exc:
        return {
            "address": address,
            "family": "IPv6" if family == socket.AF_INET6 else "IPv4",
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def probe_certificate() -> int:
    parsed = urlparse(AISSTREAM_URL)
    hostname = parsed.hostname
    if not hostname:
        raise RuntimeError(f"Invalid AISSTREAM_URL: {AISSTREAM_URL}")
    port = parsed.port or 443

    max_attempts = max(1, int(os.getenv("AISSTREAM_PROBE_ATTEMPTS", "3")))
    base_backoff = max(1.0, float(os.getenv("AISSTREAM_PROBE_BACKOFF_SECONDS", "10")))
    all_attempts: list[dict[str, Any]] = []
    successful: list[dict[str, Any]] = []

    for attempt in range(1, max_attempts + 1):
        loop = asyncio.get_running_loop()
        addrinfo = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        addresses: list[tuple[int, str]] = []
        seen: set[tuple[int, str]] = set()
        for family, _socktype, _proto, _canonname, sockaddr in addrinfo:
            address = sockaddr[0]
            key = (family, address)
            if key not in seen:
                seen.add(key)
                addresses.append(key)

        results = [await probe_one_address(hostname, address, family, port) for family, address in addresses]
        all_attempts.append({"attempt": attempt, "results": results})
        successful.extend(result for result in results if result.get("ok"))
        if successful:
            break
        if attempt < max_attempts:
            await asyncio.sleep(base_backoff * attempt)

    print(json.dumps({
        "hostname": hostname,
        "port": port,
        "attempts": all_attempts,
    }, indent=2))

    fingerprints = sorted({result["fingerprint_sha256"] for result in successful})
    for fingerprint in fingerprints:
        display = ":".join(fingerprint[i:i + 2] for i in range(0, 64, 2)).upper()
        print(f"::notice title=AISstream SHA-256 certificate pin::{display}")

    if not successful:
        print("ERROR: no AISstream endpoint returned a TLS certificate after all probe attempts")
        return 1
    if len(fingerprints) > 1:
        print("ERROR: AISstream backends presented different leaf certificates; do not enable pinned emergency mode yet")
        return 2
    return 0


async def main() -> int:
    api_key = clean_str(os.getenv("AISSTREAM_API_KEY"))
    if not api_key:
        raise SystemExit("AISSTREAM_API_KEY missing")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    watch_idx = load_watchlist_index()
    risk_mids = load_flag_risk_mids()
    ru_codes, ru_names = load_russian_port_terms()
    subscription = {
        "APIKey": api_key,
        "BoundingBoxes": BOUNDING_BOXES,
        "FilterMessageTypes": MESSAGE_TYPES,
    }

    duration_seconds = max(30, int(os.getenv("AISSTREAM_SAMPLE_SECONDS", "1800")))
    contacts_raw, fetch_stats = await collect_stream(subscription, duration_seconds)
    contacts_raw = apply_russian_route_state(
        contacts_raw,
        ru_codes,
        ru_names,
        provider="aisstream",
    )
    contacts_out = [
        contact
        for contact in contacts_raw
        if keep_contact(contact, watch_idx, risk_mids, ru_codes, ru_names)
    ]
    min_kept = max(0, int(os.getenv("AISSTREAM_MIN_KEPT_CONTACTS", "1")))
    if len(contacts_out) < min_kept:
        raise RuntimeError(
            f"AISstream returned {len(contacts_raw)} unique contacts but only {len(contacts_out)} passed filters; "
            "preserving the previous provider snapshot instead of writing an unexpectedly empty result."
        )

    transport_mode = clean_str(fetch_stats.get("transport_security", {}).get("mode"))
    for contact in contacts_out:
        contact["transport_security_mode"] = transport_mode

    payload = {
        "schema_version": "1.1.0",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "source": "AISStream",
        "filter_mode": "BoundingBoxes + Russian MMSI + watchlist + flag-risk MMSI prefixes + Russian destination/port terms + neutral tanker context zones",
        "coverage_mode": "global_selected_regions",
        "transport_security": fetch_stats["transport_security"],
        "fetch_stats": fetch_stats,
        "count": len(contacts_out),
        "contacts": contacts_out,
    }
    atomic_json_write(OUTPUT_PATH, payload)
    print(
        f"AISstream fetch complete: {fetch_stats['accepted_ais_messages']} AIS messages, "
        f"{len(contacts_raw)} unique contacts, {len(contacts_out)} kept; transport={transport_mode}"
    )
    return 0


def cli() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--probe-certificate",
        action="store_true",
        help="Print current AISstream endpoint certificate metadata and SHA-256 fingerprint without sending an API key.",
    )
    args = parser.parse_args()
    if args.probe_certificate:
        return asyncio.run(probe_certificate())
    return asyncio.run(main())


if __name__ == "__main__":
    raise SystemExit(cli())
