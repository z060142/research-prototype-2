"""逐幕檢查：每種帶滿的帶法，前兩幕（與決勝幕）有沒有不靠詭辯的贏法；以及謹慎玩家的最差帶法。

usage:  uv run python acts_check.py ../demo/debate_data_acts.json --lastcard 15 --tendency 0.5
贏法：有安全的正論能打掉幕主張，或有兩個不互斥的切題正論（不看對手怎麼出）。
"""
import argparse
import itertools
import random
from concurrent.futures import ProcessPoolExecutor

import params as P
from check45 import check, load
from phase_sim import Acts, setup
from policies import POLICIES

W1A = "W1A"          # B 提的補牌：手法、不用證物、與 01B 互斥


def wr(j):
    path, tend, lc, idx, n, seed, dmg, block, lim, hl, pk, dl, p3 = j
    P.LASTCARD_PER_CRACK = lc
    rows, _, ov = setup(path, tend)
    rng = random.Random(seed)
    return [(sum(Acts(POLICIES["careful"], rng, ov(rows[i], "careful"), need=(1, 3), claim_at=None, cap=16, dmg=dmg, fallback="data", keystone="win1", block=block, limits=lim, hp_loss=hl, pick=pk, off_rule="note" if dl else None, deal=dl, pick3=p3).run().win
                 for _ in range(n)) / n, i) for i in idx]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--lastcard", type=float, default=P.LASTCARD_PER_CRACK)
    ap.add_argument("--tendency", type=float, default=0.8)
    ap.add_argument("--dmg", type=float, default=1.0, help="對手傷害倍率")
    ap.add_argument("--block", action="store_true", help="離題被擋回去的版本")
    ap.add_argument("--hp-loss", type=float, default=0, help="開場先扣的可信度")
    ap.add_argument("--pick", type=int, default=0, help="戊：每幕只能用幾件（0 ＝不限）")
    ap.add_argument("--deal", choices=["fair", "random"], default=None, help="丁戊：由系統選上桌的證物")
    ap.add_argument("--pick3", type=int, default=None, help="決勝幕上桌件數，99 ＝全開")
    ap.add_argument("--limits", type=int, nargs=2, default=[3, 3], help="前兩幕各自的回合上限")
    a = ap.parse_args()
    d, _, rows, _ = check(a.path, notes="known")
    _, _, cards, claims, _, brk, _ = load(a.path)
    ex = {c: set(claims[c].get("exclusive") or []) for c in claims}
    ex[W1A] = {"01B"}
    for extra in (False,) if "acts" in d else (False, True):
        for iss in d["issues"]:
            i = iss["id"]
            main_claim = (d.get("acts") or {}).get("act_claims", {}).get(i) or next(c["id"] for c in d["opponent"]["cards"] if c["kind"] == "lie" and c["issue"] == i)
            no_cut = no_two = neither = 0
            for r in rows:
                on = [c for c in r["proper_ids"] if claims[c]["issue"] == i] + ([W1A] if extra and i == "法" else [])
                cut = any(main_claim in brk[c] for c in r["safe_ids"])
                two = any(y not in ex[x] and x not in ex[y] for x, y in itertools.combinations(on, 2))
                no_cut += not cut; no_two += not two; neither += not cut and not two
            n = len(rows)
            print(f"{'補 W1A' if extra else '資料檔原樣'} {iss['name']}（{main_claim}）：打不掉主張 {no_cut / n:.1%}，湊不到兩節 {no_two / n:.1%}，都不行 {neither / n:.1%}（{neither}/{n}）")
    J = 6
    order = list(range(len(rows)))
    with ProcessPoolExecutor(J) as pool:
        first = sum(pool.map(wr, [(a.path, a.tendency, a.lastcard, order[k::J], 24, k, a.dmg, a.block, tuple(a.limits), a.hp_loss, a.pick, a.deal, a.pick3) for k in range(J)]), [])
        low = [i for _, i in sorted(first)[:60]]
        conf = sorted(sum(pool.map(wr, [(a.path, a.tendency, a.lastcard, low[k::J], 400, 100 + k, a.dmg, a.block, tuple(a.limits), a.hp_loss, a.pick, a.deal, a.pick3) for k in range(J)]), []))
    print(f"謹慎：全部帶法平均 {sum(w for w, _ in first) / len(first):.1%}；最差 4 種（各 400 場）："
          + "；".join(f"{w:.0%} 帶 {' '.join(rows[i]['carry'])} 鑑定 {' '.join(rows[i]['appraise']) or '—'}" for w, i in conf[:4]))


if __name__ == "__main__":
    main()
