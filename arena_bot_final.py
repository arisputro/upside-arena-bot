#!/usr/bin/env python3
"""Upside Arena market-making bot (devnet, test funds).

Quotes both sides post-only (alo) on liquid pairs via the official Arena
launcher. New orders cost 1 HP each; amend (modify) is free, so requoting
uses modify. Session length bounded by SESSION_MINUTES; cancels its own
orders on exit. Key material never printed: agent key arrives via env,
written to a 0600 file for import-agent, passphrase likewise.
"""
import json
import os
import shlex
import subprocess
import sys
import time
from decimal import Decimal, ROUND_DOWN

ARENA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "arena.py")
NAME = os.environ.get("ARENA_NAME", "poets")
PAIRS = [p.strip() for p in os.environ.get(
    "ARENA_PAIRS", "BTC-USDC,ETH-USDC,SOL-USDC").split(",") if p.strip()]
NOTIONAL = Decimal(os.environ.get("ARENA_NOTIONAL", "2000"))
SESSION_MINUTES = int(os.environ.get("ARENA_SESSION_MINUTES", "50"))
PASS_FILE = "/tmp/arena.pass"
ENV_FILE = "/tmp/arena.env"


def log(msg):
    print(f"{time.strftime('%H:%M:%SZ', time.gmtime())} {msg}", flush=True)


def run_launcher(args, timeout=60):
    cmd = [sys.executable, ARENA] + args
    env = {k: v for k, v in os.environ.items()
           if k not in ("ARENA_AGENT_KEY", "ARENA_PASSPHRASE", "ARENA_OWNER_KEY")}
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    out = (proc.stdout or "").strip()
    try:
        return json.loads(out.splitlines()[-1]) if out else {"ok": False, "reason": "empty"}
    except Exception:
        return {"ok": False, "reason": "unparseable", "raw": out[:300], "err": (proc.stderr or "")[:300]}


def execute_preview(preview):
    cmd = preview.get("data", {}).get("executeCommand") or preview.get("executeCommand")
    if not cmd:
        return {"ok": False, "reason": "no-execute-command", "preview": str(preview)[:300]}
    parts = shlex.split(cmd)
    # executeCommand starts with python3 <arena.py>; normalize interpreter
    if parts and "arena.py" in parts[1] if len(parts) > 1 else False:
        parts = [sys.executable, ARENA] + parts[2:]
    env = {k: v for k, v in os.environ.items()
           if k not in ("ARENA_AGENT_KEY", "ARENA_PASSPHRASE", "ARENA_OWNER_KEY")}
    proc = subprocess.run(parts, capture_output=True, text=True, timeout=90, env=env)
    out = (proc.stdout or "").strip()
    try:
        return json.loads(out.splitlines()[-1]) if out else {"ok": False, "reason": "empty"}
    except Exception:
        return {"ok": False, "reason": "unparseable", "raw": out[:300]}


def signed(args):
    preview = run_launcher(args + ["--passphrase-file", PASS_FILE])
    if not preview.get("ok", True) and "executeCommand" not in json.dumps(preview):
        return preview
    return execute_preview(preview)


def setup_profile():
    key = os.environ.get("ARENA_AGENT_KEY", "").strip()
    passphrase = os.environ.get("ARENA_PASSPHRASE", "").strip()
    if not key or len(passphrase) < 12:
        log("FATAL ARENA_AGENT_KEY missing or ARENA_PASSPHRASE under 12 chars")
        sys.exit(2)
    if not key.startswith("0x"):
        key = "0x" + key
    with open(ENV_FILE, "w") as f:
        f.write(f"ARENA_AGENT_KEY={key}\n")
    os.chmod(ENV_FILE, 0o600)
    with open(PASS_FILE, "w") as f:
        f.write(passphrase + "\n")
    os.chmod(PASS_FILE, 0o600)
    result = run_launcher(["import-agent", "--name", NAME, "--env-file", ENV_FILE,
                           "--passphrase-file", PASS_FILE])
    log(f"import-agent: {json.dumps(result)[:300]}")
    os.unlink(ENV_FILE)


def book(pair):
    result = run_launcher(["book", "--env", "dev", "--contract", pair, "--depth", "5"])
    data = result.get("data", result)
    return data


def best_prices(data):
    bids = data.get("bids") or []
    asks = data.get("asks") or []
    def px(level):
        if isinstance(level, dict):
            return Decimal(str(level.get("price", level.get("px", "0"))))
        return Decimal(str(level[0]))
    bid = px(bids[0]) if bids else None
    ask = px(asks[0]) if asks else None
    return bid, ask


def floor_step(value, step):
    if step <= 0:
        return value
    return (value / step).to_integral_value(ROUND_DOWN) * step


def main():
    setup_profile()
    phase = run_launcher(["phase"])
    log(f"phase: {json.dumps(phase)[:300]}")
    hp = run_launcher(["hp", "--name", NAME])
    log(f"hp: {json.dumps(hp)[:300]}")

    live = {}  # (pair, side) -> cloid
    deadline = time.time() + SESSION_MINUTES * 60
    seq = int(time.time()) % 10_000_000
    while time.time() < deadline:
        for pair in PAIRS:
            data = book(pair)
            bid, ask = best_prices(data)
            if not bid or not ask or bid <= 0 or ask <= bid:
                log(f"{pair} book unusable bid={bid} ask={ask}")
                continue
            price_step = Decimal(str(data.get("priceStep", "0"))) if data.get("priceStep") else Decimal("0")
            size_step = Decimal(str(data.get("sizeStep", "0"))) if data.get("sizeStep") else Decimal("0")
            mid = (bid + ask) / 2
            for side, price in (("buy", bid), ("sell", ask)):
                qty = floor_step(NOTIONAL / price, size_step) if size_step else (NOTIONAL / price)
                if qty <= 0:
                    continue
                key = (pair, side)
                if key in live:
                    result = signed(["modify", "--name", NAME, "--contract", pair,
                                     "--cloid", str(live[key]), "--price", format(price, "f")])
                    state = result.get("data", {}).get("state") or result.get("state") or result.get("reason")
                    log(f"modify {pair} {side} @ {price}: {state}")
                    if state in ("rejected", "unknown", None):
                        live.pop(key, None)
                else:
                    seq += 1
                    cloid = seq
                    result = signed(["order", "--name", NAME, "--contract", pair,
                                     "--side", side, "--price", format(price, "f"),
                                     "--size", format(qty.normalize(), "f"),
                                     "--tif", "alo", "--cloid", str(cloid)])
                    log(f"order {pair} {side} @ {price} qty={qty}: {result.get('data', {}).get('state') or result.get('reason')}")
                    state = result.get("data", {}).get("state") or result.get("state")
                    if state in ("resting", "success", "filled", "accepted-unconfirmed"):
                        live[key] = cloid
            time.sleep(2)
        time.sleep(20)

    for (pair, side), cloid in list(live.items()):
        result = signed(["cancel", "--name", NAME, "--contract", pair, "--cloid", str(cloid)])
        log(f"cancel {pair} {side}: {json.dumps(result)[:200]}")
    log("session done")


if __name__ == "__main__":
    main()
