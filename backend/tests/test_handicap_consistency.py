"""回归测试：value_bet AH 盘口 key 符号一致性。

覆盖 value_bet_service._consensus —— AH 盘口 key 与 llm_handicap_num 同口径
（正=客让/负=主让），不得取反，主/客两侧价格不交换。
"""

from app.services.value_bet_service import _consensus


def test_consensus_ah_key_matches_handicap_num_sign():
    snaps = [{
        "odds_data": [
            {"bookmaker": "test", "entries": [
                # 客让0.5：Inter(客) 让 0.5，主侧=1.98 客侧=1.88
                {"ah_line": 0.5, "ah_home_raw": 1.98, "ah_away_raw": 1.88},
                # 主让1.75：Barca(主) 让 1.75，主侧=1.82 客侧=2.02
                {"ah_line": -1.75, "ah_home_raw": 1.82, "ah_away_raw": 2.02},
            ]},
        ],
    }]
    cons = _consensus(snaps)
    assert set(cons["ah"].keys()) == {0.5, -1.75}
    assert cons["ah"][0.5]["home_side"] == 1.98
    assert cons["ah"][0.5]["away_side"] == 1.88
    assert cons["ah"][-1.75]["home_side"] == 1.82
    assert cons["ah"][-1.75]["away_side"] == 2.02
