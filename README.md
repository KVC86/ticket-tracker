# Repair Ticket Station

A simple ticket tracking system to **record, track, and manage daily computer
repair, troubleshooting, maintenance, and PC-building projects** from start to
completion. The UI follows the boxed, black-on-white "Employee Station" template
(underlined section headers, live clock, dashed status banner, bordered stat grid).

Built with **Python's standard library only** — `http.server` for the web layer
and `sqlite3` for storage. **No installs, no external packages, no separate
database server.** Runs on the Python 3 you already have.

## Run it

```bash
cd ticket-tracker
python app.py            # http://127.0.0.1:8000
python app.py 9000       # use a different port
```

Then open <http://127.0.0.1:8000/> in your browser. Press `Ctrl+C` to stop.

The SQLite database file `tickets.db` is created automatically next to `app.py`
on first run — nothing to set up.

## Features
- **Dashboard** with a live Current Time card, a Ticket Control Panel, project
  statistics, and a filterable ticket log
- Full lifecycle: create, view, edit, delete tickets (CRUD)
- Auto-generated ticket numbers (`TKT-0001`, `TKT-0002`, …)
- Search + filter by status and category; one-click quick filters
- Priority/status badges and inline quick status updates
- Fields: client, contact, device, category, priority, status, description,
  diagnosis, resolution, and cost

## Workflow
Each job moves through **Open → In Progress → (Awaiting Parts) → Completed**
(with **Cancelled** available). Log a ticket when a device arrives, record your
diagnosis and the work done, then mark it Completed when the client picks it up.

## Files
| File | Purpose |
|------|---------|
| `app.py`           | The whole application: routing, SQLite storage, HTML rendering |
| `assets/style.css` | Styling (Employee Station template) |
| `tickets.db`       | SQLite database (auto-created at runtime) |

## Notes
- All HTML output is escaped; all SQL uses parameterized queries.
- Cost displays with a `₱` prefix — change `fmt_cost()` in `app.py` for a
  different currency.
- Binds to `127.0.0.1` (local only). To expose it on your LAN, change the host
  in `main()` to `0.0.0.0`.
