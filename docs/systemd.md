---
title: systemd (legacy script)
nav_order: 10
---

# systemd install (single zone)

The original shell version is still in the repository for Raspberry Pi or VM installs that don't use containers. It manages A records in **one** zone, and has no web UI or metrics.

```sh
sudo git clone https://github.com/nikpcenicni/cf-ddns /opt/cloudflare-ddns
cd /opt/cloudflare-ddns
sudo cp .env.example .env && sudo nano .env      # CF_API_TOKEN, ZONE, RECORDS, PROXIED
sudo ./deploy.sh
```

`deploy.sh` installs two systemd timers:

- `cf-ddns.timer` runs `cf-ddns.sh` every 5 minutes.
- `git-sync.timer` pulls the repository every minute and runs `deploy.sh` again when something changed.

It needs `curl` and `jq`. Check it with `systemctl list-timers` and `journalctl -u cf-ddns`.

To move to the container version, keep the same `.env` file: `ZONE` and `RECORDS` mean the same thing there. Then follow the [Docker](docker) guide.
