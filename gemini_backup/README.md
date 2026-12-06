# `rh_gemini_backup` View Backup

- **Project:** `rh-ga4-491819`
- **Dataset:** `rh_gemini_backup`
- **Location:** `europe-west2`
- **Captured:** `2026-12-06`

## Restore Steps

1. Ensure the target dataset `rh-ga4-491819.rh_gemini_backup` exists in `europe-west2` and all underlying `rh_curated_Bright_Test` source tables are present.
2. Run each of the eight `.sql` files in `gemini_backup/views/` in **any order** (all eight are independent views with no view-to-view dependencies):
   - `gemini_backup/views/customer_value_by_segment.sql`
   - `gemini_backup/views/exec_headlines.sql`
   - `gemini_backup/views/paid_spend_daily.sql`
   - `gemini_backup/views/sales_daily.sql`
   - `gemini_backup/views/subscriptions_new_daily.sql`
   - `gemini_backup/views/subscriptions_status_now.sql`
   - `gemini_backup/views/tracking_coverage_daily.sql`
   - `gemini_backup/views/trial_conversion.sql`
3. Verify each view returns rows and matches expected counts.

## Source Tables per View

| View | Source Tables (`rh-ga4-491819`) |
| --- | --- |
| `customer_value_by_segment` | `rh_curated_Bright_Test.customer_ltv_horizons` |
| `exec_headlines` | `rh_curated_Bright_Test.rpt_exec_summary` |
| `paid_spend_daily` | `rh_curated_Bright_Test.dim_paid_media_entity`, `rh_curated_Bright_Test.rpt_paid_media_entity_daily` |
| `sales_daily` | `rh_curated_Bright_Test.fact_transactions` |
| `subscriptions_new_daily` | `rh_curated_Bright_Test.dim_subscription_model`, `rh_curated_Bright_Test.fact_subscriptions` |
| `subscriptions_status_now` | `rh_curated_Bright_Test.fact_subscriptions` |
| `tracking_coverage_daily` | `rh_curated_Bright_Test.rpt_tracking_coverage_daily` |
| `trial_conversion` | `rh_curated_Bright_Test.rpt_trial_conversion` |
