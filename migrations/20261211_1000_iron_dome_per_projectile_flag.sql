-- Iron Dome rolls per projectile (flag iron_dome_per_projectile, ships OFF).
-- While ON: each incoming drone, missile or nuke gets its own interception roll, so a
-- single warhead can be shot down. Today the share is rounded over the whole salvo, so
-- one warhead is intercepted never (chance below 50%) or always. See
-- app_core/military/iron_dome.py.
BEGIN;

INSERT INTO feature_flags (key, enabled, rollout_percent, description, rollback_trigger)
VALUES ('iron_dome_per_projectile', FALSE, 100,
        'ON = Iron Domes roll once for each incoming projectile against the interception chance. OFF (default) = normal behaviour (count x chance, rounded: a single warhead is shot down never or always).',
        'Turn OFF if the dome interception rate over 100 launches is more than 15 points off the formula, or a strike errors. Nothing owned is removed; flipping the flag restores the old rounding at once.')
ON CONFLICT (key) DO NOTHING;

COMMIT;
