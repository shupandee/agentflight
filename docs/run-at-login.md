# Running the AgentFlight server at login

A server started with `agentflight-server serve` in a terminal belongs to that terminal's
process group and stops when the terminal closes. These recipes start it from the
operating system's service manager instead, once per login, for a personal server on
`127.0.0.1:8000` with a SQLite database.

**Testing status: the Windows and macOS recipes are not runtime-tested.** They are
syntax-checked only (the macOS plist parses with Python's `plistlib`; the PowerShell has
been reviewed but not executed) and have not been run on Windows or macOS. The Linux unit
was checked with `systemd-analyze verify` but not run as a service either; the commands it
runs (`migrate`, then `serve` with these variables) are the ones the release smoke test
runs. Report anything that doesn't work as written.

Each recipe assumes:

- a folder for the server, its database and its log: `~/agentflight` (Windows:
  `%USERPROFILE%\agentflight`);
- a virtual environment in it with the server installed:
  `python -m venv ~/agentflight/.venv` then
  `~/agentflight/.venv/bin/pip install "agentflight-sdk[server]"`
  (Windows: `.venv\Scripts\pip`);
- two keys, made with `openssl rand -hex 32` (or
  `python -c "import secrets; print(secrets.token_hex(32))"`): an **admin key** for the
  server and an **ingest key** for your recorders. Add a read key for the viewer if you
  like.

