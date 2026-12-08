-- Klaviyo segment membership as-of view (no PII).
-- Query membership as of any date d using:
--   WHERE valid_from <= DATE '2026-11-12'
--     AND (valid_to IS NULL OR valid_to > DATE '2026-11-12')

CREATE OR REPLACE VIEW `rh-ga4-491819.rh_curated_Bright_Test.vw_klaviyo_segment_membership_asof`
OPTIONS (
  description = 'Klaviyo segment membership history spells (no PII). Query as-of any date d with: WHERE valid_from <= d AND (valid_to IS NULL OR valid_to > d).',
  labels = [('layer', 'curated_view'), ('source', 'klaviyo')]
)
AS
WITH latest_segments AS (
  SELECT segment_id, name
  FROM `rh-ga4-491819.rh_raw_Bright_Test.klaviyo_segments`
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY segment_id
    ORDER BY is_current DESC, valid_from DESC, loaded_at DESC
  ) = 1
)
SELECT
  m.profile_id,
  p.customer_key,
  m.segment_id,
  s.name AS segment_name,
  m.valid_from,
  m.valid_to,
  m.is_current,
  m.snapshot_id
FROM `rh-ga4-491819.rh_raw_Bright_Test.klaviyo_segment_membership` m
LEFT JOIN latest_segments s
  ON m.segment_id = s.segment_id
LEFT JOIN `rh-ga4-491819.rh_curated_Bright_Test.dim_klaviyo_profile` p
  ON m.profile_id = p.profile_id
QUALIFY ROW_NUMBER() OVER (
  PARTITION BY m.segment_id, m.profile_id, m.valid_from
  ORDER BY m.loaded_at DESC, m.snapshot_id DESC
) = 1;
