# The SearXNG settings of the stacks, serving the JSON API the backend reads.
{
  search.formats = [ "json" ];
  # The default Tor engines fail to load without a Tor proxy.
  engines = [
    {
      name = "ahmia";
      inactive = true;
    }
    {
      name = "torch";
      inactive = true;
    }
  ];
}
