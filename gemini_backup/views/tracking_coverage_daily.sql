CREATE OR REPLACE VIEW `rh-ga4-491819.rh_gemini_backup.tracking_coverage_daily` AS
SELECT d AS date, orders, orders_tracked, pct_tracked, consent_granted_share, built_at
FROM `rh-ga4-491819.rh_curated_Bright_Test.rpt_tracking_coverage_daily`;
