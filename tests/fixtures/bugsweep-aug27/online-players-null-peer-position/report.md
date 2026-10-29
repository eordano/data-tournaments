# online-players-null-peer-position (trimmed fixture copy)

## Symptom
Every poll of the online-players list (`archipelago-ea-stats/comms/peers`) throws
`JsonSerializationException: Error converting value {null} to type 'System.Single'. Path 'peers[24].position[0]'`
out of `OnlinePlayersJsonDtoConverter.ReadJson`. The whole list is lost, so no remote-user markers reach the
map and jump-to-friend cannot resolve a location; it recurs on every poll for the rest of the session

## Root cause
`OnlinePlayersJsonDtoConverter` owns the client side of the `/comms/peers` wire contract and declared every
position component as a non-nullable `float`. `ToObject<RootObject>()` deserialises the entire `peers` list in one
call, so the first peer with a `null` component throws `JsonSerializationException` for the whole payload: zero
peers are returned, on every poll, until that peer leaves the stats node. The bad state is published by the
