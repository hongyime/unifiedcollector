CREATE TABLE IF NOT EXISTS instagram_tagged_in (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tagged_username VARCHAR(255) NOT NULL,
    tagged_user_id VARCHAR(255) NOT NULL,
    tagger_username VARCHAR(255) NOT NULL,
    tagger_user_id VARCHAR(255),
    platform_post_id VARCHAR(255) NOT NULL,
    shortcode VARCHAR(255),
    source_url TEXT,
    collected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT unique_instagram_tagged_in UNIQUE (tagged_user_id, tagger_user_id, platform_post_id)
);
CREATE INDEX IF NOT EXISTS idx_ig_tagged_in_tagged ON instagram_tagged_in(tagged_username, collected_at DESC);
CREATE INDEX IF NOT EXISTS idx_ig_tagged_in_tagger ON instagram_tagged_in(tagger_username, collected_at DESC);
CREATE INDEX IF NOT EXISTS idx_ig_tagged_in_post ON instagram_tagged_in(platform_post_id);
