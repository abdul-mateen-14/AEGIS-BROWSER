#!/usr/bin/env python3
"""Aegis Shield - generate the compile-time blocklist source file.

Fetches EasyList + EasyPrivacy and extracts:
  1. simple `||domain^` network rules      -> kAegisBlockDomains
  2. path-anchored `||domain^/path` rules  -> kAegisBlockHostPaths
     (wildcard-host rules `||*.dom^/path` collapse to the parent domain;
      the engine suffix-matches the host and prefix-matches the path)
  3. bare generic `/dir/` prefix rules     -> kAegisBlockGenericPaths
     (only directory-style prefixes; applied to third-party requests only)
Element-hiding / cosmetic filters stay out of scope (see wave 192 notes).
Rules are de-duplicated, anything covered by @@ exceptions or the Aegis
ecosystem allowlist is removed, and a sorted C++ source + header pair is
emitted.

Usage:
  python3 scripts/aegis-shield/gen_blocklist.py [--out DIR]

Output (default): scripts/patch-foundry/additions/aegis/shield/
  aegis_shield_blocklist.cc + aegis_shield_blocklist.h

Regenerate whenever you want fresher lists, then re-run the foundry and
commit the updated patch. The file is fully deterministic apart from the
"generated on" date.
"""

import argparse
import datetime
import os
import re
import sys
import urllib.request

SOURCES = [
    "EasyList",
    "https://easylist.to/easylist/easylist.txt",
    "https://raw.githubusercontent.com/easylist/easylist/master/easylist.txt",
    "EasyPrivacy",
    "https://easylist.to/easylist/easyprivacy.txt",
    "https://raw.githubusercontent.com/easylist/easylist/master/easyprivacy.txt",
]

# Never blocked, always checked first (suffix match): the Aegis ecosystem
# and the Aegis sync backend. "workers.dev" allows every *.workers.dev.
STATIC_ALLOW = [
    "am.infy.uk",
    "corex.site.je",
    "os-cloudflare.pages.dev",
    "agis-soc.whf.bz",
    "abdulmateen14.workers.dev",
    "workers.dev",
]

DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")

# Wave 193 (Shield v3): platform ad endpoints. The engine passes same-party
# requests so first-party browsing cannot break - which is exactly why
# YouTube/YT Music ads (served by youtube.com itself and streamed from
# googlevideo.com) slipped through every wave. These hosts are the rare
# case where blocking a specific first-party PATH is unambiguous ad
# infrastructure; the pairs below are EasyList's OWN rules for these
# hosts (no invented endpoints), and only path-anchored rules are taken -
# never a bare domain rule, which would block the whole platform.
FIRST_PARTY_HOSTS = [
    "youtube.com",       # also covers music.youtube.com, m.youtube.com
    "googlevideo.com",   # ad video streams
    "ytimg.com",
    "youtube-nocookie.com",
]

# Rule options that keep their semantics when widened to "block this host
# for ALL request types": request-type tokens, plus modifiers that agree
# with the engine's third-party-only policy. Everything else ($document,
# $domain=..., $csp, ~negations, ...) is skipped - widening those would
# change what the rule author meant.
SAFE_OPTIONS = {
    "third-party", "popup", "important", "all",
    "script", "image", "stylesheet", "xmlhttprequest", "subdocument",
    "object", "media", "font", "websocket", "ping", "other",
}

# Curated core ad/tracker infrastructure. These sit on top of the filter
# lists so that canonical trackers whose rules always carry options are
# covered regardless of parsing policy. Pruned by @@ exceptions like any
# other rule.
CORE_BLOCK = [
    "doubleclick.net", "google-analytics.com", "googlesyndication.com",
    "googletagservices.com", "googleadservices.com", "adsystem.google.com",
    "adservice.google.com", "2mdn.net", "admob.com", "crashlytics.com",
    "adnxs.com", "adsafeprotected.com", "amazon-adsystem.com",
    "appsflyer.com", "branch.io", "casalemedia.com", "criteo.com",
    "criteo.net", "demdex.net", "dotomi.com", "everesttech.net",
    "facebook.net", "gumgum.com", "hotjar.com", "improvedigital.com",
    "innovid.com", "yieldmo.com", "liveintent.com", "matomo.cloud",
    "mediavine.com", "moatads.com", "mookie1.com", "openx.net",
    "outbrain.com", "pixel.rubiconproject.com", "pubmatic.com",
    "quantserve.com", "quantcount.com", "revcontent.com", "rubiconproject.com",
    "scorecardresearch.com", "sharethrough.com", "smartadserver.com",
    "spotxchange.com", "taboola.com", "teads.tv", "thebrighttag.com",
    "tidaltv.com", "advertising.com", "yielddesk.com",
]


