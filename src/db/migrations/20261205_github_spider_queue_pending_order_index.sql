-- 2026-12-05: index for the github spider claim (status='pending' ordered by
-- depth then age). Without it every claim sorted the whole 1.7M-row queue
-- (~12 s per claim). On the live DB the index was created CONCURRENTLY before
-- this migration is recorded, so this file no-ops there.

SET lock_timeout = '2s';

CREATE INDEX IF NOT EXISTS idx_github_spider_queue_pending_order
  ON github_spider_queue (priority, collected_at)
  WHERE status = 'pending';
