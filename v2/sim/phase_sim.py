"""分幕制 v0.1 原型：和現行規則比較（提案用，規則未定；現行規則仍以 engine.py 為準）。

usage:  uv run python phase_sim.py ../demo/debate_data.json --lastcard 15 --tendency 0.5 [--n 4000]

假設（PH-xx）：
  PH-1 幕順序＝資料檔的爭點順序；前兩幕各最多 3 回合，第三幕是決勝幕，三個爭點全開、不限回合
  PH-2 幕主張＝他在該爭點的第一張謊言，在 claim_at 之一的回合一定開口說；同爭點的其他謊言留到決勝幕
  PH-3 贏一幕：claim 只有打掉幕主張（截斷或拆台）；nodes 再加「3 回合到了有兩節切題的節站著」
  PH-4 打掉的幕主張不能再重提；輸掉的幕主張留在他的鏈上
  PH-5 決勝幕：破防中接上一節，且這一幕接上的節數 ≥ 門檻（依前兩幕贏幾幕）就論破；贏 0 幕不能論破
  PH-6 心理牌只在決勝幕打；借題與改口牌資料檔還沒有，只模擬上下限；逆論破只在決勝幕，門檻同現行
玩家：on 盡量切題，切題的說法用完才離題；steady 前兩幕只接節、從不反駁；wander 完全不管這一幕在吵什麼（使用者抱怨的「隨時能丟」）
"""
from __future__ import annotations

import argparse
import random
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

import params as P
from check45 import check, load
from engine import ATTACK, FORCE, Card, Debate
from policies import POLICIES
from sim_data import NOTICE, base_overrides, loadout_overrides, score

ACT_ROUNDS = 3


class PhasePolicy:
    def __init__(self, inner, steady=False):
        self.inner, self.name, self.steady = inner, inner.name, steady

    def __getattr__(self, k):
        return getattr(self.inner, k)

    def decide(self, d, seen, card):
        if self.name == "psych" and d.act < 2:
            ch = POLICIES["careful"].decide(d, seen, card)
        elif self.name == "psych" and not d.psych_card_used and d.weakness and seen != "rebut":
            return {"kind": "psych", "issue": 0}
        else:
            ch = (POLICIES["careful"] if self.name == "psych" else self.inner).decide(d, seen, card)
        if self.steady and d.act < 2 and ch["kind"] in ("intercept", "dismantle"):
            ch = self.argue_proper(d) or {"kind": "stall"}
        if ch["kind"] == "argue" and d.act < 2:
            if ch["soph"] and not d.wander:
                ch = dict(ch, issue=d.act)
            d.argued += 1
            if ch["issue"] != d.act:
                d.off += 1
                d.player.hp -= d.cost
        return ch


