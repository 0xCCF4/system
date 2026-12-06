{ config, lib, ... }:
with lib;
# Containers read their agenix secrets (bind mounted from /run/agenix) when they start. A
# rotated secret keeps its path, so a deploy wouldn't restart the container and it would go
# on with the old value.
#
# Restart a container when the rekeyed copy of one of its secrets changes:
# `age.secrets.<name>.file` is a new store path after every rotation or rekey.
let
  rekeyedFileByPath = listToAttrs (map
    (secret: nameValuePair secret.path secret.file)
    (attrValues (config.age.secrets or { })));
in
{
  config.systemd.services = mapAttrs'
    (name: container: nameValuePair "container@${name}" {
      restartTriggers = concatMap
        (mount:
          let
            # only a lookup key: store paths (e.g. config files) can't be attribute names
            key = if mount.hostPath == null then "" else builtins.unsafeDiscardStringContext mount.hostPath;
          in
          optional (rekeyedFileByPath ? ${key}) rekeyedFileByPath.${key})
        (attrValues container.bindMounts);
    })
    config.containers;
}
