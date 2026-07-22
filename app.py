#!/usr/bin/env python3
"""
M365 ServiceDesk Simulator
==========================
An interactive Microsoft 365 service-desk training environment. Learners work a
queue of realistic incidents — interviewing the requester, pulling evidence from
simulated Entra ID, Exchange, Teams, SharePoint and Intune consoles, consulting
the knowledge base — then submit a diagnosis and resolution and are assessed
against how M365 support is actually practised.

Run:
    python app.py                # serves on http://127.0.0.1:8000
    python app.py 9000           # serve on a different port

To reach it from phones/laptops on the same network (Wi-Fi or Ethernet),
bind every interface instead of loopback:

    TICKET_HOST=0.0.0.0 python app.py           # macOS/Linux
    set TICKET_HOST=0.0.0.0 && python app.py    # Windows cmd
    $env:TICKET_HOST="0.0.0.0"; python app.py   # PowerShell

The startup banner then prints the URLs other devices should open. Traffic is
plain HTTP, so only do this on a network you trust. The default stays
127.0.0.1 so a reverse-proxied deployment is never exposed directly.

Set ANTHROPIC_API_KEY to enable AI assessment, requester roleplay and hints.
Without it the simulator still runs end to end on its built-in rubric.

The SQLite database (simulator.db) is created automatically next to this file.
"""

import http.server
import socket
import socketserver
import sys

from sim import ai, config, http as sim_http, scenarios


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def make_server(host: str, preferred_port: int):
    """Bind to the preferred port, or the next free one if it's in use."""
    last_err = None
    for port in range(preferred_port, preferred_port + 20):
        try:
            server = ThreadingHTTPServer((host, port), sim_http.Handler)
            if port != preferred_port:
                print(f"Port {preferred_port} was busy — using {port} instead.")
            return server, port
        except OSError as exc:
            last_err = exc
    raise SystemExit(f"Could not bind a port near {preferred_port}: {last_err}")


def lan_addresses():
    """Best-effort list of this machine's LAN IPv4 addresses (Wi-Fi, Ethernet).

    Loopback and link-local (169.254.x, assigned when DHCP fails) are dropped —
    neither is reachable from another device.
    """
    found = []
    # The routable address: connecting a UDP socket sends no packets, it just
    # asks the OS which interface it *would* use to reach the internet.
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        found.append(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    # Plus anything else the host is known by, so a machine on both Wi-Fi and
    # Ethernet shows both.
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    return [
        ip for i, ip in enumerate(found)
        if ip not in found[:i]
        and not ip.startswith(("127.", "169.254."))
    ]


def main():
    preferred = int(sys.argv[1]) if len(sys.argv) > 1 else config.DEFAULT_PORT
    host = config.HOST

    sim_http.bootstrap()
    httpd, port = make_server(host, preferred)

    with httpd:
        print(f"M365 ServiceDesk Simulator running at http://127.0.0.1:{port}/")
        if host not in ("127.0.0.1", "localhost"):
            addresses = lan_addresses()
            if addresses:
                print("On this network, other devices can open:")
                for ip in addresses:
                    print(f"  http://{ip}:{port}/")
            else:
                print(f"Listening on {host}:{port} "
                      "(no LAN address detected — are you connected?)")
            print("Traffic is unencrypted HTTP — trusted networks only.")

        print(f"Scenarios: {len(scenarios.all_scenarios())} loaded from {config.SCENARIO_DIR}")
        print(f"Database:  {config.DB_PATH}")

        status = ai.status()
        print("AI:        " + status["detail"])
        if status["ok"] and not config.ACCESS_CODE:
            print("           No SIM_ACCESS_CODE set — anyone who can reach this "
                  "server can spend your API credit.")

        print("Press Ctrl+C to stop.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


if __name__ == "__main__":
    main()
