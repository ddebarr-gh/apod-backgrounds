# APOD Backgrounds

APOD Backgrounds fetches NASA’s Astronomy Picture of the Day (APOD) and creates a macOS wallpaper and a meeting background for Zoom. It can automatically apply the wallpaper and refresh an existing Zoom background.

## Build and open the macOS app

```bash
project="$HOME/src/apod-backgrounds"
app="$project/apod_backgrounds.app"

/usr/bin/osacompile -o "$app" "$project/apod_backgrounds.applescript" &&
  /usr/bin/plutil -replace CFBundleIdentifier -string org.apod-backgrounds \
    "$app/Contents/Info.plist" &&
  /usr/bin/codesign --force --sign - "$app" &&
  /usr/bin/open "$app"
```

If macOS asks whether the app can control System Events, click **Allow**. Confirm that the wallpaper changes before installing the LaunchAgent.

## Install the LaunchAgent

```bash
project="$HOME/src/apod-backgrounds"
agent="$HOME/Library/LaunchAgents/org.apod_backgrounds.plist"

mkdir -p "$HOME/Library/LaunchAgents" &&
  cp "$project/org.apod_backgrounds.plist" "$agent" &&
  /bin/launchctl bootstrap "gui/$(id -u)" "$agent"
```

The LaunchAgent runs when loaded and at 6:00 a.m. local time each day.
