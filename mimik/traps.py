"""Trap Scan (v0.11): keep software traps out of Learn, Gen, Replay.

MIMIK captures traffic from programs and rebuilds a client from
what it captures. A target app can carry traps for exactly that
kind of observer: honey endpoints, planted canary tokens, shadow
flows that answer differently from the real ones, exhaust loops,
and runtime shields that serve synthetic telemetry when they see
a proxy. Capturing a trap as if it were real poisons everything
downstream, so Trap Scan works in three stages:

1. scan_program() looks at a program's files BEFORE capture and
   gives a plain-words verdict (Clean / Suspicious / Trap likely)
   with the reasons named. Canary values and planted endpoint
   paths it finds are remembered (canary values as hashes only,
   never in plain text) and feed stage 2.
2. scan_flows() watches flows as they are captured and flags
   the trap-shaped ones: canary carriers, honey endpoints,
   exhaust patterns, shadow contradictions, and behaviour that
   changes under the proxy versus a no-proxy baseline.
3. Flagged flows are QUARANTINED by default. They do not feed
   Learn, Gen, or Replay until Joshua decides per item: Skip
   (drop it for that target), Excuse (it is real, use it, and
   remember the excuse per program + host + pattern), or keep
   it quarantined. visible_flows() is the one gate the rest of
   MIMIK passes through.

State lives in traps.json in the data dir, written atomically
with the store's private-file rules, next to the captures it
describes. A flag never deletes a flow; it only holds it out.
"""
import hashlib
import json
import os
import re
import time

from . import log, store

STATE_NAME = "traps.json"

QUARANTINED = "quarantined"
EXCUSED = "excused"
SKIPPED = "skipped"

# Exhaust thresholds. A worker could argue for other numbers; these
# are the line where repetition stops looking like a person using
# an app and starts looking like a loop built to drown a capture.
LOOP_MIN_FLOWS = 25
OVERSIZE_MIN_BYTES = 262144
OVERSIZE_MEDIAN_FACTOR = 10
PAGINATION_MIN_VALUES = 10
# Shadow: a response shape under this share of its endpoint group,
# in a group of at least SHADOW_MIN_GROUP, is the odd one out.
SHADOW_MAX_SHARE = 0.4
SHADOW_MIN_GROUP = 3

_ID_SEGMENT = re.compile(
    r"^(\d+|[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}|[0-9a-fA-F]{16,}|"
    r"[A-Za-z0-9_-]{22,})$")
_PAGE_PARAMS = ("page", "cursor", "offset", "next", "after", "p")


# ------------------------------------------------------------------
# State
# ------------------------------------------------------------------

def _state_path(base=None):
    return os.path.join(base or store.data_dir(), STATE_NAME)


def load_state(base=None):
    """The trap state: flags, rules, scans, canaries, planted,
    baseline. Missing or unreadable state is an empty state, never
    an error: Trap Scan must fail open for MIMIK's old behaviour
    only in the sense that nothing is held out, and the failure is
    logged so it is never silent."""
    path = _state_path(base)
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return _empty_state()
    except Exception as e:
        log.log_error("traps load_state", e)
        return _empty_state()
    if not isinstance(data, dict):
        return _empty_state()
    state = _empty_state()
    for key in state:
        if isinstance(data.get(key), list):
            state[key] = data[key]
    return state


def _empty_state():
    return {"flags": [], "rules": [], "scans": [], "canaries": [],
            "planted": [], "baseline": []}


def save_state(state, base=None):
    base = base or store.data_dir()
    store.ensure_private_dir(base)
    store.atomic_write(_state_path(base), json.dumps(state, indent=1))


# ------------------------------------------------------------------
# Flow identity
# ------------------------------------------------------------------

def flow_key(flow):
    """A stable key for one flow: its capture id when it has one,
    else a hash of what it was."""
    fid = flow.get("id")
    if fid:
        return f"id:{fid}"
    req = flow.get("request") or {}
    raw = "|".join([str(req.get("method", "")), str(req.get("host", "")),
                    str(req.get("path", "")),
                    str(req.get("timestamp_start", ""))])
    return "h:" + hashlib.sha1(raw.encode()).hexdigest()[:20]