class Acts(Debate):
    def __init__(self, policy, rng, o, win="nodes", cost=0, wander=False, steady=False, need=(1, 2), extra=True, claim_at=(1, 2), cap=None, dmg=1.0, borrow=False, fallback=None):
        self.act, self.old = 0, []
        o = dict(o)
        if extra and not o.get("_acts"):      # 分幕資料檔已經有補牌                    # B 提的兩張補牌：手法一個不用證物的正論、動機一張有利的事實（另有一張謊言 L5，見 setup）
            o["hand_cards"] = o["hand_cards"] + [("fav", 2, False, False), ("lie", 2, False, o.get("_l5", False))]
            o["stmts"] = o["stmts"] + [(1, False, False, None)]
        super().__init__(None, PhasePolicy(policy, steady), rng, o)
        self.win_rule, self.cost, self.wander, self.need = win, cost, wander, need
        self.claims = [next((c for c in self.hand if c.kind == "lie" and c.issue == i), None) for i in range(3)]
        self.keys = [c for c in self.hand if c.key]      # 抓漏洞的直接論破也只在決勝幕
        for c in self.keys:
            c.key = False
        self.claim_rounds = claim_at             # None ＝照 play_order_by_act 出牌
        self.max_rounds = cap or self.max_rounds
        self.opp_base *= dmg
        self.borrow, self.fallback = borrow, fallback
        self.wins, self.how, self.lens = 0, [], []
        self.off = self.argued = 0
        self.new_act()

    # 論破門檻：只數決勝幕接上的節
    @property
    def ronpa_len(self):
        if self.act < 2 or self.wins == 0:
            return 99
        return sum(n in self.old for n in self.player.chain) + self.need[0 if self.wins == 2 else 1]

    @ronpa_len.setter
    def ronpa_len(self, v):
        self.base_len = v

    @property
    def opp_ronpa_len(self):
        return self.base_len if self.act == 2 else 99

    @opp_ronpa_len.setter
    def opp_ronpa_len(self, v):
        pass

    def new_act(self):
        self.t, self.said_claim = 0, False
        self.claim_at = self.rng.choice(self.claim_rounds) - 1 if self.claim_rounds else ACT_ROUNDS - 1
        self.spoke = 0
        self.old = list(self.player.chain)
        if self.act == 2:
            for c in self.keys:
                c.key = True

    def opp_choose(self):
        if self.act == 2:
            return super().opp_choose()
        full, cl = self.hand, self.claims[self.act]
        others = [c for c in self.claims if c is not cl] + [c for c in full if c.kind == "lie" and c is not cl]
        self.hand = [c for c in full if c.issue == self.act and c not in others]
        try:
            act, card = super().opp_choose()
        finally:
            self.hand = full
        if not self.claim_rounds and act in (ATTACK, FORCE):     # play_order_by_act：先事實，再幕主張
            fav = [c for c in full if c.kind == "fav" and c.issue == self.act]
            if self.spoke == 0 and fav:
                card = fav[0]
            elif cl in full and not self.said_claim:
                card = cl
            self.spoke += 1
        if cl in full and not self.said_claim and self.t >= self.claim_at and card is not cl:
            act, card = ATTACK, cl
            self.act_hist[-1] = act
        if card is cl:
            self.said_claim = True
        return act, card

    def free_stmt(self, need_new_issue=False, prefer_issue=None):
        if self.act == 2 or self.wander:
            return super().free_stmt(need_new_issue, prefer_issue)
        c = [s for s in self.stmts if not s.standing and not s.voided]
        on = sorted((s for s in c if s.issue == self.act), key=lambda s: s.said)
        s = (on or c or [None])[0]
        return (s, (P.RERAISE if s.said else 1.0)) if s else (None, 0.0)

    def run(self):
        r = super().run()
        if r.kind == "timeout" and self.player.hp / self.player.max_hp > self.opp.hp / self.opp.max_hp:
            r.win, r.grade = True, 4                 # 7.6：回合用完比可信度百分比
        return r

    def round(self):
        if self.act == 2:
            return super().round()
        cl = self.claims[self.act]
        res = super().round()
        if res is not None or self.endgame or self.player_locked:
            return res
        self.t += 1
        fell = self.lost_card_last and self.last_refuted is cl     # 同回合周旋會把它收回手上，仍算打掉
        new = [n for n in self.player.chain if n not in self.old]
        nodes = sum(n.issue == self.act for n in new)
        if self.borrow and nodes < len(new):       # 借題上限：每幕第一個離題節一律當切題
            nodes += 1
        if fell or self.t >= ACT_ROUNDS:
            by_nodes = not fell and self.win_rule == "nodes" and nodes >= 2
            if fell and self.fallback is not None:     # 改口牌 L1′／L2′：回到他手上，決勝幕可打
                self.hand.append(Card("lie", self.act, covered=self.fallback))
            self.how.append("claim" if fell else "nodes" if by_nodes else "lost")
            for pile in (self.refuted, self.hand):
                if fell and cl in pile:
                    pile.remove(cl)
            self.wins += fell or by_nodes
            self.lens.append(self.t)
            self.act += 1
            self.new_act()
        return None


