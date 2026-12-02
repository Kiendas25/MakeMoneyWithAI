"""The orchestrator: a coach that learns from every agent in a runs folder.

    python -m crypto_agent.orchestrator --runs <folder>            # every 15 min
    python -m crypto_agent.orchestrator --runs <folder> --once     # one pass

Each pass it

1. **reads** every agent's Brain 1 (read-only): closed trades, the candles each
   trade lived through, champions and their hold-out fitness;
2. **diagnoses** every closed trade - not just "won/lost" but *why*: did costs
   eat a small win, did it give back a profit it had, was it wrong from the
   first bar, did a target or trailing stop bank the move - using the trade's
   maximum favourable / adverse excursion rebuilt from stored candles;
3. **aggregates** across agents (timeframe, side, regime, exit reason, the
   module that led the entry) and writes advice in plain Portuguese, each line
   backed by a sample count - below ``MIN_SAMPLES`` it says there is not enough
   data instead of guessing;
4. **shares** knowledge, but never by reaching into a running agent's
   database: it *drops* files the agents pick up themselves -
   ``immigrants.json`` (other agents' proven champions, which evolution then
   has to re-earn on its own hold-out; nothing is promoted by fiat) and
   ``shared_lessons.json`` (cross-agent patterns with enough samples, which
   enter Brain 2 as evidence and so shape the memory veto and sizing).

Output: ``<runs>/_orchestrator/report.json`` (Mission Control shows it) and
``relatorio.md``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sqlite3
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

log = logging.getLogger("crypto_agent.orchestrator")

MIN_SAMPLES = 8           # below this, a group gets "not enough data"
SHARE_MIN_SAMPLES = 12    # a pattern must hold over this many trades to be shared
IMMIGRANT_MIN_TRADES = 6  # live trades a champion needs before it is exported
OUT_DIR = "_orchestrator"
IMMIGRANTS_FILE = "immigrants.json"
LESSONS_FILE = "shared_lessons.json"


# ---------------------------------------------------------------- reading
def _connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def discover(root: Path) -> List[Path]:
    return sorted(d for d in root.iterdir()
                  if d.is_dir() and not d.name.startswith("_")
                  and (d / "data" / "brain1_episodic.sqlite3").exists())


def _cfg(folder: Path) -> Dict[str, Any]:
    p = folder / "config.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def round_trip(cfg: Dict[str, Any]) -> float:
    return 2.0 * (float(cfg.get("fee_bps", 10.0)) + float(cfg.get("slippage_bps", 5.0))) / 10_000.0


LEAD_RE = re.compile(r"led by (\w+)")


def read_agent(folder: Path) -> Dict[str, Any]:
    cfg = _cfg(folder)
    tf = cfg.get("timeframe", "?")
    conn = _connect(folder / "data" / "brain1_episodic.sqlite3")
    try:
        trades = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY exit_ts")]
        for t in trades:
            bars = conn.execute(
                "SELECT high, low FROM candles WHERE symbol=? AND timeframe=? AND ts > ? AND ts <= ?",
                (t["symbol"], tf, t["entry_ts"], t["exit_ts"])).fetchall()
            # entry_ts is the open time of the bar whose close was the fill, so
            # that bar's range happened before the trade and is excluded.
            t["bars"] = len(bars)
            long = t["side"] == "long"
            e = t["entry_price"]
            if bars and e > 0:
                hi = max(b["high"] for b in bars)
                lo = min(b["low"] for b in bars)
                t["mfe"] = (hi / e - 1) if long else (1 - lo / e)
                t["mae"] = (lo / e - 1) if long else (1 - hi / e)
            else:
                t["mfe"] = t["mae"] = None
            m = LEAD_RE.search(t.get("reason_open") or "")
            t["lead"] = m.group(1) if m else "?"
            t["agent"] = folder.name
            t["timeframe"] = tf
            t["explore"] = (t.get("reason_open") or "").startswith("explore ")
        why_not = why_not_trading(conn)
        champions = champion_track_record(conn, trades)
        champ = conn.execute("""SELECT id, genes, oos_fitness, fitness FROM genomes
                                WHERE status='champion' ORDER BY created_at DESC LIMIT 1""").fetchone()
        champion = None
        if champ:
            genes = json.loads(champ["genes"])
            champion = {"id": champ["id"], "genes": genes.get("genes", genes),
                        "oos_fitness": champ["oos_fitness"], "fitness": champ["fitness"]}
    finally:
        conn.close()
    return {"name": folder.name, "timeframe": tf, "cfg": cfg, "trades": trades,
            "champion": champion, "round_trip": round_trip(cfg), "why_not": why_not,
            "champions": champions}


# ---------------------------------------------------------------- why not trading
_RISK_LABELS = (
    ("already holding", "limite de posições abertas"),
    ("would hold", "limite de exposição (moedas correlacionadas)"),
    ("cooling down", "pausa depois de uma perda"),
    ("daily trade cap", "limite de trades por dia"),
    ("daily loss limit", "limite de perda diária"),
    ("size below minimum", "tamanho abaixo do mínimo"),
    ("halted", "kill switch ativo"),
    ("shorting disabled", "shorts desligados"),
)


def decision_bucket(action: str, reason: str) -> Optional[str]:
    """Why an entry did (or did not) happen, in one stable Portuguese label.

    Returns None for decisions that are not about entering (holds, exits).
    """
    act = (action or "").lower()
    text = (reason or "").lower()
    if act.startswith("open:"):
        return "abriu trade"
    if act.startswith("close:") or act in ("hold", "waiting"):
        return None
    if act == "veto:risk":
        if " | " not in text:
            return "risco (motivo não registado)"
        head = text.split(" | ", 1)[0]
        return next((lbl for key, lbl in _RISK_LABELS if head.startswith(key)), f"risco: {head[:40]}")
    if act == "veto:memory":
        return "a memória vetou (setups parecidos perderam)"
    if act == "veto:metafilter":
        return "o filtro de entradas vetou"
    if act == "veto:radar":
        return "o radar bloqueou (evento)"
    if act == "flat":
        if text.startswith("warming up"):
            return "a aquecer indicadores"
        if "cost floor" in text:
            return "alvo não paga as taxas"
        if "above genome ceiling" in text:
            return "volatilidade acima do limite"
        if "stands aside" in text:
            return "fica de fora em mercado lateral"
        if text.startswith("stand aside") or text.startswith("probe target"):
            return "sinal fraco (abaixo do limiar)"
        return " ".join(text.split()[:4]) or "sem sinal"
    return act


def why_not_trading(conn: sqlite3.Connection, window: int = 1000) -> List[List[Any]]:
    """Share of each entry outcome over the last ``window`` decisions."""
    rows = conn.execute(
        "SELECT action, reason FROM decisions WHERE id > "
        "(SELECT COALESCE(MAX(id), 0) - ? FROM decisions)", (window,)).fetchall()
    counts: Dict[str, int] = defaultdict(int)
    for r in rows:
        b = decision_bucket(r[0], r[1])
        if b:
            counts[b] += 1
    total = sum(counts.values())
    return [[k, round(v / total, 3), v] for k, v in
            sorted(counts.items(), key=lambda kv: -kv[1])] if total else []


# ---------------------------------------------------------------- does evolution hold up live?
LIVE_CHECK_MIN = 10   # live trades a champion needs before its record counts


def champion_track_record(conn: sqlite3.Connection, trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every champion (current and retired) next to what it did with real fills.

    The promotion gate scores candidates on a hold-out window, but the best of
    many candidates on the same window is partly luck. Live trades are the
    only fully out-of-sample verdict, so each champion's hold-out score is set
    beside its live result.
    """
    rows = conn.execute("""SELECT id, generation, oos_fitness, status, created_at FROM genomes
                           WHERE status IN ('champion','retired') ORDER BY created_at""").fetchall()
    by_genome: Dict[str, List[float]] = defaultdict(list)
    for t in trades:
        by_genome[t["genome_id"]].append(t["pnl_pct"])
    out = []
    for r in rows:
        pnl = by_genome.get(r[0], [])
        out.append({"id": r[0], "generation": r[1], "oos": r[2], "status": r[3], "since": r[4],
                    "live_n": len(pnl),
                    "live_avg_pct": round(sum(pnl) / len(pnl) * 100, 3) if pnl else None,
                    "live_win_rate": round(sum(p > 0 for p in pnl) / len(pnl), 3) if pnl else None})
    return out


