#!/usr/bin/with-contenv sh
# Prepare data directories and permissions, then start the service.
set -e
mkdir -p /data/profiles
chown -R chrome:chrome /data/profiles
chmod 700 /data/profiles
# /data traversable only (711) so the browser user "chrome" reaches its profile;
# all other files stay root-only (600).
chmod 711 /data
for f in /data/options.json /data/state.json; do
  [ -f "$f" ] && chown root:root "$f" && chmod 600 "$f"
done
if ! su-exec chrome sh -c 'touch /data/profiles/.write_test && rm /data/profiles/.write_test'; then
  echo "ERROR: browser profiles directory /data/profiles is not writable for user chrome" >&2
fi
cp /app/index.html /usr/share/novnc/index.html
export LANG=C.UTF-8
export LC_ALL=C.UTF-8
exec python3 -u /app/ytm_sync.py
