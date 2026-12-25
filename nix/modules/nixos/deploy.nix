{ flake, ... }:
{
  lib,
  config,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types mkIf;
  cfg = config.services.helper-tools.deploy;
  bin = "${flake.packages.${pkgs.stdenv.hostPlatform.system}.default}/bin";
  # each subcommand reads its own settings, next to the shared connection
  environment = settings: {
    PYTHONUNBUFFERED = "1"; # otherwise stdout is delayed
    HELPER_TOOLS_DEPLOY = builtins.toJSON (
      {
        inherit (cfg.settings) nats_url seed_file;
      }
      // settings
    );
  };
  trigger = "/run/deploy-watch/trigger";

  # stream and subject names of the buckets, as publish creates them
  buckets = [
    "deploy"
    "deploy-status"
    "deploy-lock"
    "deploy-pause"
  ];
  # each host reads and watches only its own manifest and pauses, and writes only its own status and lock group
  hostUser = name: host: {
    nkey = host.publicKey;
    permissions = {
      publish = [
        "$JS.API.STREAM.INFO.KV_deploy"
        "$JS.API.DIRECT.GET.KV_deploy.$KV.deploy.${name}"
        "$JS.API.STREAM.INFO.KV_deploy-status"
        "$KV.deploy-status.${name}"
        "$JS.API.STREAM.INFO.KV_deploy-pause"
        "$JS.API.DIRECT.GET.KV_deploy-pause.$KV.deploy-pause.${name}"
        "$JS.API.DIRECT.GET.KV_deploy-pause.$KV.deploy-pause.all"
      ]
      ++ lib.optionals (host.lockGroup != null) [
        "$JS.API.STREAM.INFO.KV_deploy-lock"
        "$JS.API.DIRECT.GET.KV_deploy-lock.$KV.deploy-lock.${host.lockGroup}"
        "$KV.deploy-lock.${host.lockGroup}"
      ];
      subscribe = [
        "_INBOX.>"
        "$KV.deploy.${name}"
        "$KV.deploy-pause.${name}"
        "$KV.deploy-pause.all"
      ];
    };
  };
  # reads whole buckets through watches, which are ordered consumers
  readBucket = bucket: [
    "$JS.API.STREAM.INFO.KV_${bucket}"
    "$JS.API.DIRECT.GET.KV_${bucket}.>"
    "$JS.API.CONSUMER.CREATE.KV_${bucket}"
    "$JS.API.CONSUMER.CREATE.KV_${bucket}.>"
    "$JS.API.CONSUMER.INFO.KV_${bucket}.*"
    "$JS.API.CONSUMER.DELETE.KV_${bucket}.*"
    "$JS.FC.KV_${bucket}.>"
  ];
  # sees status, pauses hosts and frees locks, but can't change what they run
  operatorUser = key: {
    nkey = key;
    permissions = {
      publish =
        readBucket "deploy-status"
        ++ readBucket "deploy-pause"
        ++ readBucket "deploy-lock"
        ++ [
          "$KV.deploy-pause.>"
          "$KV.deploy-lock.>"
        ];
      subscribe = [ "_INBOX.>" ];
    };
  };
  publisherUser = {
    nkey = cfg.server.publisherKey;
    permissions = {
      publish = [
        "$KV.deploy.>"
        "$JS.API.DIRECT.GET.KV_deploy-status.>"
        # to remove the TTL that lock buckets used to be created with
        "$JS.API.STREAM.UPDATE.KV_deploy-lock"
      ]
      ++ lib.concatMap (bucket: [
        "$JS.API.STREAM.CREATE.KV_${bucket}"
        "$JS.API.STREAM.INFO.KV_${bucket}"
      ]) buckets;
      subscribe = [ "_INBOX.>" ];
    };
  };
in
{
  options.services.helper-tools.deploy = {
    enable = lib.mkEnableOption "upgrades to the signed deploy manifests published in NATS";
    settings = {
      nats_url = mkOption {
        type = types.str;
        example = "nats://nats:4222";
        description = "NATS server holding the deploy buckets.";
      };
      seed_file = mkOption {
        type = types.str;
        description = "File with this host's nkey seed.";
      };
      host = mkOption {
        type = types.str;
        default = config.networking.hostName;
        description = "Host whose manifest to apply.";
      };
      signers_file = mkOption {
        type = types.path;
        description = "ssh-keygen allowed_signers file; manifests must be signed by principal `deploy` in namespace `nixos-deploy`.";
      };
      reboot_window = {
        start = mkOption {
          type = types.str;
          default = "04:00";
          description = "Earliest time (HH:MM) to reboot for a kernel change.";
        };
        end = mkOption {
          type = types.str;
          default = "08:00";
          description = "Latest time (HH:MM) to reboot for a kernel change.";
        };
      };
      health_command = mkOption {
        type = types.nullOr (types.listOf types.str);
        default = null;
        description = "Command that succeeds while the host is healthy, checked with its failed units after each switch; the host switches back if either stays unhealthy.";
      };
      lock = mkOption {
        type = types.nullOr (
          types.submodule {
            options = {
              group = mkOption {
                type = types.str;
                example = "k3s";
                description = "Hosts sharing a group switch and reboot one at a time.";
              };
              ready_command = mkOption {
                type = types.nullOr (types.listOf types.str);
                default = null;
                description = "Command that succeeds once the host is healthy, retried before the lock is released.";
              };
            };
          }
        );
        default = null;
        description = "Lock to hold while switching or rebooting.";
      };
    };

    server = {
      enable = lib.mkEnableOption "a NATS server with the deploy buckets' authorization";
      publisherKey = mkOption {
        type = types.str;
        description = "Public nkey that `helper-tools deploy publish` connects with.";
      };
      hosts = mkOption {
        type = types.attrsOf (
          types.submodule {
            options = {
              publicKey = mkOption {
                type = types.str;
                description = "Public nkey the host's agent connects with.";
              };
              lockGroup = mkOption {
                type = types.nullOr types.str;
                default = null;
                description = "Lock group the host may take.";
              };
            };
          }
        );
        default = { };
        description = "Hosts whose agents may connect, by host name.";
      };
      operatorKeys = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "Public nkeys that may read status, and pause and resume hosts.";
      };
    };
  };

  config = lib.mkMerge [
    (mkIf cfg.enable {
      systemd = {
        services = {
          deploy = {
            description = "Upgrade to the latest signed deploy manifest";
            # this unit runs switch-to-configuration, so restarting or stopping it
            # during a switch would kill the switch
            restartIfChanged = false;
            unitConfig.X-StopOnRemoval = false;
            wants = [ "network-online.target" ];
            after = [ "network-online.target" ];
            environment = environment {
              apply = {
                inherit (cfg.settings)
                  host
                  signers_file
                  reboot_window
                  lock
                  health_command
                  ;
              };
            };
            path = [
              pkgs.dix
              pkgs.openssh
              config.nix.package
              config.systemd.package
            ];
            serviceConfig = {
              Type = "oneshot";
              ExecStart = "${bin}/helper-tools deploy apply";
              StateDirectory = "deploy";
              # oneshot units otherwise never time out; this leaves room to wait for the lock
              TimeoutStartSec = "2h";
            };
            # the watcher starts it right away; this catches missed manifests and staged kernel changes
            startAt = "hourly";
          };
          deploy-watch = {
            description = "Signal deploy when a new deploy manifest is published";
            wantedBy = [ "multi-user.target" ];
            wants = [ "network-online.target" ];
            after = [ "network-online.target" ];
            environment = environment {
              seed_file = "/run/credentials/deploy-watch.service/seed";
              watch = {
                inherit (cfg.settings) host;
                trigger_file = trigger;
              };
            };
            serviceConfig = {
              ExecStart = "${bin}/helper-tools-deploy-watch";
              DynamicUser = true;
              RuntimeDirectory = "deploy-watch";
              LoadCredential = "seed:${cfg.settings.seed_file}";
              Restart = "always";
              RestartSec = "30s";
            };
          };
        };
        # the watcher can't start units itself, so it writes this file instead
        paths.deploy-trigger = {
          description = "Start deploy when the watcher signals a change";
          wantedBy = [ "paths.target" ];
          pathConfig = {
            PathChanged = trigger;
            Unit = "deploy.service";
          };
        };
        timers.deploy.timerConfig = {
          RandomizedDelaySec = "5m";
          # run at next boot if the host was off at the scheduled time
          Persistent = true;
        };
      };
    })
    (mkIf cfg.server.enable {
      services.nats = {
        enable = true;
        jetstream = true;
        settings.authorization.users = [
          publisherUser
        ]
        ++ lib.mapAttrsToList hostUser cfg.server.hosts
        ++ map operatorUser cfg.server.operatorKeys;
      };
    })
  ];
}
