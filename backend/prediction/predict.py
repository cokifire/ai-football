"""
推理入口:给定 fixture_id,执行完整预测流程并写入 predictions 表.

流程:
  1. 从 DB 读取比赛信息
  2. 提取特征 → XGBoost 推理(λ, Top3, 参考概率)
  3. 赔率(API-Football 实时; 失败时回退到 Flashscore 爬取)
  4. LLM(全量数据 + XGBoost 参考) 最终决策
  5. 写入 predictions 表
"""

import os
import sys
import json
import pickle
import re
import time
from datetime import datetime, timezone
from typing import Any

import numpy as np
from scipy.stats import poisson
from loguru import logger

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from sqlalchemy import text
from app.db.session import SessionLocal
from app.core.config import settings
from llm.codex_cli import PREDICTION_SCHEMA_PATH, CodexError, run_codex
from prediction.features import extract_features_for_fixture
from prediction.training.model import load_models
from prediction.training.data import assign_group
from prediction.bayes import (
    blend_prior, market_divergence, team_elo_prior,
)
from prediction.training.model import fill_na_with_medians, load_feature_medians
from app.services.calibration_service import direction_calibration_hint
from app.services.market_odds import consensus
from prediction.derivation import build_derived_context, convert_ou_prob

import pandas as pd

MODELS_DIR = os.path.join(os.path.dirname(__file__), 'models')
FEATURE_COLS_PATH = os.path.join(MODELS_DIR, 'feature_cols.pkl')


# ── API-Football 请求 ──
# 统一走 app.core.api_football 的多通道客户端：节流、主备 key 自动切换、
# 限流重试都集中在统一模块里，预测路径与赛程同步路径共用同一份预算。
from app.core.api_football import (
    api_football_get_sync,
    ApiFootballError,
    ApiFootballQuotaExceeded,
    ApiFootballRateLimited,
    ApiFootballProxyError,
)


def _api_get(path: str, params: dict, timeout: float = 10.0) -> dict:
    """请求 API-Football 的指定接口，返回解析后的 JSON。

    统一走 app.core.api_football 的多通道客户端：主 key 当日额度耗尽时自动
    切换「备用 key + 代理出口」通道（与赛程同步共用同一份 10 次/分钟预算）。
    失败时返回 {} 供调用方降级，不抛异常——保持历史契约；唯「当日额度耗尽
    （主备都用完）」会返回 ``{"errors": {"requests": ...}}`` 哨兵，让
    ``_fetch_odds`` 能向上游透出 429「接口受限」而非误报「无赔率」。
    """
    if not settings.api_football_base_url:
        logger.debug("api_football_base_url 未配置，跳过 API-Football 请求")
        return {}
    try:
        resp = api_football_get_sync(path, params=params, timeout=timeout)
        return resp.json()
    except ApiFootballQuotaExceeded as e:
        logger.warning(f"API-Football key 额度耗尽 [{path}]: {e}")
        # 保持 _fetch_odds 的 {"__api_error__": ...} 哨兵契约, 让手动赔率抓取
        # 端点能识别「接口受限」并返回 429, 而不是误报成「无赔率」。
        return {"errors": {"requests": str(e)}}
    except ApiFootballRateLimited as e:
        logger.warning(f"API-Football 短时限流 [{path}]: {e}")
        return {}
    except ApiFootballProxyError as e:
        logger.warning(f"API-Football 代理通道不可用 [{path}]: {e}")
        return {}
    except ApiFootballError as e:
        logger.warning(f"API-Football 请求失败 [{path}]: {e}")
        return {}
    except Exception as e:  # noqa: BLE001 - json 解析失败等
        logger.warning(f"API-Football 响应解析失败 [{path}]: {e}")
        return {}


def _load_feature_cols() -> list[str]:
    with open(FEATURE_COLS_PATH, 'rb') as f:
        return pickle.load(f)


def _load_best_models(league_id: int) -> tuple[dict, str]:
    league_key = f'L_{league_id}'
    m = load_models(league_key)
    if m:
        return m, league_key
    group = assign_group(league_id)
    m = load_models(group)
    if m:
        return m, group
    m = load_models('GLOBAL')
    if m:
        return m, 'GLOBAL'
    return None, None


def _poisson_top3(lambda_home: float, lambda_away: float,
                  max_goals: int = 8) -> list[dict]:
    lh = max(0.1, min(lambda_home, 8.0))
    la = max(0.1, min(lambda_away, 8.0))
    scores = []
    for h in range(max_goals + 1):
        for a in range(max_goals + 1):
            p = poisson.pmf(h, lh) * poisson.pmf(a, la)
            scores.append({'score': f'{h}-{a}', 'prob': round(float(p), 4)})
    scores.sort(key=lambda x: x['prob'], reverse=True)
    return scores[:3]


# 胜负口径别名：llm_win 落库后要与赛果直接比对，写法不统一会导致命中率永远判不中。
_WIN_LABEL_ALIASES = {
    "home": "主胜", "home win": "主胜", "主队": "主胜", "主队胜": "主胜", "主胜": "主胜",
    "draw": "平局", "draws": "平局", "平": "平局", "平局": "平局", "和局": "平局",
    "away": "客胜", "away win": "客胜", "客队": "客胜", "客队胜": "客胜", "客胜": "客胜",
}


def _normalize_llm_fields(parsed: dict) -> dict:
    """将模型可能返回的列表/数值字段规整为字符串，避免写入 TEXT 列时报错。

    对缺失/异常字段做容错：任何字段（含值本身）只要无法安全转字符串，
    都统一落为 ""，绝不让单字段异常把整次 LLM 预测拖垮（此前曾因
    data['venue'] 缺失触发 KeyError，导致整场预测被判失败）。
    """
    out = {}
    for k, v in parsed.items():
        if v is None:
            out[k] = ""
        elif isinstance(v, list):
            try:
                out[k] = ",".join(str(x) for x in v)
            except Exception:
                out[k] = ""
        else:
            try:
                out[k] = str(v)
            except Exception:
                out[k] = ""
    alias = _WIN_LABEL_ALIASES.get(str(out.get("win", "")).strip().lower())
    if alias:
        out["win"] = alias
    return out


def _call_codex_provider(
    prompt: str, *, model: str, base_url: str, api_key: str, provider_name: str
) -> dict | None:
    """经 codex exec 完成一次预测推理，并校验其结构化输出。

    失败对 codex 重试 codex_retries 次（覆盖执行失败、解析失败、缺字段
    三类不合规输出），不回退 HTTP。输出由 --output-schema 强约束为 13 字段
    JSON，这里仍做解析/归一/必填二次校验，防 schema 之外的脏数据进库。
    """
    deadline = time.monotonic() + float(settings.codex_timeout_predict)
    attempts = max(settings.codex_retries, 0) + 1
    for attempt in range(1, attempts + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("{} 超出总超时预算，停止重试", provider_name)
            return None
        content = run_codex(
            prompt,
            schema_path=PREDICTION_SCHEMA_PATH,
            model=model,
            base_url=base_url,
            api_key=api_key,
            sandbox=settings.codex_sandbox,
            timeout=remaining,
            retries=0,
            label=provider_name,
        )
        if content is None:
            return None
        # codex 在 exec 完成前不返回中间/流式数据；这里把最终返回的原始内容落日志，
        # 便于排查前端误判为失败时后端实际收到了什么。
        logger.info("{} 返回原始内容(长度={}): {!r}", provider_name, len(content), content[:2000])
        parsed = _parse_llm_json(content)
        if not parsed:
            logger.warning("{} 返回内容中未找到 JSON，preview={!r}", provider_name, content[:500])
            continue
        # 先规整再校验：schema 已限定 win/handicap_team/ou_type 取值，这里再兜底
        # 归一一次，防止上游契约放宽后出现 home/draw/away 这类别名写法。
        parsed = _normalize_llm_fields(parsed)
        if not _has_required_llm_fields(parsed):
            logger.warning("{} 返回缺少必要预测字段，keys={}", provider_name, sorted(parsed.keys()))
            continue
        return parsed
    return None


def _call_llm(prompt: str) -> tuple[dict | None, str | None]:
    """以 codex CLI 完成最终预测；主模型不可用时改用备用模型名（仍走 codex）。

    返回 ``(结果, 实际出结果的模型名)``，两侧都失败时为 ``(None, None)``。
    模型名要落库，否则事后无法区分一条预测是主模型还是备用模型算出来的。
    """
    if settings.prediction_use_codex_default:
        logger.info("使用 codex 默认模型配置进行预测")
        result = _call_codex_provider(
            prompt,
            model="",
            base_url="",
            api_key="",
            provider_name="codex 默认模型",
        )
        if result is not None:
            return result, "codex:default"
        return None, None

    if (settings.prediction_llm_model or "").strip():
        primary_name = f"codex 主预测 ({settings.prediction_llm_model})"
        result = _call_codex_provider(
            prompt,
            model=settings.prediction_llm_model,
            base_url=settings.prediction_llm_base_url,
            api_key=settings.prediction_llm_api_key,
            provider_name=primary_name,
        )
        if result is not None:
            logger.info("预测 LLM 成功: provider=codex, model={}", settings.prediction_llm_model)
            return result, f"codex:{settings.prediction_llm_model}"
    else:
        logger.warning("未配置 prediction_llm_model，跳过主预测模型")

    fallback_model = (settings.prediction_fallback_llm_model or "").strip()
    if not fallback_model:
        return None, None
    fallback_name = f"codex 备用预测 ({fallback_model})"
    logger.warning("主预测模型不可用，切换备用模型: {}", fallback_name)
    fallback_base_url = settings.prediction_fallback_llm_base_url or settings.prediction_llm_base_url
    fallback_api_key = settings.prediction_fallback_llm_api_key or settings.prediction_llm_api_key
    result = _call_codex_provider(
        prompt,
        model=fallback_model,
        base_url=fallback_base_url,
        api_key=fallback_api_key,
        provider_name=fallback_name,
    )
    if result is not None:
        logger.info("预测 LLM 成功: provider=codex-fallback, model={}", fallback_model)
        return result, f"codex:{fallback_model}"
    return None, None


def _parse_llm_json(content: str) -> dict | None:
    """从模型回复中提取第一个合法 JSON object。"""
    decoder = json.JSONDecoder()
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)

    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _has_required_llm_fields(data: dict) -> bool:
    required = (
        "handicap_num", "handicap_team", "handicap_pct",
        "ou_line", "ou_type", "ou_pct", "deep_report",
        # 胜负与比分现在是 LLM 自己的结论（不再由贝叶斯结果回填），缺了就会让
        # llm_win/llm_score 落空：命中率判不了，auto_predict 的重算条件也会一直成立。
        "win", "win_pct", "score",
        # 三路概率：win_home/win_draw/win_away 落 LLM 最终 1X2 分布，缺了就无法
        # 落库，重算条件同样会一直成立。
        "home_pct", "draw_pct", "away_pct",
    )
    # 注意：handicap_num 可能为 0（平手盘），不能用 `or ""` 的布尔判断，
    # 否则合法值 0 会被误判为“缺失”，导致整场预测被丢弃。
    for k in required:
        v = data.get(k)
        if v is None or str(v).strip() == "":
            return False
    return True


