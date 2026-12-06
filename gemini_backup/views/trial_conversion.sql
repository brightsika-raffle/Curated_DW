CREATE OR REPLACE VIEW `rh-ga4-491819.rh_gemini_backup.trial_conversion` AS
SELECT cohort, tier, trials, active_trials, lapsed_trials,
  converted_1st, conversion_rate_1st, median_days_1st, mature_1st,
  converted_3rd, conversion_rate_3rd, median_days_3rd, mature_3rd, built_at
FROM `rh-ga4-491819.rh_curated_Bright_Test.rpt_trial_conversion`;
