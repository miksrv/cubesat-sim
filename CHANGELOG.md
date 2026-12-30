# Changelog

## 0.3.0

Questions answered over MQTT, a command line that waits for the real outcome, and newer libraries.

### Minor Changes

- `ping`, `get_position`, `get_system`, `get_environment` and `get_mission` are answered over MQTT too, not only over the radio
- Contract 1.4.0: the sender of a radio message and the request id of a deletion may be null

### Patch Changes

- `cubesat restart`, `cubesat profile` and `cubesat beacon` wait for the satellite's own answer instead of trusting an older status
- Turning the beacon on or off with a wrong value is refused instead of being reported as done
- A radio message that used its last relay now shows how many relays it took
- The first system reading asked over MQTT shows the real CPU load, not zero
- Newer versions of all Python libraries
- Documentation brought in line with the code

## 0.2.0

A published wire contract, an answer to every command, live video on the dashboard and a more patient Wi-Fi fallback.

### Minor Changes

- Every command now gets an answer: accepted, done, refused or failed, with a short reason
- Live camera video on the dashboard in GROUND, only while somebody watches it
- A mission takes a photograph every 30 seconds instead of every 5 minutes
- Each release carries `contract.json`, the shape of every MQTT message, also served at `/api/contract`
- Before raising its own access point, GROUND tries every saved Wi-Fi network by name, twice
- `host_status` and `!sys` report the satellite's IP address and the Wi-Fi network it joined
- `deploy-dashboard.sh` installs the dashboard straight from a groundstation release
