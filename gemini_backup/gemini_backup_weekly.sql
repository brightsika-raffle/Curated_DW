DECLARE snap_suffix STRING DEFAULT FORMAT_DATE('%Y%m%d', CURRENT_DATE('Europe/London'));
DECLARE views ARRAY<STRING> DEFAULT [
  'customer_value_by_segment',
  'exec_headlines',
  'paid_spend_daily',
  'sales_daily',
  'subscriptions_new_daily',
  'subscriptions_status_now',
  'tracking_coverage_daily',
  'trial_conversion'
];
FOR v IN (SELECT view_name FROM UNNEST(views) AS view_name) DO
  EXECUTE IMMEDIATE FORMAT(
    """
    CREATE OR REPLACE TABLE `rh-ga4-491819.rh_backup_Bright_Test.gemini_%s_snap_%s`
    OPTIONS(expiration_timestamp = TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL 35 DAY))
    AS SELECT * FROM `rh-ga4-491819.rh_gemini_backup.%s`
    """,
    v.view_name, snap_suffix, v.view_name
  );
END FOR;
