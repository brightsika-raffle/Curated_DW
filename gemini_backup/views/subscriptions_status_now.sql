CREATE OR REPLACE VIEW `rh-ga4-491819.rh_gemini_backup.subscriptions_status_now` AS
SELECT status, is_status_active AS is_active,
  COUNT(*) AS subscriptions, COUNT(DISTINCT customer_key) AS customers,
  SUM(monthly_value_gbp) AS monthly_value_gbp, MAX(loaded_at) AS data_loaded_at
FROM `rh-ga4-491819.rh_curated_Bright_Test.fact_subscriptions`
GROUP BY 1, 2;
