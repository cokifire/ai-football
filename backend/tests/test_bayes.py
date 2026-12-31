import json
import math
import os

from prediction.bayes import (
    blend_prior, calculate_elo_change, elo_probabilities,
    market_divergence, normalize_3way, poisson_markets,
)


def test_probabilities_are_normalized():
    probs = normalize_3way({"home": 4, "draw": 2, "away": 4})
    assert math.isclose(sum(probs.values()), 1.0)
    assert probs["draw"] == 0.2


def test_elo_home_advantage_and_blend():
    elo = elo_probabilities(1500, 1500)
    assert elo["home"] > elo["away"]
    final = blend_prior(elo, {"home": 0.2, "draw": 0.2, "away": 0.6})
    assert final["away"] > final["home"]
    assert math.isclose(sum(final.values()), 1.0)


def test_finished_fixture_elo_change_is_zero_sum_and_rewards_home_win():
    home_delta, away_delta = calculate_elo_change(1500, 1500, 2, 0)
    assert home_delta > 0
    assert away_delta < 0
    assert math.isclose(home_delta + away_delta, 0.0)


def test_poisson_market_and_devig_market_check():
    markets = poisson_markets(1.4, 0.9)
    assert math.isclose(sum(markets["1x2"].values()), 1.0, abs_tol=1e-3)
    odds = [{"bookmaker": "test", "entries": [{"home_raw": 2.0, "draw_raw": 3.5, "away_raw": 4.0}]}]
    check = market_divergence(odds, markets["1x2"])
    assert check["status"] == "AVAILABLE"
    assert math.isclose(sum(check["market"].values()), 1.0)


def test_prediction_schema_requires_final_1x2_fields():
    """预测输出契约必须包含 LLM 最终 1X2 三路概率，供 win_* 落库。"""
    schema_path = os.path.join(
        os.path.dirname(__file__), "..", "llm", "schemas", "prediction_output.schema.json",
    )
    with open(schema_path, encoding="utf-8") as fh:
        schema = json.load(fh)
    required = set(schema["required"])
    for field in ("home_pct", "draw_pct", "away_pct"):
        assert field in schema["properties"]
        assert field in required
    assert schema["additionalProperties"] is False
