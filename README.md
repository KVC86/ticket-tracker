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

## Open it from other devices on your network

By default the server binds `127.0.0.1`, so only this machine can reach it. Set
`TICKET_HOST=0.0.0.0` to serve every device on your local network — phones and
laptops alike, Wi-Fi or Ethernet:

```powershell
$env:TICKET_HOST="0.0.0.0"; python app.py     # PowerShell
```
```bash
TICKET_HOST=0.0.0.0 python app.py             # macOS/Linux
set TICKET_HOST=0.0.0.0 && python app.py      # Windows cmd
```

Startup then prints the URLs to type on the other device:

```
Repair Ticket Station running at http://127.0.0.1:8000/
On this network, other devices can open:
  http://192.168.1.12:8000/
Traffic is unencrypted HTTP — trusted networks only.
```

The first address listed is the routable one; extra entries are usually virtual
adapters (Docker, WSL, Hyper-V) that other devices can't use. Note the address
can change when your machine reconnects, unless the router has a DHCP
reservation for it.

If a device can't connect, it's almost always the network rather than the app:

- **Windows Firewall** blocks the port by default. Allow it once, from an
  administrator PowerShell, and confirm the network in use is set to *Private*:
  ```powershell
  New-NetFirewallRule -DisplayName "Ticket Tracker LAN" -Direction Inbound `
    -Protocol TCP -LocalPort 8000 -Profile Private -Action Allow
  ```
- **Guest Wi-Fi** often isolates clients from each other — use the main SSID.
- **Mesh systems and extenders** may put the device on a different subnet.

> **Security:** LAN mode is plain HTTP, so the admin password crosses the
> network unencrypted, and anyone who can reach the port can read every ticket.
> Use it on networks you trust. For access over the internet, put it behind a
> reverse proxy with TLS and leave the default `127.0.0.1` binding in place.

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
- Binds to `127.0.0.1` (local only) unless `TICKET_HOST` says otherwise — see
  [Open it from other devices on your network](#open-it-from-other-devices-on-your-network).
  The loopback default is deliberate: it keeps the app unreachable when it sits
  behind a reverse proxy.
