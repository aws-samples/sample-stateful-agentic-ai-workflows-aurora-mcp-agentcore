-- Preserve the allow decision from the transaction that admitted this execution.
-- Legacy rows have no exact link. A timestamp-based backfill could choose another request.
SET LOCAL lock_timeout = '5s';

ALTER TABLE journey_executions
    ADD COLUMN access_audit_id VARCHAR(50) REFERENCES traveler_access_audit(audit_id);