def fetch(url: str) -> str:
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "aegis-shield-gen/1.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                raise
            print(f"  retry {url}: {exc}", file=sys.stderr)


def normalize_path(path: str) -> str | None:
    """Normalize an EasyList path tail into a literal prefix, or None when
    the rule is too complex for the engine. `^` (separator) becomes `/`
    at the tail; interior wildcards/separators make the rule unusable."""
    if "*" in path or "~" in path or "=" in path or "," in path:
        return None
    path = path.lower()
    if path.endswith("^"):
        path = path[:-1] + "/"
    if ":" in path or "\\" in path:
        return None
    return path or None


def parse(text: str, block: set, allow: set, host_paths: dict,
          allow_paths: dict, generic_paths: set, stats: dict) -> None:
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("!") or line.startswith("["):
            continue
        # Element hiding / cosmetic filters are out of scope for v1.
        if "##" in line or "#@#" in line or "#$#" in line or "#?#@" in line or "#?#" in line:
            continue
        exception = line.startswith("@@||")
        if exception:
            body = line[4:]
        elif line.startswith("||"):
            body = line[2:]
        elif line.startswith("/") and not line.startswith("|"):
            # Bare generic path rule: `/dir/` or `/dir^`. Keep only
            # directory-style prefixes - they are safe as third-party
            # path prefixes; everything else needs full pattern matching.
            options = ""
            if "$" in line:
                body_g, options = line.split("$", 1)
            else:
                body_g = line
            if options:
                tokens = [t for t in options.split(",") if t]
                if any(t not in SAFE_OPTIONS for t in tokens):
                    stats["skipped_options"] += 1
                    continue
            p = normalize_path(body_g.rstrip("$"))
            if p and p.endswith("/") and len(p) >= 4 and not exception:
                generic_paths.add(p)
                stats["generic"] += 1
            else:
                stats["skipped_other"] += 1
            continue
        else:
            # Plain-domain, |http-anchored and regex rules are not handled.
            stats["skipped_other"] += 1
            continue

        # Split off rule options. A rule keeps its meaning when widened to
        # "block/allow this host for ALL request types" only if every one
        # of its option tokens is a request type or a policy-compatible
        # modifier (see SAFE_OPTIONS). $third-party matches the engine
        # exactly; $important/$popup only strengthen it.
        options = ""
        if "$" in body:
            body, options = body.split("$", 1)
        if options:
            tokens = [t for t in options.split(",") if t]
            if any(t not in SAFE_OPTIONS for t in tokens):
                stats["skipped_options"] += 1
                continue
            if exception:
                # Exceptions: keep only bare ones - an optioned exception
                # (e.g. @@||host^$document) means something narrower than
                # "never block this host".
                stats["skipped_options"] += 1
                continue
        elif exception:
            pass  # bare exception -> true allow-all

        # Path-anchored rules (||host^/path, ||host/path, ||*.dom^/path)
        # become host+path prefix pairs instead of host rules.
        if "/" in body:
            slash = body.find("/")
            host_part, path_part = body[:slash], body[slash:]
            host_part = host_part[:-1] if host_part.endswith("^") else host_part
            if not host_part or any(c in host_part for c in "*:=~,") or ":" in host_part:
                if host_part.startswith("*.") and not exception:
                    # wildcard-host: `||*.dom^/path` -> parent domain
                    host_part = host_part[2:]
                    if any(c in host_part for c in "*:=~,") or ":" in host_part:
                        stats["skipped_complex"] += 1
                        continue
                else:
                    stats["skipped_complex"] += 1
                    continue
            host_part = host_part.lower().rstrip(".")
            if not DOMAIN_RE.match(host_part):
                stats["skipped_invalid"] += 1
                continue
            p = normalize_path(path_part)
            if not p:
                stats["skipped_complex"] += 1
                continue
            if exception:
                allow_paths.setdefault(host_part, set()).add(p)
                stats["allow_path"] += 1
            else:
                host_paths.setdefault(host_part, set()).add(p)
                stats["block_path"] += 1
            continue
        # Drop a single trailing ^ anchor; what remains must be a plain host.
        body = body[:-1] if body.endswith("^") else body
        if not body or any(c in body for c in "*:=~,") or ":" in body:
            stats["skipped_complex"] += 1
            continue
        body = body.lower().rstrip(".")
        if not DOMAIN_RE.match(body):
            stats["skipped_invalid"] += 1
            continue
        if exception:
            allow.add(body)
            stats["allow"] += 1
        else:
            block.add(body)
            stats["block"] += 1


