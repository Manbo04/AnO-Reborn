# Open items (weekly worker keeps this current)

## Promised to players (2026-12-11)
- Province table is unreadable on phones.
- Red "problems" bar on every page; drones and missiles on the war page; repair-all for destroyed buildings.
- "Bad amount" when buying iron mines: not reproduced, waiting for details in the thread.
- Biome lock-in: needs a simulation before any change.
- Daily cap on how often a nation can be hit by nukes (suggested, not built).

## From the 2026-12-11 simulation review (snapshot data from about 2026-11-07)
- Flags built and OFF, owner decides: strike_building_cap, iron_dome_per_projectile, icbm_action_points,
  strategic_airstrike_limits, icbm_damage_limits, nuke_target_rules, nuke_salvo_civilian_cap, war_reparations_slow.
  Suggested order: as listed, one per day.
- ledger_sellback_haircut then unit_sell_lock: owner decides.
- Keep military_upkeep_v2 OFF: at current numbers active nations with no net income go from 7% to 40%.
  Needs rescaling (about x0.001 on gold) and a rule for unpaid upkeep, then a new simulation.
- Pension penalty is flat 5,000 per tick and irrelevant to large nations: needs a simulated proposal.
- Nuclear power costs far more per energy than any other source: needs a simulated proposal.
- Nations with an unrecognised biome value can build every mine (app_core/economy/biome_buildings.py).
- Mass purchase page scrolls sideways at 390px.

## Added 2026-12-17
- Mass Purchase preview now warns about unfilled jobs (shipped via PR, check it merged). Waiting on live reproduction details from the reporter.
- Open suggestions to look at with a simulation: farm/ration balance (thread of 2026-12-11), sanctions making growth hard, leaderboard filters for war range/truce, alliance Discord link on coalition page.
