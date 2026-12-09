#!/bin/sh
# Classroom Grader publisher helper (Mac / Linux): installs into ~/.classroom-grader-helper,
# puts a "Classroom Grader helper" shortcut on the Desktop and starts the helper.
#   curl -fsSL __SERVER__/helper/install.sh | sh -s -- <your helper key>
set -e
SERVER="__SERVER__"
KEY="$1"
DIR="$HOME/.classroom-grader-helper"

if [ -z "$KEY" ]; then
  echo "Copy the full command from the Connect Claude page (it ends with your helper key)."
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1 || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
  echo "This needs Python 3.10 or newer. Install it from https://www.python.org/downloads/ and run this command again."
  exit 1
fi

echo "Setting up the Classroom Grader helper (the first time takes a few minutes)..."
mkdir -p "$DIR"
[ -x "$DIR/venv/bin/python" ] || python3 -m venv "$DIR/venv"
"$DIR/venv/bin/python" -m pip install --quiet --upgrade pip playwright
if [ ! -d "/Applications/Google Chrome.app" ] && ! command -v google-chrome >/dev/null 2>&1; then
  echo "Google Chrome not found: installing Playwright's Chromium instead."
  "$DIR/venv/bin/python" -m playwright install chromium
fi
curl -fsSL "$SERVER/helper/classroom-grader-helper.pyz" -o "$DIR/helper.pyz"

# Desktop shortcut: updates the helper, then starts it
if [ "$(uname)" = "Darwin" ]; then
  LAUNCHER="$HOME/Desktop/Classroom Grader helper.command"
else
  LAUNCHER="$HOME/Desktop/classroom-grader-helper.sh"
fi
mkdir -p "$HOME/Desktop"
cat > "$LAUNCHER" <<LAUNCH
#!/bin/sh
curl -fsSL "$SERVER/helper/classroom-grader-helper.pyz" -o "$DIR/helper.pyz.new" && mv "$DIR/helper.pyz.new" "$DIR/helper.pyz"
exec "$DIR/venv/bin/python" "$DIR/helper.pyz" run
LAUNCH
chmod +x "$LAUNCHER"

"$DIR/venv/bin/python" "$DIR/helper.pyz" setup --server "$SERVER" --key "$KEY"
echo "Next time, start it with the \"$(basename "$LAUNCHER")\" shortcut on your Desktop."
exec "$DIR/venv/bin/python" "$DIR/helper.pyz" run
