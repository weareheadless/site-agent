"""The bookable-at-birth migration does what the decision says, and no more.

The owner's decision: a new site starts enabled for booking, because publishing
a booking form is the act of accepting bookings. Three invariants in
`mailflare-booking-service.ts` refuse an enabled state that is not real -- a
zone, hours, and at least one active type -- so the defaults have to satisfy
them rather than bypass them.

The zone is the one input that cannot be a default. Availability is computed in
it, and a guessed zone offers slots at the wrong local hour, so a tenant
without a registered zone stays unbookable on purpose.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "packages/helloada-mailflare/integration-migrations/0064_helloada_bookable_at_birth.sql"

SCHEMA = """
CREATE TABLE booking_events (
  id TEXT PRIMARY KEY, user_id TEXT, name TEXT, slug TEXT, description TEXT DEFAULT '',
  color TEXT DEFAULT '', host_ids TEXT DEFAULT '[]', duration_minutes INTEGER,
  location TEXT DEFAULT '', weekdays TEXT DEFAULT '[]', start_time TEXT DEFAULT '',
  end_time TEXT DEFAULT '', time_ranges TEXT DEFAULT '[]', time_zone TEXT DEFAULT '',
  enabled INTEGER DEFAULT 1, created_at INTEGER, updated_at INTEGER,
  helloada_buffer_minutes INTEGER DEFAULT 0,
  helloada_weekly_availability TEXT DEFAULT '[]', helloada_locales TEXT DEFAULT '[]',
  helloada_calendar_enabled INTEGER DEFAULT 0,
  helloada_minimum_notice_hours INTEGER DEFAULT 24,
  helloada_booking_window_days INTEGER DEFAULT 60,
  helloada_payload_managed INTEGER DEFAULT 0, helloada_revision INTEGER DEFAULT 1
);
CREATE TABLE helloada_tenant_owners (
  tenant_id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL UNIQUE, created_at INTEGER
);
CREATE TABLE calendar_events (
  id TEXT PRIMARY KEY, user_id TEXT, helloada_booking_type_id TEXT
);
CREATE TABLE helloada_booking_settings (
  user_id TEXT PRIMARY KEY, enabled INTEGER DEFAULT 0, time_zone TEXT DEFAULT '',
  weekly_availability TEXT DEFAULT '[]', max_concurrent_appointments INTEGER DEFAULT 1,
  minimum_notice_hours INTEGER DEFAULT 24, booking_window_days INTEGER DEFAULT 60,
  revision INTEGER DEFAULT 1, updated_at INTEGER
);
"""


@pytest.fixture()
def database() -> sqlite3.Connection:
    # D1 supplies these; stock sqlite does not.
    connection = sqlite3.connect(":memory:")
    connection.create_function("unixepoch", 0, lambda: int(time.time()))
    connection.create_function("hex", 1, lambda value: value.hex().upper())
    connection.create_function("randomblob", 1, lambda count: os.urandom(count))
    connection.executescript(SCHEMA)
    for tenant, zone in (("with-zone", "America/Cancun"), ("no-zone", "")):
        connection.execute(
            "INSERT INTO helloada_booking_settings "
            "(user_id, enabled, time_zone, weekly_availability, revision, updated_at) "
            "VALUES (?, 0, ?, '[]', 1, 1)",
            (tenant, zone),
        )
    # Both fixture tenants are workspace owners; only their zone differs.
    connection.executemany(
        "INSERT INTO helloada_tenant_owners (tenant_id, owner_user_id, created_at) VALUES (?, ?, 1)",
        (("t1", "with-zone"), ("t2", "no-zone")),
    )
    connection.executescript(MIGRATION.read_text(encoding="utf-8"))
    return connection


def state(connection: sqlite3.Connection, tenant: str) -> tuple[int, str, str, int]:
    row = connection.execute(
        "SELECT enabled, time_zone, weekly_availability FROM helloada_booking_settings WHERE user_id = ?",
        (tenant,),
    ).fetchone()
    types = connection.execute(
        "SELECT COUNT(*) FROM booking_events WHERE user_id = ? AND enabled = 1", (tenant,)
    ).fetchone()[0]
    return int(row[0]), row[1], row[2], int(types)


def test_a_tenant_with_a_registered_zone_is_bookable_at_birth(database):
    enabled, zone, hours, types = state(database, "with-zone")
    assert enabled == 1, "a site with a known zone should accept bookings"
    assert zone == "America/Cancun"
    assert hours != "[]", "default availability must satisfy the service's hours invariant"
    assert types >= 1, "enabling requires at least one active type"


def test_a_tenant_without_a_zone_stays_unbookable_rather_than_guessing(database):
    enabled, zone, hours, types = state(database, "no-zone")
    assert zone == ""
    assert enabled == 0, "a slot in the wrong zone is worse than no slot"
    # The rest of the defaults are still planted, so registering a zone later is
    # the only remaining step.
    assert hours != "[]"
    assert types >= 1


def test_registering_a_zone_later_makes_the_site_bookable(database):
    database.execute("UPDATE helloada_booking_settings SET time_zone = 'America/Mexico_City' WHERE user_id = 'no-zone'")
    enabled, zone, _, _ = state(database, "no-zone")
    assert zone == "America/Mexico_City"
    assert enabled == 1, "the tenant should become bookable without a second release"


def test_the_defaults_never_overwrite_availability_the_owner_set(database):
    database.execute(
        "UPDATE helloada_booking_settings SET weekly_availability = ? WHERE user_id = 'with-zone'",
        ('[{"day":2,"startTime":"10:00","endTime":"12:00"}]',),
    )
    # A later release ships the same migration text; only the ALTER is idempotent
    # in D1's ledger, so run just the defaults pass as a second release would.
    defaults = MIGRATION.read_text(encoding="utf-8")
    body = defaults[defaults.index("UPDATE helloada_booking_settings\nSET weekly_availability"):]
    body = body[: body.index("CREATE TRIGGER")]
    database.execute("UPDATE helloada_booking_settings SET helloada_defaults_revision = 1 WHERE user_id = 'with-zone'")
    database.executescript(body)
    hours = database.execute(
        "SELECT weekly_availability FROM helloada_booking_settings WHERE user_id = 'with-zone'"
    ).fetchone()[0]
    assert "10:00" in hours, "an owner's own hours must survive a defaults pass"


REPAIR = ROOT / "packages/helloada-mailflare/integration-migrations/0065_helloada_repair_booking_type_ids.sql"


def test_the_default_type_id_is_lowercase_hex_the_public_route_can_address(database):
    """0064 built the id from SQLite's hex(), which is uppercase.

    The public route accepts `ha_booking_<32 lowercase hex>` only, so an
    uppercase id is a type no page can link to and no visitor can book.
    """
    row = database.execute(
        "SELECT id FROM booking_events WHERE user_id = 'with-zone'"
    ).fetchone()
    assert row, "a bookable tenant needs a default type"
    type_id = row[0]
    assert len(type_id) == len("ha_booking_") + 32, type_id
    assert type_id == type_id.lower(), f"uppercase id is unaddressable: {type_id}"


def test_0065_repairs_an_uppercase_id_to_one_that_resolves(database):
    database.execute("UPDATE booking_events SET id = 'ha_booking_' || upper(substr(id, 12))")
    database.executescript(REPAIR.read_text(encoding="utf-8"))
    row = database.execute("SELECT id FROM booking_events WHERE user_id = 'with-zone'").fetchone()
    assert row[0] == row[0].lower(), "the repair must leave an addressable id"


def test_a_service_account_does_not_get_a_bookable_default_type(database):
    """The default type belongs to the workspace owner, not every settings row."""
    database.execute(
        "INSERT INTO helloada_booking_settings (user_id, enabled, time_zone, weekly_availability, revision, updated_at) "
        "VALUES ('service', 0, 'America/Cancun', '[]', 1, 1)"
    )
    database.execute(
        "INSERT INTO booking_events (id, user_id, name, slug, duration_minutes, enabled, helloada_payload_managed) "
        "VALUES ('ha_booking_' || lower(substr(hex(randomblob(16)),1,32)), 'service', 'Appointment', 'appointment', 60, 1, 0)"
    )
    database.executescript(REPAIR.read_text(encoding="utf-8"))
    assert database.execute(
        "SELECT COUNT(*) FROM booking_events WHERE user_id = 'service'"
    ).fetchone()[0] == 0, "a service account is not an owner and must not offer appointments"