def prune(block: set, allow: set) -> set:
    """Remove blocked domains that are allowed themselves or allowed by
    an allow-list suffix (an allow rule wins for its whole subtree)."""
    out = set()
    for host in block:
        parts = host.split(".")
        covered = False
        for i in range(len(parts)):
            candidate = ".".join(parts[i:])
            if candidate in allow:
                covered = True
                break
        if not covered:
            out.add(host)
    return out


def prune_host_paths(host_paths: dict, allow: set, allow_paths: dict) -> dict:
    """Drop blocked host+path pairs whose host subtree is allow-listed and
    those whose path is covered by an allow-path on the same host (an
    allow prefix that is a prefix of the blocked path, or vice versa when
    the allow rule is wider than the block rule's distinguishing part)."""
    out: dict = {}
    for host, paths in host_paths.items():
        parts = host.split(".")
        covered = False
        for i in range(len(parts)):
            if ".".join(parts[i:]) in allow:
                covered = True
                break
        if covered:
            continue
        kept = set()
        for p in paths:
            blocked = True
            for ap in allow_paths.get(host, ()):
                # an allow prefix that is a prefix of the blocked path
                # covers that rule's whole subtree
                if p.startswith(ap):
                    blocked = False
                    break
            if blocked:
                kept.add(p)
        if kept:
            out[host] = kept
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(__file__),
        "..", "patch-foundry", "additions", "aegis", "shield"))
    args = ap.parse_args()
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)

    block: set = set()
    allow: set = set()
    host_paths: dict = {}
    allow_paths: dict = {}
    generic_paths: set = set()
    stats = {"block": 0, "allow": 0, "block_path": 0, "allow_path": 0,
             "generic": 0, "skipped_other": 0, "skipped_complex": 0,
             "skipped_invalid": 0, "skipped_options": 0}

    it = iter(SOURCES)
    for name, primary, mirror in zip(it, it, it):
        print(f"fetching {name} ...")
        try:
            text = fetch(primary)
        except Exception:
            print(f"  primary failed, trying mirror ...", file=sys.stderr)
            text = fetch(mirror)
        parse(text, block, allow, host_paths, allow_paths, generic_paths, stats)

    block |= set(d.lower() for d in CORE_BLOCK)
    allow |= set(STATIC_ALLOW)
    before = len(block)
    block = prune(block, allow)
    pruned = before - len(block)

    host_paths = prune_host_paths(host_paths, allow, allow_paths)
    generic_paths = {p for p in generic_paths
                     if not any(p.startswith(a) for a in allow_paths.get("", ()))}

    # Wave 193: the first-party platform module. Same hosts, same pairs,
    # but the engine checks these BEFORE the same-party pass - the only
    # place where blocking youtube.com itself is correct.
    def is_first_party(host: str) -> bool:
        return any(host == h or host.endswith("." + h)
                   for h in FIRST_PARTY_HOSTS)

    first_party = {h: p for h, p in host_paths.items() if is_first_party(h)}
    first_party_pairs = sorted((h, p) for h, paths in first_party.items()
                               for p in paths)

    block_sorted = sorted(block)
    allow_sorted = sorted(allow)
    pairs_sorted = sorted((h, p) for h, paths in host_paths.items() for p in paths)
    generic_sorted = sorted(generic_paths)
    today = datetime.date.today().isoformat()

    out_cc = os.path.join(out_dir, "aegis_shield_blocklist.cc")
    out_h = os.path.join(out_dir, "aegis_shield_blocklist.h")

    with open(out_cc, "w", encoding="utf-8") as f:
        f.write("// Copyright 2026 The Aegis Browser Authors\n")
        f.write("// Use of this source code is governed by a BSD-style license that can be\n")
        f.write("// found in the LICENSE file.\n")
        f.write("//\n")
        f.write("// GENERATED FILE - do not edit by hand.\n")
        f.write(f"// Generated on {today} by scripts/aegis-shield/gen_blocklist.py from:\n")
        f.write("//   EasyList + EasyPrivacy (network rules: `||domain^` hosts, "
                "`||domain^/path` pairs, bare `/dir/` generic prefixes)\n")
        f.write(f"// Blocklist: {len(block_sorted)} domains\n")
        f.write(f"// Host+path rules: {len(pairs_sorted)} pairs over "
                f"{len(host_paths)} hosts\n")
        f.write(f"// Generic path prefixes: {len(generic_sorted)}\n")
        f.write(f"// Allowlist: {len(allow_sorted)} domains "
                f"(EasyList/EasyPrivacy @@ exceptions + Aegis ecosystem)\n")
        f.write("\n")
        f.write('#include "services/network/aegis_shield_blocklist.h"\n')
        f.write("\n")
        f.write("namespace aegis {\n\n")
        f.write("const char* const kAegisBlockDomains[] = {\n")
        for d in block_sorted:
            f.write(f'    "{d}",\n')
        f.write("};\n\n")
        f.write("const size_t kAegisBlockDomainsCount =\n")
        f.write("    sizeof(kAegisBlockDomains) / sizeof(kAegisBlockDomains[0]);\n\n")
        f.write("const AegisHostPath kAegisBlockHostPaths[] = {\n")
        for h, p in pairs_sorted:
            f.write(f'    {{"{h}", "{p}"}},\n')
        f.write("};\n\n")
        f.write("const size_t kAegisBlockHostPathsCount =\n")
        f.write("    sizeof(kAegisBlockHostPaths) / sizeof(kAegisBlockHostPaths[0]);\n\n")
        f.write("const char* const kAegisBlockGenericPaths[] = {\n")
        for p in generic_sorted:
            f.write(f'    "{p}",\n')
        f.write("};\n\n")
        f.write("const size_t kAegisBlockGenericPathsCount =\n")
        f.write("    sizeof(kAegisBlockGenericPaths) / sizeof(kAegisBlockGenericPaths[0]);\n\n")
        f.write("// First-party platform ad endpoints (wave 193): EasyList's own\n")
        f.write("// path rules for youtube.com / googlevideo.com / ytimg.com /\n")
        f.write("// youtube-nocookie.com. Checked BEFORE the same-party pass - the\n")
        f.write("// only table where blocking the platform's own host is correct.\n")
        f.write("const AegisHostPath kAegisFirstPartyAdPaths[] = {\n")
        for h, p in first_party_pairs:
            f.write(f'    {{"{h}", "{p}"}},\n')
        f.write("};\n\n")
        f.write("const size_t kAegisFirstPartyAdPathsCount =\n")
        f.write("    sizeof(kAegisFirstPartyAdPaths) / sizeof(kAegisFirstPartyAdPaths[0]);\n\n")
        f.write("const char* const kAegisAllowDomains[] = {\n")
        for d in allow_sorted:
            f.write(f'    "{d}",\n')
        f.write("};\n\n")
        f.write("const size_t kAegisAllowDomainsCount =\n")
        f.write("    sizeof(kAegisAllowDomains) / sizeof(kAegisAllowDomains[0]);\n\n")
        f.write("}  // namespace aegis\n")

    with open(out_h, "w", encoding="utf-8") as f:
        f.write("// Copyright 2026 The Aegis Browser Authors\n")
        f.write("// Use of this source code is governed by a BSD-style license that can be\n")
        f.write("// found in the LICENSE file.\n")
        f.write("\n")
        f.write("#ifndef SERVICES_NETWORK_AEGIS_SHIELD_BLOCKLIST_H_\n")
        f.write("#define SERVICES_NETWORK_AEGIS_SHIELD_BLOCKLIST_H_\n")
        f.write("\n")
        f.write("#include <cstddef>\n")
        f.write("\n")
        f.write("namespace aegis {\n\n")
        f.write("// Sorted, de-duplicated domain lists generated by\n")
        f.write("// aegis/shield/gen_blocklist.py (EasyList + EasyPrivacy network\n")
        f.write("// rules). A host is blocked when it equals an entry or is a\n")
        f.write("// subdomain of one.\n")
        f.write("\n")
        f.write("extern const char* const kAegisBlockDomains[];\n")
        f.write("extern const size_t kAegisBlockDomainsCount;\n")
        f.write("\n")
        f.write("// Host+path prefix rules: the host suffix-matches and the request\n")
        f.write("// path prefix-matches. Sorted by (host, path) for binary search.\n")
        f.write("struct AegisHostPath {\n")
        f.write("  const char* host;\n")
        f.write("  const char* path;\n")
        f.write("};\n")
        f.write("extern const AegisHostPath kAegisBlockHostPaths[];\n")
        f.write("extern const size_t kAegisBlockHostPathsCount;\n")
        f.write("\n")
        f.write("// Generic directory-style path prefixes blocked on any\n")
        f.write("// third-party host (e.g. \"/pagead/\").\n")
        f.write("extern const char* const kAegisBlockGenericPaths[];\n")
        f.write("extern const size_t kAegisBlockGenericPathsCount;\n")
        f.write("\n")
        f.write("// First-party platform ad endpoints (wave 193): path rules for\n")
        f.write("// youtube.com / googlevideo.com / ytimg.com / youtube-nocookie.com\n")
        f.write("// checked before the same-party pass, so YouTube's own ad\n")
        f.write("// endpoints (stats/ads, pagead, midroll info) are blocked even\n")
        f.write("// though they are same-party requests.\n")
        f.write("extern const AegisHostPath kAegisFirstPartyAdPaths[];\n")
        f.write("extern const size_t kAegisFirstPartyAdPathsCount;\n")
        f.write("\n")
        f.write("// Exceptions (EasyList/EasyPrivacy @@ whitelist rules) plus the Aegis\n")
        f.write("// ecosystem and sync domains. Always checked before the blocklist.\n")
        f.write("extern const char* const kAegisAllowDomains[];\n")
        f.write("extern const size_t kAegisAllowDomainsCount;\n")
        f.write("\n")
        f.write("}  // namespace aegis\n")
        f.write("\n")
        f.write("#endif  // SERVICES_NETWORK_AEGIS_SHIELD_BLOCKLIST_H_\n")

    print(f"block rules parsed      : {stats['block']}")
    print(f"allow rules parsed      : {stats['allow']}")
    print(f"host+path rules parsed  : {stats['block_path']}")
    print(f"allow path rules parsed : {stats['allow_path']}")
    print(f"generic prefixes parsed : {stats['generic']}")
    print(f"pruned by allowlist     : {pruned}")
    print(f"final block domains     : {len(block_sorted)}")
    print(f"final host+path pairs   : {len(pairs_sorted)} over {len(host_paths)} hosts")
    print(f"final generic prefixes  : {len(generic_sorted)}")
    print(f"first-party ad paths    : {len(first_party_pairs)} over {len(first_party)} hosts")
    print(f"final allow domains     : {len(allow_sorted)}")
    print(f"skipped: other={stats['skipped_other']} complex={stats['skipped_complex']} "
          f"invalid={stats['skipped_invalid']} options={stats['skipped_options']}")
    print(f"wrote {out_cc}")
    print(f"wrote {out_h}")


if __name__ == "__main__":
    main()
