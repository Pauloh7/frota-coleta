[← README](../README.md)

# Technical decisions

What was chosen, what was left out, and what it costs. The numbers are in
[Measurements](measurements.md).

## One pace per site for the whole fleet, kept in Redis

A site sees requests, not workers. If each worker had its own limit, scaling from 1 to 8 would multiply
the pressure on the site by 8, and the gazette
[bans whoever asks too much](sigpub.md#the-site-limits-by-volume-and-answers-429-without-a-delay).
So before each request a worker takes a key of that site in Redis ([`fleet/pacing.py`](../fleet/pacing.py)),
and a 429 seen by one slows down all.

**The cost:** two or more trips to Redis per request, and more workers do not make one site faster. That
is on purpose, and [measured](measurements.md#more-workers-22122026).

## Redis Streams for the queue

The pace already needs a store that every worker shares, so the queue uses the same one instead of a
second server. Streams keep who claimed each task and for how long, and that is what gives the task of a
dead worker to another one.

- **Celery:** its `rate_limit` is
  [per worker instance, not global](https://docs.celeryq.dev/en/stable/userguide/tasks.html#Task.rate_limit),
  and the shared pace is the centre of this project. It would have to be written anyway.
- **Kafka:** one more server to run, for a queue that held about 800 tasks on a day of the gazette and
  thousands in the largest test.

**The cost:** the claim, the renewal, the retries and the dead tasks are code of this repository, with
[their tests](tests.md), and not of a library that others maintain. And Redis is a single point: without
it the fleet stops ([limitations](limitations.md)).

## A worker chooses the site, then the task

In version 1.0.0 a slot took the next task of the stream and then waited for the turn of its site. With 8 workers
over 32 sites the slots spent [62% to 65% of their time](measurements.md#more-workers-22122026) waiting, and a
site on pause after a 429 could hold all of them. Now each site has a list of its tasks, and a worker takes from
the site that has been free the longest. With 8 slots per worker, 8 workers went from 91 to 290 requests per
second.

The tasks stay in one stream, and only the choice changed. So the autoscaler still reads one number, and the task
of a dead worker comes back as before. The turn is still taken before each request, so choosing wrong costs a
wait and never an extra request.

**The cost:** a worker asks Redis for work every 50 ms at most when there is none, instead of being woken up. And a
task that enters the stream without entering the list of its site would never run, so there is a single way in,
and [a test](tests.md) that checks it after each of 150 random operations.

## No Scrapy

Scrapy's documentation says it
[has no built-in facility for distributed crawls](https://docs.scrapy.org/en/latest/topics/practices.html#distributed-crawls),
and here the distribution is the project: queue, shared pace, and a verdict over what several workers did.
For a single site on a single machine, Scrapy would be less code to maintain.

## A page is read in full or it is an error

A reader that takes what it finds turns a changed layout into a shorter list, and nobody is told. Here an
unknown structure, a missing row or an empty field stops the task, with its reason, and the run is not `ok`.

**The cost:** a harmless change on a site also stops the collection until someone looks. On 20/12/2026 an
edition label never seen before, `4246a extraordinária`,
[killed four listings](measurements.md#measured-on-20122026). The other choice was four entities with fewer
articles and no warning.

## The verdict compares counts from different places

The site's own total can be wrong in the same way as its listing. When there is a second source (the PDF of
the gazette, the spreadsheet of the North Carolina portal), its ids have to be the same too.

**The cost:** more requests and more code per source. Crossref has no second source, and
[its page says so](crossref.md).

## A browser only for what needs one

The North Carolina listing only shows up in a browser. Those tasks go to a lane of their own, with their
own image: 1.12 GB, against 286 MB for the light one. The details and the attachments of the same portal go
over plain HTTP.

**The cost:** two images and two deployments to keep.

## KEDA scales by the work left, not by CPU

A worker spends most of its time waiting for a site, so its CPU says little about how much work there is.
The size of the queue does, and it also allows zero workers when there is none.

**The cost:** one more component in the cluster. And two triggers, because the tasks waiting for a retry are
not in the stream: with only the first, a run whose last tasks were all waiting stayed at zero workers.

## GitHub Actions for the daily collection, not a cluster

It is free for a public repository, and the result and its log are public. Kubernetes is tested in CI and is
there for a larger volume; one site at one request every 10 s does not need it.

**The cost:** the schedule is not exact: on 22/12/2026 the run set for 04:37 was
[created at 12:16](limitations.md).

## With 100 times the volume

The parts I would change, in the order in which I expect them to matter. None of this is built or tested.

1. **Redis with a replica and failover**, because today it is a single point.
2. **Every raw page in object storage.** Today only the ones a reader refused are kept, in Redis and for as long as
   the run (`fleet reread`). Keeping all would also allow reading again what was read wrong.
3. **Items to the database during the run.** Today they stay in Redis until the verdict, and its memory is
   the limit of a run.
4. **An owner and an alert for each source**, because with hundreds of sites some layout is always changing.
