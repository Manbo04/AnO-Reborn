-- Red problems bar on every page (flag problems_bar, ships OFF).
-- See app_core/problems_bar.py. Display only: it changes no game numbers.
BEGIN;

INSERT INTO feature_flags (key, enabled, rollout_percent, description, rollback_trigger)
VALUES ('problems_bar', FALSE, 100,
        'ON = a red bar on every page lists provinces without power, rations short for the next hour, and resources running out within 24h. OFF (default) = no bar.',
        'Turn OFF if pages or /api/problems get slow or error, or the bar disagrees with the overview page. Display only, nothing to undo.')
ON CONFLICT (key) DO NOTHING;

COMMIT;
