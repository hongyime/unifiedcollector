-- Recon observation provenance (T13, 2026-12-16): every stored finding
-- carries where it came from. run_at is the first-store instant (kept on
-- conflict); source/method/evidence_ref/scope_label refresh on re-seen rows.
-- Pre-existing rows keep NULL provenance (unknown origin, honestly).
ALTER TABLE recon_observations ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE recon_observations ADD COLUMN IF NOT EXISTS run_at TIMESTAMPTZ;
ALTER TABLE recon_observations ADD COLUMN IF NOT EXISTS method TEXT;
ALTER TABLE recon_observations ADD COLUMN IF NOT EXISTS evidence_ref TEXT;
ALTER TABLE recon_observations ADD COLUMN IF NOT EXISTS scope_label TEXT;
