"""分幕制 v0.1 原型：和現行規則比較（提案用，規則未定；現行規則仍以 engine.py 為準）。

usage:  uv run python phase_sim.py ../demo/debate_data.json --lastcard 15 --tendency 0.5 [--n 4000]

假設（PH-xx）：
  PH-1 幕順序＝資料檔的爭點順序；前兩幕各最多 3 回合，第三幕是決勝幕，三個爭點全開、不限回合
  PH-2 幕主張＝他在該爭點的第一張謊言，在 claim_at 之一的回合一定開口說；同爭點的其他謊言留到決勝幕
  PH-3 贏一幕：claim 只有打掉幕主張（截斷或拆台）；nodes 再加「3 回合到了有兩節切題的節站著」
  PH-4 打掉的幕主張不能再重提；輸掉的幕主張留在他的鏈上
  PH-5 決勝幕：破防中接上一節，且這一幕接上的節數 ≥ 門檻（依前兩幕贏幾幕）就論破；贏 0 幕不能論破
  PH-6 心理牌只在決勝幕打；借題已從規則拿掉；逆論破只在決勝幕，門檻同現行
  PH-7 抓漏洞的時機成立時，讀招準的玩家 95%、粗心的 50% 會去拆
  PH-8 離題被擋回去：他的立論照常打中、周旋照常回復，反駁沒有東西可打、不算落空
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
        if d.act == 2 and d.keystone_open() and d.rng.random() < (0.5 if self.name in ("careless", "staller") else 0.95):
            return {"kind": "dismantle", "node": d.keystone_node(), "soph": False}     # PH-7
        if ch["kind"] == "argue" and d.act < 2:
            if ch["soph"] and not d.roams():
                ch = dict(ch, issue=d.act)
            d.argued += 1
            if ch["issue"] != d.act:
                d.off += 1
                d.player.hp -= d.cost
                if d.block:
                    d.blocked_acts.add(d.act)
                    return {"kind": "pass"}
        return ch


class Acts(Debate):
    def __init__(self, policy, rng, o, win="nodes", cost=0, wander=False, steady=False, need=(1, 2), extra=True, claim_at=(1, 2), cap=None, dmg=1.0, fallback=None, keystone=False, block=False, learns=False, limits=(ACT_ROUNDS, ACT_ROUNDS), hp_loss=0):
        self.act, self.old = 0, []
        o = dict(o)
        if extra and not o.get("_acts"):      # 分幕資料檔已經有補牌                    # B 提的兩張補牌：手法一個不用證物的正論、動機一張有利的事實（另有一張謊言 L5，見 setup）
            o["hand_cards"] = o["hand_cards"] + [("fav", 2, False, False), ("lie", 2, False, o.get("_l5", False))]
            o["stmts"] = o["stmts"] + [(1, False, False, None)]
        super().__init__(None, PhasePolicy(policy, steady), rng, o)
        self.win_rule, self.cost, self.wander, self.need = win, cost, wander, need
        ids = dict(zip(o.get("_ids") or [], self.hand))      # 牌 ID → 牌（撿來的證物排在後面，不在內）
        self.claims = ([ids[x] for x in o["_claims"]] if o.get("_claims") else
                       [next((c for c in self.hand if c.kind == "lie" and c.issue == i), None) for i in range(3)])
        self.drop = {a: [ids[x] for x in v] for a, v in (o.get("_drop") or {}).items()}
        self.keys = [c for c in self.hand if c.key]      # 抓漏洞的直接論破也只在決勝幕
        for c in self.keys:
            c.key = False
        self.claim_rounds = claim_at             # None ＝照 play_order_by_act 出牌
        self.max_rounds = cap or self.max_rounds
        self.opp_base *= dmg
        self.fallback, self.keystone, self.block, self.learns = fallback, keystone, block, learns
        self.blocked_acts, self.key_fired = set(), False
        self.player.hp -= hp_loss
        self.limits = limits                     # 前兩幕各自的回合上限
        self.turns = self.dry = 0
        self.retract = o.get("_retract", {})     # 爭點 → 這種帶法打不打得掉改口牌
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
        self.claim_at = self.rng.choice(self.claim_rounds) - 1 if self.claim_rounds else (self.limits + (99,))[self.act] - 1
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

    def roams(self):
        """這回合會不會亂丟；learns：這一幕被擋過一次之後就改切題。"""
        return self.wander and not (self.learns and self.act in self.blocked_acts)

    # 抓漏洞（規則 0.2）：決勝幕拆台打掉仍站著的要害，且他可信度 ≤ 50% 或破防中 → 直接論破
    def keystone_node(self):
        return next((n for n in self.opp.chain if n.card in self.keys), None)

    def keystone_open(self):
        n = self.keystone_node()
        if not self.keystone or n is None or not n.card.covered:
            return False
        if self.keystone == "win1" and self.wins == 0:
            return False
        low = self.opp.hp <= 0.5 * self.opp.max_hp
        return low if self.keystone == "hp" else (low or self.broken > 0)

    def free_stmt(self, need_new_issue=False, prefer_issue=None):
        if self.act == 2 or self.roams():
            return super().free_stmt(need_new_issue, prefer_issue)
        c = [s for s in self.stmts if not s.standing and not s.voided]
        on = sorted((s for s in c if s.issue == self.act), key=lambda s: s.said)
        s = (on or ([] if self.block else c) or [None])[0]
        return (s, (P.RERAISE if s.said else 1.0)) if s else (None, 0.0)

    def run(self):
        r = super().run()
        if r.kind == "timeout" and self.player.hp / self.player.max_hp > self.opp.hp / self.opp.max_hp:
            r.win, r.grade = True, 4                 # 7.6：回合用完比可信度百分比
        return r

    def round(self):
        if self.act == 2:
            node, open_ = self.keystone_node(), self.keystone_open()
            res = super().round()
            if (open_ and res is None and not self.endgame and not self.player_locked
                    and node not in self.opp.chain and self.lost_card_last and self.last_refuted is node.card):
                self.key_fired = True
                return self.enter_endgame("ronpa")
            return res
        self.turns += 1
        self.dry += not any(s.issue == self.act and not s.standing and not s.voided for s in self.stmts)
        cl = self.claims[self.act]
        res = super().round()
        if res is not None or self.endgame or self.player_locked:
            return res
        self.t += 1
        fell = self.lost_card_last and self.last_refuted is cl     # 同回合周旋會把它收回手上，仍算打掉
        nodes = sum(n.issue == self.act and n not in self.old for n in self.player.chain)
        if fell or self.t >= self.limits[self.act]:
            by_nodes = not fell and self.win_rule == "nodes" and nodes >= 2
            fb = self.retract.get(self.act) if self.fallback == "data" else self.fallback
            if fell and fb is not None:                # 改口牌 L1′／L2′：回到他手上，決勝幕可打
                self.hand.append(Card("lie", self.act, covered=fb))
            self.how.append("claim" if fell else "nodes" if by_nodes else "lost")
            for pile in (self.refuted, self.hand):
                if fell and cl in pile:
                    pile.remove(cl)
            self.wins += fell or by_nodes
            if fell or by_nodes:                       # 贏了這一幕，他就不再打的牌
                self.hand = [c for c in self.hand if c not in self.drop.get(self.act, [])]
            self.lens.append(self.t)
            self.act += 1
            self.new_act()
        return None


def setup(path, tendency):
    d, need, rows, _ = check(path, notes="known")
    _, ev, cards, claims, appr, brk, _ = load(path)
    order = (d.get("acts") or {}).get("order")
    if order:                                    # 幕順序以 acts.order 為準，不看 issues 的排列
        d["issues"].sort(key=lambda x: order.index(x["id"]))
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
        o["_ids"] = [c["id"] for c in d["opponent"]["cards"] if c["kind"] in ("lie", "fav", "unfav")]
        o["_claims"] = [d["acts"]["act_claims"][x["id"]] for x in d["issues"]] if order else None
        o["_drop"] = {order.index(k): v for k, v in (d["acts"].get("dropped_if_act_won") or {}).items()} if order else {}
        ix = {x["id"]: n for n, x in enumerate(d["issues"])}
        o["_retract"] = {ix[c["issue"]]: bool(set(c["retract"]["breakable_by"]) & set(row["safe_ids"]))
                         for c in d["opponent"]["cards"] if c.get("retract")}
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
    kw = dict(kw) if kw is not None else None
    if kw and kw.pop("one_appraisal", False):
        pools = {k: [r for r in v if len(r["appraise"]) <= 1] for k, v in pools.items()}
    rng = random.Random(name + pol)
    turns = dry = 0
    key = [0, 0, 0, 0]             # 場次、第二幕輸的場次、其中抓漏洞論破、其中再獲勝
    res, how, lens, by, off, arg = [], [Counter(), Counter()], Counter(), {k: [0, 0, 0] for k in range(3)}, 0, 0
    for _ in range(n):
        o = ov(rng.choice(pools[pol]), pol)
        g = Debate(None, POLICIES[pol], rng, o) if kw is None else Acts(POLICIES[pol], rng, o, **kw)
        r = g.run()
        res.append(r)
        if kw is not None:
            off += g.off; arg += g.argued
            turns += g.turns; dry += g.dry
            if g.act == 2 and g.how[1] == "lost":
                key[1] += 1; key[2] += g.key_fired; key[3] += g.key_fired and r.win
            lens.update(g.lens)
            for i, h in enumerate(g.how):
                how[i][h] += 1
            if g.act == 2:
                b = by[g.wins]
                b[0] += 1; b[1] += r.win; b[2] += r.ronpa
    p = lambda x: f"{100 * x:.0f}%"
    line = f"| {name} | {pol} | {p(sum(r.win for r in res) / n)} | {sum(r.rounds for r in res) / n:.1f} | {p(sum(r.ronpa for r in res) / n)} | "
    if kw is None:
        return line + "— | — | — | — | — | — | — |"
    acts = "；".join("／".join(p(h[k] / max(1, sum(h.values()))) for k in ("claim", "nodes", "lost")) for h in how)
    tm = sum(r.kind == "timeout" for r in res) / n
    wr = "／".join(f"{p(b[1] / b[0])}（{p(b[0] / n)}）" if b[0] >= 20 else "—" for b in (by[2], by[1], by[0]))
    if kw.get("cap"):
        line = line.replace(f"| {pol} |", f"| {pol}（{p(tm)} 打到上限） |", 1)
    return line + f"{acts} | {sum(k * v for k, v in lens.items()) / max(1, sum(lens.values())):.1f} | {p(lens[1] / max(1, sum(lens.values())))} | {p(off / max(1, arg))} | {wr} | {100 * dry / max(1, turns):.1f}% | {p(key[1] / n)}／{p(key[2] / max(1, key[1]))}／{p(key[3] / max(1, key[1]))} |"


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
        base = dict(cost=0, need=(1, 3), claim_at=None, cap=16, fallback="data", keystone="win1")    # 規則 0.4 之後
        V = [(name, dict(base, **kw)) for name, kw in (
            ("甲 切題", {}), ("甲 亂丟", dict(wander=True)),
            ("乙 切題", dict(block=True)),
            ("乙 亂丟，被擋一次就改", dict(block=True, wander=True, learns=True)),
            ("乙 亂丟，一直不改", dict(block=True, wander=True)),
            ("甲 切題，沒有抓漏洞", dict(keystone=False)),
            ("甲 切題，抓漏洞只看可信度 ≤ 50%", dict(keystone="hp")),
            ("甲 切題，抓漏洞不看贏幾幕", dict(keystone=True)),
            ("乙 切題，前兩幕各 2 回合", dict(block=True, limits=(2, 2))),
            ("乙 切題，第一幕 2 回合", dict(block=True, limits=(2, 3))),
            ("乙 切題，只有 1 次鑑定", dict(block=True, one_appraisal=True)),
            ("乙 切題，開場可信度 −20", dict(block=True, hp_loss=20)))]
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
    out = ["| 規則 | 策略 | 勝率 | 回合 | 論破率 | 第一幕；第二幕（打掉主張／站住兩節／輸） | 每幕回合 | 1 回合就結束 | 離題的議論 | 前兩幕贏 2／1／0 幕的勝率（占比） | 前兩幕沒有切題正論可出的回合 | 第二幕輸的場次／其中靠抓漏洞論破／且獲勝 |",
           "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    with ProcessPoolExecutor(max_workers=6) as ex:
        out += list(ex.map(job, jobs, chunksize=2))
    print("\n".join(out))
    if a.md:
        open(a.md, "w", encoding="utf-8").write("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
