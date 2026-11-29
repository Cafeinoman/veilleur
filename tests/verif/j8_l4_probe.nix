# SPDX-License-Identifier: EUPL-1.2
# What the verifier of batch J8-L4 asks of the NixOS module (R07, ENF-04). Read by tests/verif/test_j8_l4_verif.py.
{ root }:
let
  flake = builtins.getFlake "git+file://${root}";
  inherit (flake.inputs.nixpkgs) lib;

  config =
    (lib.nixosSystem {
      system = "x86_64-linux";
      modules = [
        {
          boot.loader.grub.enable = false;
          fileSystems."/" = {
            device = "/dev/vda";
            fsType = "ext4";
          };
          system.stateVersion = "26.05";
        }
        flake.nixosModules.default
        {
          services.veilleur = {
            enable = true;
            publicHost = "watch.example.org";
          };
        }
      ];
    }).config;
  units = config.systemd.services;
  keep = sc: removeAttrs sc [ "ExecStart" "ExecStartPre" "ExecStop" "Type" "RemainAfterExit" "Restart" "RestartSec" "Environment" "EnvironmentFile" "LoadCredential" "ReadWritePaths" "ReadOnlyPaths" "BindReadOnlyPaths" "TimeoutStartSec" "TimeoutStopSec" ];
in
{
  secrets = units.veilleur-ntfy-secrets.serviceConfig // { ExecStart = null; };
  service = keep units.veilleur.serviceConfig;
  round = keep units.veilleur-round.serviceConfig;
}
