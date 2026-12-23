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
  cfg = config.services.helper-tools.secret;
  helper-tools = "${flake.packages.${pkgs.stdenv.hostPlatform.system}.default}/bin/helper-tools";
in
{
  options.services.helper-tools.secret = {
    enable = mkEnableOption "Enable secret";
    settings = {
      file = mkOption {
        type = types.str;
        description = "Path to the source secrets file.";
      };
    };
  };

  config = mkIf cfg.enable {
    systemd.services.helper-tools-secret = {
      description = "Load secrets into Podman";
      wantedBy = [ "multi-user.target" ];
      # sops-nix installs secrets from this unit when it uses systemd activation
      after = [ "sops-install-secrets.service" ];
      path = [ pkgs.podman ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${helper-tools} secret --file ${cfg.settings.file}";
      };
    };
  };
}
