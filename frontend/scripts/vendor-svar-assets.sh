#!/usr/bin/env bash
# Vendor SVAR's runtime CDN assets (icon font + file-type icons) so the UI loads nothing from
# third parties (strict CSP: font-src/img-src 'self'). Re-run when upgrading @svar-ui/*.
# Names = the `fe` table in @svar-ui/react-filemanager dist (icons resolved by type/extension).
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=public/vendor/svar
CDN=https://cdn.svar.dev
mkdir -p $OUT/fonts $OUT/icons/big $OUT/icons/small
curl -fsS $CDN/fonts/wxi/wx-icons.css -o $OUT/fonts/wx-icons.css
for f in wx-icons.woff wx-icons.woff2; do curl -fsS "$CDN/fonts/wxi/$f" -o "$OUT/fonts/$f"; done
NAMES="7z rar zip css html js php md xml sql aif mid mp3 waw wma doc docx txt avi mov mp4 mpeg mpg pdf xls xlsx gif jpg jpeg png psd tiff svg folder file multiple search none"
for size in big small; do for n in $NAMES; do
  # multiple/search/none exist only in "big" (preview-pane states)
  if [ "$size" = small ] && [[ " multiple search none " == *" $n "* ]]; then continue; fi
  curl -fsS "$CDN/icons/filemanager/vivid/$size/$n.svg" -o "$OUT/icons/$size/$n.svg"
done; done
echo "vendored $(ls $OUT/icons/big | wc -l) icons x2 + font"
