CREATE OR REPLACE VIEW `rh-ga4-491819.rh_gemini_backup.exec_headlines` AS
SELECT section, kpi_id, label, period, value, unit, as_of_date, health_status, note, built_at
FROM `rh-ga4-491819.rh_curated_Bright_Test.rpt_exec_summary`;
