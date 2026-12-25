[← README](../README.md)

# Known limitations

- If Redis goes away, the workers exit with the error and are restarted by compose or
  Kubernetes until it is back. The run goes on from where it was only if Redis kept its data:
  on Kubernetes it writes to a volume; on compose, only what its container saved.
- A task of several requests (a browser session, or a page and its form's token) still holds its slot while it
  waits for the turn of each one after the first.
- Workers of version 1.0.0 and of a later one must not run on the same Redis at the same time: the older ones take
  tasks without looking at their site. Tasks they left behind are picked up.
- A finished run not stored within 7 days is deleted from Redis by the next seed. `daily` stores
  each day by itself; runs seeded by hand need `store`.
- The daily workflow starts with an empty Redis. A day the time runs out on goes on in the next run, but
  one whose machine is lost, or stopped by GitHub, starts over from the last point saved.
- `reread` and `cases save` need the Redis of the run. The daily workflow starts with an empty one, and the pages of a day that failed there
  are lost with it: they name people, some with their CPF, so they are not published. The day is collected again.
- The bucket was tested on moto and on SeaweedFS, never on AWS: its permissions, its cost and the deletion after 30 days were
  not seen working. SeaweedFS creates a bucket that does not exist, without the rule; AWS refuses the page, which stays in
  Redis. The Kubernetes manifests and the daily workflow do not use a bucket.
- GitHub starts scheduled runs late: the first one, set for 04:37 on 22/12/2026, was created at 12:16.
  The watchdog that says no scheduled run started is scheduled by GitHub too.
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
- North Carolina: the additional commodity codes load by script on each solicitation's page and are
  not collected, nor are the files of the attachments (their name, size and link are). `daily` and
  `seed-missing` only take sources collected by day; the daily workflow seeds it by itself.
- North Carolina: workers that start at the same time may each ask for a token before the first one
  is kept, so there can be up to one per slot (`FLEET_CONCURRENCY`).
- Crossref: the facet is a count of the same API, not a second source, and its old documentation says
  counts are processed in batch every 24 hours. On the three days measured it matched the walk exactly;
  a day where it does not is `incomplete`, never `ok`.
- Crossref: a cursor is walked page by page; Crossref does not say on the pages read how long one stays
  valid. A day held up long enough by retries may need to run again.
- A walk through the listing starts over if a solicitation opens or closes meanwhile. After
  `FLEET_MAX_ATTEMPTS` (5 by default) it is a dead task, to run again with `requeue-dead`.
- Proxies: a timeout is charged to neither the proxy nor the site, so a proxy that hangs without
  answering is not put aside; the task is tried again. Chromium takes no SOCKS5 proxy with a password.
- Alerts: there is no Alertmanager, so nobody is told; they show in Prometheus. The Kubernetes
  manifests have no Prometheus at all.