The server's keys go in the service's own configuration, as `AGENTFLIGHT_ADMIN_API_KEY`
(0.4.1+) and `AGENTFLIGHT_API_KEYS`. Your recorders keep reading `AGENTFLIGHT_API_KEY` from
your user environment. If the service also inherits that variable, the server ignores it
because `AGENTFLIGHT_ADMIN_API_KEY` is set (one `INFO` line in the log), and the recorder's
key gets only the permissions `AGENTFLIGHT_API_KEYS` lists. See
[Client and server on one machine](../README.md#client-and-server-on-one-machine).

These files hold keys: keep them readable only by you, and out of version control.

Each recipe runs `agentflight-server migrate` before `serve`, so an upgrade
(`pip install -U "agentflight-sdk[server]"`, then restart the service) applies any new
migrations first. The server doesn't delete old runs itself; to apply the retention
period, run `agentflight-server cleanup --loop` the same way as a second task, unit or
agent (see [Retention and deletion](../README.md#retention-and-deletion)).

## Windows: Task Scheduler

> Not runtime-tested: reviewed, not yet run on Windows as written.
>
> - If `-User $env:USERNAME` is rejected, use `"$env:USERDOMAIN\$env:USERNAME"`.
> - In Windows PowerShell 5.1, redirecting the server's stderr with `*>>` wraps normal
>   start-up lines as `NativeCommandError` records in `server.log`; they are not failures.

1. Save this as `%USERPROFILE%\agentflight\run-server.ps1` (fill in the keys):

   ```powershell
   # Started by the "AgentFlight server" scheduled task at login.
   $env:AGENTFLIGHT_ADMIN_API_KEY = "<admin key>"
   $env:AGENTFLIGHT_API_KEYS = "<ingest key>:ingest"   # add ,<read key>:read for the viewer
   $env:AGENTFLIGHT_DATABASE_URL = "sqlite:///./agentflight.db"
   Set-Location "$env:USERPROFILE\agentflight"
   $server = "$env:USERPROFILE\agentflight\.venv\Scripts\agentflight-server.exe"
   & $server migrate *>> server.log
   & $server serve *>> server.log
   exit $LASTEXITCODE
   ```

   Then let only your account read it:
   `icacls "$env:USERPROFILE\agentflight\run-server.ps1" /inheritance:r /grant:r "${env:USERNAME}:F"`

2. Register the task, in PowerShell as your normal user (no administrator rights needed):

   ```powershell
   $script = "$env:USERPROFILE\agentflight\run-server.ps1"
   $action = New-ScheduledTaskAction -Execute "powershell.exe" `
       -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
   $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
   # No 72-hour time limit (the default would stop the server after three days), retry
   # if the task fails, and keep it running on battery.
   $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
       -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
       -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
   Register-ScheduledTask -TaskName "AgentFlight server" -Action $action `
       -Trigger $trigger -Settings $settings -Description "AgentFlight server on 127.0.0.1:8000"
   Start-ScheduledTask -TaskName "AgentFlight server"   # now, without logging out
   ```

3. Check it: `Invoke-WebRequest http://127.0.0.1:8000/health` (or open
   `http://127.0.0.1:8000/ui`), and read `%USERPROFILE%\agentflight\server.log`.

- Stop / start: `Stop-ScheduledTask -TaskName "AgentFlight server"`,
  `Start-ScheduledTask -TaskName "AgentFlight server"`.
- Remove: `Unregister-ScheduledTask -TaskName "AgentFlight server" -Confirm:$false`.
- A PowerShell window may flash briefly at login; the server itself runs hidden. It runs
  as a separate process tree from any terminal, so closing terminals doesn't stop it.
- `schtasks /Create /SC ONLOGON /TN "AgentFlight server" /TR "..."` works as well, but it
  keeps Task Scheduler's default limit of 72 hours: clear "Stop the task if it runs longer
  than" on the task's Settings tab afterwards.

## Linux: systemd user unit

1. Save the keys as `~/agentflight/server.env` and run `chmod 600 ~/agentflight/server.env`:

   ```ini
   AGENTFLIGHT_ADMIN_API_KEY=<admin key>
   AGENTFLIGHT_API_KEYS=<ingest key>:ingest
   AGENTFLIGHT_DATABASE_URL=sqlite:///./agentflight.db
   ```

2. Save this as `~/.config/systemd/user/agentflight.service`:

   ```ini
   [Unit]
   Description=AgentFlight server (127.0.0.1:8000)

   [Service]
   WorkingDirectory=%h/agentflight
   EnvironmentFile=%h/agentflight/server.env
   ExecStartPre=%h/agentflight/.venv/bin/agentflight-server migrate
   ExecStart=%h/agentflight/.venv/bin/agentflight-server serve
   Restart=on-failure
   RestartSec=5

   [Install]
   WantedBy=default.target
   ```

3. Enable and start it:

   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now agentflight.service
   curl -s http://127.0.0.1:8000/health
   journalctl --user -u agentflight.service -f     # the log
   ```

- A user unit starts at your first login and stops at your last logout. To keep it
  running without a login session (a headless box), run `loginctl enable-linger "$USER"`
  once.
- Stop / restart / remove: `systemctl --user stop agentflight`,
  `systemctl --user restart agentflight`, `systemctl --user disable --now agentflight`.
- The unit gets only the variables in `server.env` (plus systemd's own), not your shell
  profile's exports, so a client `AGENTFLIGHT_API_KEY` doesn't reach the server unless
  you import it (`systemctl --user import-environment`).

## macOS: launchd agent

> Not runtime-tested: syntax-checked only (the plist parses with Python's `plistlib`), not
> yet run on macOS.

1. Save this as `~/Library/LaunchAgents/dev.agentflight.server.plist`, with your home
   folder in place of `/Users/you` (launchd doesn't expand `~` or `$HOME`) and the keys
   filled in:

   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0">
   <dict>
     <key>Label</key>
     <string>dev.agentflight.server</string>
     <key>ProgramArguments</key>
     <array>
       <string>/bin/sh</string>
       <string>-c</string>
       <string>.venv/bin/agentflight-server migrate &amp;&amp; exec .venv/bin/agentflight-server serve</string>
     </array>
     <key>WorkingDirectory</key>
     <string>/Users/you/agentflight</string>
     <key>EnvironmentVariables</key>
     <dict>
       <key>AGENTFLIGHT_ADMIN_API_KEY</key>
       <string>admin key here</string>
       <key>AGENTFLIGHT_API_KEYS</key>
       <string>ingest key here:ingest</string>
       <key>AGENTFLIGHT_DATABASE_URL</key>
       <string>sqlite:///./agentflight.db</string>
     </dict>
     <key>RunAtLoad</key>
     <true/>
     <key>KeepAlive</key>
     <dict>
       <key>SuccessfulExit</key>
       <false/>
     </dict>
     <key>StandardOutPath</key>
     <string>/Users/you/agentflight/server.log</string>
     <key>StandardErrorPath</key>
     <string>/Users/you/agentflight/server.log</string>
   </dict>
   </plist>
   ```

   Then `chmod 600 ~/Library/LaunchAgents/dev.agentflight.server.plist`.

2. Load it (it also loads by itself at every login from now on):

   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/dev.agentflight.server.plist
   curl -s http://127.0.0.1:8000/health
   tail -f ~/agentflight/server.log
   ```

- Restart: `launchctl kickstart -k gui/$(id -u)/dev.agentflight.server`.
- Stop and unload: `launchctl bootout gui/$(id -u)/dev.agentflight.server` (delete the
  plist too, or it loads again at the next login).
- `KeepAlive` with `SuccessfulExit` false restarts the server if it crashes, but not after
  a clean stop.
