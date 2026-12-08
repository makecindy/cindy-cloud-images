#!/bin/bash
# Prints the Cindy region this machine was provisioned for: cn or global. Installed into both images as
# /usr/local/lib/cindy-cloud/region and called before Cindy starts.
#
# The deployment writes /etc/cindy-cloud/region (a regular file owned by root:root, mode 0444, containing
# "cn" or "global" and an optional newline) before activation. A missing file means cn, as deployments
# that predate the file are Chinese. Anything else is refused, never replaced by the other region: the
# caller must not start Cindy.
set -euo pipefail
file=/etc/cindy-cloud/region
fail() {
  printf 'cindy-cloud-region: %s; Cindy will not start\n' "$*" >&2
  exit 1
}
[[ ! -L ${file%/*} ]] || fail "${file%/*} must not be a symbolic link"
if [[ ! -e $file && ! -L $file ]]; then
  echo cn
  exit 0
fi
[[ ! -L $file ]] || fail "$file must not be a symbolic link"
[[ -f $file ]] || fail "$file must be a regular file"
[[ -n $(find "$file" -maxdepth 0 -user 0 -group 0 -perm 0444) ]] ||
  fail "$file must be owned by root:root with mode 0444"
# Keep trailing newlines: only one is allowed. The shell drops NUL bytes, so the length must match too.
export LC_ALL=C
content=$(head -c 16 -- "$file" && printf .)
content=${content%.}
[[ ${#content} -eq $(($(wc -c <"$file"))) ]] || fail "$file must contain cn or global"
case $content in
  cn | $'cn\n') echo cn ;;
  global | $'global\n') echo global ;;
  *) fail "$file must contain cn or global" ;;
esac
