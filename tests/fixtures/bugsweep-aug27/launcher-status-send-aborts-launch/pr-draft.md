fix: make status delivery best-effort in the EventChannel contract

## What

`EventChannel::send` returned the transport error, and the three core emitters propagated it with `?`:
