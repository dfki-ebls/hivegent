# A build check refusing a malformed or catch-all entry of an `IPAddressAllow`
# or `IPAddressDeny` list, since systemd drops a malformed one silently.
{
  lib,
  runCommand,
  ipcalc,
}:
name: addresses:
runCommand name { nativeBuildInputs = [ ipcalc ]; } ''
  for address in ${lib.escapeShellArgs addresses}; do
    ipcalc -c "$address"

    if [ "$(ipcalc -p --format=value "$address")" = 0 ]; then
      echo "$address matches every address" >&2
      exit 1
    fi
  done

  touch $out
''