def evolution_verdict(agents: List[Dict[str, Any]]) -> Dict[str, Any]:
    judged = [c for a in agents for c in a["champions"]
              if c["live_n"] >= LIVE_CHECK_MIN and (c["oos"] or 0) > 0]
    held = [c for c in judged if c["live_avg_pct"] > 0]
    pending = sum(1 for a in agents for c in a["champions"]
                  if 0 < c["live_n"] < LIVE_CHECK_MIN or (c["status"] == "champion" and c["live_n"] == 0))
    if not judged:
        text = (f"Ainda nenhum campeão tem {LIVE_CHECK_MIN} trades reais fechadas; "
                f"{pending} à espera de prova em live.")
    elif len(held) * 2 >= len(judged):
        text = (f"{len(held)} de {len(judged)} campeões com nota positiva também ganham em live: "
                "a evolução está a escolher bem.")
    else:
        text = (f"Só {len(held)} de {len(judged)} campeões com nota positiva ganham em live: "
                "a nota do teste está a enganar (sobreajuste); a escolha de campeões precisa de ser mais exigente.")
    return {"judged": len(judged), "held_live": len(held), "pending": pending, "text": text}


# ---------------------------------------------------------------- diagnosis
def diagnose(t: Dict[str, Any], rt: float) -> str:
    """One label for why a trade ended the way it did.

    ``rt`` is the round-trip cost (fees + slippage, both sides) as a fraction;
    ``mfe`` is the best unrealised move the trade ever had, from stored bars.
    """
    net = t["pnl_pct"]
    gross = net + rt
    mfe = t.get("mfe")
    reason = t.get("reason_close") or ""
    if net > 0:
        if reason == "take_profit":
            return "alvo atingido"
        if reason == "trailing_stop":
            return "trailing guardou o lucro"
        if reason == "signal_flip":
            return "saiu com lucro quando o sinal virou"
        return "ganhou por outro motivo"
    if gross > 0:
        return "as taxas comeram um ganho pequeno"
    if mfe is not None and mfe >= 1.5 * rt:
        return "estava a ganhar e devolveu"
    if mfe is not None and mfe < rt:
        return "errado desde o início"
    if reason == "time_stop":
        return "não andou (saiu por tempo)"
    return "perdeu por outro motivo"


