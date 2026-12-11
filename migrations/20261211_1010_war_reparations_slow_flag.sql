-- Slower war reparations (flag war_reparations_slow, ships OFF).
-- While ON: the daily plunder after a war takes 5% of the loser's resources instead of
-- 20% (Raze wars already take 5%). The one-time spoils when the war ends are unchanged.
-- See app_core/game_ticks/reparation_rate.py.
BEGIN;

INSERT INTO feature_flags (key, enabled, rollout_percent, description, rollback_trigger)
VALUES ('war_reparations_slow', FALSE, 100,
        'ON = daily war reparations take 1/20 of each resource (also from coalition bank balances when reparation_taxes_bank is on). OFF (default) = normal behaviour (1/5, Raze wars 1/20).',
        'Turn OFF if war declarations fall by more than 50% over 14 days, or the reparations tick errors. Resources already moved stay moved; flipping the flag restores the old rate from the next daily tick.')
ON CONFLICT (key) DO NOTHING;

COMMIT;
