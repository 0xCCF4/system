# Flake checks test if the caddy config is as expected
{ self
, lib
, ...
}:
with lib;
let
  hostConfig = self.nixosConfigurations.lux.config;
  caddyCfg = hostConfig.mine.services.caddyProxy;

  # the container's rendered Caddyfile (a path in the store, ending in /Caddyfile)
  caddyfile = hostConfig.containers.caddy.config.environment.etc."caddy/caddy_config".source;

  # the two addresses the caddy container listens on
  publicAddress = hostConfig.containers.caddy.localAddress6;
  ulaAddress = hostConfig.mine.guestUla.addresses.caddy or null;

  # where the module publishes the client-auth trust pool inside the container
  caFiles = map (file: "/etc/caddy/pki/${baseNameOf (toString file)}") caddyCfg.clientCaFiles;

  routeNames = attrNames caddyCfg.routes;

  # the hostnames a route is served on: its public domain plus one name per
  # enabled WireGuard network, derived exactly like the module does
  publicHostnames = routeName:
    let
      route = caddyCfg.routes.${routeName};
    in
    optional (route.public.enable && route.public.domain != null) route.public.domain;

  wgHostnames = routeName:
    let
      route = caddyCfg.routes.${routeName};
    in
    map
      (network:
        let
          netCfg = route.wireguardNetworks.${network};
        in
        if netCfg.hostname != null
        then netCfg.hostname
        else "${routeName}${hostConfig.noxa.wireguard.interfaces.${network}.dns.domain}")
      (attrNames (filterAttrs (_: netCfg: netCfg.enable) route.wireguardNetworks));

  routeHostnames = routeName: publicHostnames routeName ++ wgHostnames routeName;

  # a hostname is served on the public address, the WireGuard ULA, or both
  allPublicDomains = flatten (map publicHostnames routeNames);
  allWgHostnames = flatten (map wgHostnames routeNames);
  listenerClasses = hostname:
    optional (elem hostname allPublicDomains) "public"
    ++ optional (elem hostname allWgHostnames) "ula";

  # the client-auth state of a route on one listener class, as in vhostsFor
  clientAuthOn = route: listenerClass:
    let
      cc = route.clientCert;
    in
    if !cc.enable || !(cc.listeners == "both" || cc.listeners == listenerClass)
    then null
    else {
      mode = if cc.onlyPaths == [ ] && !cc.optional then "require_and_verify" else "verify_if_given";
    };

  # One entry per hostname the module serves on that listener: the mode it must
  # ask for the certificate with (null: it must not ask at all), and whether it
  # must delete the inbound fingerprint headers and forward the fingerprint.
  vhostsOn = listenerClass:
    flatten (map
      (routeName:
        let
          route = caddyCfg.routes.${routeName};
          auth = clientAuthOn route listenerClass;
        in
        map
          (hostname: {
            inherit hostname;
            route = routeName;
            enabled = route.clientCert.enable;
            mode = if auth == null then null else auth.mode;
            forward = auth != null && route.clientCert.forward;
          })
          (filter (hostname: elem listenerClass (listenerClasses hostname)) (routeHostnames routeName)))
      routeNames);

  expectations = {
    inherit caFiles;
    listeners =
      optional (publicAddress != null) {
        class = "public";
        listen = "[${publicAddress}]:443";
        vhosts = vhostsOn "public";
      }
      ++ optional (ulaAddress != null) {
        class = "ula";
        listen = "[${ulaAddress}]:443";
        vhosts = vhostsOn "ula";
      };
  };
