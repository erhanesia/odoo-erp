-- Erdigma Stock Move Sync: jangan pernah mengirim ke endpoint produksi
-- dari database hasil neutralize (staging/dev).

-- matikan flag aktif
INSERT INTO ir_config_parameter (key, value)
VALUES ('erdigma_stock_move_sync.active', 'False')
    ON CONFLICT (key) DO
       UPDATE SET value = 'False';

-- kosongkan endpoint, token, dan jeda pemutus (paused_until)
DELETE FROM ir_config_parameter
 WHERE key IN ('erdigma_stock_move_sync.endpoint_url',
               'erdigma_stock_move_sync.token',
               'erdigma_stock_move_sync.paused_until');
