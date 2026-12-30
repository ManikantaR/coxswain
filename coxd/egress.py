"""Worker egress policy core (docs/DESIGN-EGRESS.md) — PROPOSED, inert.

Pure decision logic for "may a worker connect to host:port?" plus the task-event
shape for destinations that are not on the allow-list. Nothing here starts a proxy,
touches nft/iptables, or is called from the sandbox yet: the enforcement slices are
held until the owner approves the design.

Modes:
  off      — no policy, nothing logged.
  observe  — everything is allowed; a non-listed destination is logged as a
             would-block (`egress_blocked` event, `blocked: false`).
  enforce  — a non-listed destination is denied and logged (`blocked: true`).
"""
from __future__ import annotations

import sys
from collections.abc import Iterable
from typing import NamedTuple

MODES = ("off", "observe", "enforce")
DEFAULT_MODE = "observe"  # unknown/garbled config must never silently enforce or disable

EVENT_KIND = "egress_blocked"

# Model API, GitHub, and nothing else. Package registries are per-repo (see
# `allow_for`) because each repo only needs its own ecosystem.
DEFAULT_ALLOW: tuple[str, ...] = (
    "api.anthropic.com",
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
)

# Registry hosts per ecosystem, selected by a repo's `egress_ecosystems` setting.
ECOSYSTEM_HOSTS: dict[str, tuple[str, ...]] = {
    "npm": ("registry.npmjs.org",),
    "yarn": ("registry.yarnpkg.com", "registry.npmjs.org"),
    "pypi": ("pypi.org", "files.pythonhosted.org"),
}


class Decision(NamedTuple):
    allowed: bool      # the connection may proceed
    would_block: bool  # destination is NOT on the allow-list (log it, whatever the mode)


def parse_mode(value: object) -> str:
    """`off|observe|enforce` (case/space-insensitive); anything else → observe."""
    v = str(value).strip().lower() if value is not None else ""
    return v if v in MODES else DEFAULT_MODE


def normalize_host(host: str) -> str:
    """Lower-case, drop a trailing dot and any `:port`/brackets; '' if unusable."""
    h = (host or "").strip().lower()
    if h.startswith("["):  # [v6]:port
        end = h.find("]")
        return h[1:end] if end > 0 else ""
    if h.count(":") == 1:  # host:port (a bare IPv6 has several colons)
        h = h.split(":", 1)[0]
    return h.rstrip(".")


def allow_for(repo_cfg: dict | None, base: Iterable[str] = DEFAULT_ALLOW) -> tuple[str, ...]:
    """Default allow-list + a repo's extras. Never mutates `base`.

    Repo config keys: `egress_ecosystems` (list of ECOSYSTEM_HOSTS keys) and
    `egress_allow` (list of extra hosts, `*.suffix` allowed). Non-list values raise
    ValueError (a bare string would otherwise be iterated per character). Unknown
    ecosystems are ignored; non-string/empty entries are dropped.
    """
    out: list[str] = [h for h in (normalize_host(x) for x in base) if h]
    cfg = repo_cfg or {}
    for key in ("egress_ecosystems", "egress_allow"):
        v = cfg.get(key)
        if v is not None and not isinstance(v, (list, tuple)):
            raise ValueError(f"{key} must be a list, got {type(v).__name__}")
    for eco in cfg.get("egress_ecosystems") or []:
        out.extend(ECOSYSTEM_HOSTS.get(str(eco).strip().lower(), ()))
    for h in cfg.get("egress_allow") or []:
        if isinstance(h, str):
            n = h.strip().lower().rstrip(".")
            if n.startswith("*."):
                n = "*." + normalize_host(n[2:])
            else:
                n = normalize_host(n)
            if n and n != "*.":
                out.append(n)
    return tuple(dict.fromkeys(out))


def host_allowed(host: str, allow: Iterable[str]) -> bool:
    """Exact match, or `*.suffix` for subdomains only (not the apex, not `evilsuffix`)."""
    h = normalize_host(host)
    if not h:
        return False
    for pat in allow:
        p = pat.strip().lower().rstrip(".")
        if p.startswith("*."):
            if h.endswith(p[1:]) and len(h) > len(p) - 1:  # p[1:] == ".suffix"
                return True
        elif h == p:
            return True
    return False


def decide(host: str, port: int | None, mode: object, allow: Iterable[str]) -> Decision:
    """Port is accepted for the log but not matched: the proxy only tunnels 443/80."""
    m = parse_mode(mode)
    if m == "off":
        return Decision(True, False)
    listed = host_allowed(host, allow)
    if listed:
        return Decision(True, False)
    return Decision(m == "observe", True)


def event_data(host: str, port: int | None, mode: object, allowed: bool) -> dict:
    """Event payload: host/port/mode/blocked only — never a URL, path, query or header,
    which can carry credentials."""
    return {"host": normalize_host(host), "port": port, "mode": parse_mode(mode),
            "blocked": not allowed}


def record(task_id: str, host: str, port: int | None, mode: object,
           allow: Iterable[str]) -> Decision:
    """Decide, and append one `egress_blocked` task event iff the host is not listed
    and the mode is not `off`. Returns the decision for the caller to act on."""
    d = decide(host, port, mode, allow)
    if d.would_block:
        try:
            import store  # lazy: keep this module import-light and side-effect-free
            store.write_or_defer(store.append_event, task_id, EVENT_KIND,
                                 event_data(host, port, mode, d.allowed))
        except Exception as e:  # noqa: BLE001 — logging must never change the decision
            print(f"egress: failed to record {EVENT_KIND} for {task_id}: {e}", file=sys.stderr)
    return d
