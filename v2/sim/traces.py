"""逐回合對照紀錄：給遊戲的參考模型／引擎核對規則 0.7.1 第 16 節用。

usage:  uv run python -X utf8 traces.py ../demo/debate_data_acts.json --commit 338a739 [--n 200000]

對手照規則的 AI 出招，玩家隨機亂試；每種情境搜尋很多場，留下回合數最短、符合條件的一場。
輸出前把每一場的出招原樣重播一次，結果不同就報錯（＝紀錄裡的出招足以重現整場）。
玩家只用「真的、對手駁不倒」的正論，沒有詭辯、接話、心理牌、援護；不重說被擋下的說法。
"""
import argparse
import json
import os
import random
from concurrent.futures import ProcessPoolExecutor

import params as P
from check45 import load
from engine import ATTACK, FORCE, PARRY, REBUT
from phase_sim import Acts, setup
from policies import POLICIES

CARRY = "E03 E04 E05 E06 E07 E08 E10 E11".split()      # 三件「他會撿」的都帶走，所以他沒有撿來的牌
APPRAISE = ["A01", "A04"]
OPP = {ATTACK: "立論", FORCE: "強辯", REBUT: "反駁", PARRY: "周旋"}
KIND = {"argue": "議論", "intercept": "截斷", "dismantle": "拆台", "stall": "打迷糊仗"}
STAGE_RESULT = {"claim": "win_cut", "nodes": "win_links", "lost": "lose"}


class Player:
    """代替策略：出招由 Trace 決定。"""
    name = "careful"

    def comeback_read(self, d):
        return 0.0

    def counter_last(self, d, has):
        return d.cut_last

    def decide(self, d, seen, card):
        return d.player_turn(card)


