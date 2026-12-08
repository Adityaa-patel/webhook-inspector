# webhook-inspector

A local tool for looking at HTTP requests. Point a webhook at it, watch the
request show up in the browser, change the response with a mock rule, then replay
the request with edits.

I built this because testing webhooks usually means deploying something or
running `nc -l` and squinting at raw text.

## Running it

```bash
python -m venv .venv
.venv\Scripts\activate        # windows
pip install -r requirements.txt
python run.py
```

Then open http://127.0.0.1:8787.

On Linux/macOS the activate line is `source .venv/bin/activate`.

`run.py` takes a few flags:

```
--host / --port     defaults 127.0.0.1:8787
--no-reload         disable uvicorn reload
--seed              insert demo traffic if the database is empty
--seed-count N      how many events --seed creates (default 20)
```

To use Docker instead:

```bash
docker compose up --build
```

Compose publishes on localhost only. There is no auth, so if you widen that
binding, treat it like exposing a request proxy to whoever can reach it.

The sqlite file lives at `./webhooks.db` (or `/data/webhooks.db` in Docker).

## Catching a request

Any method, any path under `/hook/<bucket>`:

```bash
curl -X POST http://127.0.0.1:8787/hook/stripe/payment \
  -H "content-type: application/json" \
  -d '{"type": "payment_intent.succeeded", "amount": 4999}'
```

Buckets are just a string you pick. `stripe`, `github`, `twilio`, whatever helps
you separate sources. The response is `{"ok": true, ...}` unless a mock rule
matches.

Proxy mode forwards to a real server and records both sides in the `proxy`
bucket:

```bash
curl "http://127.0.0.1:8787/proxy/anything?target=https://httpbin.org/post" \
  -X POST -d 'hello'
```

## Mock rules

The left panel creates rules. A rule matches on bucket + method + path glob and
can set:

- status code and response headers
- response body
- artificial latency in ms
- a failure percentage (returns 500 some of the time)

Existing rules can be edited with the pencil button, toggled off, or deleted.
Rules are checked oldest first, so put specific ones before catch-all ones.

Example: return `201` for `POST` requests matching `/payment*` after a 400 ms
delay, and fail 10% of the time. Patterns are matched against the path after the
bucket, so `/payment*` covers `/hook/stripe/payment` and
`/hook/stripe/payment/retry`.

## Export and import

`Export` downloads the current bucket (or everything) as newline-delimited JSON.
`Import` reads the same format back, which is handy for keeping a capture from a
staging run or moving requests between machines. Imported events are tagged with
the `import` source. Files are capped at 5 MB / 2,000 events, and non-object
`headers` are ignored.

## Replay

Select a request, open the Replay tab, edit the URL, headers or body and send it.
The result is recorded as a new event in the `replay` bucket, so you keep both
the original and what you changed.

The header shows requests per minute, average latency and 5xx count for the last
minute, scoped to the selected bucket.

## Diff

The Diff tab compares the selected request against the newest earlier request
with the same method and path (or the nearest earlier one if there is no exact
match). Header changes are side by side, and the body is shown as a line diff.

## Keyboard

| key | |
| --- | --- |
| `/` | focus search |
| `j` / `k` | next / previous request |
| `c` | copy the selected request as cURL |
| Escape | leave the search box |

`copy url` in the bucket panel copies `http://…/hook/<bucket>`, ready to paste
into a webhook config.

## Simulate traffic

The **Simulate traffic** button (or `POST /api/seed`) inserts realistic Stripe,
GitHub and Twilio payloads with a few deliberate timeouts mixed in. Handy when
the dashboard is empty and you want to see how it looks.

For a populated first launch:

```bash
python run.py --seed
```

## Layout

The dashboard talks to FastAPI over fetch and one WebSocket. Captured requests
and mock rules live in a single SQLite file in WAL mode.

| File | What's in it |
| --- | --- |
| `app.py` | routes, mock matching, websocket fan-out |
| `db.py` | schema and queries, one connection per call |
| `seed.py` | fake Stripe/GitHub/Twilio payloads |
| `static/` | the dashboard, no build step |
| `run.py` | uvicorn entrypoint |

## API

| Method | Path | |
| --- | --- | --- |
| `GET` | `/api/events` | list, filters: `bucket`, `method`, `status`, `q`, `limit` |
| `GET` | `/api/events/{id}` | single event |
| `DELETE` | `/api/events` | clear all, or one bucket |
| `GET` | `/api/export` | ndjson download of captured events |
| `POST` | `/api/import` | read an ndjson capture |
| `GET/POST` | `/api/rules` | list / create |
| `PATCH/DELETE` | `/api/rules/{id}` | edit / toggle / remove |
| `DELETE` | `/api/buckets/{bucket}` | remove a bucket with its rules |
| `POST` | `/api/replay` | send an edited request |
| `POST` | `/api/seed` | generate demo traffic |

## Security

It listens on `127.0.0.1` by default and the compose file publishes on localhost
only. There is no login. If you need it on another machine, put it behind a
reverse proxy that terminates TLS and requires auth; the proxy and replay
endpoints will fetch whatever URL they are given.

Bodies are capped at 5 MB, imports at 5 MB / 2,000 events, seeded bursts at 200
events, and rule latency at 60 seconds. Those caps exist so a typo cannot pin a
worker. Responses from rules have `content-length`, `transfer-encoding`, and
`connection` stripped.

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

## Known rough edges

- Bodies are stored as text; binary payloads are base64 encoded and shown raw.
- The event list keeps the newest 400 in the browser; old rows are still in
  sqlite.
- Multipart bodies are captured as-is but not parsed into fields.
