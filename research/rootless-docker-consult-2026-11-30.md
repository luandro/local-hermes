**Keep rootless Docker under `hermes-dispatch` and reuse the user unit already on disk.** Make `/var/lib/hermes02` the account’s real home in `/etc/passwd`, then restart `user@992.service` and connect directly to its user bus. This needs no interactive login, installer rerun, `--force`, or manually supervised daemon. [Docker rootless tips](https://docs.docker.com/engine/security/rootless/tips/) · [systemd user manager](https://www.freedesktop.org/software/systemd/man/devel/user%40.service.html)

A private rootful socket can block **direct** access by the model UID. Both `chmod 0600` and membership in the `docker` group still give the dispatcher host-root-equivalent authority through that socket. Rootless limits the impact of a dispatcher or approval-path bug to the dispatcher’s host privileges. The broker must still bind approval to the exact operation the dispatcher executes. Keep the model under a separate UID with access to neither Docker socket, and keep `hermes-dispatch` out of the `docker` group. [Docker daemon security](https://docs.docker.com/engine/security/) · [Docker group privileges](https://docs.docker.com/engine/install/linux-postinstall/)

Assuming linger is already enabled and the generated unit is readable by `hermes-dispatch`, run from your admin shell:

```sh
sudo install -d -m 0700 -o hermes-dispatch -g "$(id -gn hermes-dispatch)" /var/lib/hermes02
test "$(getent passwd hermes-dispatch | cut -d: -f6)" = /var/lib/hermes02 ||
  sudo usermod -d /var/lib/hermes02 hermes-dispatch

sudo systemctl restart user@992.service

sudo -u hermes-dispatch -H env \
  XDG_RUNTIME_DIR=/run/user/992 \
  DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/992/bus \
  systemctl --user enable --now docker.service

sudo -u hermes-dispatch -H env -u DOCKER_CONTEXT \
  DOCKER_HOST=unix:///run/user/992/docker.sock \
  sh -ec 'docker info --format "{{json .SecurityOptions}}" | grep -Fq name=rootless; docker ps'
```

Pin the dispatcher to `unix:///run/user/992/docker.sock` with `DOCKER_CONTEXT` unset and no fallback. If systemd still reports `Unit docker.service not found`, inspect `systemctl --user show -p UnitPath` using the same bus environment. It should include `/var/lib/hermes02/.config/systemd/user`. I didn’t run these commands on the ThinkPad.

Resume in Codex: codex resume 01a22eef-e989-7dd0-a555-f6409527c31a
