# The non-public addresses a host can actually route to, as systemd
# `IPAddressDeny` entries of a unit that needs the public internet alone:
# link-local (with cloud metadata), RFC 1918, shared CGNAT, and unique local.
# Loopback stays per unit, and the other reserved blocks route nowhere.
[
  "link-local"
  "10.0.0.0/8"
  "100.64.0.0/10"
  "172.16.0.0/12"
  "192.168.0.0/16"
  "fc00::/7"
]