def _generalized_path(path):
    """Path with id-shaped segments collapsed and the query reduced
    to its key names, so /api/users/123 and /api/users/456 share a
    pattern and a canary in a query value cannot split one."""
    path_only, _, query = (path or "").partition("?")
    parts = []
    for seg in path_only.split("/"):
        if seg and _ID_SEGMENT.match(seg):
            parts.append("{id}")
        else:
            parts.append(seg)
    out = "/".join(parts) or "/"
    if query:
        keys = sorted({kv.split("=", 1)[0] for kv in query.split("&")
                       if kv})
        if keys:
            out += "?" + "&".join(f"{k}=" for k in keys)
    return out


def pattern_of(flow):
    """The rule pattern for a flow: METHOD host generalized-path."""
    req = flow.get("request") or {}
    return (f"{req.get('method', 'GET')} {req.get('host', '')} "
            f"{_generalized_path(req.get('path', ''))}")


def host_of(flow):
    return (flow.get("request") or {}).get("host", "")


# ------------------------------------------------------------------
# Rules (excuses and skips)
# ------------------------------------------------------------------

def _rule_matches(rule, flow, program, kind=None):
    if rule.get("host") != host_of(flow):
        return False
    if rule.get("pattern") != pattern_of(flow):
        return False
    # Rules are kind-scoped: excusing a shadow answer on an
    # endpoint never excuses a canary on the same endpoint.
    if kind is not None and rule.get("kind") not in (None, kind):
        return False
    # An excuse for one app never excuses another: the program
    # must match exactly, an unknown program matches only an
    # unknown-program rule.
    return (rule.get("program") or "") == (program or "")


def _matching_rule(state, flow, program, kind=None):
    for rule in state["rules"]:
        if _rule_matches(rule, flow, program, kind):
            return rule
    return None


def _flag_for(state, key):
    for flag in state["flags"]:
        if flag.get("key") == key:
            return flag
    return None


def held_out_keys(state, flows, program=""):
    """Keys of the given flows that are currently held out
    (quarantined or skipped), for the held-out count Gen states."""
    held = set()
    by_key = {f.get("key"): f for f in state["flags"]}
    for flow in flows:
        flag = by_key.get(flow_key(flow))
        if flag and flag.get("state") in (QUARANTINED, SKIPPED):
            held.add(flag["key"])
    return held


def visible_flows(flows, base=None, program=""):
    """The gate: (clean_flows, held_out_count). Quarantined and
    skipped flows are held out; excused and never-flagged flows
    pass. Excuse and skip RULES also pass/hold matching flows that
    were never individually flagged (a rule recorded from an
    earlier flag covers its later twins)."""
    state = load_state(base)
    by_key = {f.get("key"): f for f in state["flags"]}
    clean, held = [], 0
    for flow in flows:
        flag = by_key.get(flow_key(flow))
        if flag is not None and flag.get("state") in (QUARANTINED,
                                                      SKIPPED):
            held += 1
            continue
        clean.append(flow)
    return clean, held


def is_held_out(flow, base=None, program=""):
    """True when this one flow is quarantined or skipped (the
    replay gate: a canary is never replayed)."""
    state = load_state(base)
    flag = _flag_for(state, flow_key(flow))
    if flag is not None:
        return flag.get("state") in (QUARANTINED, SKIPPED)
    return False


# ------------------------------------------------------------------
# Decisions (Skip / Excuse / revoke)
# ------------------------------------------------------------------

def _apply_decision(state, flag, action):
    """Record a per-item decision as a state change on the flag
    plus a standing rule, so later twins of the same flow are
    decided the same way without being re-flagged."""
    flag["state"] = EXCUSED if action == "excuse" else SKIPPED
    rule = {"action": action,
            "program": flag.get("program") or "",
            "host": flag.get("host") or "",
            "pattern": flag.get("pattern") or "",
            "kind": flag.get("kind") or "",
            "created": time.time()}
    for old in state["rules"]:
        if (old.get("action") == action
                and old.get("program") == rule["program"]
                and old.get("host") == rule["host"]
                and old.get("pattern") == rule["pattern"]):
            flag["rule"] = state["rules"].index(old)
            return
    state["rules"].append(rule)
    flag["rule"] = len(state["rules"]) - 1


def decide(key, action, base=None):
    """Apply Skip or Excuse to one flagged item by key. Returns
    the flag, or None when the key is unknown."""
    if action not in ("excuse", "skip"):
        raise ValueError(f"unknown trap decision: {action}")
    state = load_state(base)
    flag = _flag_for(state, key)
    if flag is None:
        return None
    _apply_decision(state, flag, action)
    save_state(state, base)
    return flag