def _stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if not n:
        return {"n": 0}
    pnl = [r["pnl_pct"] for r in rows]
    return {"n": n, "win_rate": round(sum(p > 0 for p in pnl) / n, 3),
            "avg_pct": round(sum(pnl) / n * 100, 3), "sum_pct": round(sum(pnl) * 100, 3)}


def group(rows: Iterable[Dict[str, Any]], key) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        out[key(r)].append(r)
    return {k: _stats(v) for k, v in sorted(out.items())}


def _gave_back(losers: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Losers that had a real profit first: how many, and how big it was."""
    rows = [t for t in losers if t["diagnosis"] == "estava a ganhar e devolveu"]
    return {"n": len(rows), "avg_mfe_pct": round(sum(t["mfe"] for t in rows) / len(rows) * 100, 3)
            if rows else None}


def _capture(winners: List[Dict[str, Any]]) -> Optional[float]:
    """Share of the best open profit that winners actually banked (1.0 = sold the top)."""
    shares = [t["pnl_pct"] / t["mfe"] for t in winners if t.get("mfe")]
    return round(sum(shares) / len(shares), 3) if shares else None


def advice(trades: List[Dict[str, Any]], diag_share: Dict[str, float],
           by_tf: Dict[str, Dict[str, Any]], by_side_regime: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Plain-language advice; every item carries its evidence count."""
    tips: List[Dict[str, Any]] = []
    losers = [t for t in trades if t["pnl_pct"] <= 0]
    n_l = len(losers)
    if len(trades) < MIN_SAMPLES:
        return [{"text": f"Ainda só há {len(trades)} trades fechadas em todos os agentes; "
                         f"preciso de pelo menos {MIN_SAMPLES} para tirar conclusões.", "n": len(trades)}]
    if n_l >= MIN_SAMPLES:
        give = diag_share.get("estava a ganhar e devolveu", 0)
        fee = diag_share.get("as taxas comeram um ganho pequeno", 0)
        wrong = diag_share.get("errado desde o início", 0)
        if give >= 0.3:
            tips.append({"text": f"{give:.0%} das perdas estiveram a ganhar antes de fechar: o lucro "
                                 "devia ser protegido mais cedo (trailing mais apertado ou alvo mais perto).",
                         "n": n_l, "hint": REFLECTIONS["estava a ganhar e devolveu"][1]})
        if fee >= 0.3:
            tips.append({"text": f"{fee:.0%} das perdas eram ganhos que as taxas comeram: os movimentos "
                                 "apanhados são pequenos demais para o custo; alvos maiores ou velas maiores.",
                         "n": n_l, "hint": REFLECTIONS["as taxas comeram um ganho pequeno"][1]})
        if wrong >= 0.4:
            tips.append({"text": f"{wrong:.0%} das perdas foram erradas desde a primeira vela: as entradas "
                                 "estão a ser fracas; exigir um sinal mais forte para entrar.",
                         "n": n_l, "hint": REFLECTIONS["errado desde o início"][1]})
    ranked = [(k, v) for k, v in by_tf.items() if v["n"] >= MIN_SAMPLES]
    if len(ranked) >= 2:
        ranked.sort(key=lambda kv: -kv[1]["avg_pct"])
        best, worst = ranked[0], ranked[-1]
        tips.append({"text": f"Melhor timeframe até agora: {best[0]} ({best[1]['avg_pct']:+.2f}% por trade, "
                             f"{best[1]['n']} trades); pior: {worst[0]} ({worst[1]['avg_pct']:+.2f}%, "
                             f"{worst[1]['n']} trades).", "n": best[1]["n"] + worst[1]["n"]})
    for key, s in by_side_regime.items():
        if s["n"] >= SHARE_MIN_SAMPLES and s["avg_pct"] < -0.1 and s["win_rate"] < 0.35:
            side, regime = key.split(" @ ")
            tips.append({"text": f"Evitar {side} em '{regime}': {s['n']} trades, {s['avg_pct']:+.2f}% "
                                 f"por trade, só {s['win_rate']:.0%} ganhas.", "n": s["n"]})
        elif s["n"] >= SHARE_MIN_SAMPLES and s["avg_pct"] > 0.1 and s["win_rate"] >= 0.5:
            side, regime = key.split(" @ ")
            tips.append({"text": f"{side} em '{regime}' está a funcionar: {s['n']} trades, "
                                 f"{s['avg_pct']:+.2f}% por trade.", "n": s["n"]})
    if not tips:
        tips.append({"text": "Nenhum padrão forte ainda: os resultados estão dentro do ruído.", "n": len(trades)})
    return tips


# ---------------------------------------------------------------- sharing
# Advice that maps to a mutation direction. Text is fixed per pattern so that
# re-sharing updates the same memory in place instead of piling up copies, and
# it uses the words ``EvolutionEngine.gene_nudges`` recalls with.
REFLECTIONS = {
    "estava a ganhar e devolveu": (
        "orchestrator: across agents losing trades often gave back open profit - "
        "tighten the trailing stop and take profit", {"trail_atr_mult": -0.6, "tp_atr_mult": -0.4}),
    "as taxas comeram um ganho pequeno": (
        "orchestrator: across agents fees ate small winners - raise the take profit "
        "and the entry threshold so each trade is worth its cost", {"tp_atr_mult": 0.6, "entry_threshold": 0.4}),
    "errado desde o início": (
        "orchestrator: across agents many trades were wrong from the first bar - "
        "raise the entry threshold", {"entry_threshold": 0.7}),
}
SHARE_MIN_SHARE = 0.3     # a loss pattern must explain this share of losers


def shared_lessons(by_side_regime: Dict[str, Dict[str, Any]], loss_diag: Dict[str, float],
                   n_losers: int) -> List[Dict[str, Any]]:
    """Cross-agent patterns strong enough to put into every Brain 2.

    Regime lessons are written in the vocabulary of ``context_text`` so the
    entry-time recall finds them, with ``side``/``avg_pct``/``samples`` so the
    memory bias weighs them like any other evidence. Reflection lessons carry
    ``gene_hints`` that steer mutation. Numbers live in ``meta`` only: the text
    is stable, so a re-share refreshes the memory rather than duplicating it.
    """
    out = []
    for key, s in by_side_regime.items():
        if s["n"] < SHARE_MIN_SAMPLES:
            continue
        side, regime = key.split(" @ ")
        out.append({
            "text": f"{side} in regime '{regime}': outcome across all agents (orchestrator)",
            "kind": "regime", "weight": 1.0,
            "meta": {"side": side, "regime": regime, "avg_pct": s["avg_pct"] / 100.0,
                     "win_rate": s["win_rate"], "samples": s["n"], "source": "orchestrator"},
        })
    if n_losers >= SHARE_MIN_SAMPLES:
        for diag, share in loss_diag.items():
            if diag in REFLECTIONS and share >= SHARE_MIN_SHARE:
                text, hints = REFLECTIONS[diag]
                out.append({"text": text, "kind": "reflection", "weight": 1.0,
                            "meta": {"gene_hints": hints, "share": share, "losers": n_losers,
                                     "source": "orchestrator"}})
    return out


def immigrants_for(target: str, agents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Champions from *other* agents that have earned an export: a positive
    hold-out and enough live trades that made money on net."""
    out = []
    for a in agents:
        if a["name"] == target or not a["champion"]:
            continue
        live = a["trades"]
        net = sum(t["pnl_pct"] for t in live)
        if (a["champion"]["oos_fitness"] or 0) > 0 and len(live) >= IMMIGRANT_MIN_TRADES and net > 0:
            out.append({"from": a["name"], "genome_id": a["champion"]["id"],
                        "genes": a["champion"]["genes"], "oos_fitness": a["champion"]["oos_fitness"],
                        "live_trades": len(live), "live_net_pct": round(net * 100, 3)})
    return out


def _digest(payload: Any) -> str:
    return hashlib.sha1(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _drop(path: Path, payload: Any) -> None:
    """Atomic write: the agent never reads half a file."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------- one pass
def run_once(root: Path, share: bool = True, now: Optional[float] = None) -> Dict[str, Any]:
    now = now or time.time()
    agents = []
    for folder in discover(root):
        try:
            agents.append(read_agent(folder))
        except sqlite3.Error as exc:
            log.warning("orchestrator: cannot read %s: %s", folder.name, exc)
    trades: List[Dict[str, Any]] = []
    for a in agents:
        for t in a["trades"]:
            t["diagnosis"] = diagnose(t, a["round_trip"])
            trades.append(t)
    losers = [t for t in trades if t["pnl_pct"] <= 0]
    winners = [t for t in trades if t["pnl_pct"] > 0]
    def share_of(rows):
        c: Dict[str, int] = defaultdict(int)
        for r in rows:
            c[r["diagnosis"]] += 1
        return {k: round(v / len(rows), 3) for k, v in sorted(c.items(), key=lambda kv: -kv[1])} if rows else {}
    by_tf = group(trades, lambda t: t["timeframe"])
    by_side_regime = group(trades, lambda t: f"{t['side']} @ {t['regime']}")
    loss_diag = share_of(losers)
    report: Dict[str, Any] = {
        "generated_at": int(now * 1000),
        "agents": [{"name": a["name"], "timeframe": a["timeframe"], **_stats(a["trades"]),
                    "champion_oos": (a["champion"] or {}).get("oos_fitness"),
                    "why_not": a["why_not"][:5]} for a in agents],
        "totals": _stats(trades),
        "why_losing": loss_diag,
        "why_winning": share_of(winners),
        "by_timeframe": by_tf,
        "by_side_regime": by_side_regime,
        "by_exit": group(trades, lambda t: t["reason_close"]),
        "by_mode": group(trades, lambda t: "exploração" if t.get("explore") else "campeão"),
        "by_lead_module": group(trades, lambda t: t["lead"]),
        "gave_back": _gave_back(losers),
        "winners_capture": _capture(winners),
        "advice": advice(trades, loss_diag, by_tf, by_side_regime),
        "evolution": evolution_verdict(agents),
        "champions": {a["name"]: a["champions"][-4:] for a in agents},
        "recent": [{k: t.get(k) for k in ("agent", "symbol", "side", "pnl_pct", "mfe", "reason_close",
                                          "diagnosis", "exit_ts", "regime")}
                   for t in sorted(trades, key=lambda t: -t["exit_ts"])[:15]],
        "shared": {},
    }
    out = root / OUT_DIR
    out.mkdir(exist_ok=True)
    if share:
        state_path = out / "state.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        sent = state.setdefault("sent", {})
        # Only the exchange agents share genomes and market lessons: a
        # memecoin sniper's rules are not a genome, and pump.fun launches say
        # nothing about BTC regimes (nor the reverse).
        cross = [a for a in agents if a["cfg"].get("kind") != "memecoin"]
        cross_trades = [t for a in cross for t in a["trades"]]
        cross_losers = [t for t in cross_trades if t["pnl_pct"] <= 0]
        lessons = shared_lessons(group(cross_trades, lambda t: f"{t['side']} @ {t['regime']}"),
                                 share_of(cross_losers), len(cross_losers))
        # Re-share only when the evidence moved (a sample count changed), so a
        # quiet market does not reinforce the same memory every 15 minutes.
        lesson_key = _digest([(l["text"], l["meta"].get("samples"), l["meta"].get("losers"))
                              for l in lessons])
        for a in cross:
            data = root / a["name"] / "data"
            mine = sent.setdefault(a["name"], {"lessons": "", "genomes": []})
            imms = [i for i in immigrants_for(a["name"], cross)
                    if i["genome_id"] not in mine["genomes"]]
            if imms:
                _drop(data / IMMIGRANTS_FILE, imms)
                mine["genomes"] = (mine["genomes"] + [i["genome_id"] for i in imms])[-50:]
            new_lessons = bool(lessons) and mine["lessons"] != lesson_key
            if new_lessons:
                _drop(data / LESSONS_FILE, lessons)
                mine["lessons"] = lesson_key
            report["shared"][a["name"]] = {"immigrants": [i["from"] for i in imms],
                                           "lessons": len(lessons) if new_lessons else 0}
        _drop(state_path, state)
    _drop(out / "report.json", report)
    (out / "relatorio.md").write_text(render_md(report), encoding="utf-8")
    return report


def render_md(r: Dict[str, Any]) -> str:
    lines = [f"# Relatório do orquestrador - {time.strftime('%Y-%m-%d %H:%M', time.localtime(r['generated_at'] / 1000))}", ""]
    t = r["totals"]
    lines.append(f"**Trades fechadas (todos os agentes):** {t.get('n', 0)}"
                 + (f" · acerto {t['win_rate']:.0%} · média {t['avg_pct']:+.3f}%/trade" if t.get("n") else ""))
    lines += ["", "## Conselhos", *[f"- {a['text']} _(base: {a['n']} trades)_" for a in r["advice"]]]
    lines += ["", "## A evolução confirma-se em live?", f"- {r['evolution']['text']}"]
    for name, champs in r["champions"].items():
        for c in champs:
            live = (f"{c['live_n']} trades, {c['live_avg_pct']:+.3f}%/trade" if c["live_n"] else "sem trades fechadas")
            oos = f"{c['oos']:+.3f}" if c["oos"] is not None else "?"
            lines.append(f"  - {name} {c['id'][:8]} (ger. {c['generation']}, {c['status']}): nota {oos} → live: {live}")
    if r.get("by_mode"):
        lines += ["", "## Campeões vs exploração",
                  *[f"- {k}: {v['n']} trades, {v['avg_pct']:+.3f}%/trade, acerto {v['win_rate']:.0%}"
                    for k, v in r["by_mode"].items() if v.get("n")]]
    if r["why_losing"]:
        lines += ["", "## Porque perde", *[f"- {k}: {v:.0%}" for k, v in r["why_losing"].items()]]
    if r["why_winning"]:
        lines += ["", "## Porque ganha", *[f"- {k}: {v:.0%}" for k, v in r["why_winning"].items()]]
    lines += ["", "## Por agente (e o que decide as entradas)"]
    for a in r["agents"]:
        lines.append(f"- **{a['name']}**: {a.get('n', 0)} trades"
                     + (f", {a['avg_pct']:+.3f}%/trade" if a.get("n") else ""))
        for label, share, _n in a.get("why_not") or []:
            lines.append(f"  - {label}: {share:.0%}")
    if r["shared"]:
        lines += ["", "## Conhecimento partilhado nesta passagem",
                  *[f"- {k}: imigrantes de {', '.join(v['immigrants']) or 'nenhum'}; {v['lessons']} lições novas"
                    for k, v in r["shared"].items()]]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Learn from every agent in a runs folder.")
    ap.add_argument("--runs", required=True)
    ap.add_argument("--every", type=float, default=900.0, help="seconds between passes")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--no-share", action="store_true", help="report only; drop nothing")
    a = ap.parse_args(argv)
    root = Path(a.runs).resolve()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not root.is_dir():
        log.error("runs folder %s does not exist", root)
        return 2
    while True:
        try:
            r = run_once(root, share=not a.no_share)
            log.info("pass done: %s trades, %s advice", r["totals"].get("n", 0), len(r["advice"]))
        except Exception:  # one bad pass must not end the coach
            log.exception("orchestrator pass failed")
            if a.once:
                return 1
        if a.once:
            return 0
        time.sleep(a.every)


if __name__ == "__main__":
    raise SystemExit(main())
