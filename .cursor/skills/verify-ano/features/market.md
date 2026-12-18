# Market: browse and post offers

Players browse buy/sell offers on `/market` and post their own from `/marketoffer/`.

## Sub-features

- `market-browse` the offer list.
- `market-offer-form` the post-an-offer form (`resource`, `amount`, `price`, offer type).
- `market-accept` accepting someone else's offer (needs two players).

## How to get to it (user POV)

- Navigation, Market; then "post offer".

## Driving it with drive.py

Preconditions: logged-in player (front-door).

- **Browse.** `GET /market` returns 200 (covered by `nation-pages`).
- **Form.** `GET /marketoffer/` returns 200 and contains `name="resource"`, `name="amount"`, `name="price"`.
- **Post / accept.** Not driven yet: needs a seller with stock and a buyer with gold, both set up through real routes, and the offer path starts a Discord notification thread (no token here, so it silently skips).

## Gotchas

- Journey incomplete: reported as "not driven" in the index, never as passing. To complete it, create two players, give the seller resources through a real in-game action, post, then accept as the buyer and compare gold/resources in `user_economy` before and after.
- All money and resource changes must go through `app_core/economy/ledger.py`; a proof should read the ledger table too.
