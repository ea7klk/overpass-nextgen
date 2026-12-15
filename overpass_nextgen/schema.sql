CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS osm_node (
  id       bigint PRIMARY KEY,
  version  int,
  lat      double precision NOT NULL,
  lon      double precision NOT NULL,
  tags     jsonb NOT NULL DEFAULT '{}'::jsonb,
  retained boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS osm_node_root_bbox ON osm_node (lat, lon) WHERE retained;
CREATE INDEX IF NOT EXISTS osm_node_tags ON osm_node USING GIN (tags jsonb_path_ops) WHERE retained;

CREATE TABLE IF NOT EXISTS osm_way (
  id         bigint PRIMARY KEY,
  version    int,
  tags       jsonb NOT NULL DEFAULT '{}'::jsonb,
  retained   boolean NOT NULL DEFAULT false,
  node_count int NOT NULL,
  geom       geometry(LineString,4326),
  CONSTRAINT way_geom_complete CHECK (
    geom IS NULL OR ST_NPoints(geom) = node_count
  )
);
CREATE INDEX IF NOT EXISTS osm_way_geom ON osm_way USING GIST (geom) WHERE retained;

CREATE TABLE IF NOT EXISTS osm_relation (
  id           bigint PRIMARY KEY,
  version      int,
  tags         jsonb NOT NULL DEFAULT '{}'::jsonb,
  retained     boolean NOT NULL DEFAULT false,
  member_count int NOT NULL,
  geom         geometry(Point,4326),      -- centre, for "out center"
  bbox         geometry(Polygon,4326)     -- extent, for bbox filtering
);
CREATE INDEX IF NOT EXISTS osm_relation_geom ON osm_relation USING GIST (geom) WHERE retained;
CREATE INDEX IF NOT EXISTS osm_relation_bbox ON osm_relation USING GIST (bbox) WHERE retained;

CREATE TABLE IF NOT EXISTS way_node (
  way_id  bigint NOT NULL REFERENCES osm_way(id) ON DELETE CASCADE,
  pos     int    NOT NULL,
  node_id bigint NOT NULL,
  PRIMARY KEY (way_id, pos)
);
CREATE INDEX IF NOT EXISTS way_node_node ON way_node (node_id);

CREATE TABLE IF NOT EXISTS relation_member (
  rel_id bigint  NOT NULL REFERENCES osm_relation(id) ON DELETE CASCADE,
  pos    int     NOT NULL,
  type   char(1) NOT NULL,
  ref    bigint  NOT NULL,
  role   text    NOT NULL DEFAULT '',
  PRIMARY KEY (rel_id, pos)
);
CREATE INDEX IF NOT EXISTS relation_member_ref ON relation_member (type, ref);

CREATE TABLE IF NOT EXISTS replication_state (
  id        boolean PRIMARY KEY DEFAULT true CHECK (id),
  sequence  bigint NOT NULL,
  timestamp timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS enrichment_queue (
  key         text PRIMARY KEY,
  version     int  NOT NULL,
  first_seen  bigint NOT NULL,
  attempts    int  NOT NULL DEFAULT 0,
  next_try_at timestamptz NOT NULL DEFAULT now(),
  last_error  text
);

-- Every outbound OSM API request. The OWG email promises this exists.
CREATE TABLE IF NOT EXISTS request_log (
  id          bigserial PRIMARY KEY,
  requested_at timestamptz NOT NULL DEFAULT now(),
  endpoint    text NOT NULL,
  status      int  NOT NULL,
  bytes       int  NOT NULL,
  duration_ms int  NOT NULL,
  outcome     text NOT NULL
);
CREATE INDEX IF NOT EXISTS request_log_time ON request_log (requested_at DESC);

CREATE TABLE IF NOT EXISTS held_root (
  key        text PRIMARY KEY,
  since      bigint NOT NULL,
  attempts   int NOT NULL DEFAULT 0,
  last_error text
);

-- The 1-4 minute gap between successful Overpass requests, enforced across
-- processes.
--
-- A per-process limiter cannot hold a global promise: two workers each keep
-- their own clock, interleave, and halve the gap. This single row is the shared
-- slot: note_success() moves it to now + a random 60-240 s gap, and the worker
-- asks ready() before sending. A failed request does not advance the slot, so
-- its retry can follow the shorter exponential schedule.
CREATE TABLE IF NOT EXISTS api_slot (
  id      smallint PRIMARY KEY,
  next_at timestamptz NOT NULL
);
INSERT INTO api_slot (id, next_at) VALUES (1, now())
ON CONFLICT (id) DO NOTHING;

-- Every outbound request to the public Overpass instance. Separate from
-- request_log, which is kept as the immutable history of the retired OSM API
-- and displayed on the Usage (old) page.
CREATE TABLE IF NOT EXISTS overpass_request_log (
  id           bigserial PRIMARY KEY,
  requested_at timestamptz NOT NULL DEFAULT now(),
  endpoint     text NOT NULL,
  target       text,
  attempt      int  NOT NULL DEFAULT 1,
  status       int  NOT NULL,
  bytes        int  NOT NULL,
  duration_ms  int  NOT NULL,
  outcome      text NOT NULL
);
CREATE INDEX IF NOT EXISTS overpass_request_log_time
  ON overpass_request_log (requested_at DESC);
CREATE INDEX IF NOT EXISTS overpass_request_log_outcome
  ON overpass_request_log (outcome, requested_at DESC);

-- One row per nightly VACUUM (FULL, ANALYZE) run, shown on the Database page.
CREATE TABLE IF NOT EXISTS maintenance_log (
  id           bigserial PRIMARY KEY,
  ran_at       timestamptz NOT NULL DEFAULT now(),
  duration_ms  int NOT NULL,
  size_before  bigint,
  size_after   bigint,
  ok           boolean NOT NULL,
  error        text
);
CREATE INDEX IF NOT EXISTS maintenance_log_time
  ON maintenance_log (ran_at DESC);

-- One row per applied minutely diff: what it changed, and what it cost.
--
-- The point of the table is the question "what has this service actually been
-- doing?", which neither replication_state (one row, current position) nor
-- request_log (only outbound API calls) can answer. It records every applied
-- sequence, including the ones that touched nothing we hold, because "how many
-- updates arrived" is the denominator for every other number on the page.
--
-- Roughly 1,440 rows/day. At that rate a year is ~525k rows and tens of MB,
-- which is less than one per mille of the dataset it describes.
CREATE TABLE IF NOT EXISTS update_log (
  sequence                bigint PRIMARY KEY,
  -- Feed timestamp: when OSM published the change, not when we applied it.
  -- A worker catching up after an outage would otherwise report a burst of
  -- "updates" in the present that describe the past.
  observed_at             timestamptz NOT NULL,
  applied_at              timestamptz NOT NULL DEFAULT now(),
  -- Roots: objects carrying the filter tag.
  new_entities            int NOT NULL DEFAULT 0,
  updated_entities        int NOT NULL DEFAULT 0,
  -- Dependencies: rows present only because something refers to them.
  new_dependencies        int NOT NULL DEFAULT 0,
  updated_dependencies    int NOT NULL DEFAULT 0,
  -- References carried by what this update wrote, excluding objects written in
  -- the same update. `present` were already held; the rest are queued and
  -- `fetched` counts them as the resolver retrieves them, which is why that
  -- column is incremented later by the worker rather than set here.
  dependencies_identified int NOT NULL DEFAULT 0,
  dependencies_present    int NOT NULL DEFAULT 0,
  dependencies_fetched    int NOT NULL DEFAULT 0,
  deleted                 int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS update_log_observed ON update_log (observed_at DESC);

-- Snapshots of the dataset's size over time, for the growth graph.
--
-- `update_log` counts what changed but cannot say how big the result is: a diff
-- that adds a node and one that adds a relation move the door differently, and
-- neither records the standing total. Reconstructing size from diffs would also
-- need a starting point nobody recorded.
--
-- Sampling is cheap (one size lookup and one count over 6.7M rows, ~200 ms) but
-- not free enough to do per request, so the worker writes a row every few
-- minutes and the page reads them. `source` says where a row came from: a
-- bootstrap measures the load it just performed; the worker measures the live
-- database. The distinction matters when reading a graph that spans a rebuild.
CREATE TABLE IF NOT EXISTS database_sample (
  sampled_at timestamptz PRIMARY KEY,
  size_bytes bigint NOT NULL,
  objects    bigint NOT NULL,
  source     text   NOT NULL
);
CREATE INDEX IF NOT EXISTS database_sample_time ON database_sample (sampled_at DESC);
