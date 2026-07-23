# Monthly scenario generation

A systemd timer that runs `python -m sim.generate` on the server once a month,
producing new **draft** scenarios for review. Drafts land in
`scenarios/drafts/`, which the live loader ignores — nothing reaches learners
until an instructor promotes it.

## Files

| File | Purpose |
|---|---|
| `generate-scenarios.sh` | The job: `cd` to the app, pick the venv Python, generate `$SCENARIO_COUNT` drafts |
| `ticket-scenario-gen.service` | Oneshot systemd unit that runs the script with the API key in its environment |
| `ticket-scenario-gen.timer` | Fires the service on the 1st of each month at 03:00 |

## Install (on the server, once)

The app is at `/home/project/ticket-tracker`, running as user `project`. Adjust
paths if yours differ.

```bash
cd /home/project/ticket-tracker && git pull
chmod +x deploy/scenario-generation/generate-scenarios.sh

# Put your provider key in the service unit (or use EnvironmentFile), then:
sudo cp deploy/scenario-generation/ticket-scenario-gen.service /etc/systemd/system/
sudo cp deploy/scenario-generation/ticket-scenario-gen.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ticket-scenario-gen.timer
```

Check it:

```bash
systemctl list-timers ticket-scenario-gen.timer     # next run time
sudo systemctl start ticket-scenario-gen.service    # run once now, to test
journalctl -u ticket-scenario-gen.service -n 50     # see what it did
```

## Promoting a draft to live

Review a draft, then move it up one directory and restart the app so the loader
picks it up:

```bash
python -m sim.linter scenarios/drafts/<id>.json     # confirm it is sound
# read it; adjust if needed
git mv scenarios/drafts/<id>.json scenarios/<id>.json
sudo systemctl restart ticket-tracker
```

## Notes

- **Keep the key out of git.** The `.service` file here ships with an empty
  `ANTHROPIC_API_KEY=`; fill it in on the server only, or point
  `EnvironmentFile=` at the same env file the main service uses.
- If the venv is missing the provider SDK, the generator exits cleanly with a
  message and writes nothing — the timer run is a no-op, not a failure.
- Decide whether to commit generated drafts. They are working artifacts; if you
  would rather not version them, add `scenarios/drafts/` to `.gitignore`.
