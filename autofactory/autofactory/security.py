"""CVE and KEV verification for a re-pin's declared security patch.

A recipe declares the CVEs its pin carries a patch for under
``metadata.security.cves``; the census carries that list onto the card as
``spec.security.cves`` and never fetches. This module is the only network in the
re-pin path: it resolves each declared CVE to a numeric CVSS score (GitHub
advisories) and to CISA KEV membership, recording the source URL, the fetch
time and the exact field read for every resolution.

The result is a plain JSON block; ``repin.security_tolerance`` turns it into the
band, so a decision replays from the recorded facts. Fail-closed: a CVE that
does not resolve is ``unverified`` and is never evidence, and the block never
widens the band for it. The cache at ``<state_dir>/security/advisories.json`` is
the fetch record, not the decision input; an entry older than 24 hours is
refetched and never reused, and a cache write failure leaves the decision
unchanged.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request

GHSA_URL = "https://api.github.com/advisories"
KEV_URL = (
    "https://www.cisa.gov/sites/default/files/feeds/"
    "known_exploited_vulnerabilities.json"
)
GHSA_FIELD = "cvss.score"
KEV_FIELD = "vulnerabilities[].cveID"
CACHE_VERSION = 1
CACHE_TTL_S = 24 * 3600
TIMEOUT_S = 10.0

Fetch = Callable[[str, float], bytes | str]


def declared(block: Mapping[str, Any] | None) -> list[str]:
    """The CVE ids a ``security`` block declares, in order, without duplicates."""
    if not isinstance(block, Mapping):
        return []
    raw = block.get("cves")
    out: list[str] = []
    for value in raw if isinstance(raw, (list, tuple)) else []:
        cve = str(value or "").strip()
        if cve and cve not in out:
            out.append(cve)
    return out


def cache_path(state_dir: Path | str) -> Path:
    return Path(state_dir) / "security" / "advisories.json"


def _epoch(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fresh(entry: Any, now: float) -> bool:
    at = _epoch(entry.get("fetched_at")) if isinstance(entry, Mapping) else None
    return at is not None and 0.0 <= now - at < CACHE_TTL_S


def _load_cache(state_dir: Path | str | None) -> dict[str, Any]:
    if state_dir is None:
        return {}
    try:
        data = json.loads(cache_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        return {}
    return data


def _save_cache(state_dir: Path | str | None, cache: Mapping[str, Any]) -> None:
    """Write the cache atomically; a failure never changes the decision."""
    if state_dir is None:
        return
    path = cache_path(state_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _fetch_json(url: str, fetch: Fetch | None) -> Any:
    if fetch is not None:
        raw = fetch(url, TIMEOUT_S)
    else:
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "autofactory-repin",
            },
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            raw = response.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return json.loads(raw)


def _ghsa(cve: str, fetch: Fetch | None) -> dict[str, Any] | None:
    """The advisory's numeric CVSS score, or ``None`` when it carries none."""
    url = f"{GHSA_URL}?cve_id={urllib.parse.quote(cve)}"
    data = _fetch_json(url, fetch)
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, Mapping) or str(row.get("cve_id") or "") != cve:
            continue
        cvss = row.get("cvss") if isinstance(row.get("cvss"), Mapping) else {}
        score = cvss.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            continue
        return {
            "cvss": float(score),
            "severity": str(row.get("severity") or ""),
            "source": url,
            "fetched_at": "",
            "field": GHSA_FIELD,
        }
    return None


def _kev_cves(fetch: Fetch | None) -> set[str]:
    data = _fetch_json(KEV_URL, fetch)
    rows = data.get("vulnerabilities") if isinstance(data, Mapping) else None
    return {
        str(row.get("cveID") or "").strip()
        for row in rows or []
        if isinstance(row, Mapping) and str(row.get("cveID") or "").strip()
    }


def verify(
    state_dir: Path | str | None,
    cves: Sequence[str],
    *,
    fetch: Fetch | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Resolve every declared CVE to evidence, or record why it is unverified."""
    declared_list = [str(cve).strip() for cve in cves if str(cve).strip()]
    if not declared_list:
        return {}
    stamp = float(now) if now is not None else datetime.now(timezone.utc).timestamp()
    cache = _load_cache(state_dir)
    advisories = cache.get("advisories")
    advisories = advisories if isinstance(advisories, dict) else {}
    dirty = False

    kev_cache = cache.get("kev") if isinstance(cache.get("kev"), Mapping) else {}
    kev: set[str] | None = None
    if _fresh(kev_cache, stamp):
        kev = {str(cve) for cve in kev_cache.get("cves") or []}
        kev_catalog: dict[str, Any] = {
            "verified": True,
            "source": KEV_URL,
            "field": KEV_FIELD,
            "fetched_at": kev_cache["fetched_at"],
        }
    else:
        try:
            kev = _kev_cves(fetch)
            cache["kev"] = {"fetched_at": _iso(stamp), "cves": sorted(kev)}
            dirty = True
            kev_catalog = {
                "verified": True,
                "source": KEV_URL,
                "field": KEV_FIELD,
                "fetched_at": _iso(stamp),
            }
        except Exception as exc:  # noqa: BLE001 - an unreachable catalog is no evidence
            kev_catalog = {
                "verified": False,
                "source": KEV_URL,
                "reason": f"{type(exc).__name__}: {exc}",
            }

    evidence: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    for cve in declared_list:
        entry = advisories.get(cve) if isinstance(advisories.get(cve), Mapping) else None
        source = f"{GHSA_URL}?cve_id={urllib.parse.quote(cve)}"
        if entry is not None and _fresh(entry, stamp):
            resolved: dict[str, Any] | None = dict(entry)
        else:
            resolved = None
            try:
                resolved = _ghsa(cve, fetch)
            except Exception as exc:  # noqa: BLE001 - record the reason, never guess
                unverified.append(
                    {"cve": cve, "source": source, "reason": f"{type(exc).__name__}: {exc}"}
                )
                continue
            if resolved is None:
                unverified.append(
                    {"cve": cve, "source": source, "reason": "no advisory carries a numeric cvss.score"}
                )
                continue
            resolved["fetched_at"] = _iso(stamp)
            advisories[cve] = dict(resolved)
            dirty = True
        evidence.append(
            {
                "cve": cve,
                "cvss": float(resolved["cvss"]),
                "severity": str(resolved.get("severity") or ""),
                "kev": bool(kev is not None and cve in kev),
                "source": str(resolved.get("source") or source),
                "fetched_at": str(resolved.get("fetched_at") or _iso(stamp)),
                "field": str(resolved.get("field") or GHSA_FIELD),
            }
        )

    if dirty:
        cache.update(
            {"version": CACHE_VERSION, "advisories": advisories}
        )
        _save_cache(state_dir, cache)
    scores = [entry["cvss"] for entry in evidence]
    return {
        "cves": declared_list,
        "evidence": evidence,
        "unverified": unverified,
        "max_cvss": max(scores) if scores else None,
        "kev": any(entry["kev"] for entry in evidence),
        "kev_catalog": kev_catalog,
        "verified_at": _iso(stamp),
    }