def _pct_to_float(value) -> float | None:
    """把 LLM 输出的百分比字符串（如 "45%"）转成 0-1 浮点，失败返回 None。"""
    if value is None:
        return None
    try:
        return float(str(value).strip().rstrip('%')) / 100.0
    except (ValueError, TypeError):
        return None


def _parse_1x2(values) -> dict | None:
    """解析 1X2（主/平/客）赔率，返回隐含概率与原始赔率，失败返回 None。"""
    try:
        vals = {v["value"]: float(v["odd"]) for v in values}
        ho, dr, aw = vals.get("Home"), vals.get("Draw"), vals.get("Away")
        if not (ho and dr and aw):
            return None
        t = 1 / ho + 1 / dr + 1 / aw
        return {
            "home_odd": round(1 / ho / t, 3), "draw_odd": round(1 / dr / t, 3), "away_odd": round(1 / aw / t, 3),
            "home_raw": ho, "draw_raw": dr, "away_raw": aw,
        }
    except Exception:
        return None


def _parse_asian_handicap(values) -> dict | None:
    """解析亚盘（Asian Handicap）。

    收集所有让球盘口，默认取双方赔率最相近（原始赔率差最小）的盘口线，
    即庄家认为最均衡的让球盘；返回该盘口的让球线与两侧隐含概率/原始赔率。
    """
    try:
        lines: dict = {}
        for v in values:
            s = v["value"]  # e.g. "Home -1.5"
            team, hcap = s.rsplit(" ", 1)
            hcap = float(hcap)
            lines.setdefault(hcap, {})[team] = float(v["odd"])
        # 仅保留主/客都有的有效盘口
        valid = {ln: o for ln, o in lines.items() if o.get("Home") and o.get("Away")}
        if not valid:
            return None
        # 默认取双方（主/客）赔率最相近的盘口线
        ln = min(valid, key=lambda l: abs(valid[l]["Home"] - valid[l]["Away"]))
        ho, ao = valid[ln]["Home"], valid[ln]["Away"]
        t = 1 / ho + 1 / ao
        return {
            "ah_line": ln,
            "ah_home_odd": round(1 / ho / t, 3), "ah_away_odd": round(1 / ao / t, 3),
            "ah_home_raw": ho, "ah_away_raw": ao,
        }
    except Exception:
        return None


def _parse_over_under(values, prefer_line: float | None = None) -> dict | None:
    """解析大小球（Goals Over/Under）。

    默认（prefer_line 为 None）取双方赔率最相近（原始赔率差最小）的盘口线，
    即庄家认为最均衡、最像"五五开"的盘口；若指定 prefer_line 且该盘口存在则优先使用。
    """
    try:
        lines: dict = {}
        for v in values:
            s = v["value"]  # e.g. "Over 2.5"
            kind, ln = s.rsplit(" ", 1)
            ln = float(ln)
            lines.setdefault(ln, {})[kind] = float(v["odd"])
        # 仅保留 Over / Under 都有的有效盘口
        valid = {ln: o for ln, o in lines.items() if o.get("Over") and o.get("Under")}
        if not valid:
            return None
        if prefer_line is not None and prefer_line in valid:
            ln = prefer_line
        else:
            # 默认：取双方（大/小）赔率最相近的盘口线
            ln = min(valid, key=lambda l: abs(valid[l]["Over"] - valid[l]["Under"]))
        ov, un = valid[ln]["Over"], valid[ln]["Under"]
        t = 1 / ov + 1 / un
        return {
            "ou_line": ln,
            "ou_over_odd": round(1 / ov / t, 3), "ou_under_odd": round(1 / un / t, 3),
            "ou_over_raw": ov, "ou_under_raw": un,
        }
    except Exception:
        return None


def _market_over25_prob(cons: dict, share: float = 0.55) -> float | None:
    """从 consensus 的 ou 共识里取「市场去水 P(大2.5)」，对齐 over25_prob 口径。

    优先取 2.5 线；无 2.5 线时取两侧隐含概率最接近 50/50 的最均衡线 L，
    经泊松反解 total 后换算到 P(大2.5)，而不是把 P(大L) 直接当 P(大2.5)
    （高线时低估 ~15-20pp）。
    share = P(主胜)/(P(主胜)+P(客胜))（模型先验两路份额），仅影响 λ 拆分。
    返回 0-1 概率，无大小球共识时返回 None。
    """
    ou = (cons or {}).get("ou") or {}
    if not ou:
        return None

    def _devig(over_odd, under_odd):
        over_odd, under_odd = float(over_odd), float(under_odd)
        return (1.0 / over_odd) / (1.0 / over_odd + 1.0 / under_odd)

    if 2.5 in ou:
        s = ou[2.5]
        return _devig(s["over"], s["under"])
    line = float(min(ou, key=lambda ln: abs(1 / float(ou[ln]["over"]) - 1 / float(ou[ln]["under"]))))
    s = ou[line]
    return convert_ou_prob(share, _devig(s["over"], s["under"]), line, target=2.5)


# 固定庄家白名单（大小写不敏感匹配）。仅抓取并保留这些庄家的赔率数据，
# 用于替代原先「取数据最多前 5 家」的逻辑，保证各家数据来源稳定一致。
ODDS_BOOKMAKER_WHITELIST = ["Bet365", "Unibet", "SBO", "Pinnacle", "Marathonbet"]


def _to_utc_date(match_date) -> str | None:
    """把比赛时间（datetime/date/字符串；naive 视为本地时间）换算成 UTC 日期。"""
    if match_date is None:
        return None
    dt = None
    if isinstance(match_date, datetime):
        dt = match_date
    elif hasattr(match_date, "strftime"):  # datetime.date
        dt = datetime(match_date.year, match_date.month, match_date.day)
    else:
        text = str(match_date).strip().replace("T", " ")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive 按本地时区解释
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


def _odds_date_candidates(match_date) -> list[str]:
    """赔率查询候选日期：比赛自身 UTC 日期优先，其次今天 UTC。

    API-Football 的 /odds 按比赛开赛的 UTC 日期索引（实测：明天 UTC 开赛的比赛用今天
    查会返回空 response，只查今天就只能覆盖当天开赛的比赛）。
    """
    dates: list[str] = []
    fixture_date = _to_utc_date(match_date)
    if fixture_date:
        dates.append(fixture_date)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if today not in dates:
        dates.append(today)
    return dates


