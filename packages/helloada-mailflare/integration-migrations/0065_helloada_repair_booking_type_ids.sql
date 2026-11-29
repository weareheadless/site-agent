-- Repair the appointment types 0064 created.
--
-- 0064 built its type id with SQLite's `hex()`, which returns uppercase, so
-- every id it wrote was `ha_booking_<32 UPPERCASE hex>`. The public booking
-- route only accepts `ha_booking_<32 lowercase hex>`, so those rows were
-- unreachable: a page could not link to them and the API answered
-- `booking_type_not_found`. It also ran for the service account, whose
-- settings row is not an owner's, leaving a second bookable type per tenant
-- that nobody asked for.
--
-- Ids are immutable by contract, so this rewrites the exact rows 0064 created
-- -- identified by slug, name and duration, never by pattern -- and only where
-- a booking has not since been made against them. A row an owner has already
-- booked is left alone; a wrong id on a real appointment is worse than an
-- unreachable type.

UPDATE booking_events
SET id = 'ha_booking_' || lower(substr(id, 12))
WHERE id GLOB 'ha_booking_[0-9A-F]*'
  AND id GLOB '*[A-F]*'
  AND slug = 'appointment'
  AND name = 'Appointment'
  AND duration_minutes = 60
  AND helloada_payload_managed = 0
  AND NOT EXISTS (
    SELECT 1 FROM calendar_events c
    WHERE c.user_id = booking_events.user_id
      AND c.helloada_booking_type_id = booking_events.id
  );

-- The default type belongs to the workspace owner; a service account's row is
-- not an owner and must not offer one.
DELETE FROM booking_events
WHERE slug = 'appointment'
  AND name = 'Appointment'
  AND duration_minutes = 60
  AND helloada_payload_managed = 0
  AND NOT EXISTS (
    SELECT 1 FROM helloada_tenant_owners o WHERE o.owner_user_id = booking_events.user_id
  )
  AND NOT EXISTS (
    SELECT 1 FROM calendar_events c
    WHERE c.user_id = booking_events.user_id
      AND c.helloada_booking_type_id = booking_events.id
  );

-- A tenant that could not be enabled because its only type was unreachable is
-- enabled now.
UPDATE helloada_booking_settings
SET enabled = 1,
    revision = revision + 1,
    updated_at = CAST(unixepoch() AS INTEGER) * 1000
WHERE enabled = 0
  AND time_zone <> ''
  AND weekly_availability <> '[]'
  AND EXISTS (
    SELECT 1 FROM booking_events b
    WHERE b.user_id = helloada_booking_settings.user_id
      AND b.enabled = 1
      AND b.id GLOB 'ha_booking_????????????????????????????????'
  );
