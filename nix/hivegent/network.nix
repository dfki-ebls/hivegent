# Outbound policy for the stack. The deployment targets enforce the resulting
# service dependencies with private Compose networks or systemd IP filters.
{
  lib,
  config,
  target,
  ...
}:
let
  inherit (lib) mkOption types;
  inherit (config) network services;
  inherit (network) operator web;
  inherit (services) backend egress platform;
  compose = target == "compose";
  systemd = target == "systemd";

  operatorEnabled = compose && operator.external != [ ];
  fetchEnabled = network.fetch.hosts != [ ];
  chatEnabled = config.bridge.enable && network.bridge.hosts != [ ];
  webAddresses = lib.optional web.enable egress.host;
  fetchAddresses = lib.optional fetchEnabled platform.host;
  chatAddresses = lib.optional chatEnabled services.chat-proxy.host;
  webDenied = lib.uniqueStrings (web.denyHosts ++ lib.optionals compose operator.external);

  # A Smokescreen wildcard covers subdomains but excludes the domain itself.
  domainGlobs = lib.concatMap (host: [ host ] ++ lib.optional (!lib.hasInfix ":" host) "*.${host}");

  # The backend validates exact operator hosts, Smokescreen the rest.
  hostname = types.strMatching "[a-z0-9.-]+";
  hostGlob = types.strMatching "[a-z0-9*.-]+";

  listOption =
    type: description:
    mkOption {
      type = types.listOf type;
      default = [ ];
      inherit description;
    };

  port =
    default:
    mkOption {
      type = types.port;
      inherit default;
      description = "Port of the proxy.";
    };

  # A Smokescreen service `name` that `client` sends its traffic through.
  proxy =
    {
      name,
      client,
      description,
      port,
      smokescreen,
    }:
    {
      services.${name} = {
        imports = [ ./smokescreen.nix ];
        inherit description port;
        smokescreen = smokescreen // {
          package = network.smokescreen;
        };
      };
      services.${client}.dependsOn.${name} = { };
    };

  viaProxy = service: direct: {
    HTTP_PROXY = service.url;
    HTTPS_PROXY = service.url;
    NO_PROXY = lib.concatStringsSep "," direct;
    NODE_USE_ENV_PROXY = "1";
  };

  serviceHosts = name: [ services.${name}.host ] ++ (services.${name}.container.aliases or [ ]);
  internalHosts = lib.uniqueStrings (map lib.toLower (lib.concatMap serviceHosts operator.internal));
  bridgeHosts =
    lib.concatMap serviceHosts (lib.remove "chat-proxy" (lib.attrNames services.bridge.dependsOn))
    ++ lib.optionals systemd network.bridge.directHosts;

  proxySettings = {
    egress_proxy_url = if web.enable then egress.url else null;
    web_urls =
      if web.enable then
        {
          allow_hosts = web.allowHosts;
        }
        // lib.optionalAttrs (webDenied != [ ]) { deny_hosts = webDenied; }
      else
        null;
    operator_proxy_url = if operatorEnabled then services.operator.url else null;
    operator_direct_hosts = if compose then internalHosts else null;
    operator_proxy_hosts = if compose then operator.external else null;
  };

