-- Strava V2 Schema

CREATE TABLE IF NOT EXISTS strava_athletes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    platform_athlete_id BIGINT UNIQUE NOT NULL,
    username VARCHAR(255),
    firstname VARCHAR(255),
    lastname VARCHAR(255),
    profile TEXT, -- URL to profile picture
    city VARCHAR(255),
    state VARCHAR(255),
    country VARCHAR(100),
    sex VARCHAR(1), -- 'M', 'F'
    weight FLOAT, -- kg
    height FLOAT, -- cm
    follower_count INTEGER DEFAULT 0,
    following_count INTEGER DEFAULT 0,
    created_at TIMESTAMP,
    collected_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    CONSTRAINT unique_platform_athlete_strava UNIQUE (platform_athlete_id)
);

CREATE TABLE IF NOT EXISTS strava_activities (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    platform_activity_id BIGINT UNIQUE NOT NULL,
    athlete_id UUID REFERENCES strava_athletes(id) ON DELETE SET NULL,
    name VARCHAR(500),
    type VARCHAR(100),
    sport_type VARCHAR(100),
    workout_type INTEGER,
    description TEXT,
    distance FLOAT, -- meters
    moving_time INTEGER, -- seconds
    elapsed_time INTEGER, -- seconds
    total_elevation_gain FLOAT, -- meters
    average_speed FLOAT,
    max_speed FLOAT,
    average_heartrate INTEGER,
    max_heartrate INTEGER,
    average_cadence FLOAT,
    max_cadence FLOAT,
    average_temp FLOAT,
    weighted_average_watts INTEGER,
    max_watts INTEGER,
    kilojoules FLOAT,
    calories INTEGER,
    average_watts INTEGER,
    start_date TIMESTAMP,               -- athlete's LOCAL time (timezone-naive, apply utc_offset to get UTC)
    start_latlng VARCHAR(50),           -- Strava privacy zone may offset or omit this for non-followers
    end_latlng VARCHAR(50),             -- same privacy-zone caveat as start_latlng
    timezone VARCHAR(100),
    utc_offset INTEGER,                 -- seconds east of UTC; start_date + INTERVAL '1s' * utc_offset = UTC
    platform_created_at TIMESTAMP,      -- UTC timestamp when the activity was uploaded to Strava
    collected_at TIMESTAMP DEFAULT NOW(), -- when our collector wrote this row
    metadata JSONB,
    CONSTRAINT unique_platform_activity_strava UNIQUE (platform_activity_id)
);

CREATE TABLE IF NOT EXISTS strava_gps_streams (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    activity_id UUID REFERENCES strava_activities(id) ON DELETE CASCADE UNIQUE,
    latlng JSONB, -- Array of [lat, lng] arrays
    altitude JSONB, -- Array of altitudes
    distance JSONB, -- Cumulative distance
    time JSONB, -- Elapsed time
    heartrate JSONB,
    cadence JSONB,
    watts JSONB,
    speed JSONB,
    grade_smooth JSONB,
    collected_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS strava_day_coverage (
    athlete_id BIGINT,
    date DATE,
    has_data BOOLEAN DEFAULT false,
    PRIMARY KEY (athlete_id, date)
);

CREATE TABLE IF NOT EXISTS strava_segments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    platform_segment_id BIGINT UNIQUE NOT NULL,
    name VARCHAR(500),
    activity_type VARCHAR(50),
    distance FLOAT,
    average_grade FLOAT,
    maximum_grade FLOAT,
    elevation_high FLOAT,
    elevation_low FLOAT,
    start_latlng VARCHAR(50),
    end_latlng VARCHAR(50),
    climb_category INTEGER,
    collected_at TIMESTAMP DEFAULT NOW(),
    CONSTRAINT unique_platform_segment_strava UNIQUE (platform_segment_id)
);

CREATE TABLE IF NOT EXISTS strava_spider_queue (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    platform_athlete_id BIGINT UNIQUE NOT NULL,
    source VARCHAR(50), -- 'followers', 'following', 'kudos', 'manual'
    source_activity_id BIGINT,
    priority INTEGER DEFAULT 5,
    status VARCHAR(20) DEFAULT 'pending',
    collected_at TIMESTAMP DEFAULT NOW(), -- when the entry was enqueued; used as queued_at for TTL pruning (SPIDER_QUEUE_TTL_DAYS)
    CONSTRAINT unique_spider_athlete_strava UNIQUE (platform_athlete_id)
);

