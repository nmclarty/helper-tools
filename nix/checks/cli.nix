# building the package never imports it
{ pkgs, perSystem, ... }:
pkgs.runCommand "cli" { nativeBuildInputs = [ perSystem.self.default ]; } ''
  helper-tools --help > /dev/null
  helper-tools deploy --help > /dev/null
  command -v helper-tools-deploy-watch > /dev/null
  touch $out
''
