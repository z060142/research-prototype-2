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
from engine import ATTACK, FORCE, PARRY, REBUT, Card, Debate, Node
from policies import POLICIES
from sim_data import NOTICE, base_overrides, loadout_overrides, score

ACT_ROUNDS = 3
# 規則 0.7.1 採用的讀法。前三項：論破不看爭點數、截斷要害也要贏一段、回合上限不打斷殘局。
# 後四項是和遊戲的參考模型對齊：zero 歸零進殘局不清他的鏈；reraise 周旋先收回「上一回合」被打掉的牌，否則最早的；
# slip 困獸與說溜嘴優先於這一段的出牌順序；order 決勝照 play_order_by_act 出牌
R071A = ("issues", "key", "cap")
R071 = R071A + ("zero", "reraise", "slip", "order")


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
        if d.invest and d.act < 2 and (seen == "rebut" if d.invest == "rebut" else d.t == 0) and not d.noted:      # 丁：故意先用一回合記一節給下一幕
            c = [s for s in d.stmts if d.tab(s) == d.act + 1 and not s.standing and not s.voided and d.usable(s)]
            best = d.kills.get(d.o_claims[d.act + 1], ()) if d.invest in ("best", "rebut") else ()
            st = max(c, key=lambda s: d.sid[id(s)] in best) if c else None
            if st is not None:
                ch = {"kind": "argue", "soph": False, "stmt": st, "issue": st.issue, "mult": 1.0}
        d.chosen = ch.get("stmt")
        if ch["kind"] == "argue" and d.act < 2:
            if ch["soph"] and not d.roams():
                ch = dict(ch, issue=d.act)
            d.argued += 1
            if (d.tab(ch["stmt"]) if ch.get("stmt") else ch["issue"]) != d.act:
                d.off += 1
                d.player.hp -= d.cost
                if d.off_rule == "note" and ch.get("stmt") and d.tab(ch["stmt"]) > d.act and not d.noted:
                    d.noted[d.tab(ch["stmt"])] = ch["stmt"]          # 丁：主持人記下來，輪到那一幕自動接上
                    ch["stmt"].standing = True
                    d.blocked_acts.add(d.act)
                    return {"kind": "pass", "whiff": "whiff" in d.r16}
                if d.off_rule == "patience":                   # 己：第一次讓他說完，之後擋下並縮短這一幕
                    if d.act not in d.blocked_acts:
                        d.blocked_acts.add(d.act)
                        return ch
                    d.limits[d.act] = max(d.t + 1, d.limits[d.act] - 1)
                    return {"kind": "pass"}
                if d.block:
                    d.blocked_acts.add(d.act)
                    return {"kind": "pass"}
        return ch