class Trace(Acts):
    def __init__(self, o, info, rng, entry, script=None):
        self.info, self.script, self.log = info, script, []
        self.snap = self.recalled = self.seg_note = None
        self.style = [rng.random() for _ in range(5)]
        self.cut_last = script["endgame"]["player"]["action"] == "截斷" if script and script["endgame"] else rng.random() < 0.7
        super().__init__(POLICIES["careful"], rng, o, claim_at=None, need=(1, 3), cap=16, fallback="data", keystone="win1",
                         block=True, off_rule="note", limits=(3, 3) if entry == "won" else (2, 3))
        self.policy = Player()
        self.counter_p = (1.0, 1.0)
        for k, c in self.by_id.items():
            c.tid = k
        self.st = {c: s for s in self.stmts for c in [self.sid[id(s)]]}

    # ---- 對手
    def opp_choose(self):
        act, card = super().opp_choose()                    # 重播時也要跑：F3 的移除、說過主張的記號都在裡面
        if self.script:
            r = self.script["rounds"][len(self.log)]["opponent"]
            act = next(k for k, v in OPP.items() if v == r["action"])
            card = next((c for c in self.hand if self.name(c) == r["card"]), None)
            assert (card is None) == (r["card"] is None), r
        self.opp_move = (act, card)
        return act, card

    def name(self, card):
        return getattr(card, "tid", None)

    # ---- 玩家
    def source(self, claim):
        e = self.info["claims"][claim]["evidence"]
        a = self.tables[e] if e else self.info["order"].index(self.info["claims"][claim]["issue"])
        if self.act == 2 or a == self.act:
            return "table"
        return "blocked_past" if a < self.act else "blocked_noted" if self.noted else "noted"

    def options(self):
        """(行動, 說法, 對象)：說法不和站著的、記下的互斥。"""
        up = [c for c, s in self.st.items() if s.standing]
        ex = self.info["ex"]
        ok = [c for c in self.info["use"] if not any(u in ex[c] for u in up)]
        args = [("argue", c, None) for c in ok if not self.st[c].standing and not self.st[c].said]
        act, card = self.opp_move
        hit = [("intercept", c, card) for c in ok if act in (ATTACK, FORCE) and card is not None and self.name(card) in self.info["brk"][c]]
        dis = [("dismantle", c, n.card) for n in self.opp.chain for c in ok if self.name(n.card) in self.info["brk"][c]]
        return args, hit, dis

    def player_turn(self, card):
        r = self.rng
        if self.script:
            m = self.script["rounds"][len(self.log)]["player"]
            kind = next(k for k, v in KIND.items() if v == m["action"])
            claim = m["claim"]
            target = self.opp_move[1] if kind == "intercept" else next((n.card for n in self.opp.chain if self.name(n.card) == m["target"]), None)
        else:
            args, hit, dis = self.options()
            on = [x for x in args if self.source(x[1]) == "table"]
            off = [x for x in args if self.source(x[1]) != "table"]
            pi, pd, po, ps, _ = self.style
            pick = (hit if hit and r.random() < pi else dis if dis and r.random() < pd else
                    off if off and r.random() < po * 0.5 else None if r.random() < ps else on)
            kind, claim, target = r.choice(pick) if pick else ("stall", None, None)
        src = self.source(claim) if claim else None
        self.move = dict(action=KIND[kind], evidence=self.info["claims"][claim]["evidence"] if claim else None, claim=claim,
                         target=self.name(target) if target is not None else None, cover=False)
        self.src_now = src
        if kind == "stall":
            return {"kind": "stall"}
        s = self.st[claim]
        if src != "table":
            if src == "noted":
                self.noted[self.tab(s)] = s
                s.standing = True
                self.seg_note = claim
            return {"kind": "pass"}
        if kind == "argue":
            self.chosen = s
            return {"kind": "argue", "soph": False, "stmt": s, "issue": s.issue, "mult": 1.0}
        s.said = True
        target.covered = True                                # 重播／選招時已確認這個說法打得掉它
        if kind == "intercept":
            return {"kind": "intercept", "soph": False}
        return {"kind": "dismantle", "soph": False, "node": next(n for n in self.opp.chain if n.card is target)}

    def keystone_open(self):
        return self.keystone_node() is not None and self.wins > 0 and (self.opp.hp <= 0.5 * self.opp.max_hp or self.broken > 0)

    # ---- 記錄
    def state(self, act):
        self.drop_gone()
        for c in self.hand:                                  # 新出現的牌＝改口牌
            if not hasattr(c, "tid"):
                c.tid = self.o_claims[c.issue] + "'"
        base, on = self.o_claims[act], [self.name(n.card) for n in self.opp.chain]
        links = sum(n not in self.old for n in self.player.chain)
        r2 = lambda x: round(x, 2)
        return dict(
            player_chain=[n.cid for n in self.player.chain], opp_chain=on, opp_hand=[self.name(c) for c in self.hand],
            stage_links=links, final_links=links if act == 2 else None,
            thesis="on" if base in on else "unsaid" if any(c is self.claims[act] for c in self.hand) and not self.was_on else "down",
            player_hp=r2(self.player.hp), opp_hp=r2(self.opp.hp), psy=dict(zip("PGA", map(r2, self.psy))),
            opp_off_guard=self.broken > 0, player_off_balance=self.shisshu or self.shisshu_next, momentum=self.hachiku)

    def new_act(self):
        if hasattr(self, "st"):                              # 換段之前先拍下這一段結束時的樣子
            self.link(self.act - 1)
            self.snap = self.state(self.act - 1)
            self.was_on = False
            self.seg_after = self.seg_note
            self.seg_note = None
        else:
            self.was_on = False
        n = len(self.player.chain)
        st = self.noted.get(self.act)
        super().new_act()
        if len(self.player.chain) > n:
            self.player.chain[-1].cid = self.recalled = self.sid[id(st)]

    def round(self):
        if self.endgame:                                     # 殘局回合另外記
            trig = self.endgame
            res = super().round()
            self.ending = dict(trigger=trig, last_card="K1", player=dict(action="截斷" if self.cut_last else "承受", claim="04B" if self.cut_last else None))
            return res
        act, before, wins = self.act, len(self.how), self.wins
        table = [e for e in self.info["hand"] if act == 2 or self.tables[e] == act]
        rec = dict(round=self.rnd, stage=self.info["order"][act], stage_round=(self.t if act < 2 else self.turns3) + 1, table=table, recalled=self.recalled)
        self.recalled = self.snap = None
        self.src_now = None
        ron = self.ronpa_done
        res = super().round()
        if not self.snap:
            self.link(act)
        st = self.snap or self.state(act)
        a, c = self.opp_move
        out = None
        if self.ronpa_done and not ron:
            out = "keystone" if self.key_fired or self.move["target"] == "L2" else "ronpa"
        elif self.endgame:
            out = "zero"
        elif self.player_locked:
            out = "reverse"
        elif res is not None:
            out = "player_zero" if not res.win else res.kind
        rec.update(player=self.move, opponent=dict(action=OPP[a], card=self.name(c) if c is not None else None), source=self.src_now,
                   noted=self.seg_after if self.snap else self.seg_note, **st,
                   stage_result=STAGE_RESULT[self.how[-1]] if len(self.how) > before else None, stages_won=self.wins, outcome=out)
        self.log.append(rec)
        return res

    def link(self, act):
        for n in self.player.chain:
            if not hasattr(n, "cid"):
                n.cid = self.move["claim"]
        if any(self.name(n.card) == self.o_claims[act] for n in self.opp.chain):
            self.was_on = True

    def dump(self):
        self.ending, self.seg_after = None, None
        r = self.run()
        if r.kind == "timeout":
            self.log[-1]["outcome"] = "timeout_win" if r.win else "timeout_lose"
        return dict(rounds=self.log, endgame=self.ending, result=dict(win=r.win, grade=r.grade if r.win else None, kind=r.kind, rounds=min(r.rounds, len(self.log) + bool(self.ending))))


