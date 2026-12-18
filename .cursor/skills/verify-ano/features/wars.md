# Wars: declare and fight

A player picks a target (`/wartarget`), chooses units (`/waramount`), declares (`/declare_war`), then attacks from `/war/<id>`.

## Sub-features

- `war-declare`, `war-attack`, `war-surrender`, `war-ally-join`.

## How to get to it (user POV)

- Military, Wars, choose a target nation in range.

## Driving it with drive.py

Not driven yet.

## Gotchas

- Unmet precondition: a war needs two nations in range and military units, and a new player has no units. A passing run needs two players plus units bought through the real military page and the war-range rule from `docs/GAME_RULES.md`. Until that exists this feature reports "not driven" and nothing should be claimed about wars from this skill.
- `/wars` list page load is covered by `nation-pages`.