def _fetch_odds(fixture_id: int, match_date=None,
                bookmaker_whitelist: list[str] | None = None) -> dict | None:
    """拉取赔率（含 1X2 / 亚盘 / 大小球）。

    仅查询 API-Football 当前日期（UTC）；每次调用都会按需请求最新赔率，不做 fixture 级
    缓存或调用次数限制。本地时区凌晨时，API 仍可能处于前一天。
    接口按比赛开赛的 UTC 日期索引赔率，因此候选日期为「比赛自身 UTC 日期 → 今天
    UTC」，两者都查不到时再不带 date 直查一次（库里开赛时间可能是赛季初的旧值）。
    仅保留真正抓到赔率的日期。

    庄家筛选使用固定白名单（默认 ODDS_BOOKMAKER_WHITELIST，大小写不敏感），只保留
    白名单内的庄家，最终按白名单顺序输出；若某家在窗口内无数据则自动缺失。
    """
    try:
        whitelist = [b.strip() for b in (bookmaker_whitelist or ODDS_BOOKMAKER_WHITELIST) if b.strip()]
        wl_lower = {b.lower(): b for b in whitelist}  # 规范名（按白名单原样）
        # API-Football 按 UTC 计算赔率日期；本地凌晨时仍可能处于 API 的前一天。
        api_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        ordered = _odds_date_candidates(match_date)
        # 候选日期查不到时（库里开赛时间是赛季初旧值、比赛已改期），不带 date 直查一次。
        # (params, 快照日期) —— 不带 date 时快照日期改用接口返回的开赛时间。
        requests: list[tuple[dict, str | None]] = [
            ({"fixture": fixture_id, "date": date_str}, date_str) for date_str in ordered
        ]
        requests.append(({"fixture": fixture_id}, None))
        logger.info(
            f"赔率 API 请求: fixture_id={fixture_id}, dates={ordered}(+无 date 兜底), "
            f"local_now={datetime.now().isoformat()}, utc_date={api_date}"
        )

        # 收集所有庄家数据: {bookmaker_name: {date: entry}}
        bookmaker_odds = {}
        raw_bookmakers: list[str] = []
        matched_bookmakers: list[str] = []
        first_api_error = None  # 记录首个 API-Football 错误（如当日配额耗尽），用于向上游暴露
        for params, date_str in requests:
            resp: dict[Any, Any] = _api_get("odds", params)
            if isinstance(resp, dict) and resp.get("errors"):
                if first_api_error is None:
                    first_api_error = resp["errors"]
                logger.warning(
                    f"赔率 API 返回错误: fixture_id={fixture_id}, date={date_str}, "
                    f"errors={resp['errors']}"
                )
                continue  # 该日期无赔率数据
            data = resp.get("response", []) if isinstance(resp, dict) else []
            if not data:
                logger.warning(
                    f"赔率 API 无数据: fixture_id={fixture_id}, date={date_str}, "
                    f"response_count=0"
                )
                continue

            # 不带 date 的请求没有自带日期，按接口返回的开赛时间记快照日期
            snapshot_date = date_str or _to_utc_date(
                data[0].get("fixture", {}).get("date")) or api_date
            raw_bookmakers = [bm.get("name", "未知") for bm in data[0].get("bookmakers", [])]
            matched_bookmakers = []
            for bm in data[0].get("bookmakers", []):
                bm_name = bm.get("name", "未知")
                # 仅保留白名单内的庄家（大小写不敏感）
                key = bm_name.lower()
                if key not in wl_lower:
                    continue
                canon = wl_lower[key]
                matched_bookmakers.append(canon)
                bm_dict = bookmaker_odds.setdefault(canon, {})
                for bet in bm.get("bets", []):
                    name = bet.get("name")
                    values = bet.get("values", [])
                    parsed = None
                    if name == "Match Winner":
                        parsed = _parse_1x2(values)
                    elif name == "Asian Handicap":
                        parsed = _parse_asian_handicap(values)
                    elif name == "Goals Over/Under":
                        parsed = _parse_over_under(values)
                    if parsed:
                        base = bm_dict.get(snapshot_date, {"date": snapshot_date})
                        base.update(parsed)
                        base["date"] = snapshot_date
                        bm_dict[snapshot_date] = base

            # 白名单内的庄家全部集满即可停止, 减少无效 API 请求
            if len(bookmaker_odds) >= len(whitelist):
                break

        if not bookmaker_odds:
            # 优先返回真实的接口错误（如限流），让上层给出明确的 429 而非误判为「无赔率」
            if first_api_error is not None:
                return {"__api_error__": first_api_error}
            logger.warning(
                f"赔率数据过滤后为空: fixture_id={fixture_id}, dates={ordered}(+无 date 兜底), "
                f"api_bookmakers={raw_bookmakers}, "
                f"whitelist={whitelist}, matched={matched_bookmakers}"
            )
            return None

        # 按白名单顺序输出（仅含白名单内且实际抓到数据的庄家）
        odds_data = []
        for canon in whitelist:
            dates = bookmaker_odds.get(canon)
            if not dates:
                continue
            all_dates = sorted(dates.keys())
            entries = [dates[d] for d in all_dates]
            odds_data.append({"bookmaker": canon, "entries": entries})

        if not odds_data:
            logger.warning(f"赔率盘口解析后为空: fixture_id={fixture_id}, date={ordered[0]}")
            return None
        return {"odds_data": odds_data}
    except Exception as e:
        logger.exception(f"赔率获取异常: fixture_id={fixture_id}, error={e}")
    return None


# Flashscore 散列表 / 赔率兜底所需：Flashscore 8位 hash -> API-Football team_id
_FLASHSCORE_TEAM_MAP_FILE = os.path.join(
    os.path.dirname(__file__), '..', 'tools', 'flashscore_team_map.json')


def _fetch_flashscore_odds(fixture: dict) -> dict | None:
    """API-Football 赔率拉取失败时的兜底：爬取 Flashscore 的 1X2 / 亚盘 / 大小球。

    仅当双方球队都能在 flashscore_team_map.json 中找到对应 hash 时可用。
    抓取前会核对页面比赛日期与双方队名，避免拿到两队之间另一场比赛的赔率。
    成功返回 {"odds_data": [...]}（与 _fetch_odds 同构），否则返回 None。
    """
    if not os.path.exists(_FLASHSCORE_TEAM_MAP_FILE):
        logger.warning("未找到 flashscore_team_map.json，跳过 Flashscore 赔率兜底")
        return None
    try:
        with open(_FLASHSCORE_TEAM_MAP_FILE, encoding="utf-8") as f:
            team_map = json.load(f)
    except Exception as e:
        logger.warning(f"读取 flashscore_team_map.json 失败，跳过兜底: {e}")
        return None

    id_to_hash = {tid: h for h, tid in team_map.items()}
    home_hash = id_to_hash.get(fixture.get('home_id'))
    away_hash = id_to_hash.get(fixture.get('away_id'))
    if not home_hash or not away_hash:
        logger.info(
            f"Flashscore 赔率兜底不可用（球队缺少 hash 映射）fixture={fixture.get('id')}: "
            f"home={fixture.get('home_name')} away={fixture.get('away_name')}"
        )
        return None

    hash_to_name = {
        home_hash: fixture.get('home_name'),
        away_hash: fixture.get('away_name'),
    }
    try:
        from tools.fetch_flashscore_odds import scrape_match_odds

        result = scrape_match_odds(
            home_hash, away_hash, hash_to_name, match_date=fixture.get('date'))
    except Exception as e:
        logger.warning(f"Flashscore 赔率抓取失败 fixture={fixture.get('id')}: {e}")
        return None

    odds_data = result.get("odds_data")
    if not odds_data:
        logger.warning(
            f"Flashscore 未抓到可用赔率 fixture={fixture.get('id')}: {result.get('error')}"
        )
        return None
    logger.info(
        f"Flashscore 赔率兜底成功 fixture={fixture.get('id')} "
        f"via={result.get('resolved_via')} page_date={result.get('page_date')}"
    )
    return {"odds_data": odds_data}


def _odds_to_text(odds_data: list) -> str:
    """将结构化赔率数据转换为可读文本，供 LLM 提示词使用（含 1X2 / 亚盘 / 大小球）。"""
    from datetime import datetime as _dt

    def _fmt_line(v):
        fv = float(v)
        return str(int(fv)) if fv == int(fv) else str(fv)

    lines = []
    for bm in odds_data:
        lines.append(f"  {bm['bookmaker']}:")
        for e in bm['entries']:
            try:
                d = _dt.strptime(e['date'], "%Y-%m-%d").strftime("%m/%d")
            except Exception:
                d = e['date']
            parts = []
            if e.get('home_odd') is not None:
                parts.append(
                    f"1X2 主{e['home_odd']:.0%}({e['home_raw']}) "
                    f"平{e['draw_odd']:.0%}({e['draw_raw']}) "
                    f"客{e['away_odd']:.0%}({e['away_raw']})"
                )
            if e.get('ah_home_odd') is not None:
                parts.append(
                    f"亚盘{_fmt_line(e['ah_line'])} "
                    f"主{e['ah_home_odd']:.0%}({e['ah_home_raw']}) "
                    f"客{e['ah_away_odd']:.0%}({e['ah_away_raw']})"
                )
            if e.get('ou_over_odd') is not None:
                parts.append(
                    f"大小球{_fmt_line(e['ou_line'])} "
                    f"大{e['ou_over_odd']:.0%}({e['ou_over_raw']}) "
                    f"小{e['ou_under_odd']:.0%}({e['ou_under_raw']})"
                )
            if parts:
                lines.append(f"    {d}: " + " | ".join(parts))

    return "\n" + "\n".join(lines)


def _fetch_weather_text(city_name: str, kickoff_ts: int | None = None) -> str:
    """获取比赛城市在**开球时刻**的天气及海拔，转换为供 LLM 使用的文本。

    ``kickoff_ts`` 必须是 UTC 时间戳（fixtures.timestamp）。注意 fixtures.date 存的是
    MySQL 服务器本地时间（北京 +08）的 naive datetime，直接用它对不齐开球时刻。

    开球时刻在 5 天预报窗口内时取预报中时间上最接近的那一格；超出窗口则降级为当前
    实况，并在文本末尾明确标注，避免 LLM 把实况当成开球时的天气。
    """
    if not city_name:
        return "未提供比赛城市，无法获取天气及海拔数据。"
    if not settings.openweathermap_api_key:
        return "未配置天气 API key，无法获取天气及海拔数据。"

    try:
        from tools.weather import get_weather_and_elevation

        raw = get_weather_and_elevation(city_name, settings.openweathermap_api_key, kickoff_ts)
        data = json.loads(raw)
        if data.get("status") != "success":
            return "天气及海拔数据获取失败，不能据此推断外部环境。"

        location = data.get("location", {})
        weather = data.get("weather", {})
        elevation = location.get("elevation_meters")
        elevation_text = f"{elevation}米" if elevation is not None else "未知"

        parts = [
            f"城市:{location.get('city') or city_name}",
            f"天气:{weather.get('description', '未知')}",
            f"气温:{weather.get('temperature_celsius', '未知')}°C",
            f"体感:{weather.get('feels_like_celsius', '未知')}°C",
        ]
        # 3 小时预报格的 min/max 只是该格区间抖动，只在实况下呈现当天最低/最高
        if weather.get("source") == "current":
            parts.append(f"最低/最高:{weather.get('temp_min', '未知')}/{weather.get('temp_max', '未知')}°C")
        parts += [
            f"湿度:{weather.get('humidity_percent', '未知')}%",
            f"气压:{weather.get('pressure_hpa', '未知')}hPa",
            f"风速:{weather.get('wind_speed_m_s', '未知')}m/s",
        ]
        pop = weather.get("pop")
        if pop is not None:
            parts.append(f"降水概率:{round(float(pop) * 100)}%")
        parts.append(f"海拔:{elevation_text}")

        if weather.get("source") == "forecast":
            parts.append(
                f"(以上为开球时刻预报，取值时刻 {weather.get('valid_at')} 当地时间，"
                f"与开球时间相差 {weather.get('offset_minutes')} 分钟)"
            )
        else:
            note = weather.get("note") or "开球时刻无可用预报"
            parts.append(f"(注意:以上为当前实况而非开球时刻天气——{note})")

        return " ".join(parts)
    except Exception:  # noqa: BLE001 - 外部环境数据不得阻断主预测流程
        return "天气及海拔数据处理失败，不能据此推断外部环境。"


