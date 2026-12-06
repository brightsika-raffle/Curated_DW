CREATE OR REPLACE VIEW `rh-ga4-491819.rh_gemini_backup.customer_value_by_segment` AS
SELECT ltv_segment, COUNT(*) AS customers,
  SUM(realised_value) AS realised_value_gbp,
  ROUND(AVG(ltv_3m), 2) AS mean_ltv_3m_gbp, APPROX_QUANTILES(ltv_3m, 100)[OFFSET(50)] AS median_ltv_3m_gbp,
  ROUND(AVG(ltv_12m), 2) AS mean_ltv_12m_gbp, APPROX_QUANTILES(ltv_12m, 100)[OFFSET(50)] AS median_ltv_12m_gbp,
  MAX(as_of_date) AS as_of_date
FROM `rh-ga4-491819.rh_curated_Bright_Test.customer_ltv_horizons`
GROUP BY 1;
