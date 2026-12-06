# box: run an AI coding agent in a bubblewrap sandbox. See box.py.
#
#   box                  pi
#   box --claude         claude
#   box --pi --claude    pi, with claude in the box too (state mounted, binary on PATH)
#   box --claude --pi    claude, with pi in the box too
#   box --tmp            pi, in a fresh temporary directory that box deletes on exit
#
# The agents are the pi-coding-agent and claude-code of this package (--local: from
# PATH). box.py holds the plan. completions.py generates the shell completions from
# the FLAGS table, so they cannot drift from the parser.
{ lib
, stdenv
, writeText
, python3
, bubblewrap
, pi-coding-agent
, claude-code
, runtimeShell
}:
let
  script = lib.replaceStrings
    [ "#!/usr/bin/env python3" "@bwrap@" "@bundledPi@" "@bundledClaude@" "@shell@" ]
    [
      "#!${python3.interpreter}"
      (lib.getExe bubblewrap)
      (lib.getExe pi-coding-agent)
      (lib.getExe claude-code)
      "${runtimeShell}"
    ]
    (builtins.readFile ./box.py);
in
stdenv.mkDerivation {
  pname = "box";
  version = "0.12.0";

  src = lib.cleanSource ./.;

  nativeBuildInputs = [ python3 ];
  strictDeps = true;

  installPhase = ''
    runHook preInstall

    install -Dm755 ${writeText "box.py" script} $out/bin/box

    install -Dm644 notes/claude.txt $out/share/box/notes/claude.txt
    install -Dm644 notes/claude-no-home.txt $out/share/box/notes/claude-no-home.txt

    # shell completions: generated from the same option table as the parser
    PYTHONPATH="$PWD" python3 completions.py $out/share

    runHook postInstall
  '';

  meta = {
    description = "Run an AI coding agent in a bubblewrap sandbox";
    mainProgram = "box";
    platforms = lib.platforms.linux;
  };
}
