# fix: skip an online peer with a null position component instead of failing the whole payload

## What does this PR change?

`OnlinePlayersJsonDtoConverter` owns the client side of the `archipelago-ea-stats/comms/peers` wire contract and