# scrape_match_analysis 会把异常吞成一段占位 Markdown，靠这个标记串识别失败。
_INTELLIGENCE_FAILURE_MARK = "获取失败，忽略该数据源"
# 搜遍可用来源仍未拿到可用情报时的占位文案（与「获取失败」不同：是查了但没查到）。
# 同样没有可注入的外部情报，账本 club_news 应记 UNAVAILABLE 而非 AVAILABLE。
_INTELLIGENCE_EMPTY_MARK = "未获取到可用的外部情报"


def _fetch_intelligence_markdown(fixture: dict) -> tuple[str, str]:
    """获取本场外部比赛情报 Markdown，失败时不阻断预测。

    返回 ``(markdown, status)``，status 为 ``AVAILABLE`` / ``UNAVAILABLE``。
    此前来源账本里 club_news 的 status 恒为 CANDIDATE，与实际取数结果完全脱节；
    这里把真实结果带回去，供 :func:`_detective_evidence` 回写账本状态。
    """
    logger.info(
        "情报获取开始: fixture={}, home={}, away={}",
        fixture.get("id"), fixture.get("home_name"), fixture.get("away_name"),
    )
    try:
        from tools.fetch_intelligence import scrape_match_analysis

        result = scrape_match_analysis(
            home_team=str(fixture.get("home_name") or ""),
            away_team=str(fixture.get("away_name") or ""),
            competition=str(fixture.get("league_name") or ""),
            year=fixture.get("season") or datetime.now().year,
            api_key=settings.firecrawl_api_key,
            firecrawl_base_url=settings.firecrawl_base_url,
            intelligence_llm_api_key=settings.intelligence_llm_api_key,
            intelligence_llm_base_url=settings.intelligence_llm_base_url,
            intelligence_llm_model=settings.intelligence_llm_model,
            limit=3,
        )
        text = result or ""
        logger.info("情报获取结束: fixture={}, output_chars={}", fixture.get("id"), len(text))
        if not text.strip() or _INTELLIGENCE_FAILURE_MARK in text or _INTELLIGENCE_EMPTY_MARK in text:
            return text, "UNAVAILABLE"
        return text, "AVAILABLE"
    except Exception as exc:
        logger.exception("情报获取异常: fixture={}, error={}", fixture.get("id"), exc)
        return "# 外部比赛情报\n\n获取失败，忽略该数据源。", "UNAVAILABLE"


_KNOCKOUT_ROUND_KEYS = ("final", "round of", "playoff", "play-off", "knockout", "淘汰")


def _is_knockout_round(round_name: str) -> bool:
    """判断轮次是否属于淘汰赛阶段（无积分榜排名的意义，不应算前后名次分差）。"""
    r = (round_name or "").lower()
    return any(k in r for k in _KNOCKOUT_ROUND_KEYS)


def _fetch_group_gap(db, league_id, season, group, team_id, round_name: str = "") -> str:
    """算该队与同组前后相邻两名的积分差（按积分降序确定排名）。

    - 榜首：领先第2名 X 分
    - 末尾：落后第N-1名 X 分
    - 中间：落后第M名 X 分、领先第M+2名 X 分（M、M+2 为具体名次）
    淘汰赛阶段直接返回空串（积分榜排名无意义）。组内不足两队或定位不到该队
    时也返回空串。用 COALESCE(group_name,'') 归一化，
    普通联赛（无 group_name）也按整个联赛算分差。
    """
    if _is_knockout_round(round_name):
        return f"这是{round_name}赛"
    rows = db.execute(text("""
        SELECT team_id, points FROM standings
        WHERE league_id=:lid AND season=:s AND COALESCE(group_name, '') = :g
        ORDER BY points DESC, goals_diff DESC
    """), {"lid": league_id, "s": season, "g": group or ""}).fetchall()
    if len(rows) < 2:
        return ""
    # teams 已按积分降序，下标 +1 即积分榜名次
    teams = [(int(r[0]), int(r[1])) for r in rows]  # (team_id, points)
    idx = next((i for i, t in enumerate(teams) if t[0] == team_id), None)
    if idx is None:
        return ""
    my_pts = teams[idx][1]
    parts = []
    # 前一名：下标 idx-1，名次 idx；后一名：下标 idx+1，名次 idx+2
    if idx > 0:
        parts.append(f"落后第{idx}名{teams[idx - 1][1] - my_pts}分")
    if idx < len(teams) - 1:
        parts.append(f"领先第{idx + 2}名{my_pts - teams[idx + 1][1]}分")
    return "，".join(parts)


def _fetch_standings_text(db, team_id, league_id, season, round_name: str = "") -> str:
    # 淘汰赛阶段无积分榜排名的意义，直接返回提示，避免输出小组赛残留积分误导模型。
    if _is_knockout_round(round_name):
        return f"这是{round_name}赛"
    row = db.execute(text("""
        SELECT `rank`, points, goals_diff, all_played, all_win, all_draw, all_lose, group_name
        FROM standings WHERE team_id=:tid AND league_id=:lid AND season=:s LIMIT 1
    """), {"tid": team_id, "lid": league_id, "s": season}).fetchone()
    if not row:
        return "无积分榜数据"
    d = dict(row._mapping)
    group = (d.get("group_name") or "").strip()
    head = (
        f"排名{d['rank']} 积{d['points']}分 "
        f"{d['all_win']}胜{d['all_draw']}平{d['all_lose']}负 净胜球{d['goals_diff']} 已赛{d['all_played']}场"
    )
    if group:
        head = f"{group} {head}"
    gap = _fetch_group_gap(db, league_id, season, group, team_id, round_name)
    if gap:
        return f"{head}｜{gap}"
    return head


def _fetch_team_recent_via_api(team_id: int) -> str:
    """通过API拉取球队近10场真实战绩（含逐场对手明细）"""
    try:
        data = _api_get("fixtures", {"team": team_id, "last": 10}).get("response", [])
        if not data:
            return "无"
        wins = draws = losses = gf = ga = 0
        details = []
        results_form = []
        for item in data:
            teams = item["teams"]
            goals = item["goals"]
            league = item.get("league", {})
            is_home = teams["home"]["id"] == team_id
            gh = goals["home"] if goals["home"] is not None else 0
            ga_ = goals["away"] if goals["away"] is not None else 0
            opponent = teams["away"]["name"] if is_home else teams["home"]["name"]
            league_name = league.get("name", "")
            if is_home:
                gf += gh; ga += ga_
                if gh > ga_: w = 'W'; wins += 1
                elif gh == ga_: w = 'D'; draws += 1
                else: w = 'L'; losses += 1
                score = f"{gh}-{ga_}"
            else:
                gf += ga_; ga += gh
                if ga_ > gh: w = 'W'; wins += 1
                elif ga_ == gh: w = 'D'; draws += 1
                else: w = 'L'; losses += 1
                score = f"{ga_}-{gh}"
            results_form.append(w)
            details.append(f"  {opponent}({league_name}) {score} {w}")

        results_form.reverse()
        details.reverse()
        n = len(data)
        detail_text = '\n'.join(details)
        form_str = ' '.join(results_form[-10:])
        return f"{wins}胜{draws}平{losses}负 进{gf}球失{ga}球 场均进{gf/n:.1f}失{ga/n:.1f}\n近10场明细:\n{detail_text}"
    except Exception as e:
        logger.debug(f"API拉取球队数据失败 team={team_id}: {e}")
        return "无"


def _fetch_team_recent_via_db(db, team_id: int, before_date=None) -> str:
    """从本地 fixtures 表聚合球队近10场真实战绩（不依赖外部 API，绕开免费版限制）。

    同时关联 fixture_statistics 表，附上每场比赛本队的 expected_goals(xG)，
    用于交给 LLM 做高阶数据（xG）维度的分析。

    before_date: 只统计该日期之前的比赛，用于计算某场比赛前的真实状态；
                 为 None 时取数据库中最新的10场。
    """
    try:
        if before_date is not None:
            sql = text("""
                SELECT id, home_id, away_id, home_name, away_name, league_name,
                       goals_home, goals_away, status_short, date
                FROM fixtures
                WHERE (home_id = :tid OR away_id = :tid)
                  AND goals_home IS NOT NULL AND goals_away IS NOT NULL
                  AND status_short IN ('FT', 'AET', 'PEN')
                  AND date < :bdate
                ORDER BY date DESC
                LIMIT 10
            """)
            params = {"tid": team_id, "bdate": before_date}
        else:
            sql = text("""
                SELECT id, home_id, away_id, home_name, away_name, league_name,
                       goals_home, goals_away, status_short, date
                FROM fixtures
                WHERE (home_id = :tid OR away_id = :tid)
                  AND goals_home IS NOT NULL AND goals_away IS NOT NULL
                  AND status_short IN ('FT', 'AET', 'PEN')
                ORDER BY date DESC
                LIMIT 10
            """)
            params = {"tid": team_id}

        rows = db.execute(sql, params).fetchall()
        if not rows:
            return "无"

        # 关联 fixture_statistics，批量拉取近10场本队的 expected_goals(xG)
        fixture_ids = tuple(r._mapping["id"] for r in rows) or (-1,)
        xg_rows = db.execute(text("""
            SELECT fixture_id, stat_value
            FROM fixture_statistics
            WHERE team_id = :tid AND stat_type = 'expected_goals'
              AND fixture_id IN :fids
        """), {"tid": team_id, "fids": fixture_ids}).fetchall()
        xg_map = {}
        for r in xg_rows:
            rm = dict(r._mapping)
            try:
                xg_map[rm["fixture_id"]] = float(str(rm["stat_value"]).replace('%', ''))
            except (TypeError, ValueError):
                xg_map[rm["fixture_id"]] = None

        wins = draws = losses = gf = ga = 0
        xg_sum = 0.0
        xg_cnt = 0
        details = []
        for r in rows:  # rows 已按 date DESC，由新到旧输出明细
            rm = dict(r._mapping)
            is_home = rm["home_id"] == team_id
            gh = int(rm["goals_home"] or 0)
            ga_ = int(rm["goals_away"] or 0)
            tg = gh if is_home else ga_
            ta = ga_ if is_home else gh
            opp = rm["away_name"] if is_home else rm["home_name"]
            gf += tg
            ga += ta
            if tg > ta:
                w, wins = "胜", wins + 1
            elif tg < ta:
                w, losses = "负", losses + 1
            else:
                w, draws = "平", draws + 1
            score = f"{gh}-{ga_}" if is_home else f"{ga_}-{gh}"

            xg = xg_map.get(rm["id"])
            if xg is not None:
                xg_sum += xg
                xg_cnt += 1
                xg_str = f" xG{xg:.2f}"
            else:
                xg_str = ""
            details.append(f"  {opp}({rm['league_name']}) {score} {w}{xg_str}")

        n = len(rows)
        detail_text = "\n".join(details)
        # xG 样本不足 5 场时代表性不足，不统计场均 xG
        avg_xg = f" 场均xG{xg_sum / xg_cnt:.2f}" if xg_cnt >= 5 else ""
        return (f"{wins}胜{draws}平{losses}负 进{gf}球失{ga}球 "
                f"场均进{gf / n:.1f}失{ga / n:.1f}{avg_xg}\n"
                f"近10场明细(由近及远):\n{detail_text}")
    except Exception as e:
        logger.debug(f"本地聚合球队近况失败 team={team_id}: {e}")
        return "无"


