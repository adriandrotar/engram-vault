#!/usr/bin/env bash
# Renders the README demo from scene.html: engram-demo.mp4 (1920x1080, 25 fps) and engram-demo.gif (880 px wide).
#   FONTS=/path/to/fonts docs/demo/render.sh
# FONTS is a folder with instrument-sans-500.woff2, jetbrains-mono.woff2 and jost-300.woff2 (all three are on
# Google Fonts, under the SIL Open Font License). Needs Chrome, Node 22+ and FFmpeg.
set -euo pipefail
cd "$(dirname "$0")"
CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
FONTS="${FONTS:?set FONTS to the folder with the three woff2 files}"
[[ -x "$CHROME" ]] || { echo "Chrome not found at $CHROME; set CHROME=/path/to/chrome" >&2; exit 1; }
for f in instrument-sans-500 jetbrains-mono jost-300; do
  [[ -f "$FONTS/$f.woff2" ]] || { echo "missing $FONTS/$f.woff2" >&2; exit 1; }
done
command -v ffmpeg >/dev/null || { echo "FFmpeg is needed" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir "$TMP/mp4" "$TMP/gif"
fonts="file://$(cd "$FONTS" && pwd)"

# The video: with film grain, as on the site.
node frames.mjs "$CHROME" "file://$PWD/scene.html?frames=1&fonts=$fonts" "$TMP/mp4" 25
ffmpeg -loglevel error -y -framerate 25 -i "$TMP/mp4/%05d.png" -c:v libx264 -preset slow -crf 18 -pix_fmt yuv420p \
  -movflags +faststart engram-demo.mp4
echo "wrote docs/demo/engram-demo.mp4"

# The GIF: without the grain (it would turn into noise in 256 colours), at half the frame rate; an ordered dither
# keeps the light leaks from banding and stays still from frame to frame.
node frames.mjs "$CHROME" "file://$PWD/scene.html?frames=1&grain=0&fonts=$fonts" "$TMP/gif" 12.5
ffmpeg -loglevel error -y -framerate 12.5 -i "$TMP/gif/%05d.png" \
  -vf "scale=880:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=192:stats_mode=full[p];[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle" \
  -loop 0 engram-demo.gif
echo "wrote docs/demo/engram-demo.gif"
ls -l engram-demo.mp4 engram-demo.gif
