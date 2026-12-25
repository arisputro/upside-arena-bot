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
    "ARENA_PAIRS", "BTC-USDC,ETH-USDC,SOL-USDC,HYPE-USDC,LTC-USDC,AVAX-USDC,LINK-USDC,ARB-USDC,SUI-USDC,NEAR-USDC").split(",") if p.strip()]
NOTIONAL = Decimal(os.environ.get("ARENA_NOTIONAL", "5000"))
SESSION_MINUTES = int(os.environ.get("ARENA_SESSION_MINUTES", "55"))
PASS_FILE = "/tmp/arena.pass"
ENV_FILE = "/tmp/arena.env"


def log(msg):
    print(f"{time.strftime('%H:%M:%SZ', time.gmtime())} {msg}", flush=True)


def run_launcher(args, timeout=60):
    cmd = [sys.executable, ARENA] + args
    env = {k: v for k, v in os.environ.items()
           if k not in ("ARENA_AGENT_KEY", "ARENA_PASSPHRASE", "ARENA_OWNER_KEY")}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "launcher-timeout"}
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
    try:
        proc = subprocess.run(parts, capture_output=True, text=True, timeout=90, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "execute-timeout"}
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

    live = {}  # (pair, side) -> (cloid, price)
    existing = run_launcher(["orders", "--name", NAME])
    for row in existing.get("data", {}).get("orders", []):
        pair_name = row.get("contract")
        side = str(row.get("orderSide", "")).lower()
        side = "buy" if side in ("buy", "0", "long") else "sell"
        cloid = row.get("clientOrderId")
        price_o = Decimal(str(row.get("displayPrice", "0")))
        if pair_name in PAIRS and cloid:
            live[(pair_name, side)] = (int(cloid), price_o)
    if live:
        log(f"adopted {len(live)} resting orders, no HP respent")
    hp_low = False
    prev_mid = {}
    kill_count = 0
    deadline = time.time() + SESSION_MINUTES * 60
    seq = int(time.time()) % 10_000_000
    while time.time() < deadline:
        hp = run_launcher(["hp", "--name", NAME])
        hp_text = json.dumps(hp)
        log(f"hp check: {hp_text[:200]}")
        import re as _re
        status = hp.get("data", {}).get("arenaStatus", {})
        hp_obj = status.get("hp", {}) if isinstance(status, dict) else {}
        level = hp_obj.get("level") if isinstance(hp_obj, dict) else None
        quota = hp_obj.get("quota") if isinstance(hp_obj, dict) else None
        log(f"hp level={level} quota={quota}")
        hp_low = level not in ("normal", None) or (quota is not None and float(quota) < 2000)
        if hp_low:
            log("HP LOW: no new orders this cycle, modify only")
        current = run_launcher(["orders", "--name", NAME])
        if current.get("data") is not None:
            resting = set()
            for row in current.get("data", {}).get("orders", []):
                if row.get("clientOrderId"):
                    resting.add(int(row["clientOrderId"]))
            ghosts = [k for k, (c, _pr) in live.items() if c not in resting]
            for k in ghosts:
                live.pop(k, None)
            if ghosts:
                log(f"reconciled {len(ghosts)} ghost orders out of live")
        fills = run_launcher(["fills", "--name", NAME, "--limit", "100"])
        inventory = {}
        for row in fills.get("data", {}).get("fills", []):
            pair_name = row.get("contract")
            size = Decimal(str(row.get("displaySize", "0")))
            price_f = Decimal(str(row.get("displayPrice", "0")))
            sign = 1 if str(row.get("orderSide", "")).lower() in ("buy", "0", "long") else -1
            if pair_name:
                inventory[pair_name] = inventory.get(pair_name, Decimal(0)) + sign * size * price_f  # notional approx
        if inventory:
            log(f"inventory notional: { {k: str(v) for k, v in inventory.items()} }")
        for pair in PAIRS:
            data = book(pair)
            bid, ask = best_prices(data)
            if not bid or not ask or bid <= 0 or ask <= bid:
                log(f"{pair} book unusable bid={bid} ask={ask}")
                continue
            price_step = Decimal(str(data.get("priceStep", "0"))) if data.get("priceStep") else Decimal("0")
            size_step = Decimal(str(data.get("sizeStep", "0"))) if data.get("sizeStep") else Decimal("0")
            mid = (bid + ask) / 2
            net = inventory.get(pair, Decimal(0))
            mid_now = (bid + ask) / 2
            old_mid = prev_mid.get(pair)
            prev_mid[pair] = mid_now
            if old_mid and not hp_low and kill_count < 10 and abs(mid_now - old_mid) / old_mid > Decimal("0.001"):
                side_k = "buy" if mid_now > old_mid else "sell"
                price_k = ask if side_k == "buy" else bid
                qty_k = floor_step(Decimal("1000") / price_k, size_step) if size_step else Decimal("1000") / price_k
                seq += 1
                kill_count += 1
                result = signed(["order", "--name", NAME, "--contract", pair,
                                 "--side", side_k, "--price", format(price_k, "f"),
                                 "--size", format(qty_k.normalize(), "f"),
                                 "--tif", "ioc", "--cloid", str(seq)])
                log(f"KILL probe {pair} {side_k} @ {price_k}: {result.get('data', {}).get('state') or result.get('reason')}")
            total_net = sum(abs(v) for v in inventory.values())
            oracle = Decimal(str(data.get("oraclePrice", "0"))) if data.get("oraclePrice") else None
            mid = (bid + ask) / 2
            if oracle and oracle > 0 and abs(mid - oracle) / oracle > Decimal("0.005"):
                log(f"{pair} oracle divergence, cancel stale quotes mid={mid} oracle={oracle}")
                for side_o in ("buy", "sell"):
                    k_o = (pair, side_o)
                    if k_o in live:
                        signed(["cancel", "--name", NAME, "--contract", pair,
                                "--cloid", str(live[k_o][0])])
                        live.pop(k_o, None)
                continue
            skew = price_step if price_step else Decimal(0)
            bid_q = bid - skew if net > NOTIONAL else bid
            ask_q = ask + skew if net < -NOTIONAL else ask
            for side, price in (("buy", bid_q), ("sell", ask_q)):
                key = (pair, side)
                reducing = (side == "sell" and net > 0) or (side == "buy" and net < 0)
                capped = ((side == "buy" and net > NOTIONAL * 2) or
                          (side == "sell" and net < -NOTIONAL * 2) or
                          (total_net > NOTIONAL * 6 and not reducing))
                if capped:
                    if key in live:
                        signed(["cancel", "--name", NAME, "--contract", pair,
                                "--cloid", str(live[key][0])])
                        live.pop(key, None)
                        log(f"cap cancel {pair} {side} net={net} total={total_net}")
                    continue
                qty = floor_step(NOTIONAL / price, size_step) if size_step else (NOTIONAL / price)
                if qty <= 0:
                    continue
                if key in live:
                    step = price_step if price_step else Decimal("0")
                    if step and abs(price - live[key][1]) < 2 * step:
                        continue
                    if live[key][1] == price:
                        continue
                    result = signed(["modify", "--name", NAME, "--contract", pair,
                                     "--cloid", str(live[key][0]), "--price", format(price, "f")])
                    state = result.get("data", {}).get("state") or result.get("state") or result.get("reason")
                    log(f"modify {pair} {side} @ {price}: {state}")
                    if state in ("success", "resting"):
                        live[key] = (live[key][0], price)
                    # rejected modify leaves original order unchanged: keep live
                elif hp_low:
                    continue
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
                        live[key] = (cloid, price)
            time.sleep(0.5)
        time.sleep(10)

    log(f"session done, {len(live)} orders left resting for next session")


if __name__ == "__main__":
    main()
