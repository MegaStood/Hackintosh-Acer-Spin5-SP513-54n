"""Bayesian update of the scenario weights on an observed price.

    python -m rblxmc.update --config configs/rblx_2026-09.toml --day 63 --price 60 \
        [--print-move 0.20] [--paths 100000] [--out out/update.json]

The scenario mixture is a prior over regimes.  Observing the price S_d at trading day d
(and optionally the close-to-close log move on the first print day) gives a likelihood
under each scenario — estimated by simulating the model forward to day d and evaluating
a Gaussian kernel density in log-price space — so

    posterior_k  ∝  prior_k × p_k(observation) ** temper

``temper`` (default 1) discounts the likelihood: 0.5 treats the observation as carrying half
the information the model's own arithmetic assigns to it — the honest setting when the
observed path contains moves the within-scenario dynamics cannot generate.

Also reports the scorecard: where the observation fell in each scenario's and in the
blended distribution, i.e. how surprised the Aug-31 model should be.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
import torch

from .config import ModelConfig
from .engine import ShockParams, chunk_seed, log_paths


@torch.no_grad()
def prices_at(cfg: ModelConfig, sc, der, days: list[int], n: int, *, seed=20260901, chunk=25_000,
              device="cpu", dtype=torch.float32, stream=0) -> dict[int, np.ndarray]:
    """Simulate to max(days) and return the per-share price at each requested day."""
    p = ShockParams.from_scenario(cfg, sc)
    n_steps = max(days)
    dt = cfg.dt
    N = cfg.n_steps
    device = torch.device(device)
    idx = torch.arange(n_steps + 1, device=device, dtype=dtype)
    shares_t = cfg.shares0 * (1.0 + cfg.dilution * idx / N)
    cash_t = cfg.net_cash0 + (sc.cash_t - cfg.net_cash0) * idx / N
    earn = [d for d in cfg.earn_days if d < n_steps]
    gm = list(der.gap_means[: len(earn)])
    fr = list(cfg.schedule[: len(earn)])
    out = {d: [] for d in days}
    done = ci = 0
    while done < n:
        m = min(chunk, n - done)
        gen = torch.Generator(device=device).manual_seed(chunk_seed(seed, 0, ci, 500 + stream))
        L, _, _, cash_adj = log_paths(p, m, n_steps, dt, drift=der.mu, earn_days=earn, gap_means=gm,
                                      gen=gen, device=device, dtype=dtype,
                                      schedule_sum=sum(cfg.schedule), gap_fracs=fr)
        px = (cfg.ev0 * torch.exp(L) + torch.clamp(cash_t - cash_adj, min=0.0)) / shares_t
        for d in days:
            out[d].append(px[:, d].cpu().numpy().astype(np.float64))
        done += m
        ci += 1
    return {d: np.concatenate(v) for d, v in out.items()}


def kde_logdensity(samples: np.ndarray, x: float, bw: float | None = None) -> float:
    """Gaussian KDE of log(samples) evaluated at log(x); bandwidth: Silverman unless given."""
    z = np.log(samples)
    if bw is None:
        bw = 1.06 * z.std() * len(z) ** (-1 / 5)
    u = (math.log(x) - z) / bw
    return float(np.mean(np.exp(-0.5 * u * u)) / (bw * math.sqrt(2 * math.pi)))


def kde2_logdensity(a: np.ndarray, b: np.ndarray, xa: float, xb: float) -> float:
    """2-D Gaussian KDE (diagonal bandwidth, Scott) at (xa, xb) on (a, b) samples."""
    n = len(a)
    ha = a.std() * n ** (-1 / 6)
    hb = b.std() * n ** (-1 / 6)
    ua = (xa - a) / ha
    ub = (xb - b) / hb
    return float(np.mean(np.exp(-0.5 * (ua * ua + ub * ub))) / (2 * math.pi * ha * hb))


def bayes_update(cfg: ModelConfig, day: int, price: float, *, print_move: float | None = None,
                 paths: int = 100_000, seed: int = 20260901, device="cpu", temper: float = 1.0) -> dict:
    print_day = cfg.earn_days[0] if cfg.earn_days and cfg.earn_days[0] + 1 <= day else None
    # a gap on increment index d lands on the close at index d+1, so the print-day
    # close-to-close move is px[d+1] / px[d]
    days = [day] + ([print_day, print_day + 1] if (print_move is not None and print_day) else [])
    rows, likes, parts = [], [], []
    for i, sc in enumerate(cfg.scenarios):
        der = cfg.derive(sc)
        px = prices_at(cfg, sc, der, days, paths, seed=seed, device=device, stream=i)
        s = px[day]
        parts.append(s)
        pct = float((s <= price).mean())
        dens = kde_logdensity(s, price)
        row = dict(key=sc.key, prior=sc.prob, percentile=pct, p3m_median=float(np.median(s)),
                   p3m_p5=float(np.percentile(s, 5)), p3m_p95=float(np.percentile(s, 95)),
                   density_price=dens)
        if print_move is not None and print_day:
            mv = np.log(px[print_day + 1] / px[print_day])
            row["print_move_median"] = float(np.median(mv))
            row["print_move_percentile"] = float((mv <= print_move).mean())
            row["density_joint"] = kde2_logdensity(mv, np.log(s), print_move, math.log(price))
        rows.append(row)
    key = "density_joint" if (print_move is not None and print_day) else "density_price"
    w = np.array([r["prior"] * max(r[key], 1e-300) ** temper for r in rows])
    post = w / w.sum()
    w_full = np.array([r["prior"] * max(r[key], 1e-300) for r in rows])
    post_full = w_full / w_full.sum()
    for r, p, pf in zip(rows, post, post_full):
        r["posterior"] = float(p)
        r["posterior_untempered"] = float(pf)
        base_d = max(next(x[key] for x in rows if x["key"] == "base"), 1e-300)
        r["likelihood_ratio_vs_base"] = float(max(r[key], 1e-300) / base_d)
    # blended scorecard
    pool = np.concatenate(parts)
    wts = np.concatenate([np.full(len(s), sc.prob / len(s)) for s, sc in zip(parts, cfg.scenarios)])
    o = np.argsort(pool)
    pool, wts = pool[o], wts[o]
    cdf = np.cumsum(wts) / wts.sum()
    blend_pct = float(cdf[np.searchsorted(pool, price)]) if price < pool[-1] else 1.0
    q = lambda p: float(pool[np.searchsorted(cdf, p)])
    return dict(day=day, price=price, print_move=print_move, print_day=print_day, paths=paths, temper=temper,
                scenarios=rows, blend=dict(percentile=blend_pct, P_at_or_above=1 - blend_pct,
                                           p5=q(.05), p50=q(.5), p95=q(.95)),
                prior=[sc.prob for sc in cfg.scenarios], posterior=post.tolist(),
                posterior_untempered=post_full.tolist(), keys=[sc.key for sc in cfg.scenarios])


def format_update(u: dict) -> str:
    out = [f"observation: ${u['price']:.2f} at trading day {u['day']}"
           + (f", print-day move {u['print_move']*100:+.1f}%" if u["print_move"] is not None else "")]
    hdr = f"{'scenario':10s}{'prior':>7s}{'3m median':>11s}{'3m 90% range':>20s}{'pct of obs':>11s}"
    if u["print_move"] is not None:
        hdr += f"{'print pct':>11s}"
    out.append(hdr + f"{'LR vs base':>12s}{'posterior':>11s}")
    for r in u["scenarios"]:
        line = (f"{r['key']:10s}{r['prior']:>7.0%}{r['p3m_median']:>11.2f}"
                f"{'$'+format(r['p3m_p5'],'.0f')+' – $'+format(r['p3m_p95'],'.0f'):>20s}{r['percentile']:>11.1%}")
        if u["print_move"] is not None:
            line += f"{r['print_move_percentile']:>11.1%}"
        line += f"{r['likelihood_ratio_vs_base']:>12.3f}{r['posterior']:>11.1%}"
        if u.get("temper", 1.0) != 1.0:
            line += f"  (untempered {r['posterior_untempered']:.1%})"
        out.append(line)
    b = u["blend"]
    out.append(f"blend: 3m median ${b['p50']:.2f}, 90% range ${b['p5']:.2f} – ${b['p95']:.2f}; "
               f"observation at the {b['percentile']:.1%} percentile (P(≥obs) = {b['P_at_or_above']:.1%})")
    return "\n".join(out)


def patch_toml(path: str | Path, u: dict) -> None:
    """Set each [[scenario]] prob to its posterior and replace/append the [update] table."""
    import re
    text = Path(path).read_text()
    post = dict(zip(u["keys"], u["posterior"]))
    blocks = text.split("[[scenario]]")
    for i in range(1, len(blocks)):
        key = re.search(r'key\s*=\s*"(\w+)"', blocks[i]).group(1)
        if key in post:
            blocks[i] = re.sub(r"^(\s*prob\s*=\s*)([^\n#]*)", lambda m: f"{m.group(1)}{post[key]:.4f}", blocks[i], count=1, flags=re.M)
    text = "[[scenario]]".join(blocks)
    # first weight_set labelled "posterior" gets the posterior weights too
    text = re.sub(r'(label\s*=\s*"posterior[^"]*"\s*\nweights\s*=\s*)\[[^\]]*\]',
                  lambda m: m.group(1) + "[" + ", ".join(f"{post[k]:.4f}" for k in u["keys"]) + "]", text, count=1)
    upd = ["[update]",
           f"day = {u['day']}", f"price = {u['price']}", f"temper = {u.get('temper', 1.0)}",
           f"paths = {u['paths']}",
           "prior = [" + ", ".join(f"{p:.4f}" for p in u["prior"]) + "]",
           "posterior = [" + ", ".join(f"{p:.4f}" for p in u["posterior"]) + "]",
           "posterior_untempered = [" + ", ".join(f"{p:.4f}" for p in u["posterior_untempered"]) + "]",
           "keys = [" + ", ".join(f'"{k}"' for k in u["keys"]) + "]",
           "blend = { percentile = %.4f, P_at_or_above = %.4f, p5 = %.2f, p50 = %.2f, p95 = %.2f }" % (
               u["blend"]["percentile"], u["blend"]["P_at_or_above"], u["blend"]["p5"], u["blend"]["p50"], u["blend"]["p95"]),
           "[[update.scenarios]]"]
    sc_lines = []
    for r in u["scenarios"]:
        sc_lines.append("[[update.scenarios]]")
        for k in ("key", "prior", "percentile", "p3m_median", "p3m_p5", "p3m_p95", "density_price",
                  "likelihood_ratio_vs_base", "posterior", "posterior_untempered",
                  "print_move_median", "print_move_percentile"):
            if k in r:
                v = r[k]
                sc_lines.append(f'{k} = "{v}"' if isinstance(v, str) else f"{k} = {v!r}")
    upd = upd[:-1] + sc_lines
    block = "\n".join(upd) + "\n"
    m = re.search(r"^\[update\]\s*$", text, flags=re.M)        # a real table header, not a comment
    if m:
        text = text[: m.start()].rstrip() + "\n\n" + block
    else:
        text = text.rstrip() + "\n\n" + block
    Path(path).write_text(text)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Bayesian scenario-weight update on an observed price")
    ap.add_argument("--config", required=True)
    ap.add_argument("--day", type=int, required=True, help="trading days after the config's as-of date")
    ap.add_argument("--price", type=float, required=True)
    ap.add_argument("--print-move", type=float, default=None, help="close-to-close log move on the first print day")
    ap.add_argument("--paths", type=int, default=100_000)
    ap.add_argument("--seed", type=int, default=20260901)
    ap.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    ap.add_argument("--out", default=None)
    ap.add_argument("--temper", type=float, default=1.0, help="exponent on the likelihood (1 = full Bayes)")
    ap.add_argument("--write-toml", default=None, help="config to patch: sets each scenario's prob to the posterior and writes an [update] block")
    args = ap.parse_args(argv)
    cfg = ModelConfig.load(args.config)
    u = bayes_update(cfg, args.day, args.price, print_move=args.print_move, paths=args.paths,
                     seed=args.seed, device=args.device, temper=args.temper)
    print(format_update(u))
    if args.write_toml:
        patch_toml(args.write_toml, u)
        print(f"patched {args.write_toml}: scenario probs -> posterior, [update] block written")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(u, indent=1))
        print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
