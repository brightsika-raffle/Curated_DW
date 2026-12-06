CREATE OR REPLACE VIEW `rh-ga4-491819.rh_gemini_backup.paid_spend_daily` AS
SELECT r.d AS date,
  CASE WHEN STARTS_WITH(r.entity_id,'g-') THEN 'Google'
       WHEN STARTS_WITH(r.entity_id,'b-') THEN 'Microsoft (Bing)'
       WHEN STARTS_WITH(r.entity_id,'ps-') THEN 'Meta'
       WHEN r.entity_id = 'aff' THEN 'Affiliates' END AS platform,
  e.name AS campaign_group,
  SUM(r.spend) AS spend_ex_vat,
  SUM(r.spend_inc_vat) AS spend_inc_vat,
  MAX(r.built_at) AS data_built_at
FROM `rh-ga4-491819.rh_curated_Bright_Test.rpt_paid_media_entity_daily` r
JOIN `rh-ga4-491819.rh_curated_Bright_Test.dim_paid_media_entity` e USING (entity_id)
WHERE r.basis = 'L' AND (e.kind = 'group' OR r.entity_id = 'aff')
GROUP BY 1, 2, 3;