def _fetch_lineups_text(fixture_id: int, home_id: int, away_id: int) -> str:
    """拉取确认首发；未公布时返回阵容不确定提示。"""
    try:
        data = _api_get("fixtures/lineups", {"fixture": fixture_id}).get("response", [])
        if not data:
            return "未获取到确认首发。国家队/世界杯阵容轮换、临场战术和球员状态不确定，必须降低置信度。"

        lines = []
        for team_entry in data:
            team = team_entry.get("team") or {}
            tid = team.get("id")
            side = "主队" if tid == home_id else "客队" if tid == away_id else "球队"
            formation = team_entry.get("formation") or "未知阵型"
            starters = []
            for item in team_entry.get("startXI") or []:
                player = item.get("player") or {}
                name = player.get("name")
                pos = player.get("pos")
                if name:
                    starters.append(f"{name}{f'({pos})' if pos else ''}")
            if starters:
                lines.append(f"{side} {team.get('name', '')} {formation}: " + ", ".join(starters))

        if not lines:
            return "已查询阵容接口，但未得到有效首发名单。按阵容未确认处理，降低置信度。"
        return "确认首发:\n" + "\n".join(lines)
    except Exception as e:
        logger.debug(f"首发阵容获取失败 fixture={fixture_id}: {e}")
        return "首发阵容获取失败。按阵容未确认处理，特别是世界杯/国家队赛事必须降低置信度。"


# --- 无效控球(possession trap) 判定已移除 ---
# 战术风格维改由 LLM 自行从 xG/末三区传球/情报判断，不再用控球占比 − Field Tilt 的
# 机械判定（见 SKILL.md 十一维模型的「战术风格」维）。


def _stat_float(value) -> float | None:
    """把 fixture_statistics.stat_value 字符串转成浮点数。

    控球率等存的是 '58%' 这类带百分号的字符串, 与 features.py 的 pf() 口径一致。
    """
    if value is None:
        return None
    try:
        return float(str(value).replace('%', '').strip())
    except (TypeError, ValueError):
        return None


# 战术画像指标：近 N 场均值注入。passes_final_third 回填稀疏（仅 Flashscore 部分
# 场次），其余控球/传球/射门/对抗/纪律指标均全覆盖。表里没有压迫次数/tackles/
# 边路对位等指标，这些由 LLM 在 deep_report 声明降权。
_TACTICAL_STATS = (
    'expected_goals', 'expected_goals_against', 'passes_final_third',
    'Ball Possession', 'Passes accurate', 'Total passes',
    'Total Shots', 'Shots on Goal', 'Shots insidebox', 'Shots outsidebox',
    'Blocked Shots', 'Corner Kicks', 'Offsides',
    'Fouls', 'Yellow Cards', 'Red Cards', 'Goalkeeper Saves',
)
# 百分比口径指标（stat_value 形如 '55%'），fmt 时补回 %。
_TACTICAL_PCT_STATS = frozenset({'Ball Possession'})


def _fetch_team_tactical_xg(db, team_id: int, before_date=None, n: int = 5) -> str:
    """近 n 场多指标战术画像，供 prompt 注入（战术风格维由 LLM 据此自行判断）。

    数据来自 fixture_statistics（Flashscore 回填）。覆盖 xG/控球/传球/射门/对抗/
    纪律等维度；passes_final_third 回填稀疏，缺失标 UNAVAILABLE。表里没有压迫次数/
    tackles/边路对位等指标，这些由 LLM 在 deep_report 声明降权。
    """
    if before_date is None:
        return "UNAVAILABLE（缺少本场日期）"
    # stat_type 为硬编码常量，f-string 内联无注入风险
    types_in = ", ".join(f"'{t}'" for t in _TACTICAL_STATS)
    rows = db.execute(text(f"""
        SELECT fs.fixture_id, fs.stat_type, fs.stat_value
          FROM fixture_statistics fs
          JOIN fixtures f ON fs.fixture_id = f.id
         WHERE fs.team_id = :tid AND f.date < :dt
           AND f.status_short IN ('FT','AET','PEN')
           AND fs.stat_type IN ({types_in})
         ORDER BY f.date DESC LIMIT :lim
    """), {"tid": team_id, "dt": before_date,
           "lim": n * len(_TACTICAL_STATS) * 2}).fetchall()

    from collections import defaultdict
    fstats = defaultdict(dict)
    order = []
    for r in rows:
        if r[0] not in fstats and len(order) >= n:
            break
        if r[0] not in fstats:
            order.append(r[0])
        fstats[r[0]][r[1]] = r[2]

    def _avg(key):
        vals = []
        for fid in order:
            v = _stat_float(fstats[fid].get(key))
            if v is not None:
                vals.append(v)
        return round(sum(vals) / len(vals), 2) if vals else None

    def _fmt(key):
        v = _avg(key)
        if v is None:
            return "UNAVAILABLE"
        return f"{v:.2f}%" if key in _TACTICAL_PCT_STATS else f"{v:.2f}"

    return (
        f"场均xG {_fmt('expected_goals')} / xGA {_fmt('expected_goals_against')}"
        f" / 末三区传球 {_fmt('passes_final_third')}（样本 {len(order)} 场）\n"
        f"控球率 {_fmt('Ball Possession')} / 场均准确传球 {_fmt('Passes accurate')}"
        f" / 场均总传球 {_fmt('Total passes')}\n"
        f"总射门 {_fmt('Total Shots')} / 射正 {_fmt('Shots on Goal')}"
        f" / 禁区内射门 {_fmt('Shots insidebox')} / 禁区外射门 {_fmt('Shots outsidebox')}"
        f" / 被封堵 {_fmt('Blocked Shots')}\n"
        f"犯规 {_fmt('Fouls')} / 黄牌 {_fmt('Yellow Cards')} / 红牌 {_fmt('Red Cards')}"
        f" / 角球 {_fmt('Corner Kicks')} / 越位 {_fmt('Offsides')}"
        f" / 门将扑救 {_fmt('Goalkeeper Saves')}"
    )


def _fetch_h2h_via_db(db, home_id: int, away_id: int, before_date=None) -> str:
    """从本地 fixtures 表取两队历史交锋（结构化 H2H），供「交锋脉络」维注入。

    用已有数据库数据，不依赖外部 API；只取已完赛且有比分的场次，按日期倒序
    列最近至多 10 场。每条用存储的 home_name/away_name + 比分原样呈现，LLM 可
    自行判断主客。
    """
    try:
        if home_id is None or away_id is None:
            return "无交锋记录"
        params = {"home": home_id, "away": away_id}
        cond = ""
        if before_date is not None:
            cond = " AND date < :bdate"
            params["bdate"] = before_date
        rows = db.execute(text(f"""
            SELECT home_name, away_name, goals_home, goals_away, date, league_name
            FROM fixtures
            WHERE ((home_id = :home AND away_id = :away)
                OR (home_id = :away AND away_id = :home))
              AND goals_home IS NOT NULL AND goals_away IS NOT NULL
              AND status_short IN ('FT','AET','PEN')
              {cond}
            ORDER BY date DESC
            LIMIT 10
        """), params).fetchall()
        if not rows:
            return "无交锋记录"
        lines = []
        for r in rows:
            rm = dict(r._mapping)
            gh = int(rm["goals_home"] or 0)
            ga = int(rm["goals_away"] or 0)
            d = rm["date"].strftime('%Y-%m-%d') if rm.get("date") else "-"
            lines.append(f"{d} {rm['home_name']} {gh}-{ga} {rm['away_name']}（{rm['league_name']}）")
        return f"近{len(rows)}次交锋(由近及远):\n" + "\n".join(lines)
    except Exception as e:
        logger.debug(f"本地聚合交锋记录失败 home={home_id} away={away_id}: {e}")
        return "无交锋记录"


