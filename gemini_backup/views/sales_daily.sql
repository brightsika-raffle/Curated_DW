CREATE OR REPLACE VIEW `rh-ga4-491819.rh_gemini_backup.sales_daily` AS
SELECT purchase_date AS date,
  COUNTIF(revenue_gbp > 0) AS paid_orders,
  COUNTIF(revenue_gbp = 0 OR IFNULL(is_free_entry, FALSE)) AS zero_value_orders,
  SUM(revenue_gbp) AS revenue_gbp,
  SUM(IF(IFNULL(is_subscription_payment, FALSE), revenue_gbp, 0)) AS subscription_revenue_gbp,
  SUM(IF(IFNULL(is_subscription_payment, FALSE), 0, revenue_gbp)) AS one_off_revenue_gbp,
  COUNT(DISTINCT IF(IFNULL(is_first_purchase, FALSE) AND revenue_gbp > 0, customer_key, NULL)) AS new_paying_customers,
  ROUND(AVG(IF(revenue_gbp > 0, revenue_gbp, NULL)), 2) AS mean_paid_order_gbp,
  APPROX_QUANTILES(IF(revenue_gbp > 0, revenue_gbp, NULL), 100)[OFFSET(50)] AS median_paid_order_gbp,
  MAX(loaded_at) AS data_loaded_at
FROM `rh-ga4-491819.rh_curated_Bright_Test.fact_transactions`
GROUP BY 1;
