{ flake, ... }:
{
  lib,
  config,
  pkgs,
  ...
}:
let
  inherit (lib)
    mkEnableOption
    mkOption
    types
    mkIf
    ;
  cfg = config.services.helper-tools.backup;
  helper-tools = "${flake.packages.${pkgs.stdenv.hostPlatform.system}.default}/bin/helper-tools";
in
{
  options.services.helper-tools.backup = {
    enable = mkEnableOption "Enable backup";
    interval = mkOption {
      type = types.str;
      description = "Run backup services at this interval.";
    };
    settings = {
      command = mkOption {
        type = with types; listOf str;
        description = "Wrapped backup command to run (should be absolute path)";
      };
      services = mkOption {
        type = with types; listOf str;
        default = [ ];
        description = "A list of systemd services to be stopped for snapshotting.";
      };
      zpool = {
        name = mkOption {
          type = types.str;
          description = "The zpool that contains all the datasets to be backed up.";
        };
        directory = mkOption {
          type = types.str;
          default = "/.backup";
          description = "The directory that snapshots will be mounted into for backup.";
        };
        datasets = mkOption {
          type = with types; nonEmptyListOf str;
          description = "A list of zfs datasets that will be backed up.";
        };
      };
      retain = {
        datasets = mkOption {
          type = with types; listOf str;
          default = [ ];
          example = [ "zroot/nixos" ];
          description = "Datasets, including their pool, to keep daily and weekly local snapshots of.";
        };
        daily = mkOption {
          type = types.ints.positive;
          default = 7;
          description = "The number of daily snapshots to keep.";
        };
        weekly = mkOption {
          type = types.ints.positive;
          default = 4;
          description = "The number of weekly snapshots to keep.";
        };
      };
    };
  };

  config = mkIf cfg.enable {
    systemd = {
      tmpfiles.rules = [ "d ${cfg.settings.zpool.directory}" ];
      services = {
        backup = {
          description = "Snapshot disks and backup";
          restartIfChanged = false;
          after = [
            "network-online.target"
            "zfs.target"
          ];
          requires = [
            "network-online.target"
            "zfs.target"
          ];
          path = with pkgs; [
            zfs
            util-linux
          ];
          environment = {
            PYTHONUNBUFFERED = "1"; # otherwise stdout is delayed
            HELPER_TOOLS_BACKUP = "${builtins.toJSON cfg.settings}";
          };
          serviceConfig = {
            Type = "oneshot";
            ExecStart = "${helper-tools} backup";
          };
        };
      };
      timers.backup = {
        enable = true;
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnCalendar = cfg.interval;
          Persistent = true;
        };
      };
    };
  };
}
