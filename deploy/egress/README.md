# Egress firewall and proxy (security plan v3, L4)

What leaves the host from the services that read business data or run models:

- `egress_nft.py`: the nftables table `inet plx_egress`. It matches the API user's sockets
  (`plx-workbench`: the API, the app and every Ask/Assist Claude session it starts) and the
  listed units' cgroups (`egress.json`). `log` mode logs each new non-loopback connection and
  lets it through. `enforce` mode logs and drops it, so the only way out is loopback, where
  the proxy and the local tunnels listen.
- `egress_proxy.py` (`plx-egress-proxy.service`): `127.0.0.1:3128` admits a CONNECT only to
  a host on `allowlist.json` (log mode: `would_deny`, let through). `127.0.0.1:3129` is the
  web reader's (`PLX_WEB_PROXY`): any public address, nothing private. The log has the host
  and decision of each connection, never a path or query.
- The services point at the proxy with `HTTPS_PROXY`/`HTTP_PROXY`/`PLX_WEB_PROXY`
  (`deploy/systemd/host/plx-api.service.d/zzzz-egress-proxy.conf`).
- What may leave once a model session has read untrusted content is decided at the tool
  boundary, before the network: `operating/taint.py`.

Order: proxy up, services on the proxy, table in `log`, at least 2 h of logs read
(`sudo python3 deploy/egress/egress_nft.py report --since '2 hours ago'`), then `enforce`.

Rollback, one command: `sudo nft delete table inet plx_egress` (`egress_nft.py rollback`).
A unit listed in `egress.json` gets a new cgroup when it restarts: apply the table again
after a restart (`egress_nft.py apply`); the uid match needs nothing.