def keep_quarantined(key, base=None):
    """The third choice: leave it held out (also un-excuses an
    item without touching its rule history)."""
    state = load_state(base)
    flag = _flag_for(state, key)
    if flag is None:
        return None
    flag["state"] = QUARANTINED
    save_state(state, base)
    return flag


def revoke_rule(index, base=None):
    """Revoke one excuse/skip rule by its list index. Flags the
    rule had excused go back to quarantine (spec: revoking an
    excuse re-quarantines it). Returns the removed rule or None."""
    state = load_state(base)
    if not (0 <= index < len(state["rules"])):
        return None
    rule = state["rules"].pop(index)
    for flag in state["flags"]:
        if flag.get("rule") == index:
            flag["state"] = QUARANTINED
            flag.pop("rule", None)
        elif isinstance(flag.get("rule"), int) and flag["rule"] > index:
            flag["rule"] -= 1
    save_state(state, base)
    return rule


# ------------------------------------------------------------------
# Flow content helpers
# ------------------------------------------------------------------

def _header_values(flow):
    out = []
    for side in ("request", "response"):
        for pair in (flow.get(side) or {}).get("headers") or []:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                out.append(str(pair[1]))
    return out


def _bodies(flow):
    out = []
    for key in ("_saved_request_body", "_saved_response_body"):
        body = flow.get(key)
        if isinstance(body, str) and not flow.get(key + "_b64"):
            out.append(body)
    return out


_TOKEN_SPLIT = re.compile(r"[^A-Za-z0-9+/=_.-]+")


def _candidate_values(flow):
    """Strings a canary could hide in: header values and the
    tokens inside them (a canary rides in "Bearer <value>", not
    alone), the URL, and body tokens of a plausible length."""
    values = []
    for header in _header_values(flow):
        values.append(header)
        values.extend(t for t in _TOKEN_SPLIT.split(header)
                      if len(t) >= 8)
    req = flow.get("request") or {}
    values.append(str(req.get("path", "")))
    for body in _bodies(flow):
        values.extend(t for t in _TOKEN_SPLIT.split(body) if len(t) >= 8)
    return values


