#!/usr/bin/env python3
"""Count Claude Code tokens from local session logs and publish only sums.

Reads  ~/.claude/projects/**/*.jsonl  (only: message id, requestId, usage,
timestamp - never any text/paths/prompts), de-duplicates streamed duplicates,
keeps a local ledger so sums survive Claude Code's log clean-up, and writes
data/tokens.json + assets/tokens.svg + assets/cost.svg (API-equivalent cost at the
list prices in config/stats.config.json; the model id stays in the local ledger).

Stdlib only (no dependencies = no supply-chain surface). No network access.
Nothing but integers and dates is ever written to the repo files.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cards import render_cost_card, render_refresh_card, render_tokens_card  # noqa: E402
from common import (  # noqa: E402
    FIELDS, MACHINE_RE, atomic_write, dump_json, validate_loc, validate_tokens,
)

ROOT = Path(__file__).resolve().parent.parent
MAX_LINE = 50 * 1024 * 1024  # skip absurdly long lines (defence against odd files)
MODEL_RE = re.compile(r"^[a-z0-9.-]{1,48}\Z")


def _n(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10**9 else 0


def load_config() -> dict:
    return json.loads((ROOT / "config" / "stats.config.json").read_text())


def scan(claude_dir: Path, since: str):
    """Yield (key, day, [in, out, cache_read, cache_creation], model, cache_creation_1h) per usage record."""
    for dirpath, dirnames, filenames in os.walk(claude_dir, followlinks=False):
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for fn in filenames:
            if not fn.endswith(".jsonl"):
                continue
            p = os.path.join(dirpath, fn)
            if os.path.islink(p):
                continue
            with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if len(line) > MAX_LINE or '"usage"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    m = d.get("message") if isinstance(d, dict) else None
                    if not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
                        continue
                    mid, rid, ts = m.get("id"), d.get("requestId"), d.get("timestamp")
                    if not (isinstance(mid, str) and isinstance(ts, str) and len(ts) >= 10):
                        continue
                    day = ts[:10]
                    if day < since:
                        continue
                    u = m["usage"]
                    vals = [_n(u.get(k, 0)) for k in ("input_tokens", "output_tokens",
                                                      "cache_read_input_tokens", "cache_creation_input_tokens")]
                    cc = u.get("cache_creation")
                    c1h = min(_n(cc.get("ephemeral_1h_input_tokens", 0)), vals[3]) if isinstance(cc, dict) else 0
                    model = m.get("model")
                    yield (f"{mid}|{rid}", day, vals,
                           model if isinstance(model, str) and MODEL_RE.match(model) else None, c1h)


def cost(ledger: dict, prices: dict) -> tuple[dict, dict, int]:
    """API-equivalent cost in cents: ({family: cents}, {day: cents}, entries without a price).

    prices: model id prefix -> USD per million tokens [input, output, cache read, 5m write, 1h write].
    Entries without a priced model (logs gone before the model was recorded, or a model missing
    from the table) get the average per-field rate of the priced ones, as family "estimated".
    """
    usd_sum, tok_sum = [0.0] * 4, [0] * 4
    fam: dict[str, float] = {}
    daily: dict[str, float] = {}
    unpriced = []
    for e in ledger.values():
        model = e[5] if len(e) > 5 else None
        key = max((k for k in prices if model and model.startswith(k)), key=len, default=None)
        if key is None:
            unpriced.append(e)
            continue
        p, c1h = prices[key], e[6]
        usd = [e[1] * p[0], e[2] * p[1], e[3] * p[2], (e[4] - c1h) * p[3] + c1h * p[4]]
        for i in range(4):
            usd_sum[i] += usd[i]
            tok_sum[i] += e[1 + i]
        f = key.split("-")[1]
        fam[f] = fam.get(f, 0) + sum(usd)
        daily[e[0]] = daily.get(e[0], 0) + sum(usd)
    rate = [u / t if t else 0 for u, t in zip(usd_sum, tok_sum)]
    for e in unpriced:
        usd = sum(v * r for v, r in zip(e[1:5], rate))
        fam["estimated"] = fam.get("estimated", 0) + usd
        daily[e[0]] = daily.get(e[0], 0) + usd

    def cents(x: float) -> int:  # tokens * USD-per-million -> cents
        return round(x / 1e4)

    return ({k: cents(v) for k, v in fam.items() if cents(v)},
            {k: cents(v) for k, v in sorted(daily.items())},
            sum(1 for e in unpriced if len(e) > 5 and e[5]))


def main() -> int:
    cfg = load_config()
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--machine", default=os.environ.get("CLAUDE_STATS_MACHINE", cfg["tokens"]["default_machine"]))
    ap.add_argument("--claude-dir", default=os.path.expanduser("~/.claude/projects"))
    ap.add_argument("--state-dir", default=os.path.expanduser("~/.claude-profile-stats"))
    ap.add_argument("--data", default=str(ROOT / "data" / "tokens.json"))
    ap.add_argument("--svg-dir", default=str(ROOT / "assets"))
    ap.add_argument("--no-write", action="store_true", help="only print the sums")
    a = ap.parse_args()

    if not MACHINE_RE.match(a.machine):
        print("invalid machine name", file=sys.stderr)
        return 2
    since = cfg["since"]

    # 1) ledger (local only, outside the repo): key -> [day, in, out, cr, cc, model, cc_1h]
    #    (entries written before the cost card have only the first five fields)
    state_dir = Path(a.state_dir)
    ledger_path = state_dir / f"ledger-{a.machine}.json"
    ledger: dict = {}
    if ledger_path.exists():
        ledger = json.loads(ledger_path.read_text())

    for key, day, vals, model, c1h in scan(Path(a.claude_dir), since):
        old = ledger.get(key)
        if old:  # streamed duplicates can only grow -> keep the max per field
            day, vals = old[0], [max(x, y) for x, y in zip(old[1:5], vals)]
            if len(old) > 5:
                model, c1h = model or old[5], max(c1h, old[6])
        ledger[key] = [day, *vals, model, c1h]

    # 2) aggregate per day
    daily: dict[str, list[int]] = {}
    for e in ledger.values():
        acc = daily.setdefault(e[0], [0, 0, 0, 0])
        for i, v in enumerate(e[1:5]):
            acc[i] += v
    mach = {f: sum(v[i] for v in daily.values()) for i, f in enumerate(FIELDS)}
    mach["daily"] = dict(sorted(daily.items()))
    families, cost_daily, unpriced = cost(ledger, cfg["cost"]["usd_per_mtok"])
    mach["cost"] = {"families": families, "daily": cost_daily}

    # 3) merge into the public JSON (keeps other machines untouched)
    data_path = Path(a.data)
    machines = {}
    if data_path.exists():
        machines = json.loads(data_path.read_text()).get("machines", {})
    machines[a.machine] = mach
    total = {f: sum(m[f] for m in machines.values()) for f in FIELDS}
    total_cost: dict[str, int] = {}
    for m in machines.values():
        for f, c in m.get("cost", {}).get("families", {}).items():
            total_cost[f] = total_cost.get(f, 0) + c
    out = validate_tokens({
        "schema": 1,
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "since": since,
        "machines": machines,
        "total": total,
        "cost": total_cost,
    })

    print(f"[{a.machine}] messages={len(ledger)} days={len(daily)} "
          f"input={mach['input']} output={mach['output']} "
          f"cache_read={mach['cache_read']} cache_creation={mach['cache_creation']} "
          f"cost_cents={sum(families.values())} unpriced={unpriced}")
    if a.no_write:
        return 0

    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    atomic_write(ledger_path, json.dumps(ledger), mode=0o600)
    atomic_write(data_path, dump_json(out))
    svg_dir = Path(a.svg_dir)
    atomic_write(svg_dir / "tokens.svg", render_tokens_card(out))
    atomic_write(svg_dir / "cost.svg", render_cost_card(out))
    loc_p = data_path.parent / "loc.json"  # refresh card needs both pipelines' timestamps
    loc = validate_loc(json.loads(loc_p.read_text())) if loc_p.exists() else None
    atomic_write(svg_dir / "refresh.svg", render_refresh_card(loc, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
