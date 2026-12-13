# The CIDR ranges that are no public unicast addresses, from the IANA
# special-purpose registries, which a service reaching the internet must never
# connect to: private, shared, link-local, documentation, benchmarking,
# reserved, and the IPv6 prefixes embedding IPv4 addresses.
# Loopback lies in `::/8` and `127.0.0.0/8` is left out, since a unit reaches
# it as `loopback` and Smokescreen refuses it itself.
[
  "0.0.0.0/8"
  "10.0.0.0/8"
  "100.64.0.0/10"
  "169.254.0.0/16"
  "172.16.0.0/12"
  "192.0.0.0/24"
  "192.0.2.0/24"
  "192.88.99.0/24"
  "192.168.0.0/16"
  "198.18.0.0/15"
  "198.51.100.0/24"
  "203.0.113.0/24"
  "240.0.0.0/4"
  "::/8"
  "64:ff9b::/96"
  "64:ff9b:1::/48"
  "100::/64"
  "2001::/23"
  "2001:db8::/32"
  "2002::/16"
  "3fff::/20"
  "5f00::/16"
  "fc00::/7"
  "fe80::/10"
  "fec0::/10"
]
