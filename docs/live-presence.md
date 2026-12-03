# Who is online: the heartbeat

How the web app learns who is online. It asks the server on a light timer. The WebSocket (`/ws/presence/`) still exists and still works, but the app does not need it. The app half is in its own repo: `docs/live-presence.md` in [product-quality-platform-fe](https://github.com/RandomKid24/product-quality-platform-fe).

## The endpoint

`POST /api/web/v1/presence/beat/` (session cookie and CSRF, like every web API call)

```json
{ "tab": "k3j9x0a1b2", "path": "/tickets/12/", "active": true }
```

Returns the list of people seen in the last 75 seconds:

```json
{ "users": [
  { "user_id": 9, "name": "Dev Rao", "status": "online", "activity": "Viewing ticket #4",
    "ticket_id": 4, "clocked_in_at": null, "tickets_in_progress": 2 }
] }
```

- `tab` is a random id per browser tab. Each tab is one `PresenceSession` row (`http.<user>.<tab>`).
- `path` is turned into a plain label by `service.activity_for`. It never carries a title or a product name.
- A person is **online** if any of their tabs is `active`, otherwise **away**.
- Code: `apps/webapi/system.py` (`PresenceBeatView`) and `apps/presence/service.py` (`beat`, `snapshot`).

## What one beat costs

1. Find or create the tab's row, then update `last_seen`, `path` and `is_active`.
2. Build the list: sessions with their users, roles, who is clocked in, and tickets in progress. Several small queries.
3. If something changed, tell tabs that do have a socket (`group_send`). Best effort.

Because every beat rebuilds the list, **the cheapest saving is fewer beats**. The app sends about 1.3 a minute per tab in use.

## How often the app calls it

| State | Wait |
| --- | --- |
| Tab in use | about 45 s |
| Hidden, or no input for 5 min | about 60 s |
| After a failure | doubles each time, up to 5 min |
| Browser offline | none |

`STALE_AFTER` in `apps/presence/service.py` is **75 seconds**. The longest normal wait (60 s plus 10% jitter) must stay under it, or tabs flicker off the list. If you change `STALE_AFTER`, change the app's constants too.

## Before and after

| | Before (socket) | After (heartbeat) |
| --- | --- | --- |
| Server needs | Daphne, nginx `Upgrade` headers, Redis for several processes | Any HTTP server |
| Cookie | Must reach the socket host | Same as every API call |
| Delay | None | Up to about a minute |
| Notifications | Pushed over the socket | The app asks again every 3 minutes |
| Backend code | `PresenceConsumer` | No change. `beat` was already there as the fallback |

## The optional socket

Still served by Daphne (`core/asgi.py`, `PresenceConsumer`), guarded by an Origin check and the session cookie. To use it, nginx must pass the `Upgrade` header:

```nginx
location /ws/ {
    proxy_pass http://127.0.0.1:8011;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 120s;
}
```

This block is already on the live `crm.beforth.in`. The app does not use it today. The socket authenticates with the session cookie, so the app must be opened from the same host as the API for it to work.

## Ideas not done

- Cache `snapshot(company)` for a few seconds, so many tabs beating at once share one rebuild.
- A count-only notifications endpoint, so the app can check for new ones cheaply.
