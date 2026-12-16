{
  description = "zotero-watcher — watch a BibTeX file and import new entries into Zotero via the local API";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-26.11";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems =
        f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAllSystems (
        pkgs:
        rec {
          zotero-watcher = pkgs.stdenvNoCC.mkDerivation {
            pname = "zotero-watcher";
            version = "0.1.0";
            src = self;

            dontConfigure = true;
            dontBuild = true;

            installPhase = ''
              runHook preInstall
              install -Dm755 zotero-watcher $out/bin/zotero-watcher
              substituteInPlace $out/bin/zotero-watcher \
                --replace-fail '#!/usr/bin/env python3' '#!${pkgs.python3}/bin/python3'
              runHook postInstall
            '';

            meta = {
              description = "Watch a BibTeX file and import new entries into Zotero via its local API";
              mainProgram = "zotero-watcher";
              platforms = nixpkgs.lib.platforms.linux;
            };
          };
          default = zotero-watcher;
        }
      );

      apps = forAllSystems (pkgs: {
        default = {
          type = "app";
          program = "${self.packages.${pkgs.stdenv.hostPlatform.system}.zotero-watcher}/bin/zotero-watcher";
        };
      });
    };
}