def _detective_evidence(db, fixture: dict, lineups_text: str,
                        intel_status: str = "UNAVAILABLE") -> tuple[list[dict], list[str], str]:
    """侦探模式的数据账本：只收集可审计来源与风险提示，不做概率证据更新。

    概率结论由 LLM 的十一维软打分给出（「模型先验」维是唯一数值锚点），后端
    不再用 log-odds 更新概率。账本与风险仅用于审计与 deep_report 参考。
    """
    now = datetime.now().isoformat()
    candidates = [
        ("official_lineups", f"API-Football fixtures/lineups?fixture={fixture['id']}"),
        ("flashscore", "fixture_statistics:passes_final_third ← Flashscore .../summary/stats/overall/"),
        ("club_news", f"https://www.google.com/search?q={fixture['home_name']}+{fixture['away_name']}+team+news"),
    ]
    ledger = [{"id": f"source-{i + 1}", "kind": kind, "query_or_url": url,
               "fetched_at": now, "status": "CANDIDATE", "tier": 1 if kind.startswith("official") else 2}
              for i, (kind, url) in enumerate(candidates)]
    ledger.append({"id": "source-local-fixtures", "kind": "local_verified_history",
                   "query_or_url": "fixtures/fixture_statistics", "fetched_at": now,
                   "status": "AVAILABLE", "tier": 1})
    resolved = {"club_news": intel_status}
    for entry in ledger:
        if entry["kind"] in resolved:
            entry["status"] = resolved[entry["kind"]]

    risks: list[str] = []
    # 赛程密度：作为十一维之一的数据点注入 prompt，不再移动概率
    rest_parts = []
    for side, team_id in (("home", fixture["home_id"]), ("away", fixture["away_id"])):
        row = db.execute(text("""
            SELECT date FROM fixtures WHERE (home_id=:team OR away_id=:team)
              AND date < :kickoff AND status_short IN ('FT','AET','PEN')
            ORDER BY date DESC LIMIT 1
        """), {"team": team_id, "kickoff": fixture["date"]}).fetchone()
        label = "主队" if side == "home" else "客队"
        if not row or not row[0] or not fixture.get("date"):
            rest_parts.append(f"{label}距上场：UNAVAILABLE")
            continue
        rest_days = max(0.0, (fixture["date"] - row[0]).total_seconds() / 86400)
        rest_parts.append(f"{label}距上场 {rest_days:.1f} 天")
        if rest_days < 3:
            risks.append(f"{label}短休（{rest_days:.1f} 天），体能不确定性上升")
    schedule_text = "；".join(rest_parts)

    confirmed = "确认首发:" in (lineups_text or "")
    if not confirmed:
        risks.append("首发未确认；核心轴线伤停和轮换影响只能降级处理")

    return ledger, risks, schedule_text



def _competition_context(fixture: dict) -> str:
    league_name = str(fixture.get("league_name") or "")
    round_name = str(fixture.get("round") or "")
    text = f"{league_name} {round_name}".lower()

    if "world cup" in text or "世界杯" in text:
        kind = "世界杯/国家队正赛"
    elif any(k in text for k in ("qualifier", "qualification", "预选")):
        kind = "国家队预选赛"
    elif any(k in text for k in ("friendlies", "friendly", "友谊")):
        kind = "友谊赛"
    elif any(k in text for k in ("u23", "u21", "u20", "u19")):
        kind = "青年队赛事"
    elif any(k in text for k in ("women", "女足")):
        kind = "女足赛事"
    elif any(k in text for k in ("cup", "杯", "fifa", "euro", "copa", "olympic", "奥运")):
        kind = "杯赛/锦标赛"
    else:
        kind = ""

    if kind:
        return (
            f"本场属于{kind}。"
            "这类比赛样本少、轮换多、战意和赛制影响大，历史交锋与模型样本可靠性下降，"
            "但赔率市场仍可作为先验参考；仅当市场明显失真或无有效赔率时才放弃市场判断。"
        )
    return (
        "本场是常规联赛。赔率市场是可用的先验，"
        "最终判断应结合球队状态、主客场、积分背景与近10场双方比赛历史。"
    )


def _build_llm_prompt(fixture: dict, xgb_result: dict, odds_text: str,
                      home_stats: str, away_stats: str,
                      home_standings: str, away_standings: str,
                      lineups_text: str, weather_text: str = "",
                      intelligence_markdown: str = "",
                      detective_context: dict | None = None,
                      home_xg_text: str = "", away_xg_text: str = "",
                      calibration_hint: str = "",
                      market_over25_prob: float | None = None,
                      derived_text: str = "") -> str:
    pw = xgb_result
    top3_str = '  '.join(f"{t['score']}({t['prob']:.0%})" for t in pw['top3'])

    competition_context = _competition_context(fixture)
    detective_context = detective_context or {}
    evidence_text = json.dumps(detective_context.get("evidence", []), ensure_ascii=False)

    # 十一维之「模型先验」：宿主用 blend_prior(Elo + XGBoost) 混合的唯一数值锚点。
    model_prior = detective_context.get("model_prior") or {}
    if all(v is not None for v in (model_prior.get('home'), model_prior.get('draw'), model_prior.get('away'))):
        model_prior_text = f"主{model_prior['home']:.0%} 平{model_prior['draw']:.0%} 客{model_prior['away']:.0%}"
    else:
        model_prior_text = "暂无"

    # XGBoost 原始先验（未经 Elo 混合），仅供校准参考。
    xgb_prior = detective_context.get("xgb_prior") or {}
    model_probs = {'主胜': xgb_prior.get('home'), '平局': xgb_prior.get('draw'), '客胜': xgb_prior.get('away')}
    if all(v is not None for v in model_probs.values()):
        xgb_win_text = f"主{model_probs['主胜']:.0%} 平{model_probs['平局']:.0%} 客{model_probs['客胜']:.0%}"
        _top = max(model_probs, key=model_probs.get)
        model_top_text = f"{_top}({model_probs[_top]:.0%})"
    else:
        xgb_win_text = "暂无"
        model_top_text = "暂无"
    lambda_text = f"主{pw['lambda_home']:.2f} 客{pw['lambda_away']:.2f}"

    # Elo 段落预先拼好（f-string 里不嵌多行三元）：team_elos 缺队时显式写明暂无，
    # 避免模型在拿不到的项上自行臆造实力差。
    elo_meta = detective_context.get("elo") or {}
    if elo_meta.get("status") == "AVAILABLE" and elo_meta.get("home_elo") is not None \
            and elo_meta.get("away_elo") is not None:
        elo_gap = float(elo_meta["home_elo"]) - float(elo_meta["away_elo"])
        elo_section = (
            f"{elo_meta.get('home_name') or fixture.get('home_name', '')} "
            f"{float(elo_meta['home_elo']):.1f} / "
            f"{elo_meta.get('away_name') or fixture.get('away_name', '')} "
            f"{float(elo_meta['away_elo']):.1f}｜分差 {elo_gap:+.1f}（正=主队更高）"
            f"｜主场加成 {elo_meta.get('home_advantage')}"
        )
    else:
        elo_section = f"暂无（{elo_meta.get('reason') or 'team_elos 无该队评分'}）"

    # 赔率段落预先拼好：f-string 里不要再嵌多行三元表达式（可读性差且易写成
    # `if x:` 的语句语法导致 SyntaxError）。无赔率（含纯空白）时显式告知模型，
    # 避免它在没有市场定价依据的情况下臆造让球/大小球盘口，此时要求用 "-" 占位。
    odds_section = (
        "【市场赔率】各庄家逐日行情(1X2 / 亚盘 / 大小球)，括号内为原始赔率、前面为隐含概率:" + odds_text
        if (odds_text or "").strip()
        else '【市场赔率】暂无，不用预测盘口及大小球，对应的数据输出用 "-" 替代'
    )

    # 市场去水大球概率：宿主已从 consensus 算好（对齐 over25_prob 口径 P>2.5）。
    # 无大小球共识时显式写暂无，让 LLM 用 50% 兜底（blend_total 的 p_market_over25）。
    market_over25_text = (
        f"{market_over25_prob:.0%}"
        if market_over25_prob is not None
        else "暂无（blend_total 用 50% 兜底）"
    )

    h2h_text = detective_context.get("h2h") or "无交锋记录"
    schedule_text = detective_context.get("schedule") or "UNAVAILABLE"

    # 分析方法与最终输出由 codex 技能接管：技能负责推演过程，但最终回复只交付 JSON。
    skill_name = (settings.codex_skill_name or "").strip()

    return f"""# 【比赛信息】
    {fixture.get('home_name','')} vs {fixture.get('away_name','')}
    联赛:{fixture.get('league_name','')} 赛季:{fixture.get('season','')}
    轮次:{fixture.get('round') or '-'}
    赛事属性:{competition_context}
    阵容信息:{lineups_text}
    比赛场地:{fixture.get('venue_city','')}
    比赛地天气及海拔:{weather_text}

    # 【外部比赛情报】情报仅供参考。
    {intelligence_markdown}

    # 核心数据输入（请基于以下信息进行推理）

    *【{fixture['home_name']} 数据】
    积分榜: {home_standings}
    近10场战绩: {home_stats}
    近5场战术画像: {home_xg_text}

    *【{fixture['away_name']} 数据】
    积分榜: {away_standings}
    近10场战绩: {away_stats}
    近5场战术画像: {away_xg_text}

    *【交锋脉络】结构化 H2H（十一维之一，仅作背景，多年未交手的陈旧交锋降权）
    {h2h_text}

    *【赔率数据】
    {odds_section}
    市场去水大球概率(P>2.5，供 blend_total 的 p_market_over25): {market_over25_text}

    *【赛程密度】十一维之一，数据点，不做概率修正
    {schedule_text}

    *【十一维画像数据】「模型先验」是唯一数值锚点（Elo+XGBoost 混合），其余十维由你按注入数据软打分，不要臆造；你的 win/win_pct 是独立判断，可与模型先验不同但需说明依据
    模型先验(主/平/客): {model_prior_text}
    风险提示: {json.dumps(detective_context.get('risks', []), ensure_ascii=False)}
    证据账本: {evidence_text}

    *【Elo 评分】球队长期实力的客观标尺，用于检验市场定价与模型结论是否偏离基本面
    {elo_section}

    *【机器模型数据】XGBoost 原始输出（先验与参数，未经 Elo 混合），仅供校准参考
    胜平负先验: {xgb_win_text}
    参考 λ（回归器原始输出，仅参考）: {lambda_text}（让球/大小球以【参考派生值】为派生基准，不要直接用该 λ）
    大小球参考(模型P>2.5，供 blend_total 的 p_model_over25):{pw['over25_prob']:.0%}大球
    Top3比分参考: {top3_str}
    模型最高项:{model_top_text}

    *【参考派生值】宿主已按 blend_total（市场65%/模型35%）+ solve_lambda 以模型先验两路份额预计算，是让球/大小球的默认派生基准，不必自己跑脚本；有独立判断时按偏离规则（与自洽分布偏差 ≥10pp 且写明量化依据）调整
    {derived_text or '暂无（模型先验或赔率不足，按 skill 默认规则自行派生）'}

    *【校准方向参考】（历史统计，仅供对称校验，不强制服从）
    {calibration_hint}

    # 分析方法（技能）
    - 请使用 ${skill_name} 的宿主路径（路径 B）完成分析。

    # output-schema
    输出约束,请严格输出JSON格式:
    {{"win":"主胜|平局|客胜",
    "win_pct":"win 所选项的概率（win=主胜则主胜概率），如85%",
    "home_pct":"主胜概率，与draw_pct/away_pct合成最终1X2分布（和=100%），如45%",
    "draw_pct":"平局概率，如25%",
    "away_pct":"客胜概率，如30%",
    "score":"三个最可能比分用逗号分隔如2-1,1-1,3-0",
    "handicap_num":"让球盘口线，负数=主队让，正数=客队让，如-1=主让1球（必须取已提供赔率中的盘口）",
    "handicap_team":"建议下注的一方：主队或客队",
    "handicap_pct":"handicap_team 这一方的赢盘概率，如65%",
    "ou_line":"大小球线，如2.5（必须取已提供赔率中的盘口）",
    "ou_type":"大或小","ou_pct":"ou_type 所选项的概率（大=大球概率，小=小球概率），如60%",
    "deep_report":"500字内的深度分析"}}
    """


