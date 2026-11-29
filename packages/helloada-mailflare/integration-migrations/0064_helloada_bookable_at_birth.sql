-- Bookable at birth, without inventing a time zone.
--
-- A new site used to be created with enabled=0, an empty time zone and no
-- appointment type, so its booking page rendered but could never offer a slot
-- until someone wrote those rows by hand. The owner's decision is that a site
-- starts enabled: publishing a booking form is the act of accepting bookings,
-- so a disabled-by-default setting only added a step.
--
-- `enabled`, default hours and one default appointment type can be inherited.
-- The time zone cannot: it is the owner's real location. Guessing it from a
-- locale would offer slots at the wrong local hour -- `es` is not
-- America/Cancun and `en` spans dozens of zones -- so it is registered per
-- tenant and carried into the Worker as HELLOADA_BOOKING_TIME_ZONE. A tenant
-- with no registered zone stays unbookable, which is correct and visible,
-- rather than bookable in the wrong zone.
--
-- This is a new integration migration, so every tenant applies it through the
-- normal gated release: the release proves the live ledger is a strict prefix
-- of the committed chain before it runs.

ALTER TABLE helloada_booking_settings
  ADD COLUMN helloada_defaults_revision INTEGER NOT NULL DEFAULT 1;

-- Monday to Friday, 09:00-17:00, for every owner who has never set their own
-- availability. Deliberately independent of the time zone: hours are a shape,
-- and a tenant that registers its zone later inherits them unchanged.
-- helloada_defaults_revision advances so a later release cannot overwrite
-- hours the owner has since changed.
UPDATE helloada_booking_settings
SET weekly_availability = '[{"day":1,"startTime":"09:00","endTime":"17:00"},{"day":2,"startTime":"09:00","endTime":"17:00"},{"day":3,"startTime":"09:00","endTime":"17:00"},{"day":4,"startTime":"09:00","endTime":"17:00"},{"day":5,"startTime":"09:00","endTime":"17:00"}]',
    revision = revision + 1,
    helloada_defaults_revision = 2,
    updated_at = CAST(unixepoch() AS INTEGER) * 1000
WHERE weekly_availability = '[]'
  AND helloada_defaults_revision = 1;

-- One bookable appointment type, so enabling can satisfy the service's own
-- invariant that a bookable site offers at least one. A generic 60 minute
-- appointment is the shape every business can correct; it does not describe a
-- service the owner has not agreed to sell.
--
-- Two details the tenant API depends on. The id must be lowercase hex: the
-- public route accepts `ha_booking_<32 lowercase hex>` and `hex()` in SQLite
-- returns uppercase, so an id built from it is one no booking page can ever
-- address. And it belongs to the workspace owner only: a service account's row
-- is a second bookable type nobody asked for.
INSERT INTO booking_events
  (id, user_id, name, slug, description, color, host_ids, duration_minutes,
   location, weekdays, start_time, end_time, time_ranges, time_zone, enabled,
   created_at, updated_at, helloada_weekly_availability, helloada_locales,
   helloada_calendar_enabled, helloada_minimum_notice_hours,
   helloada_booking_window_days, helloada_payload_managed)
SELECT 'ha_booking_' || lower(substr(hex(randomblob(16)), 1, 32)),
       s.user_id, 'Appointment', 'appointment', '', '#f28b55',
       '[]', 60, '', '[]', '', '', '[]', '', 1,
       CAST(unixepoch() AS INTEGER), CAST(unixepoch() AS INTEGER),
       '[]', '["en"]', 1, 24, 60, 0
FROM helloada_booking_settings s
WHERE s.helloada_defaults_revision = 2
  AND EXISTS (
    SELECT 1 FROM helloada_tenant_owners o WHERE o.owner_user_id = s.user_id
  )
  AND NOT EXISTS (
    SELECT 1 FROM booking_events b WHERE b.user_id = s.user_id
  );

-- Enabled only where the zone is known: the service refuses an enabled state
-- with no zone, and a slot in the wrong zone is worse than no slot.
UPDATE helloada_booking_settings
SET enabled = 1,
    revision = revision + 1,
    updated_at = CAST(unixepoch() AS INTEGER) * 1000
WHERE helloada_defaults_revision = 2
  AND enabled = 0
  AND time_zone <> ''
  AND weekly_availability <> '[]'
  AND EXISTS (
    SELECT 1 FROM booking_events b WHERE b.user_id = helloada_booking_settings.user_id AND b.enabled = 1
  );

-- A tenant whose zone is registered after this migration becomes bookable
-- immediately, using the defaults it already holds.
CREATE TRIGGER helloada_booking_defaults_time_zone
AFTER UPDATE OF time_zone ON helloada_booking_settings
WHEN NEW.time_zone <> '' AND NEW.weekly_availability <> '[]' AND NEW.enabled = 0
BEGIN
  UPDATE helloada_booking_settings
  SET enabled = 1,
      revision = revision + 1,
      updated_at = CAST(unixepoch() AS INTEGER) * 1000
  WHERE user_id = NEW.user_id
    AND enabled = 0
    AND EXISTS (SELECT 1 FROM booking_events b WHERE b.user_id = NEW.user_id AND b.enabled = 1);
END;