in
{
  _class = "deployStack";

  options.network = {
    smokescreen = mkOption {
      type = types.package;
      description = "Smokescreen package shared by the outbound proxies.";
    };

    operator =
      lib.optionalAttrs systemd {
        allowedAddresses = listOption types.str ''
          IP addresses and CIDRs the backend reaches directly besides loopback
          and its web proxy.
        '';
        hostResolver = mkOption {
          type = types.bool;
          default = true;
          description = "Whether the backend resolves names beyond /etc/hosts.";
        };
      }
      // lib.optionalAttrs compose {
        internal = listOption types.str "Compose service names the backend reaches on private networks.";
        external = listOption hostname ''
          Exact external hostnames reached through the operator proxy, including
          any hosts named by discovery documents. An empty list omits the proxy.
        '';
        privateRanges = listOption types.str ''
          Private IPv4 and unique local IPv6 addresses and CIDRs permitted for all external operator hosts.
        '';
        port = port 4750;
        directDatabases = mkOption {
          type = types.bool;
          default = false;
          description = ''
            Give the backend an outbound bridge for external SQL databases.
            This grants unrestricted network access. Only enable it with
            independent firewall rules limiting access to the database.
          '';
        };
      };

    web = {
      enable = mkOption {
        type = types.bool;
        readOnly = true;
        default = web.allowHosts != [ ] && !(lib.elem "*" web.denyHosts);
        defaultText = lib.literalMD "Whether the web policy permits outbound requests.";
      };
      allowHosts = listOption types.str ''
        Hosts and subdomains web_fetch can open. Use * for public sites.
        An empty list disables web_fetch and its proxy.
      '';
      denyHosts = listOption types.str "Hosts and subdomains web_fetch never opens, even if allowed above.";
      port = port 4750;
    };

    fetch = {
      hosts = mkOption {
        type = types.listOf hostGlob;
        default =
          domainGlobs [
            "huggingface.co"
            "hf.co"
          ]
          ++ [ "openaipublic.blob.core.windows.net" ];
        description = ''
          Download hosts. Use *.example.org for subdomains of example.org.
          An empty list disables the download proxy.
        '';
      };
      port = port 4751;
    };

    bridge = {
      hosts = mkOption {
        type = types.listOf hostname;
        default = lib.optionals (config.bridge.settings.adapters.teams or false) [
          "login.botframework.com"
          "login.microsoftonline.com"
          "graph.microsoft.com"
          "smba.trafficmanager.net"
        ];
        defaultText = lib.literalMD "The public Teams endpoints when the Teams adapter is enabled.";
        description = "Exact chat proxy hosts. Include any external OIDC discovery and token hosts.";
      };
      port = port 4752;
    }
    // lib.optionalAttrs systemd {
      directHosts = listOption hostname "Additional hosts the bridge reaches directly, such as a private issuer.";
      allowedAddresses = listOption types.str "IP addresses and CIDRs the bridge may reach directly.";
    };
  };

  config = lib.mkMerge [
    {
      settings.security = lib.filterAttrs (_: value: value != null) proxySettings;
      services.fetch.environment = lib.mkIf fetchEnabled (viaProxy platform [ ]);
      services.bridge = lib.mkIf chatEnabled {
        environment = viaProxy services.chat-proxy bridgeHosts;
      };
    }

    (lib.mkIf web.enable (proxy {
      name = "egress";
      client = "backend";
      description = "Hivegent web proxy";
      inherit (web) port;
      smokescreen = {
        open = lib.elem "*" web.allowHosts;
        allowHosts = domainGlobs (lib.remove "*" web.allowHosts);
        denyHosts = domainGlobs webDenied;
      };
    }))

    (lib.mkIf fetchEnabled (proxy {
      name = "platform";
      client = "fetch";
      description = "Hivegent download proxy";
      inherit (network.fetch) port;
      smokescreen.allowHosts = network.fetch.hosts;
    }))

    (lib.mkIf chatEnabled (proxy {
      name = "chat-proxy";
      client = "bridge";
      description = "Hivegent chat proxy";
      inherit (network.bridge) port;
      smokescreen.allowHosts = network.bridge.hosts;
    }))

    (lib.mkIf operatorEnabled (proxy {
      name = "operator";
      client = "backend";
      description = "Hivegent operator proxy";
      inherit (operator) port;
      smokescreen = {
        allowHosts = operator.external;
        allowRanges = operator.privateRanges;
      };
    }))

    (lib.optionalAttrs compose {
      services.backend = {
        dependsOn = lib.genAttrs operator.internal (_: { });
        internet = operator.directDatabases;
      };
    })

    (lib.optionalAttrs systemd {
      services = {
        backend = {
          loopback = false;
          inherit (operator) hostResolver;
          allowedAddresses = [ backend.host ] ++ webAddresses ++ operator.allowedAddresses;
          deniedAddresses = fetchAddresses ++ chatAddresses;
        };

        fetch = {
          loopback = false;
          hostResolver = false;
          allowedAddresses = fetchAddresses;
        };
        platform = lib.mkIf fetchEnabled { bind = "127.0.0.2"; };

        bridge = lib.mkIf config.bridge.enable {
          loopback = false;
          allowedAddresses = lib.unique (
            [
              services.bridge.host
              backend.host
            ]
            ++ chatAddresses
            ++ network.bridge.allowedAddresses
          );
          deniedAddresses = fetchAddresses ++ webAddresses;
        };
        chat-proxy = lib.mkIf chatEnabled { bind = "127.0.0.3"; };

        egress = lib.mkIf web.enable {
          bind = "127.0.0.4";
          deniedAddresses = operator.allowedAddresses;
        };
      };
    })
  ];
}