def has(t, **kw):
    return [r for r in t["rounds"] if all(r[k] == v for k, v in kw.items())]


def results(t):
    return [r["stage_result"] for r in t["rounds"] if r["stage_result"]]


def last(t):
    return t["rounds"][-1]["outcome"]


def recall_links(t):
    x = [r for r in t["rounds"] if r["stage"] == "機"]
    return len(x) == 3 and x[0]["recalled"] and x[-1]["stage_result"] == "win_links" and x[-1]["stage_links"] == 2 and x[0]["recalled"] in x[-1]["player_chain"]


def reused(t):
    """站住兩節贏的段：主張留在鏈上，決勝被拆掉、周旋收回、再打一次。"""
    for i, s, k in ((0, "法", "L2"), (1, "機", "L1")):
        seg = has(t, stage=s, stage_result="win_links")
        fin = has(t, stage="動")
        if seg and k in seg[0]["opp_chain"] and any(r["player"]["target"] == k for r in fin) and any(r["opponent"]["card"] == k for r in fin):
            return True
    return False


def swapped(t):
    fin = has(t, stage="動")
    return any(r["opponent"]["card"] == "L5'" for r in fin) and any(r["player"]["target"] == "L5'" for r in fin)


def f3_gone(t):
    f = [r for r in t["rounds"] if "F3" in r["opp_hand"]]
    return results(t)[:1] == ["lose"] and has(t, stage="動") and f and t["rounds"][-1] not in f and not has(t, opponent=dict(action="立論", card="F3")) and not has(t, opponent=dict(action="強辯", card="F3"))


WANT = [
    ("T1", "won", "兩段都打掉主張，決勝破防時接 1 節論破", lambda t: results(t) == ["win_cut"] * 2 and last(t) == "ronpa" and t["rounds"][-1]["final_links"] == 1),
    ("T2", "lost", "第 1 段只有 2 回合且他守住，第 2 段站住兩節贏，決勝拆掉 L2 抓漏洞", lambda t: results(t) == ["lose", "win_links"] and last(t) == "keystone" and t["rounds"][-1]["player"]["action"] == "拆台"),
    ("T3", "won", "第 1 段記下一筆，第 2 段開場提回，靠它湊成站住兩節", lambda t: recall_links(t) and t["result"]["win"]),
    ("T4", "won", "同一段第二次拿包裡的，以及拿已經談過的證物：都被擋下", lambda t: has(t, source="blocked_past") and any(has(t, source="noted", stage=r["stage"]) for r in has(t, source="blocked_noted"))),
    ("T5", "won", "兩段都輸，決勝不能論破，磨到歸零進殘局", lambda t: results(t) == ["lose"] * 2 and last(t) == "zero" and has(t, stage="動")),
    ("T6", "won", "時限到了，玩家贏", lambda t: last(t) == "timeout_win"),
    ("T7", "won", "時限到了，玩家輸", lambda t: last(t) == "timeout_lose"),
    ("T8", "won", "站住兩節贏的段，主張留在他鏈上；決勝被拆掉後周旋收回，再打一次", reused),
    ("T9", "won", "決勝打掉 L5，換成 L5′；L5′ 打出來又被打掉", swapped),
    ("T10", "won", "第 1 段輸（F3 沒被移除），07A 或 07B 站住後 F3 從他手上移除", f3_gone),
    ("T11", "won", "最後一個回合論破，殘局照樣打完", lambda t: len(t["rounds"]) == 16 and last(t) in ("ronpa", "keystone")),
]
_S = {}


