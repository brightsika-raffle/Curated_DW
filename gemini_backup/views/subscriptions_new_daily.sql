CREATE OR REPLACE VIEW `rh-ga4-491819.rh_gemini_backup.subscriptions_new_daily` AS
SELECT s.created_date AS date, IFNULL(m.tier_name, 'Unknown') AS tier,
  COUNT(*) AS new_subscriptions, COUNTIF(s.is_status_active) AS still_active_now,
  MAX(s.loaded_at) AS data_loaded_at
FROM `rh-ga4-491819.rh_curated_Bright_Test.fact_subscriptions` s
LEFT JOIN `rh-ga4-491819.rh_curated_Bright_Test.dim_subscription_model` m USING (subscription_model_key)
WHERE s.status != 'PENDING'
GROUP BY 1, 2;
