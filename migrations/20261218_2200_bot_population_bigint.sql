-- Bot nations: population_per_province must hold what size_bot() can compute.
-- A bot is sized from the strongest human it covers (population = strength * 1000, split
-- over the province count), which passes 2^31 for the biggest nations. The INSERT into
-- bot_nations then failed with "integer out of range" and the whole hourly spawn stopped.
-- provinces.population and the pop_* columns are already BIGINT; this column was the odd one out.
-- bot_nations is capped at MAX_BOTS (300) rows, so the rewrite is instant.
BEGIN;

ALTER TABLE bot_nations ALTER COLUMN population_per_province TYPE BIGINT;

COMMIT;