class Acts(Debate):
    def __init__(self, policy, rng, o, win="nodes", cost=0, wander=False, steady=False, need=(1, 2), extra=True, claim_at=(1, 2), cap=None, dmg=1.0, fallback=None, keystone=False, block=False, learns=False, limits=(ACT_ROUNDS, ACT_ROUNDS), hp_loss=0, off_rule=None, invest=False, pick=0, deal=None, pick3=None, note_as="node", r16=R071):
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
        self.o_claims = o.get("_claims") or []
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
        self.off_rule, self.noted, self.invest, self.pick = off_rule, {}, invest, pick
        self.deal, self.pick3 = deal, pick if pick3 is None else pick3     # pick3：決勝幕件數，99 ＝全開
        self.optn = []
        self.r16 = r16                    # 和原型不同的讀法：R071 三項已採用；whiff、parry 試過沒採用；() ＝第五輪以前的原型
        self.ronpa_issues = 1 if "issues" in r16 else 2
        self.gone = o.get("_gone") or {}      # 牌 ID → 這些說法站住之後他就不再打
        self.l5_down = False
        self.rr, self.prev_down = [], None     # 改口重提過的牌；上一回合被打掉的牌
        self.final = o.get("_final") or {}     # 決勝的出牌順序：{"won": [...], "lost": [...]}
        self.note_as = note_as            # 記下的那一節怎麼上場：node 算一節／kill 能破幕主張就直接打掉／free 接上但不算兩節
        self.sid = dict(zip(map(id, self.stmts), o.get("_sid") or []))
        self.kills = o.get("_kill") or {}
        self.src = dict(zip(map(id, self.stmts), o.get("_ev") or []))       # 說法 → 證物
        self.tables = o.get("_table") or {}
        self.tabbed, self.chosen = [], None
        self.breakers = o.get("_brk") or {}                                 # 牌 ID → 能打掉它的證物
        self.by_id = dict(zip(o.get("_all") or [], self.hand))
        self.frames = [c for k, c in self.by_id.items() if k in (o.get("_frames") or ())]
        self.carry = o.get("_carry") or []
        self.turns3 = self.dry3 = 0
        self.limits = list(limits)                     # 前兩幕各自的回合上限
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

    def tab(self, s):
        """這個說法屬於哪一幕：有 acts.table 就看證物擺在哪一段的桌上，否則看爭點。"""
        return self.tables.get(self.src.get(id(s)), s.issue)

    def usable(self, s):
        return not self.pick or self.src[id(s)] is None or self.src[id(s)] in self.table

    def choose_table(self):
        """戊：這一幕開始前挑 pick 件。謹慎先挑能打掉他的牌的，粗心只從有切題說法的裡面隨便挑。"""
        on = Counter(self.src[id(s)] for s in self.stmts if s.issue == self.act or self.act == 2)
        goal = [c for c in self.o_claims[self.act:self.act + 1]] if self.act < 2 else [
            k for k, c in self.by_id.items() if c.is_lie and (c in self.hand or c in self.refuted or any(n.card is c for n in self.opp.chain))]
        kill = Counter(e for k in goal for e in self.breakers.get(k, []))
        noise = {e: self.rng.random() for e in self.carry}
        if self.policy.name in ("careless", "staller"):
            key = lambda e: (on[e] > 0, noise[e])
        else:
            key = lambda e: ((kill[e] > 0) if self.act < 2 else kill[e], on[e], noise[e])
        k = self.pick3 if self.act == 2 else self.pick
        if self.deal == "fair" and self.act < 2:
            # 系統選材：帶了能打掉幕主張的就給一件，切題的至少兩件，留一格給之後幕的證物，其餘隨機
            order_ = sorted(self.carry, key=lambda e: noise[e])
            later = {self.src[id(s)] for s in self.stmts if s.issue > self.act}
            t = [e for e in order_ if kill[e]][:1]
            t += [e for e in order_ if on[e] and e not in t][:max(0, k - 1 - len(t))]
            t += [e for e in order_ if e not in t and e in later][:k - len(t)]
            t += [e for e in order_ if e not in t][:k - len(t)]
            self.table = set(t)
        elif self.deal == "random" or (self.deal == "fair" and k < len(self.carry)):
            self.table = set(sorted(self.carry, key=lambda e: (self.deal == "fair" and kill[e] > 0, noise[e]), reverse=True)[:k])
        else:
            self.table = set(sorted(self.carry, key=key, reverse=True)[:k])
        for k, c in self.by_id.items():
            c.covered = any(e is None or e in self.table for e in self.breakers.get(k, []))

    def win_by_note(self):
        """記下的說法在開幕時直接打掉幕主張：這一幕 0 回合就贏。"""
        self.hand = [c for c in self.hand if c is not self.claims[self.act] and c not in self.drop.get(self.act, [])]
        self.how.append("claim")
        self.lens.append(0)
        self.wins += 1
        self.act += 1
        self.new_act()

    def new_act(self):
        if self.pick:
            self.choose_table()
        elif self.tables:                    # 前兩幕只能用桌上的證物截斷、拆台；決勝幕全開
            for k, c in self.by_id.items():
                c.covered = any(e is None or self.act == 2 or self.tables.get(e) == self.act for e in self.breakers.get(k, []))
        self.t, self.said_claim = 0, False
        self.claim_at = self.rng.choice(self.claim_rounds) - 1 if self.claim_rounds else (self.limits + [99])[self.act] - 1
        self.spoke = 0
        self.old = list(self.player.chain)
        st = self.noted.pop(self.act, None)
        if st is not None:
            st.said = True
            n = Node(st.issue, false=st.false)
            self.player.chain.append(n)
            self.tabbed.append(n)
            if self.note_as == "free":
                self.old.append(n)
            if self.note_as == "kill" and self.act < 2 and self.sid[id(st)] in self.kills.get(self.o_claims[self.act], ()):
                self.win_by_note()
        if self.act == 2:
            for c in self.keys:
                c.key = "key" not in self.r16 or self.wins > 0

    def enter_endgame(self, trigger):
        chain = list(self.opp.chain)
        r = super().enter_endgame(trigger)
        if trigger == "zero" and "zero" in self.r16:
            self.opp.chain[:] = chain
        return r

    def parry_reraise(self):
        if "reraise" not in self.r16:
            return super().parry_reraise()
        if self.refuted:
            c = self.prev_down if self.prev_down in self.refuted else self.refuted[0]
            self.refuted.remove(c)
            self.hand.append(c)
            self.rr.append(c)

    def final_card(self):
        """決勝開口時打的牌：資料的順序，沒列到的排最後（照手牌順序）。"""
        hand = [c for c in self.playable() if not (self.over[1] and c in self.frames)] or self.playable()
        out = []
        for x in self.final["lost" if self.how[0] == "lost" else "won"]:
            if x.startswith("pickups"):
                out += [c for c in hand if c.kind.startswith("picked") and c not in self.rr]
            elif x.startswith("re-raised"):
                out += [c for c in self.rr if c in hand]
            else:
                out += [c for c in hand if c is self.by_id[x] and c not in self.rr]
        return (out + [c for c in hand if c not in out])[0]

    def drop_gone(self):
        """not_after_claims：清單裡的說法站上過玩家的鏈，這張牌就從他手上移除。"""
        up = {self.sid.get(id(s)) for s in self.stmts if s.standing}
        for k, v in self.gone.items():
            if up & set(v):
                self.hand = [c for c in self.hand if c is not self.by_id[k]]

    def opp_choose(self):
        self.drop_gone()
        if self.act == 2:
            act, card = super().opp_choose()
            if "order" in self.r16 and self.final and card is not None and card.kind != "unfav":
                card = self.final_card()
            return act, card
        full, cl = self.hand, self.claims[self.act]
        others = [c for c in self.claims if c is not cl] + [c for c in full if c.kind == "lie" and c is not cl]
        self.hand = [c for c in full if c.issue == self.act and c not in others]
        try:
            act, card = super().opp_choose()
            if "parry" in self.r16 and not self.playable() and act == REBUT:
                act = self.act_hist[-1] = PARRY
        finally:
            self.hand = full
        if not self.claim_rounds and act in (ATTACK, FORCE):     # play_order_by_act：先事實，再幕主張
            fav = [c for c in full if c.kind == "fav" and c.issue == self.act]
            if "slip" in self.r16 and card.kind == "unfav":
                pass
            elif self.spoke == 0 and fav:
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
            full = self.stmts
            self.stmts = [s for s in full if self.usable(s)]
            try:
                return super().free_stmt(need_new_issue, prefer_issue)
            finally:
                self.stmts = full
        c = [s for s in self.stmts if not s.standing and not s.voided and self.usable(s)]
        on = sorted((s for s in c if self.tab(s) == self.act), key=lambda s: s.said)
        s = (on or ([] if self.block else c) or [None])[0]
        return (s, (P.RERAISE if s.said else 1.0)) if s else (None, 0.0)

    def run(self):
        if "cap" in self.r16:
            while True:
                self.rnd += 1
                if self.rnd > self.max_rounds and not self.endgame:
                    r = self.finish(False, "timeout")
                    break
                r = self.round()
                if r is not None:
                    return r
        else:
            r = super().run()
        if r.kind == "timeout" and self.player.hp / self.player.max_hp > self.opp.hp / self.opp.max_hp:
            r.win, r.grade = True, 4                 # 7.6：回合用完比可信度百分比
        return r

    def round(self):
        self.prev_down = self.last_refuted if self.lost_card_last else None
        if self.act == 2:
            self.turns3 += 1
            self.dry3 += not any(not s.standing and not s.voided and self.usable(s) for s in self.stmts)
            node, open_ = self.keystone_node(), self.keystone_open()
            res = super().round()
            cl = self.claims[2]
            if self.fallback == "data" and 2 in self.retract and not self.l5_down and self.lost_card_last and self.last_refuted is cl:
                self.l5_down = True            # 決勝幕的主張也有改口牌（L5′）：原牌作廢，換成改口牌
                for pile in (self.refuted, self.hand):
                    if cl in pile:
                        pile.remove(cl)
                self.hand.append(Card("lie", 2, covered=self.retract[2]))
            if (open_ and res is None and not self.endgame and not self.player_locked
                    and node not in self.opp.chain and self.lost_card_last and self.last_refuted is node.card):
                self.key_fired = True
                return self.enter_endgame("ronpa")
            return res
        self.turns += 1
        self.optn.append(sum(self.tab(s) == self.act and not s.standing and not s.voided and self.usable(s) for s in self.stmts))
        self.dry += not any(self.tab(s) == self.act and not s.standing and not s.voided and self.usable(s) for s in self.stmts)
        cl = self.claims[self.act]
        before, self.chosen = len(self.player.chain), None
        res = super().round()
        if res is not None or self.endgame or self.player_locked:
            return res
        self.t += 1
        if self.chosen is not None and self.chosen.standing and self.tab(self.chosen) == self.act and len(self.player.chain) >= before:
            self.tabbed.append(self.player.chain[-1])
        fell = self.lost_card_last and self.last_refuted is cl     # 同回合周旋會把它收回手上，仍算打掉
        nodes = sum((n.issue == self.act or n in self.tabbed) and n not in self.old for n in self.player.chain)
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
        fin = d["opponent"]["behavior"].get("play_order_by_act", {}).get(order[-1]) if order else None
        o["_final"] = {k.rsplit("_", 1)[1]: v for k, v in fin.items()} if isinstance(fin, dict) else None
        o["_frames"] = {c["id"] for c in d["opponent"]["cards"] if c.get("frames")}
        o["_gone"] = {c["id"]: c["not_after_claims"] for c in d["opponent"]["cards"] if c.get("not_after_claims")}
        held = list(row["held"])[1 if o["picked_last"] else 0:]
        o["_all"] = o["_ids"] + held
        o["_ev"] = [claims[c]["evidence"] for c in row["proper_ids"]]
        o["_brk"] = {k: [claims[c]["evidence"] for c in row["safe_ids"] if k in brk[c]] for k in o["_all"]}
        tb = ((d.get("acts") or {}).get("table") or {}).get("by_act") or {}
        o["_table"] = {e: order.index(k) for k, v in tb.items() if k in order for e in v} if order else {}
        o["_sid"] = list(row["proper_ids"])
        o["_kill"] = {k: {c for c in row["safe_ids"] if k in brk[c]} for k in o["_all"]}
        o["_carry"] = list(row["carry"])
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
    turns = dry = t3 = d3 = 0
    optn = []
    key = [0, 0, 0, 0]             # 場次、第二幕輸的場次、其中抓漏洞論破、其中再獲勝
    res, how, lens, by, off, arg = [], [Counter(), Counter()], Counter(), {k: [0, 0, 0] for k in range(3)}, 0, 0
    for _ in range(n):
        o = ov(rng.choice(pools[pol]), pol)
        g = Debate(None, POLICIES[pol], rng, o) if kw is None else Acts(POLICIES[pol], rng, o, **kw)
        r = g.run()
        res.append(r)
        if kw is not None:
            off += g.off; arg += g.argued
            optn += g.optn; turns += g.turns; dry += g.dry; t3 += g.turns3; d3 += g.dry3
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
    return line + f"{acts} | {sum(k * v for k, v in lens.items()) / max(1, sum(lens.values())):.1f} | {p(lens[1] / max(1, sum(lens.values())))} | {p(off / max(1, arg))} | {wr} | {100 * dry / max(1, turns):.1f}%（決勝幕 {100 * d3 / max(1, t3):.1f}%）；平均 {sum(optn) / max(1, len(optn)):.1f} 個、只剩 1 個 {p(sum(x == 1 for x in optn) / max(1, len(optn)))} | {p(key[1] / n)}／{p(key[2] / max(1, key[1]))}／{p(key[3] / max(1, key[1]))} |"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--n", type=int, default=1500)
    ap.add_argument("--lastcard", type=float, default=None)
    ap.add_argument("--tendency", type=float, default=None)
    ap.add_argument("--md", default=None)
    ap.add_argument("--only", nargs="+", help="只跑名稱含這些字的變體")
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
            ("乙 切題，開場可信度 −20", dict(block=True, hp_loss=20)),
            *[(f"丁戊 有關的全上桌，{n}{w}", dict(block=True, off_rule="note", note_as=a_, **b_)) for n, a_ in (
                ("記下的算一節", "node"), ("記下的可直接打掉主張", "kill"), ("記下的不算兩節", "free"))
              for w, b_ in ((" 每幕先記最強的", dict(invest="best")), (" 亂丟", dict(wander=True)))],
            *[(f"第16節 {n}：{w}", dict(block=True, off_rule="note", r16=r_, **b_)) for n, r_ in (
                ("原型", ()), ("反駁落空", ("whiff",)), ("不看爭點數", ("issues",)), ("截斷要害要贏一段", ("key",)),
                ("沒牌就周旋", ("parry",)), ("四處都照字面", ("whiff", "issues", "key", "parry")), ("0.7.1 對齊前", R071A), ("0.7.1", R071), *[(f"0.7.1 只加 {k}", R071A + (k,)) for k in R071[3:]])
              for w, b_ in (("切題", {}), ("先記最強的", dict(invest="best")), ("看到反駁預兆才記", dict(invest="rebut")))],
            *[(f"丁戊 {n}{w}", dict(block=True, off_rule="note", **a_, **b_)) for n, a_ in (
                ("系統發 4 件保證有解，決勝幕全開", dict(pick=4, deal="fair", pick3=99)),
                ("系統發 4 件保證有解，決勝幕 5 件", dict(pick=4, deal="fair", pick3=5)),
                ("系統發 3 件保證有解，決勝幕全開", dict(pick=3, deal="fair", pick3=99)),
                ("系統發 4 件全隨機，決勝幕全開", dict(pick=4, deal="random", pick3=99)))
              for w, b_ in ((" 切題", {}), (" 故意先記", dict(invest=True)), (" 亂丟", dict(wander=True)))],
            ("丁 故意先記一節", dict(block=True, off_rule="note", invest=True)),
            ("戊 每幕挑 3 件", dict(block=True, pick=3)), ("戊 每幕挑 4 件", dict(block=True, pick=4)),
            ("丁 亂丟，記過一次就改", dict(block=True, off_rule="note", wander=True, learns=True)),
            ("丁 亂丟，一直不改", dict(block=True, off_rule="note", wander=True)),
            ("己 亂丟，被擋一次就改", dict(off_rule="patience", wander=True, learns=True)),
            ("己 亂丟，一直不改", dict(off_rule="patience", wander=True)))]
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
    if a.only:
        V = [v for v in V if any(k in v[0] for k in a.only)]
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