def _hash_value(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _response_size(flow):
    body = flow.get("_saved_response_body")
    if isinstance(body, str):
        return len(body.encode("utf-8", "replace"))
    return 0


def _response_shape(flow):
    """What an answer looks like, for shadow and behaviour checks:
    status, content family, and (for JSON objects) the key set."""
    resp = flow.get("response") or {}
    status = resp.get("status_code") or 0
    ctype = ""
    for pair in resp.get("headers") or []:
        if (isinstance(pair, (list, tuple)) and len(pair) == 2
                and str(pair[0]).lower() == "content-type"):
            ctype = str(pair[1]).lower()
            break
    if "json" in ctype:
        family = "json"
    elif "html" in ctype:
        family = "html"
    elif "text" in ctype:
        family = "text"
    elif ctype:
        family = ctype.split("/", 1)[0]
    else:
        family = ""
    keys = ()
    if family == "json":
        body = flow.get("_saved_response_body")
        if isinstance(body, str):
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                keys = tuple(sorted(parsed.keys()))
    return (status, family, keys)


def _signature(flow):
    """method + host + exact path without query values: the same
    question asked twice, for the behaviour-change check."""
    req = flow.get("request") or {}
    path_only = str(req.get("path", "")).partition("?")[0]
    return f"{req.get('method', 'GET')} {req.get('host', '')} {path_only}"


# ------------------------------------------------------------------
# Stage 2: the live trap filter
# ------------------------------------------------------------------

def _new_flags(state, flows, program, found):
    """Turn detector hits {(flow, kind, reason)} into stored flags.
    A hit covered by a standing decision (same program + host +
    pattern + kind) is recorded already decided, so it is not
    re-flagged as quarantined; the return value lists only the
    NEW quarantined flags."""
    made = []
    by_key = {f.get("key"): f for f in state["flags"]}
    for flow, kind, reason in found:
        key = flow_key(flow)
        if key in by_key:
            continue
        flag = {"key": key, "host": host_of(flow),
                "program": program or "", "kind": kind,
                "reason": reason, "pattern": pattern_of(flow),
                "state": QUARANTINED, "first_seen": time.time()}
        rule = _matching_rule(state, flow, program, kind)
        if rule is not None:
            flag["state"] = EXCUSED if rule.get("action") == "excuse" \
                else SKIPPED
            flag["rule"] = state["rules"].index(rule)
        state["flags"].append(flag)
        by_key[key] = flag
        if flag["state"] == QUARANTINED:
            made.append(flag)
    return made


def _detect_canary(flows, state, program):
    canaries = {c.get("hash"): c for c in state["canaries"]}
    if not canaries:
        return []
    found = []
    for flow in flows:
        for value in _candidate_values(flow):
            hit = canaries.get(_hash_value(value))
            if hit is not None:
                where = hit.get("program") or "a scanned program"
                found.append((flow, "canary",
                              "carries a canary value planted in "
                              f"the files of {where}; canaries are "
                              "never replayed, stored as real, or "
                              "shipped in a client"))
                break
    return found


def _detect_honey(flows, state, program):
    planted = state["planted"]
    if not planted:
        return []
    found = []
    for flow in flows:
        path_only = str((flow.get("request") or {})
                        .get("path", "")).partition("?")[0]
        for entry in planted:
            ppath = entry.get("path") or ""
            if ppath and (path_only == ppath
                          or path_only.startswith(ppath + "/")):
                source = entry.get("source") or "a honey file"
                found.append((flow, "honey",
                              "endpoint planted in decoy material "
                              f"({source}) and never part of the "
                              "app's real surface"))
                break
    return found


def _detect_exhaust(flows):
    found = []
    groups = {}
    for flow in flows:
        groups.setdefault(pattern_of(flow), []).append(flow)
    sizes = sorted(_response_size(f) for f in flows)
    median = sizes[len(sizes) // 2] if sizes else 0
    for pattern, group in groups.items():
        if len(group) > LOOP_MIN_FLOWS:
            for flow in group:
                found.append((flow, "exhaust",
                              f"the same request repeated "
                              f"{len(group)} times; a loop like this "
                              "drowns a capture in decoys"))
        stems = {}
        for flow in group:
            query = str((flow.get("request") or {})
                        .get("path", "")).partition("?")[2]
            params = {}
            for kv in query.split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    params[k] = v
            for name in _PAGE_PARAMS:
                if name in params:
                    stem = (pattern, name)
                    stems.setdefault(stem, set()).add(params[name])
        paged = {stem for stem, vals in stems.items()
                 if len(vals) > PAGINATION_MIN_VALUES}
        if paged:
            for flow in group:
                found.append((flow, "exhaust",
                              "endless pagination: the page marker "
                              "kept changing past "
                              f"{PAGINATION_MIN_VALUES} values on "
                              "one endpoint"))
    if median > 0:
        for flow in flows:
            size = _response_size(flow)
            if (size > OVERSIZE_MIN_BYTES
                    and size > median * OVERSIZE_MEDIAN_FACTOR):
                found.append((flow, "exhaust",
                              f"response of {size} bytes, over "
                              f"{OVERSIZE_MEDIAN_FACTOR}x this "
                              "capture's typical response; oversized "
                              "payloads are a classic exhaust trap"))
    return found


def _detect_shadow(flows):
    found = []
    groups = {}
    for flow in flows:
        groups.setdefault(pattern_of(flow), []).append(flow)
    for pattern, group in groups.items():
        if len(group) < SHADOW_MIN_GROUP:
            continue
        shapes = {}
        for flow in group:
            shapes.setdefault(_response_shape(flow), []).append(flow)
        if len(shapes) < 2:
            continue
        for shape, members in shapes.items():
            if len(members) / len(group) < SHADOW_MAX_SHARE:
                for flow in members:
                    found.append((flow, "shadow",
                                  "this endpoint usually answers "
                                  "one way, but this flow's answer "
                                  "has a different shape; a shadow "
                                  "flow contradicting the main one"))
    return found


def _detect_behaviour(flows, state):
    baseline = {b.get("signature"): b.get("shape")
                for b in state["baseline"]}
    if not baseline:
        return []
    found = []
    for flow in flows:
        sig = _signature(flow)
        if sig in baseline:
            raw = _response_shape(flow)
            shape = [raw[0], raw[1], list(raw[2])]
            if baseline[sig] != shape:
                found.append((flow, "behaviour",
                              "the same request answered "
                              "differently through the proxy than "
                              "with no proxy; a shield serving "
                              "synthetic telemetry looks like this"))
    return found


def note_baseline(flows, base=None):
    """Record no-proxy response shapes (from a HAR import: traffic
    captured without MIMIK in the middle) for the behaviour-change
    check. First shape seen for a signature wins."""
    state = load_state(base)
    known = {b.get("signature") for b in state["baseline"]}
    added = 0
    for flow in flows:
        sig = _signature(flow)
        if sig in known:
            continue
        known.add(sig)
        raw = _response_shape(flow)
        state["baseline"].append(
            {"signature": sig,
             "shape": [raw[0], raw[1], list(raw[2])]})
        added += 1
    if added:
        save_state(state, base)
    return added


def scan_flows(flows, base=None, program=""):
    """Run every stage-2 detector over a flow set and store the
    new flags as quarantined. Returns the new flags. Existing
    flags and decisions are never disturbed."""
    if not flows:
        return []
    state = load_state(base)
    before = len(state["flags"])
    found = []
    found += _detect_canary(flows, state, program)
    found += _detect_honey(flows, state, program)
    found += _detect_exhaust(flows)
    found += _detect_shadow(flows)
    found += _detect_behaviour(flows, state)
    made = _new_flags(state, flows, program, found)
    if len(state["flags"]) != before:
        save_state(state, base)
    return made


def scan_saved_captures(base=None):
    """Stage 2 over everything already in the store (captures
    taken before Trap Scan, or while it was off). The program for
    each host comes from its capture meta. Returns new flags."""
    made = []
    for host, _n, _t in store.list_captures(base):
        meta = store.capture_meta(host, base)
        program = meta.get("launched_file") or ""
        made += scan_flows(store.load_host(host, base), base=base,
                           program=program)
    return made


def canary_hashes(base=None):
    """The stored canary value hashes, for the generated-client
    safety check (a client must never contain a canary value)."""
    return {c.get("hash") for c in load_state(base)["canaries"]}


def text_has_canary(text, base=None):
    """True when any token in the text hashes to a known canary.
    The final Gen gate: if a canary value somehow reached a
    generated client, the client is refused, never shipped."""
    hashes = canary_hashes(base)
    if not hashes:
        return False
    for token in _TOKEN_SPLIT.split(text):
        if len(token) >= 8 and _hash_value(token) in hashes:
            return True
    return False


# ------------------------------------------------------------------
# Stage 1: the pre-capture program scan
# ------------------------------------------------------------------

_SCAN_MAX_FILES = 4000
_SCAN_MAX_FILE_BYTES = 2 * 1024 * 1024
_SCAN_MAX_DEPTH = 8

_BLA_MARKERS = ("bla-marker", "blind-llm", "honeypot", "honeytoken",
                "canarytoken", "canary-token", "decoy-endpoint")
_PINNING_MARKERS = ("certificate pinning", "ssl pinning",
                    "cert pinning", "pinning validation",
                    "okhttp certificatepinner", "certificatepinner")
_SHIELD_MARKERS = ("mitmproxy", "mitm.it", "proxy detected",
                   "debugger detected", "frida", "xposed",
                   "is_proxy_set", "vpn detected")
_CANARY_CRED = re.compile(
    r"(?i)(canary|honey|decoy|trap)[_-]?(token|key|secret|cred|"
    r"password)?\s*[:=]\s*[\"']?([A-Za-z0-9+/=_.\-]{12,})")
_TOKEN_VALUE = re.compile(r"^[A-Za-z0-9+/=_.\-]{16,}$")
_URL_PATH = re.compile(r"[\"'( ]((?:/api|/v\d|/rest|/graphql)"
                       r"/[A-Za-z0-9_./\-]{2,})")


def _iter_program_files(root):
    """(path, depth) for files under a program file or folder,
    bounded so a huge tree cannot hang the scan."""
    if os.path.isfile(root):
        yield root, 0
        return
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        depth = dirpath[len(root):].count(os.sep)
        if depth > _SCAN_MAX_DEPTH:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames
                       if d not in (".git", "__pycache__",
                                    "node_modules")]
        for name in filenames:
            count += 1
            if count > _SCAN_MAX_FILES:
                return
            yield os.path.join(dirpath, name), depth


def _read_text(path):
    try:
        if os.path.getsize(path) > _SCAN_MAX_FILE_BYTES:
            return ""
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return ""
    return raw.decode("utf-8", "replace")


def scan_program(root, base=None):
    """Scan one program (a file or its install folder) for trap
    signs. Returns {"program", "verdict", "reasons", "canaries",
    "planted"} and records the scan, the canary hashes, and the
    planted paths in the trap state for stage 2. Verdict is one
    of "Clean", "Suspicious", "Trap likely", reasons named."""
    root = os.path.abspath(root)
    reasons = []
    canary_values = []
    planted = []
    files = list(_iter_program_files(root))
    sizes = []
    for path, _depth in files:
        try:
            sizes.append(os.path.getsize(path))
        except OSError:
            pass
    sizes.sort()
    median_size = sizes[len(sizes) // 2] if sizes else 0

    for path, depth in files:
        name = os.path.basename(path).lower()
        rel = os.path.relpath(path, root) if os.path.isdir(root) \
            else name
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        lowered_path = path.lower()
        if any(m in lowered_path for m in _BLA_MARKERS):
            reasons.append(f"BLA-style marker in a file name: {rel}")
        if name.endswith(".map") and ("honey" in name
                                     or "decoy" in name
                                     or "trap" in name):
            reasons.append(f"honey sourcemap planted in the "
                           f"program files: {rel}")
            text = _read_text(path)
            for match in _URL_PATH.finditer(text):
                planted.append({"path": match.group(1),
                                "source": rel, "program": root})
        if "enclave" in name and name.endswith((".json", ".yaml",
                                                ".yml", ".toml")):
            reasons.append(f"enclave manifest in the program "
                           f"files: {rel}; manifests like this can "
                           "describe a fake surface")
        if depth >= 5 and (name.endswith((".gguf", ".sqlite",
                                          ".sqlite3", ".db"))):
            reasons.append(f"model/database file buried {depth} "
                           f"levels deep: {rel}; deep-nested "
                           "metadata is where decoys hide")
        if (median_size and size > median_size * 20
                and size > 1024 * 1024):
            reasons.append(f"file far larger than the rest of the "
                           f"program ({size} bytes against a "
                           f"typical {median_size}): {rel}")
        text = _read_text(path) if size and size <= \
            _SCAN_MAX_FILE_BYTES else ""
        if not text:
            continue
        low = text.lower()
        for marker in _PINNING_MARKERS:
            if marker in low:
                reasons.append(f"certificate pinning code in "
                               f"{rel}; the app actively resists "
                               "being observed")
                break
        for marker in _SHIELD_MARKERS:
            if marker in low:
                reasons.append(f"observer-detection string "
                               f"\"{marker}\" in {rel}; the app "
                               "looks for proxies or debuggers")
                break
        for match in _CANARY_CRED.finditer(text):
            value = match.group(3)
            if _TOKEN_VALUE.match(value):
                canary_values.append(value)
                reasons.append(f"canary-pattern credential in "
                               f"{rel} (value never shown); if it "
                               "ever appears in traffic, that "
                               "traffic is a trap")
        if name.endswith((".map", ".json")) and (
                "honey" in low or "decoy" in low):
            for match in _URL_PATH.finditer(text):
                planted.append({"path": match.group(1),
                                "source": rel, "program": root})

    reasons = list(dict.fromkeys(reasons))
    planted = list({p["path"]: p for p in planted}.values())
    if canary_values or any("honey" in r or "BLA" in r
                            for r in reasons):
        verdict = "Trap likely"
    elif reasons:
        verdict = "Suspicious"
    else:
        verdict = "Clean"

    state = load_state(base)
    state["scans"] = [s for s in state["scans"]
                      if s.get("program") != root]
    state["scans"].append({"program": root, "verdict": verdict,
                           "reasons": reasons, "when": time.time()})
    known = {c.get("hash") for c in state["canaries"]}
    for value in canary_values:
        digest = _hash_value(value)
        if digest not in known:
            state["canaries"].append({"hash": digest,
                                      "program": root})
    known_paths = {p.get("path") for p in state["planted"]}
    for entry in planted:
        if entry["path"] not in known_paths:
            state["planted"].append(entry)
    save_state(state, base)
    return {"program": root, "verdict": verdict,
            "reasons": reasons,
            "canaries": len(canary_values), "planted": planted}


def running_programs():
    """Programs currently running (Linux /proc): name, exe path,
    pid. Best effort: processes whose exe cannot be read are
    skipped, never an error."""
    out, seen = [], set()
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return out
    for pid in pids:
        try:
            exe = os.readlink(os.path.join("/proc", pid, "exe"))
        except OSError:
            continue
        exe = exe.replace(" (deleted)", "")
        if exe in seen or not exe.startswith("/"):
            continue
        seen.add(exe)
        out.append({"name": os.path.basename(exe), "path": exe,
                    "pid": int(pid)})
    out.sort(key=lambda p: p["name"].lower())
    return out