class PredictionDataError(Exception):
    """数据缺失/不足：比赛不存在、特征缺失或模型缺失，属于「数据问题」而非模型/外部服务问题。"""
    pass


class PredictionLLMError(Exception):
    """LLM 校验失败：模型未返回完整/合规的预测结果（解析失败或字段缺失）。"""
    pass


def predict_fixture(fixture_id: int, db=None) -> dict:
    own_db = db is None
    if own_db:
        db = SessionLocal()

    try:
        # 1. 读取比赛
        row = db.execute(text("""
            SELECT f.id, f.home_id, f.away_id, f.league_id, f.season,
                   f.date, f.timestamp, f.goals_home, f.goals_away,
                   f.home_name, f.away_name, f.home_logo, f.away_logo,
                   f.league_name, f.venue_name, f.venue_city,
                   COALESCE(NULLIF(f.venue_city, ''), NULLIF(v.city, '')) AS weather_city
            FROM fixtures f
            LEFT JOIN venues v ON v.id = f.venue_id
            WHERE f.id = :fid
        """), {"fid": fixture_id}).fetchone()
        if not row:
            raise PredictionDataError(f"比赛不存在 fixture_id={fixture_id}")
        fixture = dict(row._mapping)

        # 2. 赔率（尽早抓取并落库，独立于后续特征/模型/LLM 是否成功，
        #        确保点击「预测」即把可用赔率写入 odds 表）
        odds = _fetch_odds(fixture_id, fixture.get('date'))
        if not (odds and odds.get("odds_data")):
            # api-football 无赔率（联赛未覆盖 / 配额耗尽等），回退爬取 Flashscore
            odds = _fetch_flashscore_odds(fixture)
        if not (odds and odds.get("odds_data")):
            raise PredictionDataError("未获取到可用赔率，无法生成让球和大小球预测")
        odds_text = _odds_to_text(odds["odds_data"]) if odds and odds.get("odds_data") else ""
        if odds and odds.get("odds_data"):
            try:
                _save_odds(db, fixture_id, odds)
            except Exception as e:
                logger.error(f"赔率保存失败 fixture={fixture_id}: {e}")

        # 3. 特征 + XGBoost
        feat = extract_features_for_fixture(db, fixture)
        if feat is None:
            raise PredictionDataError("特征数据不足，无法构建预测特征（历史/阵容等数据缺失）")

        feature_cols = _load_feature_cols()
        models, model_group = _load_best_models(fixture['league_id'])
        if models is None:
            raise PredictionDataError(f"未加载到可用模型（league_id={fixture['league_id']}，请先训练/导入模型）")

        X = pd.DataFrame([feat])[feature_cols]
        # 必须用训练段持久化的中位数填充：单行 X.median() 等于自身，NaN 会被
        # XGBoost 当缺失值走默认分支，与训练时的填充口径不一致。
        medians = load_feature_medians(model_group)
        if medians is None:
            logger.warning(
                "fixture={} 分组 {} 无持久化特征中位数，回退列中位数填充",
                fixture_id, model_group,
            )
        X_filled = fill_na_with_medians(X, medians)
        win_probs = models['win'].predict_proba(X_filled)[0]
        over25_prob = float(models['over25'].predict_proba(X_filled)[0][1])
        lambda_home = float(models['lambda_home'].predict(X_filled)[0])
        lambda_away = float(models['lambda_away'].predict(X_filled)[0])
        top3 = _poisson_top3(lambda_home, lambda_away)

        # 不再由 λ 差值派生「模型盘口」：λ 回归器过拟合，其差值方向在样本外与
        # 抛硬币无异，派生出的盘口会与胜平负概率公开放置时自相矛盾。
        # 展示层改为直接呈现 λ 原值，盘口结论以 LLM 基于市场赔率的推荐为准。

        xgb_result = {
            'win_home': float(win_probs[2]),
            'win_draw': float(win_probs[1]),
            'win_away': float(win_probs[0]),
            'over25_prob': over25_prob,
            'top3': top3,
            'lambda_home': lambda_home,
            'lambda_away': lambda_away,
        }

        # 4. 全量数据
        home_stats = _fetch_team_recent_via_db(db, fixture['home_id'], fixture['date'])
        away_stats = _fetch_team_recent_via_db(db, fixture['away_id'], fixture['date'])
        home_xg_text = _fetch_team_tactical_xg(db, fixture['home_id'], fixture.get('date'))
        away_xg_text = _fetch_team_tactical_xg(db, fixture['away_id'], fixture.get('date'))
        home_standings = _fetch_standings_text(db, fixture['home_id'], fixture['league_id'], fixture['season'], fixture.get('round') or '')
        away_standings = _fetch_standings_text(db, fixture['away_id'], fixture['league_id'], fixture['season'], fixture.get('round') or '')
        lineups_text = _fetch_lineups_text(fixture_id, fixture['home_id'], fixture['away_id'])
        weather_text = _fetch_weather_text(fixture.get('weather_city'), fixture.get('timestamp'))
        intelligence_markdown, intel_status = _fetch_intelligence_markdown(fixture)

        # 4.5 侦探模式：模型先验 = blend_prior(Elo + XGBoost)，是十一维里唯一
        # 数值锚点。不再做 log-odds 证据更新，概率结论由 LLM 的十一维软打分给出。
        xgb_prior = {
            "home": xgb_result["win_home"], "draw": xgb_result["win_draw"],
            "away": xgb_result["win_away"],
        }
        elo_prior, elo_meta = team_elo_prior(db, fixture)
        model_prior = blend_prior(elo_prior, xgb_prior) if elo_prior else dict(xgb_prior)
        h2h_text = _fetch_h2h_via_db(db, fixture['home_id'], fixture['away_id'], fixture.get('date'))
        evidence, risks, schedule_text = _detective_evidence(db, fixture, lineups_text, intel_status)
        if elo_prior is None:
            risks.append("team_elos 缺少球队 Elo；模型先验已降级为 XGBoost 先验")
        market_check = market_divergence(odds.get("odds_data", []) if odds else [], model_prior)
        if market_check.get("risk"):
            risks.append(market_check["risk"])
        if market_check.get("status") != "AVAILABLE":
            risks.append("缺少完整市场赔率；盘口相关结论已降级")
        detective_context = {
            "model_prior": model_prior,
            "elo": elo_meta,
            "xgb_prior": xgb_prior,
            "evidence": evidence,
            "risks": risks,
            "market_check": market_check,
            "h2h": h2h_text,
            "schedule": schedule_text,
        }
        # win_home/win_draw/win_away 改在拿到 LLM 最终 1X2 后写入（见第 6 步）。

        # 5. LLM
        llm_result = None
        llm_model = None
        try:
            # 校准方向参考只作对称校验输入；生成失败不阻断预测。
            # 赔率已在第 2 步落库，此处用同一份结构化快照取两侧市场基线。
            # 市场去水大球概率也一并算好注入，供 blend_total 的 p_market_over25，
            # 避免 LLM 自己去解析多庄家赔率文本。
            market_over25_prob = None
            cons = None
            # 模型先验两路份额：无 2.5 线时 _market_over25_prob 需要它做 λ 拆分换算。
            _wh = float(model_prior.get("home", 0) or 0)
            _wa = float(model_prior.get("away", 0) or 0)
            share = _wh / (_wh + _wa) if _wh + _wa > 0 else 0.55
            try:
                cons = consensus([odds["odds_data"]])
                calibration_hint = direction_calibration_hint(cons)
                market_over25_prob = _market_over25_prob(cons, share)
            except Exception as e:
                logger.warning("校准方向参考生成失败 fixture={}: {}", fixture_id, e)
                calibration_hint = ""
            # 宿主预计算让球/大小球派生基准（blend_total → solve_lambda），
            # 以模型先验为派生基准注入 prompt，替代 skill 让 LLM 自行跑脚本的不可控路径。
            derived_text = build_derived_context(
                model_prior, market_over25_prob,
                xgb_result.get("over25_prob"), cons,
            )
            prompt = _build_llm_prompt(fixture, xgb_result, odds_text,
                                       home_stats, away_stats,
                                       home_standings, away_standings,
                                       lineups_text, weather_text,
                                       intelligence_markdown, detective_context,
                                       home_xg_text, away_xg_text,
                                       calibration_hint=calibration_hint,
                                       market_over25_prob=market_over25_prob,
                                       derived_text=derived_text)
            llm_result, llm_model = _call_llm(prompt)
        except CodexError:
            # codex 配置/环境错误（如 schema 文件缺失）不是可重试的模型故障，
            # 不能降级成 PredictionLLMError（否则会被当成"重试一下就好"）
            raise
        except Exception as e:
            logger.debug("LLM失败: {}", e)
        if llm_result is None:
            logger.warning(f"预测失败 fixture={fixture_id}: LLM 未返回完整盘口预测，跳过入库")
            raise PredictionLLMError("LLM 未返回完整/合规的让球或大小球预测结果（可重试）")

        # win_* 落 LLM 最终 1X2 分布（home_pct/draw_pct/away_pct），与 llm_win 同源；
        # 解析失败则回退模型先验，避免三列落空。
        llm_home = _pct_to_float(llm_result.get('home_pct'))
        llm_draw = _pct_to_float(llm_result.get('draw_pct'))
        llm_away = _pct_to_float(llm_result.get('away_pct'))
        if llm_home is not None and llm_draw is not None and llm_away is not None:
            xgb_result["win_home"] = llm_home
            xgb_result["win_draw"] = llm_draw
            xgb_result["win_away"] = llm_away
        else:
            logger.warning("fixture={} 三路概率解析失败，win_* 回退模型先验", fixture_id)
            xgb_result["win_home"] = model_prior["home"]
            xgb_result["win_draw"] = model_prior["draw"]
            xgb_result["win_away"] = model_prior["away"]

        logger.info("模型先验(elo+xgb)={}；LLM 最终 1X2={}/{}/{}",
                    model_prior, llm_result.get('home_pct'),
                    llm_result.get('draw_pct'), llm_result.get('away_pct'))

        # 6. 写库（外部情报只注入 prompt 与本次返回，不再落库）
        _save_prediction(db, fixture, xgb_result, llm_result, odds, model_group,
                         detective_context,
                         llm_model=llm_model)

        # 近10场原始战绩仅本次返回给前端核对，不落库
        result = {
            **xgb_result,
            'llm': {**llm_result, 'home_stats': home_stats, 'away_stats': away_stats},
            'weather': weather_text,
            'intelligence_markdown': intelligence_markdown,
            'bayes': detective_context,
            'model_group': model_group,
        }
        logger.info(
            f"预测完成 fixt={fixture_id} "
            f"{fixture['home_name']} vs {fixture['away_name']} "
            f"LLM:{llm_result.get('win','-') if llm_result else '-'}"
        )
        return result

    finally:
        if own_db:
            db.close()


