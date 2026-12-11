-- ICBM strikes cost action points (flag icbm_action_points, ships OFF).
-- While ON: each ICBM strike costs 3 air action points, like a normal air attack. A
-- strike that is refused costs nothing. See wars/icbm_action_points.py.
BEGIN;

INSERT INTO feature_flags (key, enabled, rollout_percent, description, rollback_trigger)
VALUES ('icbm_action_points', FALSE, 100,
        'ON = an ICBM strike costs 3 air action points. OFF (default) = normal behaviour (no action points).',
        'Turn OFF on any ICBM strike error, or if no ICBM is used for 14 days. Nothing owned is removed; flipping the flag makes ICBMs free of action points again at once.')
ON CONFLICT (key) DO NOTHING;

COMMIT;
