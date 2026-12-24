# 逐回合對照紀錄（規則 0.7.1）

`acts_0_7_1.json` 是陣列，每場一個物件。雙方出招都寫死，重播就能得到同樣結果（產生時已自動重播核對）。
產生：在 `v2/sim` 執行 `uv run python -X utf8 traces.py ../demo/debate_data_acts.json --commit <資料檔的 commit> --n 90000`。

* 每一回合的欄位都是**這回合結算後**的狀態，而且拍在換段之前：下一段開場提回的節，記在下一回合的 `recalled`，那時才出現在 `player_chain`。
* `source`：`table`／`noted`／`blocked_noted`（筆記上已有一筆）／`blocked_past`（已經談過）；打迷糊仗是 null。被記下或擋下的回合，`player` 寫的是玩家原本想做的事。
* `noted`：這一段記下的說法，記下之後到段末都會列出。提回之後可以再記下一筆。
* `stage_links`：這一段接上、還站著的節（含提回的）。`final_links`：同一個數，只在決勝有值。
* `thesis`：這一段的主張（法 L2、機 L1、動 L5）。`unsaid` 沒打出來過、`on` 在他鏈上、`down` 不在鏈上也不會再以原牌出現。
* `opponent.card`：`L1'` `L2'` `L5'` 是改口牌。`opp_hand` 是結算後他手上的牌。
* `opp_off_guard`／`player_off_balance`：帶到下一回合的破防／失守。`momentum`：破竹層數。`psy`：P 壓力、G 罪惡感、A 怒氣。
* `outcome`：`ronpa`／`keystone`／`zero`（他歸零）／`reverse`（被逆論破）／`player_zero`／`timeout_win`／`timeout_lose`。
* 殘局不列在 `rounds`，寫在 `endgame`；`result.rounds` 含殘局那一回合。`承受` 是玩家選擇不截斷最後一張牌。
* 數字來自模擬自己的引擎，只供參考。範圍限制：沒有詭辯、接話、心理牌、援護、失守，他也沒有撿來的牌。