def _save_prediction(db, fixture, xgb, llm, odds, model_group, bayes=None,
                     llm_model: str | None = None):
    """写入预测结果。

    win_home/win_draw/win_away 落的是 LLM 最终 1X2 分布（home_pct/draw_pct/away_pct），
    与 llm_win 同源。贝叶斯证据更新（P0/P1/updates）已废弃，不再落库；来源账本、
    风险提示与市场校验属于可审计信息，予以保留，便于事后复盘某次预测当时依据了什么。

    llm_model 落的是实际出结论的那个预测模型的名字（codex:<模型名>）：
    主模型可用时是 prediction_llm_model，主模型失败改由备用模型出结果时是
    prediction_fallback_llm_model。只记名字，不记它的推导过程。

    外部情报不落库：它只注入预测 prompt 与本次接口返回；历史行里的
    intelligence_markdown 保留不动。
    """
    llm = llm or {}

    def _j(value):
        """序列化为 JSON；无值时写 NULL，避免把字面量 "null" 存进列里。"""
        return json.dumps(value, ensure_ascii=False) if value is not None else None

    db.execute(text("""
        INSERT INTO predictions (
            fixture_id, home_name, away_name, home_logo, away_logo,
            league_name, match_date, model_group,
            win_home, win_draw, win_away, over25_prob,
            top3_scores, lambda_home, lambda_away,
            llm_win, llm_score, llm_win_pct,
            llm_deep_report,
            llm_handicap_num, llm_handicap_team, llm_handicap_pct,
            llm_ou_line, llm_ou_type, llm_ou_pct, llm_model,
            bayes_updates, bayes_evidence, bayes_risk,
            created_at, updated_at
        ) VALUES (
            :fid, :hname, :aname, :hlogo, :alogo,
            :lname, :mdate, :mgroup,
            :wh, :wd, :wa, :o25,
            :top3, :lh, :la,
            :lw, :ls, :lwp,
            :ldr,
            :hcn, :hct, :hcp,
            :oun, :out, :oup, :lmodel,
            :bupdates, :bevidence, :brisk,
            :now, :now
        )
        ON DUPLICATE KEY UPDATE
            win_home=:wh, win_draw=:wd, win_away=:wa, over25_prob=:o25,
            top3_scores=:top3, lambda_home=:lh, lambda_away=:la,
            llm_win=:lw, llm_score=:ls, llm_win_pct=:lwp,
            llm_deep_report=:ldr,
            llm_handicap_num=:hcn, llm_handicap_team=:hct, llm_handicap_pct=:hcp,
            llm_ou_line=:oun, llm_ou_type=:out, llm_ou_pct=:oup,
            llm_model=COALESCE(:lmodel, llm_model),
            bayes_updates=:bupdates, bayes_evidence=:bevidence, bayes_risk=:brisk,
            model_group=:mgroup, updated_at=:now
    """), {
        'fid': fixture['id'],
        'hname': fixture['home_name'], 'aname': fixture['away_name'],
        'hlogo': fixture.get('home_logo'), 'alogo': fixture.get('away_logo'),
        'lname': fixture['league_name'], 'mdate': fixture['date'],
        'mgroup': model_group,
        'wh': xgb['win_home'], 'wd': xgb['win_draw'], 'wa': xgb['win_away'],
        'o25': xgb['over25_prob'],
        'top3': json.dumps(xgb['top3']),
        'lh': xgb['lambda_home'], 'la': xgb['lambda_away'],
        'lw': llm.get('win'), 'ls': llm.get('score'), 'lwp': llm.get('win_pct'),
        'ldr': llm.get('deep_report'),
        'hcn': llm.get('handicap_num'), 'hct': llm.get('handicap_team'), 'hcp': llm.get('handicap_pct'),
        'oun': llm.get('ou_line'), 'out': llm.get('ou_type'), 'oup': llm.get('ou_pct'),
        'bupdates': None,
        'bevidence': _j((bayes or {}).get('evidence')),
        'brisk': _j({"risks": (bayes or {}).get('risks', []),
                     "market": (bayes or {}).get('market_check')}) if bayes else None,
        'lmodel': llm_model,
        'now': datetime.now(),
    })
    db.commit()


def _canonical_odds(obj) -> str:
    """将赔率结构规范化为可比较字符串（排序键 + 关闭 ensure_ascii）。

    用于快照去重时规避「键顺序不同」或「浮点文本表示略有差异」造成的误判：
    只要语义内容一致就判定为同一快照。
    """
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def _save_odds(db, fixture_id: int, odds_result: dict) -> None:
    """将赔率数据快照写入 odds 表（快照去重 + 复合索引）。

    策略:
    - 仅当本次抓取结果与同一 fixture 最近一次快照内容**不一致**时才插入新行,
      内容相同则跳过。既保留赔率变动历史,又避免每次点击都写入一份完全相同的大
      JSON 导致表无谓膨胀。
    - 建表时建立复合索引 (fixture_id, created_at),支撑「按 fixture 取最新/历史」
      的高效回查。
    """
    odds_data = odds_result.get("odds_data")
    if odds_data is None:
        # 无有效赔率,不写入空快照
        return

    now = datetime.now()
    # 兼容旧表结构（fixture_id 为主键的覆盖式表）：检测到旧结构则重建为追加式
    try:
        if db.execute(text("SHOW TABLES LIKE 'odds'")).fetchone():
            if not db.execute(text("SHOW COLUMNS FROM odds LIKE 'id'")).fetchone():
                db.execute(text("DROP TABLE odds"))
                db.commit()
    except Exception:
        pass
    # 确保表存在（追加式 + 复合索引）
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS odds (
            id INT AUTO_INCREMENT PRIMARY KEY,
            fixture_id INT NOT NULL,
            odds_data JSON,
            created_at DATETIME,
            INDEX ix_odds_fixture_created (fixture_id, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))

    # 去重：比较本次快照与最近一次快照的规范 JSON 是否一致
    try:
        last = db.execute(text(
            "SELECT odds_data FROM odds WHERE fixture_id = :fid "
            "ORDER BY created_at DESC, id DESC LIMIT 1"
        ), {"fid": fixture_id}).fetchone()
        if last is not None:
            prev = last[0]
            if isinstance(prev, (str, bytes, bytearray)):
                try:
                    prev = json.loads(prev)
                except Exception:
                    prev = None
            if _canonical_odds(prev) == _canonical_odds(odds_data):
                # 内容无变化,跳过插入
                return
    except Exception:
        # 读不到旧数据（如表刚建）则直接插入
        pass

    db.execute(text("""
        INSERT INTO odds (fixture_id, odds_data, created_at)
        VALUES (:fid, :odata, :now)
    """), {
        "fid": fixture_id,
        "odata": json.dumps(odds_data, ensure_ascii=False),
        "now": now,
    })
    db.commit()
