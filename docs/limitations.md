[← README](../README.md)

# Known limitations

- If Redis goes away, the workers exit with the error and are restarted by compose or
  Kubernetes until it is back. The run goes on from where it was only if Redis kept its data:
  on Kubernetes it writes to a volume; on compose, only what its container saved.
- A finished run not stored within 7 days is deleted from Redis by the next seed. `daily` stores
  each day by itself; runs seeded by hand need `store`.
- The daily workflow starts with an empty Redis, so a day interrupted by the time limit starts over.
  With a Redis that lasts, `daily` goes on from where it stopped.
- The Kubernetes manifests have no database, and no Prometheus nor Grafana: the pods expose `/metrics` and
  carry the usual scrape annotations, but nothing there reads them.
- Reading the PDF of the 467-page edition takes about 42 s. The claim is renewed meanwhile
  (checked on 21/12/2026 with a 6 s timeout: read once, 562 codes), but the edition is only
  checked after that.
- SIGPub: an edition is only reached through one of its articles. An edition of the day
  none of whose articles shows up in the search is never downloaded nor checked.
- SIGPub: the accepted edition labels are the ones seen on 20/12/2026 (`4246` and
  `4246a extraordinária`). Any other format kills the listing with `UnknownStructure`, on
  purpose.
- One Docker image for every worker, with Chromium in it: 1.12 GB, against 286 MB before (21/12/2026).
  Any worker may get a browser task, so there is no light image nor a queue of its own for the browser.
- North Carolina: attachments, addenda and additional commodity codes load by script on each
  solicitation's page and are not collected. The database stores the run, but `daily` and `seed-missing`
  only take sources collected by day.
- A walk through the listing starts over if a solicitation opens or closes meanwhile. After
  `FLEET_MAX_ATTEMPTS` (5 by default) it is a dead task, to run again with `requeue-dead`.
- Proxies: from here, a proxy that is down and a site that is down look the same, so a site that is
  down puts them to rest too. Chromium takes no SOCKS5 proxy with a password.
