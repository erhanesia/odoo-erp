-- Erdigma WMS Sync: database staging/dev (hasil neutralize) tidak boleh menarik
-- data atau memakai kredensial produksi.
INSERT INTO ir_config_parameter (key, value)
VALUES ('erdigma_wms_sync.active', 'False')
    ON CONFLICT (key) DO
       UPDATE SET value = 'False';

DELETE FROM ir_config_parameter
 WHERE key IN ('erdigma_wms_sync.base_url', 'erdigma_wms_sync.api_key');

-- job yang sudah antre tidak boleh jalan di database neutralize
UPDATE erdigma_wms_job SET state = 'failed', next_attempt_at = NULL,
       error = 'Dibatalkan oleh neutralize'
 WHERE state IN ('pending', 'running');
