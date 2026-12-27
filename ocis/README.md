# ocis-app

A small Bash script that installs, updates and removes web apps (extensions) in
a self-hosted ownCloud Infinite Scale (oCIS) server.

The App Store in the oCIS web interface only downloads an app as an archive. An
administrator still has to unpack it on the server and restart oCIS. `ocis-app`
does that part, checks that oCIS really loaded the app, and rolls back if it
did not.

## Requirements

- oCIS running directly on the server as a systemd service (not in a container)
- an environment file that contains `OCIS_URL` and, ideally, `OCIS_BASE_DATA_PATH`
- the server must be able to reach its own `OCIS_URL`
- root access
- `bash` 4.4 or newer, `curl`, `unzip`, `tar`, `python3`, `flock`

Tested with oCIS 9.0.0. In production it runs on AlmaLinux 9.9.

## Installation

```bash
install -m 755 ocis-app /usr/local/sbin/ocis-app
ocis-app list
```

## Usage

1. In the oCIS web interface, open **App Store** and click **Download**.
2. Copy the archive to `/root/apps` on the server.
3. Run `ocis-app install` or `ocis-app update`.
4. Reload the oCIS page in the browser with **Ctrl+F5**.

| Command | What it does |
|---|---|
| `ocis-app list` | Lists installed apps, their versions and whether oCIS loaded them |
| `ocis-app install [FILE...]` | Installs new apps and updates existing ones |
| `ocis-app update [FILE...]` | Updates installed apps only, skips the rest |
| `ocis-app remove NAME...` | Removes apps |

Without `FILE`, `install` and `update` process every `.zip`, `.tar.gz` and
`.tgz` file in `/root/apps`.

`NAME` can be any part of the app name that matches only one app.

### Examples

```bash
# install everything in /root/apps
ocis-app install

# install one specific archive
ocis-app install /root/apps/unzip-0.5.1.zip

# remove com.github.sawjan.3dviewer
ocis-app remove 3dviewer
```

Output of `ocis-app list`:

```text
APP                                              VERSION    STATUS
draw-io                                          0.4.1      loaded
json-viewer                                      0.4.1      loaded
unzip                                            0.5.1      loaded
```

## How it works

1. Each archive is unpacked into a temporary directory and checked. It must
   contain an app directory with a valid `manifest.json` whose entry point
   exists. Archives with links or special files are rejected. Nothing has been
   changed up to this point.
2. The app directories are swapped and oCIS is restarted.
3. The script waits up to about a minute for oCIS and reads its `config.json`
   to see which apps were loaded.
4. Apps that did not load are rolled back to the previous version, or removed
   if they were new. oCIS is then restarted again.

## Good to know

- **Downtime:** every install, update and remove restarts oCIS, so the web
  interface is unavailable for a short time.
- **No confirmation:** `remove` acts immediately. It deletes only the app, never
  users' files.
- **Clean-up:** archives in `/root/apps` are deleted after a successful
  installation. Archives stored elsewhere are kept.
- **Same version:** an archive with the version already installed is installed
  again.
- **Downgrades:** older archives found in `/root/apps` are skipped. To downgrade
  on purpose, pass the file explicitly.
- **Versions:** apps do not state their version in the manifest, so it is taken
  from the archive name and stored in `/root/apps/.versions`. Apps installed by
  hand show `?` until their next update.
- **No online updates:** the script does not look for or download new versions.
  Compare `ocis-app list` with the App Store.
- **Exit code:** `0` on success, `1` if anything failed.

## Configuration

Edit these variables at the top of the script if your setup differs:

| Variable | Default | Meaning |
|---|---|---|
| `INBOX` | `/root/apps` | Directory for downloaded archives |
| `ENV_FILE` | `/etc/ocis/ocis.env` | oCIS environment file |
| `OCIS_USER` | `ocis` | User and group that oCIS runs as |
| `SERVICE` | `ocis` | Name of the systemd service |

Apps are stored in `$OCIS_BASE_DATA_PATH/web/assets/apps`. If
`OCIS_BASE_DATA_PATH` is not set in the environment file, `/data/ocis` is used.
A custom `WEB_ASSET_APPS_PATH` is not supported.

## Security

Web apps run in the browser with the permissions of the signed-in user and can
access that user's files. The script checks the structure of an archive, not
whether its code is safe. Install only apps from authors you trust.

## Troubleshooting

If an app shows `NOT LOADED` or oCIS does not start, check the log:

```bash
journalctl -u ocis -n 40 --no-pager
```

To remove a broken app by hand:

```bash
rm -rf /data/ocis/web/assets/apps/APP_NAME
systemctl restart ocis
```