def setup(path, tendency):
    d, need, rows, _ = check(path, notes="known")
    _, ev, cards, claims, appr, brk, _ = load(path)
    base = base_overrides(d, [])
    if tendency is not None:
        base["tendency"] = tendency
    psych_ev = {e["id"] for e in d["evidence"] if e.get("psych_card")}
    ranked = sorted(rows, key=score, reverse=True)
    top = ranked[:max(1, len(ranked) // 4)]
    nop = [r for r in top if not psych_ev & set(r["carry"])] or top
    wp = [r for r in ranked if psych_ev & set(r["carry"])]
    pools = dict(careful=nop, sophist=nop, psych=wp[:max(1, len(wp) // 4)] or top, careless=rows, staller=rows)

    def ov(row, pol):
        o = loadout_overrides(d, row, base, cards, claims, brk)
        cut = o.pop("_cut")
        o["counter_p"] = (cut[0] * NOTICE[pol], cut[1] * NOTICE[pol])
        o["_acts"] = "acts" in d
        o["_l5"] = bool({"10A", "10B", "08A"} & set(row["safe_ids"]))
        return o
    return rows, pools, ov


_S = {}


def job(j):
    path, tend, lastcard, n, name, kw, pol = j
    if lastcard is not None:
        P.LASTCARD_PER_CRACK = lastcard
    if path not in _S:
        _S[path] = setup(path, tend)
    rows, pools, ov = _S[path]
    rng = random.Random(name + pol)
    res, how, lens, by, off, arg = [], [Counter(), Counter()], Counter(), {k: [0, 0, 0] for k in range(3)}, 0, 0
    for _ in range(n):
        o = ov(rng.choice(pools[pol]), pol)
        g = Debate(None, POLICIES[pol], rng, o) if kw is None else Acts(POLICIES[pol], rng, o, **kw)
        r = g.run()
        res.append(r)
        if kw is not None:
            off += g.off; arg += g.argued
            lens.update(g.lens)
            for i, h in enumerate(g.how):
                how[i][h] += 1
            if g.act == 2:
                b = by[g.wins]
                b[0] += 1; b[1] += r.win; b[2] += r.ronpa
    p = lambda x: f"{100 * x:.0f}%"
    line = f"| {name} | {pol} | {p(sum(r.win for r in res) / n)} | {sum(r.rounds for r in res) / n:.1f} | {p(sum(r.ronpa for r in res) / n)} | "
    if kw is None:
        return line + "— | — | — | — | — |"
    acts = "；".join("／".join(p(h[k] / max(1, sum(h.values()))) for k in ("claim", "nodes", "lost")) for h in how)
    tm = sum(r.kind == "timeout" for r in res) / n
    wr = "／".join(f"{p(b[1] / b[0])}（{p(b[0] / n)}）" if b[0] >= 20 else "—" for b in (by[2], by[1], by[0]))
    if kw.get("cap"):
        line = line.replace(f"| {pol} |", f"| {pol}（{p(tm)} 打到上限） |", 1)
    return line + f"{acts} | {sum(k * v for k, v in lens.items()) / max(1, sum(lens.values())):.1f} | {p(lens[1] / max(1, sum(lens.values())))} | {p(off / max(1, arg))} | {wr} |"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--n", type=int, default=1500)
    ap.add_argument("--lastcard", type=float, default=None)
    ap.add_argument("--tendency", type=float, default=None)
    ap.add_argument("--md", default=None)
    ap.add_argument("--acts", action="store_true", help="分幕資料檔：跑企劃裁定的版本")
    a = ap.parse_args()
    V = [("現行", None)]
    if a.acts:
        base = dict(cost=0, need=(1, 3), claim_at=None, cap=16)          # 企劃裁定的版本
        V = [(name, dict(base, **kw)) for name, kw in (
            ("裁定版 切題", {}), ("裁定版 亂丟", dict(wander=True)), ("裁定版 只接節", dict(steady=True)),
            ("裁定版 亂丟 離題−5", dict(cost=5, wander=True)), ("切題 借題上限", dict(borrow=True)), ("亂丟 借題上限", dict(borrow=True, wander=True)),
            ("切題 改口牌（玩家打得掉）", dict(fallback=True)), ("切題 改口牌（玩家打不掉）", dict(fallback=False)),
            ("裁定版 切題 傷害×0.9", dict(dmg=0.9)), ("裁定版 亂丟 傷害×0.9", dict(dmg=0.9, wander=True)))]
    for win in () if a.acts else ("claim", "nodes"):
        for at in ((1, 2), (2, 3)):
            V.append((f"{win} 主張第{at[0]}～{at[1]}回合 切題", dict(win=win, claim_at=at)))
    late = dict(claim_at=(2, 3))
    acts_v = list(V)
    V.append(("claim 主張第2～3回合 只接節", dict(late, win="claim", steady=True)))
    V.append(("nodes 主張第2～3回合 只接節", dict(late, steady=True)))
    for cost in (0, 5, 10):
        V.append((f"nodes 主張第2～3回合 亂丟 離題−{cost}", dict(late, cost=cost, wander=True)))
    for need in ((1, 3), (2, 3), (2, 4), (3, 4)):
        V.append((f"nodes 主張第2～3回合 切題 門檻{need[0]}/{need[1]}", dict(late, need=need)))
    V.append(("nodes 主張第2～3回合 切題 不補牌", dict(late, extra=False)))
    if a.acts:
        V = acts_v
    jobs = [(a.path, a.tendency, a.lastcard, a.n, name, kw, pol) for name, kw in V for pol in ("careful", "careless", "sophist", "psych")]
    out = ["| 規則 | 策略 | 勝率 | 回合 | 論破率 | 第一幕；第二幕（打掉主張／站住兩節／輸） | 每幕回合 | 1 回合就結束 | 離題的議論 | 前兩幕贏 2／1／0 幕的勝率（占比） |",
           "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    with ProcessPoolExecutor(max_workers=6) as ex:
        out += list(ex.map(job, jobs, chunksize=2))
    print("\n".join(out))
    if a.md:
        open(a.md, "w", encoding="utf-8").write("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
