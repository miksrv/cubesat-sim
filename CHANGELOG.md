# Changelog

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