ALTER TABLE strava_activities ADD COLUMN IF NOT EXISTS summary_polyline TEXT;

-- GPS privacy-zone / truncation metadata (ported from stravatoolkit transform_streams).
-- stream_status: 'ok' | 'incomplete' (no latlng stream) | 'truncated_empty' (stream
-- present but no points). privacy_zone_* flags whether the real start/end was hidden
-- by a Strava privacy zone; truncation_point_* is the first/last VISIBLE coord ("lat,lng").
ALTER TABLE strava_activities ADD COLUMN IF NOT EXISTS stream_status VARCHAR(20);
ALTER TABLE strava_activities ADD COLUMN IF NOT EXISTS privacy_zone_start BOOLEAN;
ALTER TABLE strava_activities ADD COLUMN IF NOT EXISTS privacy_zone_end BOOLEAN;
ALTER TABLE strava_activities ADD COLUMN IF NOT EXISTS truncation_point_start VARCHAR(50);
ALTER TABLE strava_activities ADD COLUMN IF NOT EXISTS truncation_point_end VARCHAR(50);

CREATE TABLE IF NOT EXISTS strava_activity_photos (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    platform_photo_id TEXT NOT NULL,
    platform_activity_id BIGINT NOT NULL,
    athlete_id UUID REFERENCES strava_athletes(id) ON DELETE SET NULL,
    activity_name VARCHAR(500),
    athlete_name VARCHAR(255),
    caption TEXT,
    media_type INTEGER DEFAULT 1,
    source_url_large TEXT,
    source_url_thumbnail TEXT,
    activity_date TIMESTAMP,
    source VARCHAR(50),
    collected_at TIMESTAMP DEFAULT NOW(),
    CONSTRAINT unique_photo_activity UNIQUE (platform_photo_id, platform_activity_id)
);

CREATE TABLE IF NOT EXISTS strava_activity_kudos (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    platform_activity_id BIGINT NOT NULL,
    platform_athlete_id BIGINT NOT NULL,
    athlete_name VARCHAR(255),
    collected_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (platform_activity_id, platform_athlete_id)
);

CREATE TABLE IF NOT EXISTS strava_activity_comments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    platform_activity_id BIGINT NOT NULL,
    platform_athlete_id BIGINT NOT NULL,
    athlete_name VARCHAR(255),
    comment_text TEXT,
    platform_created_at TIMESTAMP,
    collected_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (platform_activity_id, platform_athlete_id, platform_created_at)
);

CREATE INDEX IF NOT EXISTS idx_strava_activities_athlete ON strava_activities(athlete_id);
CREATE INDEX IF NOT EXISTS idx_strava_activity_photos_activity ON strava_activity_photos(platform_activity_id);
CREATE INDEX IF NOT EXISTS idx_strava_activity_kudos_activity ON strava_activity_kudos(platform_activity_id);
CREATE INDEX IF NOT EXISTS idx_strava_activity_comments_activity ON strava_activity_comments(platform_activity_id);

-- One row per segment effort, parsed from the activity page's preloaded
-- pageView.segmentEfforts() data (no API credentials needed).
CREATE TABLE IF NOT EXISTS strava_segment_efforts (
    platform_effort_id BIGINT PRIMARY KEY,
    platform_activity_id BIGINT NOT NULL,
    platform_segment_id BIGINT NOT NULL,
    platform_athlete_id BIGINT,
    segment_name VARCHAR(500),
    elapsed_time_s INTEGER,
    distance_m FLOAT,
    avg_grade FLOAT,
    avg_hr FLOAT,
    max_hr FLOAT,
    avg_watts FLOAT,
    avg_cadence FLOAT,
    start_index INTEGER,
    end_index INTEGER,
    effort_rank INTEGER,
    achievement TEXT,
    collected_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_strava_segment_efforts_activity ON strava_segment_efforts (platform_activity_id);
CREATE INDEX IF NOT EXISTS idx_strava_segment_efforts_segment ON strava_segment_efforts (platform_segment_id);
