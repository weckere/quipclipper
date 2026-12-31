# The quipclipper-web backend, packaged like the CLI: a buildPythonApplication
# with ffmpeg + mkvmerge + yt-dlp wrapped onto PATH. `quipclipper` (the engine)
# is passed in by the flake so both share one Python.
{ lib
, python3Packages
, ffmpeg
, makeFontsConf
, mkvtoolnix-cli
, yt-dlp
, quipclipper
}:

python3Packages.buildPythonApplication {
  pname = "quipclipper-web";
  # The root pyproject.toml is the one version source (web/backend/pyproject.toml
  # is kept equal to it by scripts/release.sh and tests/test_version.py).
  version = (builtins.fromTOML (builtins.readFile ../pyproject.toml)).project.version;
  pyproject = true;

  src = ../web/backend;

  build-system = [ python3Packages.hatchling ];

  dependencies = [
    quipclipper
    python3Packages.fastapi
    python3Packages.uvicorn
    # LAN advertising (`quipclipper-web advertise`, QC_ADVERTISE=1). LGPL-2.1, used as a
    # library; the NixOS module advertises with Avahi instead.
    python3Packages.zeroconf
  ];

  # web/backend/tests/ exercises the API via fastapi's TestClient (httpx). Run
  # them at build time so `nix flake check` (and every rebuild) covers the
  # backend, not just the Linux VM test. quipclipper (the engine) is already on
  # the import path via dependencies; ffmpeg/mkvmerge are wrapped on for the
  # /api/health tool probe (the tests mock out the actual cut calls).
  nativeCheckInputs = [
    python3Packages.pytestCheckHook
    python3Packages.httpx
    ffmpeg
    mkvtoolnix-cli
    yt-dlp
  ];

  makeWrapperArgs = [
    "--prefix" "PATH" ":" (lib.makeBinPath [ ffmpeg mkvtoolnix-cli yt-dlp ])
    # A font for burned-in subtitles, also on a system with none: the system's own fonts,
    # plus DejaVu (makeFontsConf adds it).
    "--set-default" "FONTCONFIG_FILE" "${makeFontsConf { fontDirectories = [ ]; }}"
    # Check for updates (M24): the update steps for a Nix install; the NixOS module sets
    # QC_INSTALL=nixos (and the commit) itself.
    "--set-default" "QC_INSTALL" "nix"
  ];

  meta = {
    description = "Web app for QuipClipper — find and cut clips from a browser";
    homepage = "https://github.com/weckere/quipclipper";
    license = lib.licenses.mit;
    mainProgram = "quipclipper-web";
  };
}