in
{
  perSystem = { pkgs, ... }: {
    checks.caddy-client-cert-vhosts =
      pkgs.runCommandLocal "caddy-client-cert-vhosts"
        {
          nativeBuildInputs = [
            pkgs.caddy
            pkgs.python3
          ];
          expectations = builtins.toJSON expectations;
        }
        ''
          mkdir -p $out
          cp ${caddyfile} Caddyfile
          caddy adapt --config Caddyfile --adapter caddyfile > adapted.json
          cat > check.py <<'PY'
          import json
          import os

          adapted = json.load(open("adapted.json"))
          expected = json.loads(os.environ["expectations"])

          problems = []


          def problem(message):
              problems.append(message)


          def listens(server):
              return server.get("listen") or []


          def policies(server):
              return server.get("tls_connection_policies") or []


          def sni_of(policy):
              return (policy.get("match") or {}).get("sni")


          servers = adapted["apps"]["http"]["servers"]

          by_listen = {}
          for listener in expected["listeners"]:
              by_listen[listener["listen"]] = listener


          def server_on(listen):
              return [s for s in servers.values() if listen in listens(s)]


          def where(server, name):
              found = listens(server)
              if len(found) == 1 and found[0] in by_listen:
                  return "the " + by_listen[found[0]]["class"] + " listener (" + found[0] + ")"
              return "server " + name + " (" + ", ".join(found) + ")"


          def vhosts_on(listen):
              if listen not in by_listen:
                  return {}
              want = {}
              for entry in by_listen[listen]["vhosts"]:
                  known = want.get(entry["hostname"])
                  if known is not None and known != entry:
                      problem(
                          "route " + entry["route"] + ": hostname " + entry["hostname"]
                          + " on " + where_of(listen) + " is derived twice with different"
                          + " client-certificate states (" + str(known) + " and " + str(entry) + ")"
                      )
                  want[entry["hostname"]] = entry
              return want


          def where_of(listen):
              return "the " + by_listen[listen]["class"] + " listener (" + listen + ")"


          # 1 + 2: the connection policies with client authentication on the
          # public and on the ULA listener, per hostname and mode.
          accounted = set()

          for listen in by_listen:
              klass = by_listen[listen]["class"]
              heading = where_of(listen)
              found = server_on(listen)
              if len(found) != 1:
                  problem(heading + ": expected exactly one Caddy server listening there, found "
                          + str(len(found)))
                  continue
              want = vhosts_on(listen)
              for policy in policies(found[0]):
                  auth = policy.get("client_authentication")
                  if auth is None:
                      continue
                  sni = sni_of(policy)
                  if not sni:
                      problem(heading + ": a connection policy without an SNI matcher carries"
                              + " client_authentication; client auth must stay scoped to the vhosts"
                              + " that declare clientCert: "
                              + ", ".join(sorted(h for h, e in want.items() if e["mode"])))
                      continue
                  for hostname in sni:
                      entry = want.get(hostname)
                      if entry is None:
                          problem(heading + ": the connection policy for " + hostname
                                  + " carries client_authentication, but no route declares"
                                  + " clientCert.enable for that hostname on the " + klass
                                  + " listener")
                          continue
                      accounted.add((listen, hostname))
                      if entry["mode"] is None:
                          reason = (
                              "clientCert.listeners excludes that listener"
                              if entry["enabled"]
                              else "the route does not declare clientCert.enable"
                          )
                          problem("route " + entry["route"] + ": hostname " + hostname + " on "
                                  + heading + " must not ask for a client certificate"
                                  + " (" + reason + "), but its connection policy carries"
                                  + " client_authentication")
                          continue
                      if auth.get("mode") != entry["mode"]:
                          problem("route " + entry["route"] + ": expected client_auth mode "
                                  + entry["mode"] + " on " + heading + " for hostname "
                                  + hostname + ", got " + str(auth.get("mode")))
                      # 3: every such policy trusts the module's trust pool
                      pem = (auth.get("ca") or {}).get("pem_files")
                      if pem != expected["caFiles"]:
                          problem("route " + entry["route"] + ": the client_auth trust pool for"
                                  + " hostname " + hostname + " on " + heading + " must be "
                                  + str(expected["caFiles"]) + ", got " + str(pem))
              for hostname in sorted(want):
                  entry = want[hostname]
                  if entry["mode"] and (listen, hostname) not in accounted:
                      problem("route " + entry["route"] + ": expected " + heading + " to ask for"
                              + " a TLS client certificate (mode " + entry["mode"] + ") on hostname "
                              + hostname + ", but no connection policy carries"
                              + " client_authentication for it")

          # 4: no other server asks for a client certificate
          for name in servers:
              server = servers[name]
              if any(listen in by_listen for listen in listens(server)):
                  continue
              for policy in policies(server):
                  if policy.get("client_authentication") is not None:
                      problem(where(server, name) + ": carries client_authentication, but only the"
                              + " listeners that declare clientCert may ask for a client certificate: "
                              + ", ".join(by_listen[listen]["class"] + " " + listen for listen in by_listen))

          # 4 + 5: the fingerprint headers, per block
          delete_headers = ["X-Client-Cert-Fp", "X_Client_Cert_Fp"]
          set_header = "X-Client-Cert-Fp"
          # empty without a certificate, caddy's fingerprint alone is the SHA-256 of nothing then
          fingerprint_map = {
              "source": "{http.request.tls.client.serial}:{http.request.tls.client.fingerprint}",
              "destinations": ["{client_cert_fp}"],
              "mappings": [{"input_regexp": "^[0-9]+:([0-9a-f]{64})$", "outputs": ["$" + "{1}"]}],
              "defaults": [""],
          }


          def collect(node, acc):
              if isinstance(node, dict):
                  handler = node.get("handler")
                  if handler == "headers":
                      for header in (node.get("request") or {}).get("delete") or []:
                          acc["delete"].add(header)
                  elif handler == "map":
                      acc["map"].append({k: node.get(k) for k in ("source", "destinations", "mappings", "defaults")})
                  elif handler == "reverse_proxy":
                      request = (node.get("headers") or {}).get("request") or {}
                      for header, values in (request.get("set") or {}).items():
                          acc["set"].setdefault(header, []).extend(values)
                  for value in node.values():
                      collect(value, acc)
              elif isinstance(node, list):
                  for value in node:
                      collect(value, acc)


          for name in servers:
              server = servers[name]
              heading = where(server, name)
              found = listens(server)
              listen = found[0] if len(found) == 1 and found[0] in by_listen else None
              want = vhosts_on(listen) if listen else {}
              for block in server.get("routes") or []:
                  hosts = []
                  for matcher in block.get("match") or []:
                      hosts.extend(matcher.get("host") or [])
                  hostname = hosts[0] if len(hosts) == 1 else None
                  entry = want.get(hostname) if hostname else None
                  acc = {"delete": set(), "set": {}, "map": []}
                  collect(block.get("handle") or [], acc)
                  deleted = [header for header in delete_headers if header in acc["delete"]]
                  forwarded = set_header in acc["set"]
                  label = hostname or (str(hosts) if hosts else "a block without a host matcher")
                  if entry is not None and entry["forward"]:
                      for header in delete_headers:
                          if header not in acc["delete"]:
                              problem("route " + entry["route"] + ": " + heading + " block for "
                                      + label + " must delete the inbound " + header + " header"
                                      + " (clientCert.forward), but does not")
                      if not forwarded:
                          problem("route " + entry["route"] + ": " + heading + " block for "
                                  + label + " must set header_up " + set_header + " on its"
                                  + " reverse proxy (clientCert.forward), but no reverse_proxy"
                                  + " handler sets it")
                      elif acc["set"][set_header] != ["{client_cert_fp}"] or acc["map"] != [fingerprint_map]:
                          problem("route " + entry["route"] + ": " + heading + " block for "
                                  + label + " must set header_up " + set_header + " to"
                                  + " {client_cert_fp}, mapped from the certificate serial, got "
                                  + str(acc["set"][set_header]) + " " + str(acc["map"]))
                  elif deleted or forwarded:
                      owner = ("route " + entry["route"] + ": ") if entry else ""
                      problem(owner + heading + " block for " + label + " must not touch the"
                              + " client-certificate fingerprint headers: it "
                              + ", ".join(
                                  (["deletes " + header for header in deleted] if deleted else [])
                                  + (["sets header_up " + set_header + " on its reverse proxy"] if forwarded else [])
                              )
                              + ("" if entry else " (clientCert.forward is the only reason to"
                                 + " forward a fingerprint)"))

          if problems:
              print("caddy client-certificate vhosts: " + str(len(problems)) + " problem(s)")
              for message in problems:
                  print("  - " + message)
              raise SystemExit(1)

          for listen in by_listen:
              asking = sorted(
                  (hostname, entry["mode"])
                  for hostname, entry in vhosts_on(listen).items()
                  if entry["mode"]
              )
              print(
                  where_of(listen) + ": "
                  + ", ".join(hostname + "=" + mode for hostname, mode in asking)
              )
          print("ok: client-certificate vhosts match mine.services.caddyProxy.routes.*.clientCert")
          PY
          if ! python3 check.py > $out/report.txt; then
            cat $out/report.txt
            exit 1
          fi
          cat $out/report.txt
        '';
  };
}