def prepare(path):
    if path not in _S:
        P.LASTCARD_PER_CRACK = 15
        rows, _, ov = setup(path, 0.5)
        d, ev, cards, claims, _, brk, _ = load(path)
        row = next(r for r in rows if r["carry"] == CARRY and r["appraise"] == APPRAISE)
        brk = {c: set(v) for c, v in brk.items()}
        for c in d["opponent"]["cards"]:
            for x in (c.get("retract") or {}).get("breakable_by", []):
                brk[x].add(c["id"] + "'")
        ex = {c: set(v.get("exclusive") or []) for c, v in claims.items()}
        for c in list(ex):
            for x in ex[c]:
                ex[x].add(c)
        hand = [e["id"] for e in d["evidence"] if e.get("on_table") or e["id"] in CARRY]
        info = dict(claims=claims, brk=brk, ex=ex, hand=hand, order=d["acts"]["order"], use=[c for c in row["safe_ids"] if claims[c]["true"]])
        _S[path] = info, ov(row, "careful")
    return _S[path]


def play(path, seed, entry, script=None):
    info, o = prepare(path)
    return Trace(o, info, random.Random(seed), entry, script).dump()


def search(j):
    path, k, n = j
    best = {}
    for i in range(n):
        for entry in ("won", "lost") if i % 4 == 0 else ("won",):
            t = play(path, f"{k}-{i}", entry)
            for w, e, _, ok in WANT:
                if e == entry and (w not in best or len(t["rounds"]) < len(best[w]["rounds"])) and ok(t):
                    best[w] = t
    return best


def replays(path, entry, t):
    try:
        return all(t[k] == v for k, v in play(path, "replay", entry, script=t).items())
    except (AssertionError, KeyError, IndexError, StopIteration):
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--commit", required=True, help="資料檔的 commit，寫進紀錄")
    ap.add_argument("--n", type=int, default=30000, help="搜尋場數")
    ap.add_argument("--out", default="traces/acts_0_7_1.json")
    ap.add_argument("--fresh", action="store_true", help="全部重找；預設保留舊檔裡照現在的規則重播仍相同的場次")
    a = ap.parse_args()
    J = 6
    with ProcessPoolExecutor(J) as ex:
        found = list(ex.map(search, [(a.path, k, a.n // J) for k in range(J)]))
    old = {} if a.fresh or not os.path.exists(a.out) else {t["id"]: t for t in json.load(open(a.out, encoding="utf-8"))}
    out = []
    for w, entry, text, _ in WANT:
        c = [f[w] for f in found if w in f]
        if w in old and replays(a.path, entry, old[w]):
            out.append(old[w])
            print(f"{w} 保留")
            continue
        if not c:
            print(f"{w} 找不到：{text}")
            continue
        t = min(c, key=lambda t: len(t["rounds"]))
        again = play(a.path, "replay", entry, script=t)
        assert again == t, f"{w} 重播結果不同"
        out.append(dict(id=w, note=text, data_commit=a.commit, rules="0.7.1", carry=CARRY, on_table=["E01"], appraisals=APPRAISE, entry=entry, **t))
        print(f"{w} {len(t['rounds'])} 回合 {results(t)} {last(t)} → {'贏' if t['result']['win'] else '輸'} 等級 {t['result']['grade']}：{text}")
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    json.dump(out, open(a.out, "w", encoding="utf-8", newline="\n"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
