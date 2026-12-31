"""AI Strategy Lab: AI proposes trading strategies as structured rules,
the app validates and backtests them, results feed back for the next
round. The AI never writes code and never trades — it only proposes
rule sets in a small JSON language that this module validates.

Overfitting guard: strategies are developed on the first 70% of the
candles; the top finishers are then validated on the held-out last
30% they never influenced, and flagged when they only worked
in-sample.

Backends are OpenAI-style chat-completion endpoints (Ollama locally,
Cloudflare Workers AI via James's translator Worker, EXAONE, Gemini).
API keys come only from environment variables, never from code.
"""

import ast
import inspect
import datetime
import json
import math
import os
import random
import re
import statistics

import requests

from paper_trade import (DEFAULT_COINS, FEE_RATE, STARTING_CASH,
                         apply_buy, apply_sell, ema_series,
                         fetch_candles, format_price, rsi_series,
                         sma_series)

# ---------- backends ----------

# name -> (base_url, default model, env var holding the key or None,
#          env var that may override the model or None)
BACKENDS = {
    'ollama': ('http://localhost:11434/v1', 'qwen3.5:4b', None,
               'OLLAMA_MODEL'),
    'cloudflare': ('https://ai-translator.pdevelopr.workers.dev/v1',
                   '@cf/meta/llama-3.3-70b-instruct-fp8-fast',
                   'CLOUDFLARE_API_TOKEN', 'CLOUDFLARE_MODEL'),
    'exaone': ('https://api.exaone.ai/v1', 'k-exaone_v2.5',
               'EXAONE_API_KEY', 'EXAONE_MODEL'),
    'gemini': ('https://generativelanguage.googleapis.com/v1beta/openai',
               'gemini-4-hydrogen', 'GEMINI_API_KEY', 'GEMINI_MODEL'),
}

BACKEND_LABELS = {'ollama': 'Ollama (local)', 'cloudflare': 'Cloudflare',
                  'exaone': 'EXAONE', 'gemini': 'Gemini'}


class LabError(Exception):
    """A Strategy Lab problem the user can act on (missing key, AI
    backend unreachable, unparseable reply, ...)."""


def backend_config(backend):
    """(base_url, model, api_key_or_None) for a backend name.

    Raises LabError with setup instructions when the backend is
    unknown or its API key environment variable is not set.
    """
    name = str(backend).strip().lower()
    if name not in BACKENDS:
        raise LabError(f"Unknown AI backend '{backend}'. "
                       f"Choose one of: {', '.join(BACKENDS)}.")
    base_url, model, key_env, model_env = BACKENDS[name]
    if model_env and os.environ.get(model_env):
        model = os.environ[model_env]
    api_key = None
    if key_env:
        api_key = os.environ.get(key_env)
        if not api_key:
            raise LabError(
                f"The {BACKEND_LABELS[name]} backend needs an API key in "
                f"the {key_env} environment variable, which is not set. "
                f"Set it (PowerShell: $env:{key_env} = 'your-key') and "
                f"restart the app, or pick the Ollama backend, which "
                f"runs locally with no key.")
    return base_url, model, api_key


def chat(backend, messages, timeout=120):
    """Send chat messages to a backend; return the assistant's text.

    OpenAI-style POST {base_url}/chat/completions. Keys come from the
    environment only and are never logged.
    """
    base_url, model, api_key = backend_config(backend)
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    try:
        response = requests.post(
            f'{base_url}/chat/completions', headers=headers, timeout=timeout,
            json={'model': model, 'messages': messages,
                  'temperature': 0.7})
    except requests.exceptions.ConnectionError:
        if str(backend).strip().lower() == 'ollama':
            raise LabError(
                "Could not reach Ollama at http://localhost:11434. "
                "Start Ollama, then pull the model once with: "
                "ollama pull qwen3.5:4b") from None
        raise LabError(f"Could not connect to the "
                       f"{BACKEND_LABELS.get(str(backend).lower(), backend)} "
                       f"backend at {base_url}. Check your network.") from None
    except requests.exceptions.Timeout:
        raise LabError(f"The AI backend did not answer within "
                       f"{timeout} seconds. Try again, or fewer rounds.") from None
    except requests.exceptions.RequestException as e:
        raise LabError(f"AI backend request failed: {e}") from None
    if response.status_code != 200:
        detail = ''
        try:
            detail = str(response.json())[:300]
        except ValueError:
            detail = response.text[:300]
        raise LabError(f"AI backend returned HTTP {response.status_code}: "
                       f"{detail}")
    try:
        return response.json()['choices'][0]['message']['content']
    except (ValueError, KeyError, IndexError, TypeError):
        raise LabError("AI backend reply was not in the expected "
                       "chat-completion shape.") from None


# ---------- the rule language ----------

INDICATORS = ('rsi', 'sma', 'ema', 'price', 'volume_ratio', 'obv',
              'macd', 'macd_signal', 'bollinger', 'stochastic',
              'atr', 'vwap', 'donchian_high', 'donchian_low',
              'adx', 'supertrend', 'mfi')
OPERATORS = ('<', '>', 'crosses_above', 'crosses_below')
# Indicators that take a window; 'price' does not.
WINDOWED = ('rsi', 'sma', 'ema', 'volume_ratio', 'obv', 'macd',
            'macd_signal', 'bollinger', 'stochastic', 'atr', 'vwap',
            'donchian_high', 'donchian_low', 'adx', 'supertrend',
            'mfi')
MIN_WINDOW = 2
MAX_WINDOW = 336  # hourly cap (2 weeks); see INTERVALS for daily

# Candle intervals the lab can run on. Windows are always counted in
# candles; only the unit words, the window cap, and the Sharpe
# annualization change. Daily mode gets ~720 candles from Kraken
# (~2 years, several market regimes) instead of ~30 days hourly, so
# the window cap is 200 days (the classic SMA200) — the development
# slice is ~504 candles either way.
INTERVALS = {
    '1m': {'unit': 'minutes', 'unit_singular': 'minute',
           'label': '1m', 'span': '~12 hours',
           'max_window': 200, 'periods_per_year': 60 * 24 * 365,
           'kraken_minutes': 1},
    '5m': {'unit': '5-minute candles',
           'unit_singular': '5-minute candle',
           'label': '5m', 'span': '~2.5 days',
           'max_window': 200,
           'periods_per_year': 12 * 24 * 365,
           'kraken_minutes': 5},
    '15m': {'unit': '15-minute candles',
            'unit_singular': '15-minute candle',
            'label': '15m', 'span': '~7.5 days',
            'max_window': 200,
            'periods_per_year': 4 * 24 * 365,
            'kraken_minutes': 15},
    '30m': {'unit': '30-minute candles',
            'unit_singular': '30-minute candle',
            'label': '30m', 'span': '~15 days',
            'max_window': 200,
            'periods_per_year': 2 * 24 * 365,
            'kraken_minutes': 30},
    'hourly': {'unit': 'hours', 'unit_singular': 'hour',
               'label': 'Hourly', 'span': '~30 days',
               'max_window': 336, 'periods_per_year': 24 * 365,
               'kraken_minutes': 60},
    '4h': {'unit': '4-hour candles',
           'unit_singular': '4-hour candle',
           'label': '4h', 'span': '~120 days',
           'max_window': 200,
           'periods_per_year': 6 * 365,
           'kraken_minutes': 240},
    'daily': {'unit': 'days', 'unit_singular': 'day',
              'label': 'Daily', 'span': '~2 years',
              'max_window': 200, 'periods_per_year': 365,
              'kraken_minutes': 1440},
    'weekly': {'unit': 'weeks', 'unit_singular': 'week',
               'label': 'Weekly', 'span': '~13 years',
               'max_window': 100, 'periods_per_year': 52,
               'kraken_minutes': 10080},
    '15d': {'unit': '15-day candles',
            'unit_singular': '15-day candle',
            'label': '15d', 'span': '~13 years',
            'max_window': 50,
            'periods_per_year': 365 / 15,
            'kraken_minutes': 21600},
}
INTERVAL_LABELS = {spec['label']: name
                   for name, spec in INTERVALS.items()}
_INTERVAL_ALIASES = {'1min': '1m', 'minute': '1m', '5min': '5m',
                     '15min': '15m', '30min': '30m',
                     '60m': 'hourly', '1h': 'hourly',
                     'hour': 'hourly', '1d': 'daily',
                     'day': 'daily', '1w': 'weekly',
                     'week': 'weekly'}


def normalize_interval(interval):
    """Canonical interval name (default hourly); LabError otherwise.

    Accepts '1m'/'5m'/'15m'/'30m'/'hourly'/'daily' plus GUI labels
    ('Hourly') and a few aliases ('1h', '60m', '1d')."""
    name = str(interval or 'hourly').strip().lower()
    name = _INTERVAL_ALIASES.get(name, name)
    if name not in INTERVALS:
        raise LabError(
            f"Unknown lab interval '{interval}'. Choose one of: "
            f"{', '.join(INTERVALS)}.")
    return name


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _clean_window(value, what, interval='hourly'):
    spec = INTERVALS[normalize_interval(interval)]
    if not _is_number(value) or int(value) != value:
        raise ValueError(f"{what} window must be a whole number of "
                         f"{spec['unit']}.")
    window = int(value)
    if not MIN_WINDOW <= window <= spec['max_window']:
        raise ValueError(f"{what} window must be between {MIN_WINDOW} and "
                         f"{spec['max_window']} {spec['unit']}, "
                         f"got {window}.")
    return window


def _clean_condition(raw, where, interval='hourly'):
    if not isinstance(raw, dict):
        raise ValueError(f"{where} condition must be an object, "
                         f"got {type(raw).__name__}.")
    indicator = str(raw.get('indicator', '')).strip().lower()
    if indicator not in INDICATORS:
        raise ValueError(f"{where}: unknown indicator "
                         f"'{raw.get('indicator')}'. Use one of: "
                         f"{', '.join(INDICATORS)}.")
    op = str(raw.get('op', '')).strip()
    if op not in OPERATORS:
        raise ValueError(f"{where}: unknown operator '{raw.get('op')}'. "
                         f"Use one of: {', '.join(OPERATORS)}.")
    condition = {'indicator': indicator, 'op': op}
    if indicator in WINDOWED:
        condition['window'] = _clean_window(raw.get('window'), indicator,
                                            interval)
    has_value = raw.get('value') is not None
    has_compare = raw.get('compare_indicator') is not None
    if has_value == has_compare:
        raise ValueError(f"{where}: give exactly one of 'value' (a number) "
                         f"or 'compare_indicator' (another indicator).")
    if has_value:
        if not _is_number(raw['value']):
            raise ValueError(f"{where}: 'value' must be a number.")
        value = float(raw['value'])
        if indicator == 'rsi' and not 0 <= value <= 100:
            raise ValueError(f"{where}: RSI value must be 0-100, got {value:g}.")
        if indicator in ('macd', 'macd_signal'):
            raise ValueError(f"{where}: MACD has no fixed scale; "
                             f"compare macd with macd_signal at the "
                             f"same window instead of a number.")
        if indicator in ('donchian_high', 'donchian_low',
                         'supertrend'):
            raise ValueError(f"{where}: {indicator} is a price "
                             f"level; compare price/sma/ema/vwap/"
                             f"donchian/supertrend with it instead "
                             f"of a number.")
        if indicator in ('adx', 'mfi') and not 0 <= value <= 100:
            raise ValueError(f"{where}: {indicator} value must be "
                             f"0-100, got {value:g}.")
        if indicator == 'vwap':
            raise ValueError(f"{where}: VWAP is a price level; "
                             f"compare price/sma/ema/vwap with it "
                             f"instead of a number.")
        if indicator == 'bollinger' and not -2 <= value <= 3:
            raise ValueError(f"{where}: bollinger (%B) value must "
                             f"be -2 to 3, got {value:g}.")
        if indicator == 'stochastic' and not 0 <= value <= 100:
            raise ValueError(f"{where}: stochastic value must be "
                             f"0-100, got {value:g}.")
        if indicator == 'atr' and not 0 <= value <= 100:
            raise ValueError(f"{where}: atr value (percent of "
                             f"price) must be 0-100, got {value:g}.")
        if indicator == 'obv':
            raise ValueError(f"{where}: OBV has no fixed scale; compare "
                             f"obv with obv at another window instead "
                             f"of a number.")
        if indicator == 'volume_ratio' and not 0 < value <= 20:
            raise ValueError(f"{where}: volume_ratio value must be "
                             f"0-20, got {value:g}.")
        condition['value'] = value
    else:
        compare = str(raw['compare_indicator']).strip().lower()
        if compare not in INDICATORS:
            raise ValueError(f"{where}: unknown compare_indicator "
                             f"'{raw['compare_indicator']}'.")
        if (indicator == 'obv') != (compare == 'obv'):
            raise ValueError(f"{where}: OBV only compares with OBV "
                             f"(its scale is cumulative volume); use "
                             f"obv vs obv at two windows.")
        macd_pair = {'macd', 'macd_signal'}
        if (indicator in macd_pair) != (compare in macd_pair):
            raise ValueError(f"{where}: MACD only compares with its "
                             f"signal line; use macd vs macd_signal "
                             f"at the same window.")
        price_like = {'price', 'sma', 'ema', 'vwap', 'donchian_high',
                      'donchian_low', 'supertrend'}
        if (indicator in price_like and indicator != 'price'
                and compare not in price_like) or \
                (compare in price_like and compare != 'price'
                 and indicator not in price_like):
            raise ValueError(f"{where}: price levels (sma/ema/vwap/"
                             f"donchian/supertrend) only compare "
                             f"with price or each other.")
        bounded = {'rsi', 'stochastic', 'bollinger', 'atr',
                   'volume_ratio', 'adx', 'mfi'}
        if (indicator in bounded or compare in bounded) and \
                compare != indicator:
            raise ValueError(f"{where}: {indicator} has its own "
                             f"scale; compare it with a number "
                             f"instead.")
        if op in ('<', '>') and indicator == 'rsi' and compare != 'rsi':
            raise ValueError(f"{where}: comparing RSI with {compare} mixes "
                             f"scales; compare RSI with a number instead.")
        condition['compare_indicator'] = compare
        if compare in WINDOWED:
            condition['compare_window'] = _clean_window(
                raw.get('compare_window'), compare, interval)
    return condition


def _clean_percent(raw, field, low, high):
    value = raw.get(field)
    if value is None:
        return None
    if not _is_number(value) or not low < float(value) <= high:
        raise ValueError(f"'{field}' must be a number above {low:g} and "
                         f"at most {high:g}, got {value!r}.")
    return float(value)


def validate_strategy(obj, interval='hourly'):
    """Validate one AI-proposed strategy; return a cleaned dict.

    interval sets the window unit and cap (hourly: 2-336 hours,
    daily: 2-200 days). Raises ValueError with a clear, fixable
    message — the lab feeds these back to the AI so the next round
    can correct itself.
    """
    interval = normalize_interval(interval)
    if not isinstance(obj, dict):
        raise ValueError(f"A strategy must be an object, "
                         f"got {type(obj).__name__}.")
    name = str(obj.get('name') or 'Unnamed strategy').strip()[:60] \
        or 'Unnamed strategy'
    entry_raw = obj.get('entry')
    if not isinstance(entry_raw, list) or not entry_raw:
        raise ValueError(f"Strategy '{name}' needs a non-empty 'entry' "
                         f"list of conditions.")
    if len(entry_raw) > 4:
        raise ValueError(f"Strategy '{name}': at most 4 entry conditions.")
    exit_raw = obj.get('exit') or []
    if not isinstance(exit_raw, list) or len(exit_raw) > 4:
        raise ValueError(f"Strategy '{name}': 'exit' must be a list of "
                         f"at most 4 conditions.")
    strategy = {
        'name': name,
        'entry': [_clean_condition(c, f"'{name}' entry", interval)
                  for c in entry_raw],
        'exit': [_clean_condition(c, f"'{name}' exit", interval)
                 for c in exit_raw],
        'stop_loss_pct': _clean_percent(obj, 'stop_loss_pct', 0, 90),
        'take_profit_pct': _clean_percent(obj, 'take_profit_pct', 0, 500),
        'trailing_stop_pct': _clean_percent(obj, 'trailing_stop_pct', 0, 90),
    }
    position = obj.get('position_pct', 100)
    if not _is_number(position) or not 10 <= float(position) <= 100:
        raise ValueError(f"Strategy '{name}': 'position_pct' must be "
                         f"10-100, got {position!r}.")
    strategy['position_pct'] = float(position)
    if not strategy['exit'] and not any(
            strategy[k] is not None for k in
            ('stop_loss_pct', 'take_profit_pct', 'trailing_stop_pct')):
        raise ValueError(f"Strategy '{name}' has no way out: give exit "
                         f"conditions or a stop/take-profit.")
    return strategy


def _describe_condition(condition, interval='hourly'):
    def label(indicator, window):
        if indicator == 'price':
            return 'price'
        if indicator == 'rsi':
            return f'RSI({window})'
        if indicator == 'obv':
            return f'OBV-SMA({window})'
        if indicator == 'macd':
            return 'MACD'
        if indicator == 'macd_signal':
            return f'MACD-signal({window})'
        if indicator == 'bollinger':
            return f'Bollinger %B({window})'
        if indicator == 'stochastic':
            return f'Stochastic %K({window})'
        if indicator == 'atr':
            return f'ATR({window}) %'
        if indicator == 'vwap':
            return f'VWAP({window})'
        if indicator == 'donchian_high':
            return f'Donchian-high({window})'
        if indicator == 'donchian_low':
            return f'Donchian-low({window})'
        if indicator == 'adx':
            return f'ADX({window})'
        if indicator == 'supertrend':
            return f'Supertrend({window})'
        if indicator == 'mfi':
            return f'MFI({window})'
        if indicator == 'volume_ratio':
            # The average is over the condition's own window, in
            # candles — say so in the interval's unit.
            name = normalize_interval(interval)
            if name == 'hourly':
                return f'volume vs its {window}h average'
            spec = INTERVALS[name]
            return (f"volume vs its {window}-"
                    f"{spec['unit_singular']} average")
        return f'{indicator.upper()}({window})'

    left = label(condition['indicator'], condition.get('window'))
    if 'value' in condition:
        right = f"{condition['value']:g}"
        if condition['indicator'] == 'volume_ratio':
            right += 'x'
    else:
        right = label(condition['compare_indicator'],
                      condition.get('compare_window'))
    op_text = {'<': 'below', '>': 'above',
               'crosses_above': 'crosses above',
               'crosses_below': 'crosses below'}[condition['op']]
    return f'{left} {op_text} {right}'


def describe_strategy(strategy, interval='hourly'):
    """Plain-English summary of a validated strategy."""
    entry = ' AND '.join(_describe_condition(c, interval)
                         for c in strategy['entry'])
    exits = [_describe_condition(c, interval)
             for c in strategy['exit']]
    if strategy.get('stop_loss_pct') is not None:
        exits.append(f"stop-loss {strategy['stop_loss_pct']:g}%")
    if strategy.get('take_profit_pct') is not None:
        exits.append(f"take-profit {strategy['take_profit_pct']:g}%")
    if strategy.get('trailing_stop_pct') is not None:
        exits.append(f"trailing stop {strategy['trailing_stop_pct']:g}%")
    size = strategy.get('position_pct', 100)
    size_text = '' if size >= 100 else f" with {size:g}% of cash"
    return (f"Buy{size_text} when {entry}; sell when "
            f"{' OR '.join(exits)}.")


# ---------- backtesting rule strategies ----------

def _indicator_series(candles, indicator, window):
    closes = [c['close'] for c in candles]
    if indicator == 'price':
        return closes
    if indicator == 'sma':
        return sma_series(closes, window)
    if indicator == 'ema':
        return ema_series(closes, window)
    if indicator == 'rsi':
        return rsi_series(closes, window)
    if indicator == 'obv':
        # On-Balance Volume: cumulative signed volume (+volume on an
        # up close, -volume on a down close, 0 unchanged), smoothed
        # with an SMA of the condition's window. Raw OBV has no fixed
        # scale, so obv(window) is that smoothed line and strategies
        # compare a fast window against a slow one, like an SMA cross
        # on volume flow instead of price.
        obv = []
        total = 0.0
        for i, candle in enumerate(candles):
            if i > 0:
                if candle['close'] > candles[i - 1]['close']:
                    total += candle.get('volume', 0.0)
                elif candle['close'] < candles[i - 1]['close']:
                    total -= candle.get('volume', 0.0)
            obv.append(total)
        return sma_series(obv, window)
    if indicator in ('macd', 'macd_signal'):
        # Classic MACD: EMA(12) - EMA(26); the window is the signal
        # line's EMA period (9 classic). macd vs macd_signal at the
        # same window is the standard crossover.
        fast = ema_series(closes, 12)
        slow = ema_series(closes, 26)
        macd = [None if f is None or s_ is None else f - s_
                for f, s_ in zip(fast, slow)]
        if indicator == 'macd':
            return macd
        values = [v for v in macd if v is not None]
        signal = ema_series(values, window)
        out, j = [], 0
        for v in macd:
            if v is None:
                out.append(None)
            else:
                out.append(signal[j])
                j += 1
        return out
    if indicator == 'bollinger':
        # Bollinger %B: where the close sits inside the +-2 sigma
        # bands around SMA(window). 0 = lower band, 0.5 = middle,
        # 1 = upper band; outside 0-1 means beyond a band.
        middle = sma_series(closes, window)
        out = []
        for i, close in enumerate(closes):
            if middle[i] is None:
                out.append(None)
                continue
            chunk = closes[i - window + 1:i + 1]
            variance = sum((c - middle[i]) ** 2 for c in chunk) / window
            band = 2 * math.sqrt(variance)
            out.append(0.5 if band == 0 else
                       (close - (middle[i] - band)) / (2 * band))
        return out
    if indicator == 'stochastic':
        # Stochastic %K: close's position in the window's high-low
        # range, 0-100. Below 20 oversold, above 80 overbought.
        out = []
        for i, candle in enumerate(candles):
            if i < window - 1:
                out.append(None)
                continue
            chunk = candles[i - window + 1:i + 1]
            low = min(c['low'] for c in chunk)
            high = max(c['high'] for c in chunk)
            out.append(50.0 if high == low else
                       (candle['close'] - low) / (high - low) * 100)
        return out
    if indicator == 'atr':
        # Average True Range as a percent of price (scale-free, so
        # one threshold works across coins): Wilder smoothing of
        # true range over the window, divided by the close.
        out = [None] * len(candles)
        if len(candles) <= window:
            return out
        ranges = []
        for i in range(1, len(candles)):
            c, prev = candles[i], candles[i - 1]['close']
            ranges.append(max(c['high'] - c['low'],
                              abs(c['high'] - prev),
                              abs(c['low'] - prev)))
        atr = sum(ranges[:window]) / window
        out[window] = atr / closes[window] * 100
        for i in range(window + 1, len(candles)):
            atr = (atr * (window - 1) + ranges[i - 1]) / window
            out[i] = atr / closes[i] * 100 if closes[i] else None
        return out
    if indicator == 'vwap':
        # Rolling VWAP over the window: typical price weighted by
        # volume. A price level, like sma/ema.
        out = []
        for i in range(len(candles)):
            if i < window - 1:
                out.append(None)
                continue
            chunk = candles[i - window + 1:i + 1]
            volume = sum(c.get('volume', 0.0) for c in chunk)
            if volume <= 0:
                out.append(None)
                continue
            out.append(sum((c['high'] + c['low'] + c['close']) / 3
                           * c.get('volume', 0.0) for c in chunk)
                       / volume)
        return out
    if indicator in ('donchian_high', 'donchian_low'):
        # Highest high / lowest low of the PREVIOUS window candles
        # (current candle excluded, so a close can actually break
        # out above the channel — Turtle Trading style).
        out = []
        for i in range(len(candles)):
            if i < window:
                out.append(None)
                continue
            chunk = candles[i - window:i]
            out.append(max(c['high'] for c in chunk)
                       if indicator == 'donchian_high'
                       else min(c['low'] for c in chunk))
        return out
    if indicator == 'adx':
        # Average Directional Index (Wilder): trend strength 0-100,
        # directionless. >25 a real trend, <20 ranging.
        out = [None] * len(candles)
        if len(candles) <= 2 * window:
            return out
        trs, plus_dm, minus_dm = [], [], []
        for i in range(1, len(candles)):
            c, p = candles[i], candles[i - 1]
            trs.append(max(c['high'] - c['low'],
                           abs(c['high'] - p['close']),
                           abs(c['low'] - p['close'])))
            up, down = c['high'] - p['high'], p['low'] - c['low']
            plus_dm.append(up if up > down and up > 0 else 0.0)
            minus_dm.append(down if down > up and down > 0 else 0.0)
        def wilder(values):
            total = sum(values[:window])
            smoothed = [total]
            for v in values[window:]:
                total = total - total / window + v
                smoothed.append(total)
            return smoothed
        tr_s, plus_s, minus_s = (wilder(trs), wilder(plus_dm),
                                 wilder(minus_dm))
        dx = []
        for tr, plus, minus in zip(tr_s, plus_s, minus_s):
            if tr <= 0:
                dx.append(0.0)
                continue
            plus_di, minus_di = plus / tr * 100, minus / tr * 100
            denom = plus_di + minus_di
            dx.append(abs(plus_di - minus_di) / denom * 100
                      if denom else 0.0)
        if len(dx) < window:
            return out
        adx = sum(dx[:window]) / window
        # dx[j] aligns to candle window + j; first ADX averages the
        # first window DX values.
        out[2 * window - 1] = adx
        for j in range(window, len(dx)):
            adx = (adx * (window - 1) + dx[j]) / window
            out[window + j] = adx
        return out
    if indicator == 'supertrend':
        # Supertrend: hl2 +/- 3*ATR(window) bands that ratchet;
        # the line sits below price in an uptrend, above in a
        # downtrend, and flips when the close crosses it.
        atr_pct = _indicator_series(candles, 'atr', window)
        out = [None] * len(candles)
        upper = lower = None
        uptrend = True
        for i, candle in enumerate(candles):
            if atr_pct[i] is None or not candle['close']:
                continue
            atr = atr_pct[i] / 100 * candle['close']
            hl2 = (candle['high'] + candle['low']) / 2
            basic_upper, basic_lower = hl2 + 3 * atr, hl2 - 3 * atr
            if upper is None:
                upper, lower = basic_upper, basic_lower
            else:
                prev_close = candles[i - 1]['close']
                upper = (basic_upper if basic_upper < upper
                         or prev_close > upper else upper)
                lower = (basic_lower if basic_lower > lower
                         or prev_close < lower else lower)
                if uptrend and candle['close'] < lower:
                    uptrend = False
                elif not uptrend and candle['close'] > upper:
                    uptrend = True
            out[i] = lower if uptrend else upper
        return out
    if indicator == 'mfi':
        # Money Flow Index: volume-weighted RSI, 0-100. Typical
        # price x volume, signed by typical-price direction.
        out = [None] * len(candles)
        typical = [(c['high'] + c['low'] + c['close']) / 3
                   for c in candles]
        for i in range(window, len(candles)):
            positive = negative = 0.0
            for j in range(i - window + 1, i + 1):
                flow = typical[j] * candles[j].get('volume', 0.0)
                if typical[j] > typical[j - 1]:
                    positive += flow
                elif typical[j] < typical[j - 1]:
                    negative += flow
            if negative == 0:
                out[i] = 100.0 if positive else 50.0
            else:
                out[i] = 100 - 100 / (1 + positive / negative)
        return out
    if indicator == 'volume_ratio':
        volumes = [c.get('volume', 0.0) for c in candles]
        average = sma_series(volumes, window)
        return [None if avg is None or avg <= 0 else vol / avg
                for vol, avg in zip(volumes, average)]
    raise ValueError(f"Unknown indicator '{indicator}'.")


def _condition_series(candles, condition, cache):
    """Boolean series: condition true at candle i (uses closes up to i)."""
    def series(indicator, window):
        key = (indicator, window)
        if key not in cache:
            cache[key] = _indicator_series(candles, indicator, window)
        return cache[key]

    left = series(condition['indicator'], condition.get('window'))
    if 'value' in condition:
        right = [condition['value']] * len(candles)
    else:
        right = series(condition['compare_indicator'],
                       condition.get('compare_window'))
    op = condition['op']
    result = []
    for i in range(len(candles)):
        a, b = left[i], right[i]
        if a is None or b is None:
            result.append(False)
        elif op == '<':
            result.append(a < b)
        elif op == '>':
            result.append(a > b)
        elif op == 'crosses_above':
            result.append(i > 0 and left[i - 1] is not None
                          and right[i - 1] is not None
                          and left[i - 1] <= right[i - 1] and a > b)
        else:  # crosses_below
            result.append(i > 0 and left[i - 1] is not None
                          and right[i - 1] is not None
                          and left[i - 1] >= right[i - 1] and a < b)
    return result


def backtest_strategy(candles, strategy, starting_cash=STARTING_CASH,
                      warmup_candles=None, interval='hourly'):
    """Backtest a validated rule strategy on OHLC candles.

    interval ('hourly'/'daily') sets the window cap and the Sharpe
    annualization; the candle math itself is interval-agnostic.

    Long-only. Entry: ALL entry conditions true at a candle's close ->
    buy position_pct of cash at that close. Exit: ANY exit condition
    true at a close -> sell all at that close. Stop-loss / take-profit
    / trailing stop are checked intra-candle against high/low and fill
    at the trigger price. 0.26% fee each side. Signals only use data
    up to the current candle — no lookahead.

    warmup_candles are earlier candles used ONLY to seed indicators
    (a 336-candle SMA needs 336 closes before it exists); no trades or
    equity are counted on them. Held-out validation passes the
    development candles here, so a long-window strategy can trade
    from the first held-out candle instead of sitting blind for most
    of the validation period.
    """
    interval = normalize_interval(interval)
    strategy = validate_strategy(strategy, interval)
    if len(candles) < 3:
        raise ValueError("Need at least 3 candles to backtest a strategy.")
    warmup = list(warmup_candles or [])
    combined = warmup + list(candles)
    cache = {}
    entry_ok = [_condition_series(combined, c, cache)[len(warmup):]
                for c in strategy['entry']]
    exit_ok = [_condition_series(combined, c, cache)[len(warmup):]
               for c in strategy['exit']]
    closes = [c['close'] for c in candles]
    cash = float(starting_cash)
    coin = 0.0
    entry_price = None
    peak_price = None
    trades = []
    equity = []

    def sell(price, index, reason):
        nonlocal cash, coin, entry_price, peak_price
        gross = coin * price
        fee = gross * FEE_RATE
        cash += gross - fee
        trades.append({'index': index, 'action': 'sell', 'price': price,
                       'fee': fee, 'reason': reason})
        coin = 0.0
        entry_price = peak_price = None

    for i, candle in enumerate(candles):
        sold_this_candle = False
        if coin > 0:
            # Intra-candle protective exits first: if the candle's range
            # touched a trigger, that fill happened before the close.
            peak_price = max(peak_price, candle['high'])
            stop = take = trail = None
            if strategy['stop_loss_pct'] is not None:
                stop = entry_price * (1 - strategy['stop_loss_pct'] / 100)
            if strategy['take_profit_pct'] is not None:
                take = entry_price * (1 + strategy['take_profit_pct'] / 100)
            if strategy['trailing_stop_pct'] is not None:
                trail = peak_price * (1 - strategy['trailing_stop_pct'] / 100)
            # Conservative order when a candle spans both sides: the
            # stop is assumed to fill before the take-profit.
            if stop is not None and candle['low'] <= stop:
                sell(min(candle['open'], stop), i, 'stop-loss')
            elif trail is not None and candle['low'] <= trail:
                sell(min(candle['open'], trail), i, 'trailing stop')
            elif take is not None and candle['high'] >= take:
                sell(max(candle['open'], take), i, 'take-profit')
            elif exit_ok and any(series[i] for series in exit_ok):
                sell(candle['close'], i, 'exit rule')
            sold_this_candle = coin == 0
        # No same-candle re-entry after an exit: the next candle is
        # the earliest a fresh entry can trigger.
        if (coin == 0 and not sold_this_candle and cash > 0
                and all(s[i] for s in entry_ok)):
            spend = cash * strategy['position_pct'] / 100
            fee = spend * FEE_RATE
            coin = (spend - fee) / candle['close']
            cash -= spend
            entry_price = peak_price = candle['close']
            trades.append({'index': i, 'action': 'buy',
                           'price': candle['close'], 'fee': fee,
                           'reason': 'entry rule'})
        equity.append(cash + coin * candle['close'])

    final_value = equity[-1]
    bh_coin = starting_cash * (1 - FEE_RATE) / closes[0]
    buy_hold_value = bh_coin * closes[-1] * (1 - FEE_RATE)
    peak = equity[0]
    max_drawdown = 0.0
    for value in equity:
        peak = max(peak, value)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - value) / peak * 100)
    returns = [equity[i] / equity[i - 1] - 1
               for i in range(1, len(equity)) if equity[i - 1] > 0]
    sharpe = 0.0
    if len(returns) > 1:
        mean = sum(returns) / len(returns)
        variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
        stdev = math.sqrt(variance)
        if stdev > 0:
            sharpe = (mean / stdev * math.sqrt(
                INTERVALS[interval]['periods_per_year']))
    return {
        'strategy': strategy['name'],
        'starting_cash': starting_cash,
        'final_value': final_value,
        'return_pct': (final_value / starting_cash - 1) * 100,
        'buy_hold_value': buy_hold_value,
        'buy_hold_pct': (buy_hold_value / starting_cash - 1) * 100,
        'max_drawdown_pct': max_drawdown,
        'sharpe': sharpe,
        'trades': trades,
        'trade_count': len(trades),
        'still_holding': coin > 0,
        'candles': len(candles),
        'first_price': closes[0],
        'last_price': closes[-1],
    }


def score_result(result):
    """Leaderboard score: return penalized by drawdown, so a strategy
    that gained 10% with a 40% drawdown ranks below one that gained
    8% smoothly. score = return_pct - 0.5 * max_drawdown_pct.

    A strategy that never traded scores a -999 sentinel: sitting in
    cash at 0.00% would otherwise outrank every losing strategy and
    waste held-out validation slots. It stays on the leaderboard,
    sorted below everything that actually traded."""
    if not result.get('trade_count'):
        return -999.0
    return result['return_pct'] - 0.5 * result['max_drawdown_pct']


def overfit_reason(in_sample, out_of_sample):
    """Why a strategy looks overfit, or None if it doesn't.

    Flagged only when it made money in-sample and then either lost
    money out-of-sample AND did worse than buy-and-hold there, or
    its drawdown blew up (more than double the in-sample drawdown,
    and at least 10 points worse). Losing a little while
    buy-and-hold cratered is NOT overfitting — e.g. -5.6%
    out-of-sample against buy-and-hold -36% is a
    capital-preservation strategy doing exactly its job. Merely
    trailing a rising buy-and-hold is not flagged either."""
    if in_sample['return_pct'] <= 0:
        return None
    reasons = []
    buy_hold = out_of_sample.get('buy_hold_pct', 0.0)
    if out_of_sample['return_pct'] < min(0.0, buy_hold):
        reasons.append('lost money out-of-sample and trailed '
                       'buy-and-hold')
    in_dd = in_sample['max_drawdown_pct']
    if out_of_sample['max_drawdown_pct'] > max(2 * in_dd, in_dd + 10):
        reasons.append('drawdown blew up out-of-sample')
    return ' and '.join(reasons) or None


def _strategy_key(strategy):
    """Canonical identity of a validated strategy, ignoring its name,
    for duplicate detection across rounds."""
    return json.dumps({k: v for k, v in strategy.items()
                       if k != 'name'}, sort_keys=True)


# ---------- parsing AI replies ----------

_SMART_QUOTES = {'“': '"', '”': '"', '„': '"',
                 '‘': "'", '’': "'"}


def _fix_smart_quotes(text):
    for smart, plain in _SMART_QUOTES.items():
        text = text.replace(smart, plain)
    return text


def _strip_comments(text):
    """Remove // and /* */ comments, leaving string contents alone."""
    out = []
    i, quote = 0, None
    while i < len(text):
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == '\\' and i + 1 < len(text):
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
        elif ch in ('"', "'"):
            quote = ch
            out.append(ch)
            i += 1
        elif text.startswith('//', i):
            newline = text.find('\n', i)
            i = len(text) if newline == -1 else newline
        elif text.startswith('/*', i):
            close = text.find('*/', i + 2)
            i = len(text) if close == -1 else close + 2
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _replace_outside_strings(text, replacements):
    """Apply word replacements only outside double-quoted strings, so
    a strategy named 'None Shall Pass' survives literal repair."""
    parts = re.split(r'("(?:\\.|[^"\\])*")', text)
    for i, part in enumerate(parts):
        if part.startswith('"'):
            continue
        for word, replacement in replacements:
            part = re.sub(rf'\b{word}\b', replacement, part)
        parts[i] = part
    return ''.join(parts)


def _repair_json(text):
    """Best-effort cleanup of the malformations models actually emit:
    smart quotes, comments, Python literals, trailing commas."""
    text = _strip_comments(_fix_smart_quotes(text))
    text = _replace_outside_strings(
        text, [('True', 'true'), ('False', 'false'), ('None', 'null')])
    previous = None
    while previous != text:  # nested trailing commas: [1, [2,],]
        previous = text
        text = re.sub(r',(\s*[}\]])', r'\1', text)
    return text


def _jsonable(value):
    """Convert an ast.literal_eval result to plain JSON-able data."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _loads_lenient(candidate):
    """Parse candidate as JSON, repairing common model mistakes.

    Order: strict JSON, repaired JSON, then ast.literal_eval (which
    accepts single-quoted strings and Python literals). Raises
    ValueError with the strict-JSON error if everything fails.
    """
    try:
        return json.loads(candidate)
    except ValueError as e:
        strict_error = str(e)
    try:
        return json.loads(_repair_json(candidate))
    except ValueError:
        pass
    pythonish = _replace_outside_strings(
        _strip_comments(_fix_smart_quotes(candidate)),
        [('true', 'True'), ('false', 'False'), ('null', 'None')])
    try:
        return _jsonable(ast.literal_eval(pythonish))
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        raise ValueError(strict_error) from None


def _balanced_object(text, start):
    """End index (exclusive) of the {...} starting at start, or None
    if it never closes. String contents don't affect brace depth."""
    depth, quote, i = 0, None, start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == '\\':
                i += 1
            elif ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _salvage_objects(text):
    """Last resort: pull out every balanced {...} that parses as a
    strategy-like dict (has 'entry', so nested condition objects from
    a broken strategy aren't mistaken for strategies). Partial
    success beats total failure."""
    starts = [i for i in (text.find('['), text.find('{')) if i != -1]
    i = min(starts) if starts else len(text)
    salvaged = []
    while i < len(text):
        if text[i] != '{':
            i += 1
            continue
        end = _balanced_object(text, i)
        if end is not None:
            try:
                obj = _loads_lenient(text[i:end])
            except ValueError:
                obj = None
            if isinstance(obj, dict) and 'entry' in obj:
                salvaged.append(obj)
                i = end
                continue
        i += 1  # broken or truncated: dig inside for intact objects
    return salvaged


def parse_strategies(text):
    """Extract a JSON array of strategies from an AI reply.

    Tolerant of code fences, prose around the array, trailing commas,
    smart quotes, comments, single-quoted strings, and Python
    literals; if the array as a whole still won't parse, individual
    strategy objects are salvaged from it. Returns a list of raw
    objects (validation happens separately). Raises LabError when
    nothing parseable can be found.
    """
    if not text or not str(text).strip():
        raise LabError("The AI returned an empty reply.")
    cleaned = re.sub(r'```(?:json)?', '', str(text), flags=re.IGNORECASE)
    start, end = cleaned.find('['), cleaned.rfind(']')
    candidate = (cleaned[start:end + 1] if start != -1 and end > start
                 else cleaned)
    parse_error = None
    try:
        parsed = _loads_lenient(candidate)
    except ValueError as e:
        parse_error = e
    else:
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            return [parsed]
    salvaged = _salvage_objects(cleaned)
    if salvaged:
        return salvaged
    if parse_error is not None and start != -1:
        raise LabError(f"The AI reply's JSON did not parse: "
                       f"{parse_error}") from None
    raise LabError("The AI reply contained no JSON array of "
                   "strategies. Try again, or a stronger model.")


# ---------- the lab loop ----------

def _rule_schema(interval='hourly'):
    """Rule-language description for the prompt, in the interval's
    units, with examples that are valid under its window cap."""
    interval = normalize_interval(interval)
    spec = INTERVALS[interval]
    if interval != 'hourly':
        price_example = ('{"indicator": "price", "op": ">", '
                         '"compare_indicator": "sma", '
                         '"compare_window": 50}')
        cross_example = ('{"indicator": "sma", "window": 20, '
                         '"op": "crosses_above", '
                         '"compare_indicator": "sma", '
                         '"compare_window": 50}')
        volume_example = ('{"indicator": "volume_ratio", "window": 20, '
                          '"op": ">", "value": 1.5}')
    else:
        price_example = ('{"indicator": "price", "op": ">", '
                         '"compare_indicator": "sma", '
                         '"compare_window": 168}')
        cross_example = ('{"indicator": "sma", "window": 24, '
                         '"op": "crosses_above", '
                         '"compare_indicator": "sma", '
                         '"compare_window": 168}')
        volume_example = ('{"indicator": "volume_ratio", "window": 24, '
                          '"op": ">", "value": 1.5}')
    return f"""\
Each strategy is a JSON object with these fields:
"name" (short string), "entry" (list of conditions, ALL must be true
to buy), "exit" (list of conditions, ANY true sells; may be []),
"stop_loss_pct", "take_profit_pct", "trailing_stop_pct" (numbers
like 8 for 8%, or null), "position_pct" (10-100, % of cash per entry).
Example: {{"name": "Dip buyer", "entry": [{{"indicator": "rsi", "window": 14, "op": "<", "value": 35}}], "exit": [{{"indicator": "rsi", "window": 14, "op": ">", "value": 65}}], "stop_loss_pct": 8, "take_profit_pct": null, "trailing_stop_pct": null, "position_pct": 75}}
A condition is one of:
  {{"indicator": "rsi", "window": 14, "op": "<", "value": 35}}
  {price_example}
  {cross_example}
  {volume_example}
Indicators: rsi (0-100 vs a number), sma, ema, price, volume_ratio (volume / its window average, vs a number), obv (On-Balance Volume smoothed by an SMA of its window; obv vs obv at two windows only), macd + macd_signal (classic EMA12-EMA26; window is the signal period, 9 classic; macd vs macd_signal at the same window only), bollinger (%B position in +-2 sigma bands, 0=lower 1=upper, vs a number), stochastic (%K 0-100 vs a number), atr (average true range as % of price, vs a number — a volatility filter), vwap (rolling volume-weighted price level), donchian_high/donchian_low (highest high/lowest low of previous window candles — breakouts; price levels), supertrend (ATR trailing line, price level), adx (trend strength 0-100 vs a number; >25 trending — a filter), mfi (volume-weighted RSI 0-100 vs a number). Price levels only compare with price or each other.
Operators: "<", ">", "crosses_above", "crosses_below".
Note: crosses_above/crosses_below fire ONLY on the single candle where the cross happens and suit slow trend entries (one entry per signal). ">" / "<" state entries (e.g. sma 50 ">" sma 200, "already above") can enter any time the state holds, but they re-buy immediately after a stop-loss/trailing-stop exit while it still holds, causing churn (many trades and fees) — prefer crosses for slow trend; if you use a state entry, avoid tight stops or accept many trades. Never AND two crosses_* entry conditions together: both crosses must happen on the exact same candle, so it almost never fires and the strategy never trades — use ONE cross as the trigger plus state (">"/"<") filters instead.
Windows are in {spec['unit']}, {MIN_WINDOW}-{spec['max_window']}. At most 4 entry and 4 exit conditions.
Every strategy needs an exit rule or a stop/take-profit."""


RULE_SCHEMA = _rule_schema('hourly')


def _data_summary(coin, candles, interval='hourly'):
    interval = normalize_interval(interval)
    closes = [c['close'] for c in candles]
    change = (closes[-1] / closes[0] - 1) * 100
    returns = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
    mean = sum(returns) / len(returns) if returns else 0.0
    variance = (sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
                if len(returns) > 1 else 0.0)
    vol = math.sqrt(variance) * 100
    spec = INTERVALS[interval]
    minutes = spec['kraken_minutes'] * len(candles)
    if minutes < 60 * 48:
        span = f"~{minutes / 60:.1f} hours"
    elif minutes < 60 * 24 * 60:
        span = f"~{minutes / (60 * 24):.1f} days"
    else:
        span = f"~{minutes / (60 * 24 * 365):.1f} years"
    label = interval if interval in ('hourly', 'daily') \
        else spec['label']
    return (f"{coin}, {len(candles)} {label} candles "
            f"({span}) of development data. "
            f"Price {closes[0]:g} -> {closes[-1]:g} ({change:+.1f}%). "
            f"Per-candle volatility ~{vol:.2f}%. "
            f"Buy-and-hold over this period returns about {change:+.1f}% "
            f"before fees. Fees are 0.26% per trade.")


def _round_prompt(goal, coin, dev_candles, history, proposals,
                  interval='hourly'):
    lines = [
        f"Goal: {goal}",
        f"Market data: {_data_summary(coin, dev_candles, interval)}",
        "",
        _rule_schema(interval),
        "",
    ]
    if history:
        lines.append("Strategies tried so far and their backtest "
                     "results on the development data "
                     "(return %, max drawdown %, trades):")
        for entry in history:
            if entry.get('error'):
                lines.append(f"- INVALID {entry['name']}: {entry['error']}")
            else:
                r = entry['in_sample']
                lines.append(
                    f"- {entry['name']}: {r['return_pct']:+.2f}% return, "
                    f"{r['max_drawdown_pct']:.1f}% max drawdown, "
                    f"{r['trade_count']} trades. "
                    f"Rules: {json.dumps(entry['strategy'])}")
        lines.append("")
        lines.append("Propose improved and DIVERSE strategies: fix what "
                     "failed, vary indicators/windows/exits, do not "
                     "repeat a previous strategy unchanged.")
    else:
        lines.append("Propose diverse first strategies: mix trend "
                     "following, mean reversion, and volume-confirmed "
                     "entries.")
    lines.append(f"Reply with ONLY the JSON array of exactly "
                 f"{proposals} strategy objects. No markdown fences, "
                 f"no comments, no trailing commas, double quotes "
                 f"only, no prose before or after.")
    return '\n'.join(lines)


def _topup_prompt(goal, coin, dev_candles, history, remainder,
                  interval='hourly'):
    """Ask for the rest of a round's proposals when the model
    returned fewer than asked (Llama often returns 1-2 of 6).
    The history section lists every strategy already proposed this
    run — names, rules, and results — so the top-up can be told
    to differ from all of them."""
    return (
        f"Top-up request: your previous reply contained fewer "
        f"strategies than asked. Propose exactly {remainder} NEW "
        f"strategies, each different from every strategy already "
        f"proposed this run (listed below with names and rules) — "
        f"do not repeat or lightly rename any of them.\n\n"
        + _round_prompt(goal, coin, dev_candles, history, remainder,
                        interval)
        + "\nEvery strategy in this reply must be different from "
          "the ones listed above.")


def _rejection_category(error):
    """Coarse bucket for a rejection reason, for the per-round
    summary line ("2 duplicate, 1 window out of range"). The full
    reason is still recorded and fed back to the AI."""
    text = str(error).lower()
    if 'duplicate' in text:
        return 'duplicate'
    if 'unknown indicator' in text or 'unknown compare_indicator' in text:
        return 'unknown indicator'
    if 'unknown operator' in text:
        return 'unknown operator'
    if 'window must be between' in text:
        return 'window out of range'
    if 'window must be a whole number' in text:
        return 'bad window'
    if 'position_pct' in text:
        return 'bad position size'
    if 'no way out' in text:
        return 'no exit'
    if 'entry' in text and ('non-empty' in text or 'at most 4' in text):
        return 'bad entry list'
    if "'exit' must be" in text:
        return 'bad exit list'
    if 'rsi value' in text or 'volume_ratio value' in text:
        return 'value out of range'
    if 'stop_loss_pct' in text or 'take_profit_pct' in text \
            or 'trailing_stop_pct' in text:
        return 'bad stop/take-profit'
    if 'exactly one of' in text or 'mixes scales' in text:
        return 'bad comparison'
    if 'must be an object' in text or 'must be a number' in text:
        return 'malformed strategy'
    if 'did not parse' in text or 'no json' in text \
            or 'empty' in text:
        return 'unparseable reply'
    return 'invalid rules'


def _round_summary_line(round_no, accepted, rejected_errors,
                        received, asked):
    """One-line diagnostics for a round: how many proposals the
    model actually returned, how many were accepted, and why the
    rest were rejected (coarse counts)."""
    parts = []
    if received < asked:
        parts.append(f"model returned {received} of {asked} asked")
    elif received > asked:
        parts.append(f"model returned {received}, using first {asked}")
    counts = {}
    for error in rejected_errors:
        category = _rejection_category(error)
        counts[category] = counts.get(category, 0) + 1
    rejected = len(rejected_errors)
    summary = f"Round {round_no}: {accepted} accepted, {rejected} rejected"
    if counts:
        detail = ', '.join(f"{n} {category}" for category, n in
                           sorted(counts.items(),
                                  key=lambda kv: (-kv[1], kv[0])))
        summary += f" ({detail})"
    if parts:
        summary += f" — {'; '.join(parts)}"
    return summary + '.'


def _candle_date_range(candles):
    """'2024-01-01 to 2025-12-20' from candle timestamps, or None.
    Candles from fetch_candles carry 'time' (unix seconds); test
    candles may not."""
    times = [c.get('time') for c in (candles[:1] + candles[-1:])
             if isinstance(c, dict) and c.get('time')]
    if len(times) < 2:
        return None
    try:
        first = datetime.datetime.fromtimestamp(
            times[0], datetime.timezone.utc).date()
        last = datetime.datetime.fromtimestamp(
            times[-1], datetime.timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        return None
    return f"{first.isoformat()} to {last.isoformat()}"


# ---------- multi-coin validation ----------

MULTI_COIN_CAP = 5


def default_validate_coins(coin, cap=MULTI_COIN_CAP):
    """Liquid majors to cross-check a strategy on: the first `cap`
    DEFAULT_COINS other than the coin the lab ran on (BTC origin ->
    ETH, SOL, ADA, XRP, DOGE)."""
    origin = str(coin).upper()
    return [symbol for symbol in DEFAULT_COINS
            if symbol != origin][:cap]


def _resolve_validate_coins(validate_coins, coin):
    """Normalize run_lab's validate_coins argument to a coin list.

    None/False -> [] (off; the GUI and CLI opt in explicitly, so
    existing callers never fetch extra coins by surprise).
    True -> the default majors. A list/tuple -> those coins,
    upper-cased, origin removed, duplicates dropped, capped."""
    if not validate_coins:
        return []
    if validate_coins is True:
        return default_validate_coins(coin)
    origin = str(coin).upper()
    resolved = []
    for symbol in validate_coins:
        symbol = str(symbol).upper()
        if symbol != origin and symbol not in resolved:
            resolved.append(symbol)
    return resolved[:MULTI_COIN_CAP]


def multi_coin_summary(results):
    """Aggregate per-coin held-out results into a summary dict.

    results: [{'coin', 'return_pct', 'buy_hold_pct', 'trade_count'},
    ...]. Returns None for an empty list. Median/worst/beat/
    positive are computed over coins the strategy actually traded
    on only: a never-traded coin sits at 0.00%, which would
    otherwise flatter the median and count as "beat buy-and-hold"
    in any downtrend. 'total' is coins checked, 'traded' how many
    it traded on; median/worst are None when it traded nowhere.
    A result without 'trade_count' counts as traded (older saved
    summaries predate the field)."""
    if not results:
        return None
    traded = [r for r in results if r.get('trade_count', 1)]
    summary = {
        'coins': [r['coin'] for r in results],
        'median_return_pct': None,
        'worst_coin': None,
        'worst_return_pct': None,
        'beat_buy_hold': 0,
        'positive': 0,
        'traded': len(traded),
        'total': len(results),
    }
    if traded:
        worst = min(traded, key=lambda r: r['return_pct'])
        summary.update({
            'median_return_pct': statistics.median(
                [r['return_pct'] for r in traded]),
            'worst_coin': worst['coin'],
            'worst_return_pct': worst['return_pct'],
            'beat_buy_hold': sum(
                1 for r in traded
                if r['return_pct'] > r['buy_hold_pct']),
            'positive': sum(1 for r in traded
                            if r['return_pct'] > 0),
        })
    return summary


def format_multi_summary_short(multi):
    """One-line multi-coin summary for saved-strategy listings.

    Handles summaries saved before traded-only medians (no
    'traded' key: every checked coin counted) and strategies that
    never traded on any checked coin (median is None)."""
    if not multi:
        return None
    total = multi.get('total', 0)
    traded = multi.get('traded', total)
    if multi.get('median_return_pct') is None:
        return (f"multi-coin never traded "
                f"(traded {traded}/{total})")
    text = (f"multi-coin median "
            f"{multi['median_return_pct']:+.1f}%, beat B&H "
            f"{multi['beat_buy_hold']}/{traded}")
    if traded != total:
        text += f", traded {traded}/{total}"
    return text


def format_multi_coin(multi):
    """Leaderboard lines for one strategy's multi-coin check:
    a compact summary plus one indented detail line per coin."""
    if not multi:
        return []
    summary = multi.get('summary')
    if not summary:
        skipped = ', '.join(s['coin'] for s in multi.get('skipped', []))
        return [f"    multi-coin: no other coin could be checked"
                + (f" (skipped {skipped})" if skipped else '')]
    coins = '/'.join(summary['coins'])
    traded = summary.get('traded', summary['total'])
    if summary['median_return_pct'] is None:
        lines = [f"    multi-coin ({coins}): never traded on any "
                 f"checked coin (traded {traded}/"
                 f"{summary['total']})"]
    else:
        lines = [f"    multi-coin ({coins}): "
                 f"median {summary['median_return_pct']:+.1f}%, "
                 f"worst {summary['worst_coin']} "
                 f"{summary['worst_return_pct']:+.1f}%, "
                 f"beat B&H {summary['beat_buy_hold']}/{traded}, "
                 f"positive {summary['positive']}/{traded}, "
                 f"traded {traded}/{summary['total']}"]
    for r in multi['results']:
        lines.append(f"      {r['coin']} {r['return_pct']:+.2f}% "
                     f"(B&H {r['buy_hold_pct']:+.2f}%, "
                     f"drawdown {r['max_drawdown_pct']:.1f}%, "
                     f"{r['trade_count']} trades)")
    for s in multi.get('skipped', []):
        lines.append(f"      {s['coin']} skipped — {s['error']}")
    return lines


def _run_multi_coin(entries, coins, interval, report, fetch_fn,
                    coin_map):
    """Backtest each validated entry on other coins' held-out data.

    Each coin is fetched once (same interval); its last 30% is the
    test period and the first 70% only seeds indicators, starting
    flat — the same protocol as the origin coin's held-out check.
    A coin that fails to fetch (or has too little data) is skipped
    with a note, never fatal. Results land on entry['multi_coin'].
    Report-only: ranking/score are untouched."""
    if not entries or not coins:
        return
    report(f"Multi-coin check: validating the top {len(entries)} "
           f"strategies on {', '.join(coins)} "
           f"(same held-out protocol)...")
    minutes = INTERVALS[interval]['kraken_minutes']
    splits = {}
    skipped = []
    for symbol in coins:
        try:
            if fetch_fn is not None:
                other = fetch_fn(symbol, minutes)
            else:
                other = fetch_candles(symbol, interval=minutes,
                                      coin_map=coin_map)
            if len(other) < 100:
                raise ValueError(
                    f"only {len(other)} {interval} candles")
        except Exception as e:  # one bad coin must not kill the run
            skipped.append({'coin': symbol, 'error': str(e)})
            report(f"  {symbol}: skipped — {e}")
        else:
            split_at = int(len(other) * 0.7)
            splits[symbol] = (other[:split_at], other[split_at:])
    for entry in entries:
        results = []
        for symbol in coins:
            if symbol not in splits:
                continue
            dev, held_out = splits[symbol]
            r = backtest_strategy(held_out, entry['strategy'],
                                  warmup_candles=dev,
                                  interval=interval)
            results.append({
                'coin': symbol,
                'return_pct': r['return_pct'],
                'buy_hold_pct': r['buy_hold_pct'],
                'max_drawdown_pct': r['max_drawdown_pct'],
                'trade_count': r['trade_count'],
            })
        entry['multi_coin'] = {
            'results': results,
            'skipped': list(skipped),
            'summary': multi_coin_summary(results),
        }
        for line in format_multi_coin(entry['multi_coin'])[:1]:
            report(f"  {entry['name']}: {line.strip()}")


# Proposal top-up: models (Llama via Cloudflare especially) often
# return 1-2 strategies when asked for 6, with none rejected — the
# reply is just short. A round may make up to TOPUP_CALLS extra
# calls asking for the remainder, and MAX_CALLS_PER_ROUND caps the
# total chat calls in a round (initial + parse retries + top-ups)
# so the two retry mechanisms can't multiply into a neuron bonfire.
TOPUP_CALLS = 2
MAX_CALLS_PER_ROUND = 5


def run_lab(goal, coin, candles, backend='ollama', rounds=3,
            proposals_per_round=6, chat_fn=None, progress=None,
            interval='hourly', validate_coins=None, fetch_fn=None,
            coin_map=None, cancel_check=None):
    """Run the propose -> backtest -> feedback loop.

    candles: full candle list at the chosen interval ('hourly'
    ~30 days or 'daily' ~2 years from Kraken); first 70% is
    development data, last 30% is held out for validation.
    chat_fn(backend, messages) returns AI text (defaults to
    chat()). progress(line) receives human-readable updates,
    including a per-round accepted/rejected summary with coarse
    rejection reasons. A round that receives fewer proposals than
    asked tops up with up to TOPUP_CALLS extra calls for the
    remainder (total calls per round capped at
    MAX_CALLS_PER_ROUND, parse retries included). Returns a dict
    with the leaderboard (best
    first; the top 5 strategies that actually traded carry
    out-of-sample results + overfit flag), per-round records, and
    split info including the in-sample buy-and-hold return.

    validate_coins: multi-coin generalization check on the
    validated strategies. None/False (default) is off — the GUI
    and CLI opt in — True uses the default majors (see
    default_validate_coins), or pass an explicit coin list.
    Each other coin is fetched at the same interval and tested on
    its own held-out last 30% (dev slice seeds indicators).
    fetch_fn(coin, kraken_minutes) may override candle fetching
    (tests); coin_map is passed to fetch_candles otherwise.
    Multi-coin results are report-only; ranking is unchanged.
    """
    interval = normalize_interval(interval)
    if len(candles) < 100:
        raise LabError(f"Need at least 100 {interval} candles for "
                       f"the lab, got {len(candles)}.")
    rounds = max(1, min(5, int(rounds)))
    proposals_per_round = max(1, min(8, int(proposals_per_round)))
    if chat_fn is None:
        backend_config(backend)  # fail fast on a missing API key
        chat_fn = chat
    split_at = int(len(candles) * 0.7)
    dev, held_out = candles[:split_at], candles[split_at:]
    # Buy-and-hold on the development data, fees both ways — the
    # yardstick the leaderboard header shows for goal assessment.
    in_sample_bh = ((1 - FEE_RATE) ** 2
                    * dev[-1]['close'] / dev[0]['close'] - 1) * 100
    split = {'dev_candles': len(dev),
             'held_out_candles': len(held_out),
             'interval': interval,
             'date_range': _candle_date_range(candles),
             'in_sample_buy_hold_pct': in_sample_bh}

    def report(line):
        if progress:
            progress(line)

    report(f"Strategy Lab: {coin} ({interval}), goal: {goal}")
    date_range = split['date_range']
    range_text = f" Covering {date_range}." if date_range else ''
    report(f"Development data: {len(dev)} {interval} candles; "
           f"held-out validation: {len(held_out)} candles the AI "
           f"never sees.{range_text}")
    history = []       # every proposal, valid or not, in order
    seen_keys = set()  # canonical keys of strategies already tried
    round_records = []
    for round_no in range(1, rounds + 1):
        if cancel_check and cancel_check():
            progress('Lab cancelled.')
            break
        report(f"Round {round_no}/{rounds}: asking "
               f"{BACKEND_LABELS.get(str(backend).lower(), backend)} "
               f"for {proposals_per_round} strategies...")
        system_message = {
            'role': 'system',
            'content': 'You are a quantitative trading strategy '
                       'designer. You propose rule-based strategies '
                       'as JSON only. The app backtests them; be '
                       'diverse and learn from results.'}
        calls_used = 0  # every chat call this round, retries incl.

        def fetch_batch(prompt, asked, allow_empty=False):
            """One proposal batch: a call plus up to two corrective
            re-asks if the reply won't parse (models usually fix
            formatting when told exactly what broke), all within
            the round's MAX_CALLS_PER_ROUND budget. Returns
            (raw_strategies, parse_error); raw is None when nothing
            parseable arrived, [] only for an empty top-up reply.
            Backend errors still propagate."""
            nonlocal calls_used
            messages = [system_message,
                        {'role': 'user', 'content': prompt}]
            parse_error = None
            for attempt in range(3):
                if calls_used >= MAX_CALLS_PER_ROUND:
                    break
                calls_used += 1
                text = chat_fn(backend, messages)
                try:
                    parsed = parse_strategies(text)
                except LabError as e:
                    parse_error = str(e)
                else:
                    if parsed or allow_empty:
                        return parsed, None
                    parse_error = ("The AI returned an empty "
                                   "strategy list.")
                if attempt < 2 and calls_used < MAX_CALLS_PER_ROUND:
                    report(f"  The reply didn't parse "
                           f"({parse_error}) — asking again "
                           f"(retry {attempt + 1} of 2)...")
                    messages = messages + [
                        {'role': 'assistant',
                         'content': str(text or '')[:4000]},
                        {'role': 'user',
                         'content': f"That reply could not be "
                                    f"parsed: {parse_error} Reply "
                                    f"with ONLY a JSON array of "
                                    f"exactly {asked} strategy "
                                    f"objects. No markdown fences, "
                                    f"no comments, no trailing "
                                    f"commas, double quotes only, "
                                    f"no prose before or after."},
                    ]
            return None, parse_error

        round_entries = []
        received = 0  # raw proposals across all calls this round

        def process_batch(raw_strategies):
            """Validate/backtest up to the round's remaining slots;
            returns how many proposals were taken (accepted +
            rejected). Dedupe spans rounds and top-ups alike."""
            taken = 0
            for raw in raw_strategies:
                if len(round_entries) >= proposals_per_round:
                    break
                taken += 1
                name = (str(raw.get('name') or 'Unnamed')[:60]
                        if isinstance(raw, dict) else 'Unnamed')
                try:
                    strategy = validate_strategy(raw, interval)
                    key = _strategy_key(strategy)
                    if key in seen_keys:
                        raise ValueError(
                            'duplicate of a strategy already tried '
                            '(same rules, name ignored) — propose '
                            'something different')
                    seen_keys.add(key)
                except ValueError as e:
                    entry = {'name': name, 'strategy': None,
                             'error': str(e), 'round': round_no}
                    report(f"  ✗ {name}: invalid — {e}")
                else:
                    result = backtest_strategy(dev, strategy,
                                               interval=interval)
                    entry = {'name': strategy['name'],
                             'strategy': strategy,
                             'interval': interval,
                             'description': describe_strategy(
                                 strategy, interval),
                             'in_sample': result,
                             'score': score_result(result),
                             'round': round_no, 'error': None}
                    report(f"  • {strategy['name']}: "
                           f"{result['return_pct']:+.2f}% in-sample, "
                           f"{result['max_drawdown_pct']:.1f}% max "
                           f"drawdown, {result['trade_count']} "
                           f"trades")
                history.append(entry)
                round_entries.append(entry)
            return taken

        raw_strategies, parse_error = fetch_batch(
            _round_prompt(goal, coin, dev, history,
                          proposals_per_round, interval),
            proposals_per_round)
        if raw_strategies is None:
            # Record and move on: later rounds (and whatever is
            # already on the leaderboard) still count.
            entry = {'name': f'Round {round_no} reply',
                     'strategy': None,
                     'error': f"AI reply did not parse after "
                              f"{calls_used} attempt(s): "
                              f"{parse_error}",
                     'round': round_no}
            report(f"  ✗ Round {round_no}: reply never parsed — "
                   f"moving on.")
            summary = _round_summary_line(
                round_no, 0, [entry['error']], 0,
                proposals_per_round)
            report('  ' + summary)
            history.append(entry)
            round_records.append({'round': round_no,
                                  'entries': [entry],
                                  'accepted': 0, 'rejected': 1,
                                  'received': 0,
                                  'asked': proposals_per_round,
                                  'calls': calls_used, 'topups': 0,
                                  'summary': summary,
                                  'error': entry['error']})
            continue
        received += len(raw_strategies)
        process_batch(raw_strategies)
        # Top-up: a short reply (accepted + rejected below the
        # ask) earns up to TOPUP_CALLS extra calls for the
        # remainder. Stop when the round is full, a top-up brings
        # no new parseable proposals, or the call budget runs out.
        topups = 0
        while (len(round_entries) < proposals_per_round
               and topups < TOPUP_CALLS
               and calls_used < MAX_CALLS_PER_ROUND):
            remainder = proposals_per_round - len(round_entries)
            topups += 1
            report(f"  Round {round_no}: model returned "
                   f"{len(round_entries)} of {proposals_per_round}; "
                   f"topping up (call {calls_used + 1})...")
            raw_topup, topup_error = fetch_batch(
                _topup_prompt(goal, coin, dev, history, remainder,
                              interval),
                remainder, allow_empty=True)
            if not raw_topup:
                # Empty list or never parsed: nothing new arrived,
                # so further top-ups would just burn allowance.
                report(f"  Top-up brought no new proposals"
                       + (f" ({topup_error})" if topup_error
                          else '')
                       + " — moving on.")
                break
            received += len(raw_topup)
            process_batch(raw_topup)
        accepted = sum(1 for e in round_entries if not e.get('error'))
        rejected_errors = [e['error'] for e in round_entries
                           if e.get('error')]
        summary = _round_summary_line(round_no, accepted,
                                      rejected_errors, received,
                                      proposals_per_round)
        report('  ' + summary)
        round_records.append({'round': round_no,
                              'entries': round_entries,
                              'accepted': accepted,
                              'rejected': len(rejected_errors),
                              'received': received,
                              'asked': proposals_per_round,
                              'calls': calls_used,
                              'topups': topups,
                              'summary': summary})

    leaderboard = sorted((e for e in history if not e.get('error')),
                         key=lambda e: e['score'], reverse=True)
    if not leaderboard:
        # Finish gracefully with the recorded errors rather than
        # throwing away the whole run.
        report("No valid strategies this run — see the errors above. "
               "Try again or switch backend/model.")
        return {
            'goal': goal, 'coin': coin, 'backend': backend,
            'interval': interval,
            'validate_coins': _resolve_validate_coins(
                validate_coins, coin),
            'leaderboard': [],
            'rounds': round_records,
            'invalid': [e for e in history if e.get('error')],
            'split': split,
        }
    # Validate the top 5 that actually traded; 0-trade strategies
    # stay listed (sorted last) but don't waste validation slots.
    to_validate = [e for e in leaderboard
                   if e['in_sample']['trade_count'] > 0][:5]
    if to_validate:
        report(f"Validating the top {len(to_validate)} traded "
               f"strategies on held-out data...")
    else:
        report("No strategy traded in-sample — nothing to validate "
               "on held-out data.")
    for entry in to_validate:
        # Dev candles seed the indicators only; trades/equity count
        # from the first held-out candle. Without this a long window
        # (168+ hourly, 200 daily) is blind for most of the ~217
        # held-out candles.
        oos = backtest_strategy(held_out, entry['strategy'],
                                warmup_candles=dev, interval=interval)
        entry['out_of_sample'] = oos
        entry['luck'] = luck_check(
            oos, held_out, entry['strategy'].get('position_pct'))
        entry['overfit_reason'] = overfit_reason(entry['in_sample'],
                                                 oos)
        entry['overfit'] = entry['overfit_reason'] is not None
        flag = '  ⚠ OVERFIT?' if entry['overfit'] else ''
        report(f"  {entry['name']}: {oos['return_pct']:+.2f}% "
               f"out-of-sample (buy & hold {oos['buy_hold_pct']:+.2f}%)"
               f"{flag}")
    other_coins = _resolve_validate_coins(validate_coins, coin)
    _run_multi_coin(to_validate, other_coins, interval, report,
                    fetch_fn, coin_map)
    return {
        'goal': goal, 'coin': coin, 'backend': backend,
        'interval': interval,
        'validate_coins': other_coins,
        'leaderboard': leaderboard,
        'rounds': round_records,
        'invalid': [e for e in history if e.get('error')],
        'split': split,
    }


def luck_check(result, candles, position_pct, sims=1000, seed=42):
    """Random-entry luck baseline for a backtest result.

    Simulates `sims` twins with the same round trips, holding
    durations, position size, and 0.26% fees, but random entry
    candles in the same window. Returns {'percentile': share of
    twins the real return beat, 'median_pct': luck median,
    'round_trips': n} or None when there are no closed round
    trips to compare. Seeded, so the number is stable."""
    pairs, buy = [], None
    for trade in result.get('trades') or []:
        if trade['action'] == 'buy':
            buy = trade['index']
        elif buy is not None:
            pairs.append(trade['index'] - buy)
            buy = None
    closes = [c['close'] for c in candles]
    if not pairs or len(closes) < 3:
        return None
    rng = random.Random(seed)
    frac = max(0.0, min(1.0, (position_pct or 100) / 100))
    sim_returns = []
    for _ in range(sims):
        cash = 1.0
        for duration in pairs:
            duration = max(0, min(duration, len(closes) - 1))
            start = rng.randrange(0, len(closes) - duration)
            spend = cash * frac
            cash -= spend
            cash += (spend * (1 - 0.0026)
                     * (closes[start + duration] / closes[start])
                     * (1 - 0.0026))
        sim_returns.append((cash - 1) * 100)
    real = result['return_pct']
    return {
        'percentile': (sum(1 for r in sim_returns if r < real)
                       / len(sim_returns) * 100),
        'median_pct': statistics.median(sim_returns),
        'round_trips': len(pairs),
        'sims': sims,
    }


def format_luck_check(luck):
    if not luck:
        return []
    return [f"    Luck check: beats {luck['percentile']:.0f}% of "
            f"{luck['sims']:,} random-entry twins (same "
            f"{luck['round_trips']} round trip(s), durations, "
            f"fees; luck median {luck['median_pct']:+.2f}%)"]


def format_lab_result(result):
    """Leaderboard lines for CLI and GUI."""
    bh = result['split'].get('in_sample_buy_hold_pct')
    bh_text = (f" In-sample buy & hold: {bh:+.2f}%."
               if bh is not None else '')
    interval = normalize_interval(
        result.get('interval')
        or result['split'].get('interval') or 'hourly')
    date_range = result['split'].get('date_range')
    range_text = f" Covering {date_range}." if date_range else ''
    lines = [f"Strategy Lab — {result['coin']} ({interval}) — "
             f"goal: {result['goal']}",
             f"Developed on {result['split']['dev_candles']} {interval} "
             f"candles, validated on {result['split']['held_out_candles']} "
             f"held-out candles.{range_text} Ranked by return minus "
             f"half the max drawdown; fees included.{bh_text} "
             f"Strategies that never traded rank last and are not "
             f"validated."
             + (" Multi-coin lines are a generalization check on "
                "other coins' held-out data (report only; ranking "
                "unchanged)." if result.get('validate_coins')
                else '')]
    if not result['leaderboard']:
        lines.append("No valid strategies were produced — the AI's "
                     "replies never parsed or never validated. Try "
                     "again, or switch backend/model.")
    for rank, entry in enumerate(result['leaderboard'], 1):
        r = entry['in_sample']
        line = (f"{rank:2}. {entry['name']}  "
                f"in-sample {r['return_pct']:+.2f}%  "
                f"drawdown {r['max_drawdown_pct']:.1f}%  "
                f"Sharpe {r['sharpe']:.2f}  {r['trade_count']} trades")
        if not r['trade_count']:
            line += "  (never traded)"
        oos = entry.get('out_of_sample')
        if oos:
            line += (f"  |  out-of-sample {oos['return_pct']:+.2f}% "
                     f"(buy & hold {oos['buy_hold_pct']:+.2f}%)")
            if entry.get('overfit'):
                reason = entry.get('overfit_reason') \
                    or 'only worked in-sample'
                line += (f"  ⚠ OVERFIT? positive in-sample but "
                         f"{reason}")
        lines.append(line)
        lines.append(f"    {entry['description']}")
        lines.extend(format_luck_check(entry.get('luck')))
        lines.extend(format_multi_coin(entry.get('multi_coin')))
    if result['invalid']:
        lines.append(f"({len(result['invalid'])} invalid proposal(s) "
                     f"were rejected and fed back to the AI.)")
    lines.append("Past backtest performance does not predict future "
                 "results — especially the in-sample column.")
    return lines


# ---------- saved strategies (definitions in strategies.json) ----------

def leaderboard_entry(result, rank):
    """The leaderboard entry at 1-based rank, ready to save.

    Returns a copy stamped with the run's coin/interval (the GUI
    and CLI save through here, so any rank can be kept — the best
    generalizer is not always #1). Raises ValueError with a
    user-facing message for a rank off the board."""
    leaderboard = (result or {}).get('leaderboard') or []
    if not isinstance(rank, int) or not 1 <= rank <= len(leaderboard):
        raise ValueError(
            f"No strategy #{rank} — the leaderboard has "
            f"{len(leaderboard)} "
            f"{'strategy' if len(leaderboard) == 1 else 'strategies'}.")
    entry = dict(leaderboard[rank - 1])
    entry['coin'] = result.get('coin')
    entry['interval'] = result.get('interval', 'hourly')
    return entry


def _saved_list(saved):
    """The mutable records list behind `saved`.

    New code passes the list loaded from strategies.json
    (paper_trade.load_strategies); a portfolio dict is still
    accepted for old callers, using its legacy 'strategies' list."""
    if isinstance(saved, dict):
        return saved.setdefault('strategies', [])
    return saved


def build_manual_strategy(name, entry_rows, exit_rows,
                          position_pct=50, stop_loss_pct=None,
                          take_profit_pct=None,
                          trailing_stop_pct=None,
                          interval='hourly'):
    """Build+validate a strategy from GUI form rows.

    Each row is a dict of strings/numbers: indicator, window, op,
    compare ('number' or an indicator name), value (number text or
    the other indicator's window). Blank optional stops = off.
    Raises ValueError with a user-facing message."""
    def num(text, label):
        try:
            value = float(str(text).strip())
        except (TypeError, ValueError):
            raise ValueError(
                f'{label} must be a number (got {text!r}).') from None
        return int(value) if value == int(value) else value

    def condition(row, where):
        indicator = str(row.get('indicator') or '').strip()
        op = str(row.get('op') or '').strip()
        compare = str(row.get('compare') or 'number').strip()
        cond = {'indicator': indicator, 'op': op}
        if indicator in WINDOWED:
            cond['window'] = num(row.get('window'),
                                 f'{where} {indicator} window')
        if compare == 'number':
            cond['value'] = num(row.get('value'),
                                f'{where} comparison value')
        else:
            cond['compare_indicator'] = compare
            if compare in WINDOWED:
                cond['compare_window'] = num(
                    row.get('value'),
                    f'{where} {compare} window')
        return cond

    def optional_pct(text, label):
        if text is None or str(text).strip() == '':
            return None
        return num(text, label)

    strategy = {
        'name': str(name or '').strip(),
        'entry': [condition(r, 'Entry') for r in entry_rows],
        'exit': [condition(r, 'Exit') for r in exit_rows],
        'position_pct': num(position_pct, 'Position %'),
        'stop_loss_pct': optional_pct(stop_loss_pct, 'Stop-loss %'),
        'take_profit_pct': optional_pct(take_profit_pct,
                                        'Take-profit %'),
        'trailing_stop_pct': optional_pct(trailing_stop_pct,
                                          'Trailing stop %'),
    }
    return validate_strategy(strategy, interval)


def save_strategy(saved, entry):
    """Save a leaderboard entry (or bare strategy) into the saved list.

    entry: a run_lab leaderboard entry or a strategy dict. Replaces a
    saved strategy with the same name. Returns the saved record.
    The caller persists the list (paper_trade.save_strategies)."""
    strategies = _saved_list(saved)
    if isinstance(entry, dict) and 'strategy' in entry:
        interval = normalize_interval(entry.get('interval')
                                      or 'hourly')
        strategy = validate_strategy(entry['strategy'], interval)
        record = {'name': strategy['name'], 'strategy': strategy,
                  'interval': interval,
                  'description': describe_strategy(strategy, interval),
                  'coin': entry.get('coin'),
                  'in_sample_pct': (entry.get('in_sample') or {})
                  .get('return_pct'),
                  'out_of_sample_pct': (entry.get('out_of_sample') or {})
                  .get('return_pct'),
                  'overfit': bool(entry.get('overfit')),
                  # Multi-coin generalization summary, if the run
                  # checked other coins (JSON-safe plain numbers).
                  'multi_coin': (entry.get('multi_coin') or {})
                  .get('summary')}
    else:
        interval = normalize_interval(
            entry.get('interval') if isinstance(entry, dict)
            else 'hourly')
        strategy = validate_strategy(entry, interval)
        record = {'name': strategy['name'], 'strategy': strategy,
                  'interval': interval,
                  'description': describe_strategy(strategy, interval),
                  'coin': None, 'in_sample_pct': None,
                  'out_of_sample_pct': None, 'overfit': False,
                  'multi_coin': None}
    strategies[:] = [s for s in strategies
                     if s.get('name') != record['name']]
    strategies.append(record)
    return record


def list_strategies(saved):
    return list(_saved_list(saved))


def get_saved_strategy(saved, name_or_index):
    """A saved strategy record by name or 1-based index.

    Raises ValueError with a user-facing message when there is no
    such saved strategy (same wording delete_strategy has always
    used)."""
    strategies = _saved_list(saved)
    if isinstance(name_or_index, int) \
            or str(name_or_index).isdigit():
        index = int(name_or_index) - 1
        if not 0 <= index < len(strategies):
            raise ValueError(f"No saved strategy #{name_or_index}.")
        return strategies[index]
    for record in strategies:
        if record.get('name') == name_or_index:
            return record
    raise ValueError(f"No saved strategy named '{name_or_index}'.")


def delete_strategy(saved, name_or_index, portfolio=None):
    """Delete a saved strategy by name or 1-based index; return it.

    Refused while the strategy holds an open live position (see
    activate_strategy): deleting the rules out from under a position
    would leave coin nobody is watching. Exit the position first
    (`strategies run <number>`), then delete. A flat run's P/L
    record is kept in strategy_runs either way. `portfolio` (for the
    live runs) may be omitted only when `saved` is a portfolio dict.
    The caller persists the list (paper_trade.save_strategies)."""
    record = get_saved_strategy(saved, name_or_index)
    if portfolio is None and isinstance(saved, dict):
        portfolio = saved
    for run in (portfolio or {}).get('strategy_runs') or []:
        if _run_name(run) == record.get('name') \
                and (run.get('position_amount') or 0) > 0:
            raise ValueError(
                f"Cannot delete '{record['name']}': it has an open "
                f"strategy position of "
                f"{_fmt_amount(run['position_amount'])} "
                f"{run.get('coin', '')}. Exit it first with "
                f"'python paper_trade.py strategies run <number> "
                f"{run.get('coin', '')}', then delete.")
    _saved_list(saved).remove(record)
    return record


# ---------- live strategy runs (approval-gated, paper only) ----------
#
# A saved strategy can be *run* against live prices, one check at a
# time: evaluate_strategy looks at the last CLOSED candle and says
# buy / sell / hold; nothing trades until the user approves and
# execute_strategy_signal is called. There is no background watcher
# and no silent auto-trading — the CLI asks every time. Each run
# (strategy name + coin) tracks its own position separately from any
# coin bought by hand, tags its trades in history as
# 'strategy:<name>', and remembers the coin price at activation so
# its P/L can be compared with simply buying and holding the coin
# over the same period. All of this is pure/testable: no network
# here, candles and prices are passed in.

def _run_name(run):
    return run.get('name') or run.get('strategy_name')


def _fmt_amount(amount):
    return f"{amount:.8f}".rstrip('0').rstrip('.') or '0'


def _record_strategy(record):
    """(validated strategy, interval) for a saved record.

    Records saved by save_strategy wrap the rules in 'strategy' with
    the lab interval beside them; a bare strategy dict is accepted
    too. Validation uses the record's own interval, so a daily
    SMA(200) is not judged by hourly window caps."""
    if isinstance(record, dict) and 'strategy' in record:
        interval = normalize_interval(record.get('interval')
                                      or 'hourly')
        return validate_strategy(record['strategy'], interval), interval
    interval = normalize_interval(
        record.get('interval') if isinstance(record, dict)
        else 'hourly')
    return validate_strategy(record, interval), interval


def closed_candles(candles, interval, now=None):
    """Candles whose interval has fully elapsed by `now`.

    now=None treats every candle as closed (tests, and candles
    without timestamps). The still-forming last candle Kraken
    returns is dropped when now is given, so a signal or backtest
    trade never un-fires when that candle finishes differently."""
    minutes = INTERVALS[normalize_interval(interval)]['kraken_minutes']
    candles = list(candles or [])
    if now is None:
        return candles
    return [c for c in candles
            if c.get('time') is None
            or c['time'] + minutes * 60 <= now]


def backtest_saved_strategy(record, candles, coin=None,
                            starting_cash=STARTING_CASH, now=None):
    """Replay a saved strategy over the full candle window.

    Unlike the Lab's 70/30 development/held-out split, this runs
    the rule over every closed candle fetched (~720: about 2 years
    daily, 30 days hourly), starting flat with `starting_cash`.
    That window includes the period the Lab developed the strategy
    on, so the result is a replay, not fresh out-of-sample proof.
    Pure: no network, no portfolio changes. Returns the
    backtest_strategy result plus name/coin/interval/description
    and the candles actually used (for trade dates)."""
    strategy, interval = _record_strategy(record)
    used = closed_candles(candles, interval, now=now)
    if len(used) < 3:
        raise ValueError(
            f"Not enough closed {interval} candles to backtest "
            f"'{strategy['name']}' (got {len(used)}).")
    result = backtest_strategy(used, strategy,
                               starting_cash=starting_cash,
                               interval=interval)
    result['luck'] = luck_check(result, used,
                                strategy.get('position_pct'))
    result.update({
        'name': strategy['name'],
        'coin': (str(coin).upper() if coin
                 else (record.get('coin') if isinstance(record, dict)
                       else None)),
        'interval': interval,
        'description': describe_strategy(strategy, interval),
        'used_candles': used,
        'dropped_forming': len(used) < len(list(candles or [])),
    })
    return result


def format_saved_backtest(result):
    """Plain-text readout of backtest_saved_strategy, shared by the
    CLI and both GUIs so every surface shows identical numbers."""
    coin = result.get('coin') or '?'
    interval = result.get('interval') or 'hourly'
    used = result.get('used_candles') or []
    lines = [f"Backtest '{result['name']}' on {coin} "
             f"({interval} candles)",
             f"  {result['description']}"]
    date_range = _candle_date_range(used)
    window = f"{len(used)} {interval} candles"
    if date_range:
        window += f", {date_range}"
    lines.append(f"  Window: {window} (full window, no 70/30 split"
                 + (", still-forming candle excluded"
                    if result.get('dropped_forming') else "")
                 + ")")
    end_state = ('still holding at the end'
                 if result.get('still_holding')
                 else 'flat at the end')
    lines.append(
        f"  Strategy: ${result['starting_cash']:,.2f} -> "
        f"${result['final_value']:,.2f} "
        f"({result['return_pct']:+.2f}%, {end_state})")
    diff = result['return_pct'] - result['buy_hold_pct']
    verdict = ('beat' if diff > 0 else
               'trailed' if diff < 0 else 'matched')
    lines.append(
        f"  Buy-and-hold: ${result['buy_hold_value']:,.2f} "
        f"({result['buy_hold_pct']:+.2f}%) — strategy {verdict} it "
        f"by {abs(diff):.2f} points")
    buys = sum(1 for t in result['trades'] if t['action'] == 'buy')
    sells = result['trade_count'] - buys
    lines.append(
        f"  Max drawdown {result['max_drawdown_pct']:.1f}% · "
        f"Sharpe {result['sharpe']:.2f} · "
        f"{result['trade_count']} trades ({buys} buys, {sells} sells)")
    if result['trades']:
        lines.append('  Trades:')
        for trade in result['trades']:
            when = f"candle {trade['index'] + 1}"
            stamp = None
            if 0 <= trade['index'] < len(used):
                stamp = used[trade['index']].get('time')
            if stamp:
                moment = datetime.datetime.fromtimestamp(stamp)
                when = moment.strftime(
                    '%Y-%m-%d' if interval == 'daily'
                    else '%Y-%m-%d %H:%M')
            lines.append(
                f"    {when}  {trade['action'].upper():4s} at "
                f"{format_price(trade['price'])} "
                f"({trade.get('reason') or 'rule'})")
    else:
        lines.append('  No trades — the entry rule never fired '
                     'in this window, so the cash sat still.')
    for line in format_luck_check(result.get('luck')):
        lines.append('  ' + line.strip())
    lines.append(
        '  Note: this replay includes the period the Lab '
        'developed the strategy on; it is not fresh '
        'out-of-sample evidence.')
    return lines


def strategy_to_python(record, coin_map=None):
    """Standalone Python script for a saved strategy.

    Needs only `requests`: embeds the strategy dict plus this
    app's indicator/backtest engine copied verbatim via inspect
    (so numbers match the app), fetches Kraken candles, prints
    the backtest and current signal. It never trades."""
    import paper_trade
    strategy, interval = _record_strategy(record)
    coin = (record.get('coin') or 'BTC').upper()
    pair, key = (coin_map or DEFAULT_COINS).get(
        coin, (coin + 'USD', coin + 'USD'))
    minutes = INTERVALS[interval]['kraken_minutes']
    engine = "\n\n\n".join(
        inspect.getsource(fn) for fn in (
            paper_trade.sma_series, paper_trade.ema_series,
            paper_trade.rsi_series, _indicator_series,
            _condition_series, backtest_strategy))
    lines = [
        '"""' + strategy['name'].replace(chr(0), '').replace('\\', '/').replace('"', "'") +
        ' - exported from the '
        'paper-trading simulator.',
        '',
        describe_strategy(strategy, interval),
        f"Coin {coin}, {interval} candles. Standalone: needs "
        "only requests.",
        'Fetches Kraken candles, backtests the rule, prints the '
        'current signal. It never trades.',
        '"""',
        '',
        'import math',
        'import statistics',
        'import time',
        '',
        'import requests',
        '',
        'STRATEGY = ' + repr(strategy),
        f'COIN = {coin!r}',
        f'PAIR = {pair!r}',
        f'KEY = {key!r}',
        f'INTERVAL = {interval!r}',
        f'MINUTES = {minutes}',
        f'FEE_RATE = {FEE_RATE}',
        f'STARTING_CASH = {STARTING_CASH}',
        'PERIODS_PER_YEAR = '
        + str(INTERVALS[interval]['periods_per_year']),
        '',
        '# Engine copied verbatim from the app so results match.',
        'def normalize_interval(interval):',
        '    return interval',
        '',
        'def validate_strategy(strategy, interval="hourly"):',
        '    return strategy',
        '',
        'class _Intervals(dict):',
        '    def __getitem__(self, name):',
        '        return {"periods_per_year": PERIODS_PER_YEAR}',
        'INTERVALS = _Intervals()',
        '',
        '',
    ]
    main = [
        '',
        '',
        'def fetch_candles():',
        '    response = requests.get(',
        '        "https://api.kraken.com/0/public/OHLC"',
        '        f"?pair={PAIR}&interval={MINUTES}", timeout=30)',
        '    response.raise_for_status()',
        '    data = response.json()',
        '    if data.get("error"):',
        '        raise SystemExit("Kraken error: " + str(data["error"]))',
        '    rows = data["result"][KEY]',
        '    candles = [{"time": int(c[0]), "open": float(c[1]),',
        '                "high": float(c[2]), "low": float(c[3]),',
        '                "close": float(c[4]),',
        '                "volume": float(c[6]) if len(c) > 6 '
        'else 0.0}',
        '               for c in rows]',
        '    now = time.time()',
        '    return [c for c in candles',
        '            if c["time"] + MINUTES * 60 <= now]',
        '',
        '',
        'def main():',
        '    candles = fetch_candles()',
        '    result = backtest_strategy(candles, STRATEGY,',
        '                               interval=INTERVAL)',
        '    print(f"{STRATEGY[\'name\']} on {COIN} '
        '({INTERVAL} candles, "',
        '          f"{len(candles)} closed candles)")',
        '    print(f"Backtest: ${result[\'starting_cash\']:,.2f} '
        '-> "',
        '          f"${result[\'final_value\']:,.2f} "',
        '          f"({result[\'return_pct\']:+.2f}%) vs '
        'buy-and-hold "',
        '          f"{result[\'buy_hold_pct\']:+.2f}%")',
        '    print(f"Max drawdown '
        '{result[\'max_drawdown_pct\']:.1f}% - "',
        '          f"Sharpe {result[\'sharpe\']:.2f} - "',
        '          f"{result[\'trade_count\']} trades")',
        '    cache = {}',
        '    entry = all(_condition_series(candles, c, cache)[-1]',
        '                for c in STRATEGY[\'entry\'])',
        '    exit_ = any(_condition_series(candles, c, cache)[-1]',
        '                for c in STRATEGY[\'exit\'])',
        '    print(f"Last closed candle close: '
        '{candles[-1][\'close\']:g}")',
        '    print(f"Entry rule met: {entry} - '
        'Exit rule met: {exit_}")',
        '',
        '',
        'if __name__ == "__main__":',
        '    main()',
        '',
    ]
    return "\n".join(lines) + engine + "\n".join(main)


def activate_strategy(portfolio, record, coin, price):
    """Create (or reuse) the live run for a strategy on a coin.

    Keyed by strategy name + coin. The first activation stamps
    started_at and benchmark_price (the buy-and-hold comparison
    point); re-activating the same name+coin returns the existing
    run untouched — benchmark, open position, and totals are never
    reset by checking again."""
    if price is None or not math.isfinite(price) or price <= 0:
        raise ValueError("Activation price must be more than $0.")
    name = record.get('name') if isinstance(record, dict) else None
    if not name:
        name = _record_strategy(record)[0]['name']
    coin = str(coin).upper()
    runs = portfolio.setdefault('strategy_runs', [])
    for run in runs:
        if _run_name(run) == name and run.get('coin') == coin:
            # Fill defaults for runs written by older/hand-edited
            # files without disturbing anything already recorded.
            run.setdefault('name', name)
            run.setdefault('started_at', None)
            run.setdefault('benchmark_price', price)
            run.setdefault('position_amount', 0.0)
            run.setdefault('entry_price', None)
            run.setdefault('peak_price', None)
            run.setdefault('invested_total', 0.0)
            run.setdefault('returned_total', 0.0)
            run.setdefault('trades', 0)
            return run
    run = {
        'name': name,
        'coin': coin,
        'interval': normalize_interval(
            record.get('interval') if isinstance(record, dict)
            else 'hourly'),
        'started_at': datetime.datetime.now().strftime(
            '%Y-%m-%d %H:%M:%S'),
        'benchmark_price': float(price),
        'position_amount': 0.0,
        'entry_price': None,
        'peak_price': None,
        'invested_total': 0.0,
        'returned_total': 0.0,
        'trades': 0,
    }
    runs.append(run)
    return run


def _protective_exit(strategy, run, price):
    """(kind, reason) when a stop/take-profit/trailing stop is hit
    at `price`, else (None, None). Same conservative order as the
    backtester: stop-loss, then trailing stop, then take-profit.
    The caller has already folded `price` into the run's peak."""
    entry = run.get('entry_price')
    if entry is None or entry <= 0 or price is None:
        return None, None
    if strategy['stop_loss_pct'] is not None:
        stop = entry * (1 - strategy['stop_loss_pct'] / 100)
        if price <= stop:
            return 'stop-loss', (
                f"Stop-loss {strategy['stop_loss_pct']:g}% hit: "
                f"price {format_price(price)} is at or below the "
                f"{format_price(stop)} stop (entry "
                f"{format_price(entry)}).")
    if strategy['trailing_stop_pct'] is not None:
        peak = run.get('peak_price') or entry
        trail = peak * (1 - strategy['trailing_stop_pct'] / 100)
        if price <= trail:
            return 'trailing stop', (
                f"Trailing stop {strategy['trailing_stop_pct']:g}% "
                f"hit: price {format_price(price)} is at or below "
                f"{format_price(trail)}, that far under the peak "
                f"{format_price(peak)} since entry.")
    if strategy['take_profit_pct'] is not None:
        take = entry * (1 + strategy['take_profit_pct'] / 100)
        if price >= take:
            return 'take-profit', (
                f"Take-profit {strategy['take_profit_pct']:g}% hit: "
                f"price {format_price(price)} is at or above the "
                f"{format_price(take)} target (entry "
                f"{format_price(entry)}).")
    return None, None


def evaluate_strategy(record, run, candles, current_price=None,
                      now=None):
    """What should this run do now? Pure: no network, no trades.

    Signals are read off the last CLOSED candle only — a candle is
    closed when candle time + interval <= now (the CLI passes
    now=time.time(); now=None treats every candle as closed, for
    tests). The still-forming candle is ignored even if it would
    flip the signal, so a signal never un-fires. Condition math is
    the backtester's own _condition_series, so live logic matches
    what was backtested exactly: entry needs ALL entry conditions,
    exit needs ANY exit condition.

    Flat + entry -> buy; in position + exit -> sell; flat + exit
    and in position + entry -> hold (nothing to sell / no
    double-buy). While in a position, stop-loss / take-profit /
    trailing stop against current_price (peak folded up first, and
    kept on the run) take precedence over the exit rule — they
    guard the position between candle closes.

    Returns a dict: action ('buy'/'sell'/'hold'), plain-English
    reason, signal candle time/close, price used, entry/exit
    condition checklists ({description, met}), and state flags.
    Cross (crosses_above/below) signals fire only on the candle
    where the cross happens: check after a candle closes, or that
    one signal is gone."""
    strategy, interval = _record_strategy(record)
    minutes = INTERVALS[interval]['kraken_minutes']
    candles = list(candles or [])
    if now is None:
        closed = candles
    else:
        closed = [c for c in candles
                  if c.get('time') is None
                  or c['time'] + minutes * 60 <= now]
    last = closed[-1] if closed else None
    if current_price is not None and (not math.isfinite(current_price) or current_price <= 0):
        raise ValueError("Current price must be more than $0.")
    price = current_price if current_price is not None else (
        last['close'] if last else None)
    in_position = (run.get('position_amount') or 0) > 0
    if in_position and price is not None:
        peak = run.get('peak_price') or run.get('entry_price') or price
        run['peak_price'] = max(peak, price)

    signal = {
        'action': 'hold',
        'reason': '',
        'strategy': strategy['name'],
        'coin': run.get('coin'),
        'interval': interval,
        'signal_time': last.get('time') if last else None,
        'signal_close': last['close'] if last else None,
        'price': price,
        'current_price': current_price,
        'in_position': in_position,
        'entry_met': False,
        'exit_met': False,
        'entry_conditions': [],
        'exit_conditions': [],
        'protective': None,
        'closed_candles': len(closed),
    }

    # Protective exits first: they do not wait for a candle close.
    if in_position:
        kind, reason = _protective_exit(strategy, run, price)
        if kind:
            signal.update(action='sell', reason=reason,
                          protective=kind)
            return signal

    if not closed:
        signal['reason'] = (
            "No closed candle yet at this interval, so there is no "
            "signal to read. Check again after the current candle "
            "closes.")
        return signal

    cache = {}
    entry_series = [_condition_series(closed, c, cache)
                    for c in strategy['entry']]
    exit_series = [_condition_series(closed, c, cache)
                   for c in strategy['exit']]
    signal['entry_conditions'] = [
        {'description': _describe_condition(c, interval),
         'met': bool(series[-1])}
        for c, series in zip(strategy['entry'], entry_series)]
    signal['exit_conditions'] = [
        {'description': _describe_condition(c, interval),
         'met': bool(series[-1])}
        for c, series in zip(strategy['exit'], exit_series)]
    signal['entry_met'] = all(d['met']
                              for d in signal['entry_conditions'])
    signal['exit_met'] = any(d['met']
                             for d in signal['exit_conditions'])

    # Indicators that need more history than we have read as "not
    # met" in the series; say so plainly instead of implying the
    # rule was checked and failed.
    def _warmup(c):
        w = c.get('window') or 0
        ind = c.get('indicator')
        if ind in ('macd', 'macd_signal'):
            return 26 + w
        if ind == 'adx':
            return 2 * w + 1
        if ind in ('rsi', 'atr', 'donchian_high', 'donchian_low', 'mfi',
                   'supertrend', 'stochastic', 'bollinger'):
            return w + 1
        return w
    windows = [_warmup(c)
               for c in strategy['entry'] + strategy['exit']]
    windows += [_warmup({'indicator': c.get('compare_indicator'),
                          'window': c.get('compare_window') or 0})
                for c in strategy['entry'] + strategy['exit']]
    needed = max(windows + [1])
    if len(closed) < needed:
        signal['reason'] = (
            f"Not enough closed candles yet: this strategy needs "
            f"{needed} {interval} candles for its indicators and "
            f"only {len(closed)} are available. Holding.")
        return signal

    entry_text = ' AND '.join(d['description']
                              for d in signal['entry_conditions'])
    met_exits = [d['description'] for d in signal['exit_conditions']
                 if d['met']]
    if not in_position and signal['entry_met']:
        signal.update(action='buy', reason=(
            f"Entry rule met on the last closed candle: "
            f"{entry_text}."))
    elif in_position and signal['exit_met']:
        signal.update(action='sell', reason=(
            f"Exit rule met on the last closed candle: "
            f"{' OR '.join(met_exits)}."))
    elif not in_position and signal['exit_met']:
        signal['reason'] = (
            f"Exit rule is met ({' OR '.join(met_exits)}) but the "
            f"strategy holds no position, so there is nothing to "
            f"sell. Holding flat.")
    elif in_position and signal['entry_met']:
        signal['reason'] = (
            f"Already holding a strategy position and the entry "
            f"rule is still met ({entry_text}) — no double-buy. "
            f"Holding.")
    elif in_position:
        signal['reason'] = (
            "Holding the strategy position; the exit rule is not "
            "met on the last closed candle.")
    else:
        unmet = [d['description']
                 for d in signal['entry_conditions'] if not d['met']]
        signal['reason'] = (
            f"Entry rule not met on the last closed candle "
            f"(waiting on: {'; '.join(unmet)}). Holding flat.")
    return signal


def execute_strategy_signal(portfolio, record, run, coin, signal,
                            price, approved_dollars=None):
    """Execute an approved buy/sell signal. Paper money only.

    Buy: spends position_pct% of the portfolio's available cash
    (portfolio['cash'] already excludes cash reserved by limit-buy
    orders) through apply_buy, tagged source='strategy:<name>' in
    history. Sell: sells exactly the run's own position_amount
    through apply_sell with the same tag — coin bought by hand is
    never touched. If holdings have fallen below the run's
    position (a manual sale or reservation ate into it), the sell
    is refused with a clear error and nothing changes.

    Callers must get the user's approval first; this function is
    the point of no return. Returns a summary dict of the trade."""
    strategy, _interval = _record_strategy(record)
    coin = str(coin).upper()
    if run.get('coin') and run['coin'] != coin:
        raise ValueError(
            f"This run is for {run['coin']}, not {coin}.")
    if _run_name(run) and _run_name(run) != strategy['name']:
        raise ValueError(
            f"This run belongs to '{_run_name(run)}', not "
            f"'{strategy['name']}'.")
    action = (signal or {}).get('action')
    if action not in ('buy', 'sell'):
        raise ValueError(
            f"Nothing to execute: signal action is "
            f"{action!r}, not 'buy' or 'sell'.")
    if price is None or not math.isfinite(price) or price <= 0:
        raise ValueError("Price must be more than $0.")
    source = f"strategy:{strategy['name']}"
    if action == 'buy':
        if (run.get('position_amount') or 0) > 0:
            raise ValueError(
                f"'{strategy['name']}' already holds a position "
                f"in {coin}; refusing to double-buy.")
        dollars = (approved_dollars if approved_dollars
                   else round(portfolio.get('cash', 0)
                              * strategy['position_pct'] / 100, 2))
        if dollars > portfolio.get('cash', 0):
            raise ValueError(
                'Approved amount exceeds available cash now; '
                're-run to get a fresh proposal.')
        if dollars <= 0:
            raise ValueError(
                f"No available cash to buy with (cash is "
                f"${portfolio.get('cash', 0):,.2f}; cash reserved "
                f"by limit orders does not count).")
        amount, fee = apply_buy(portfolio, coin, dollars, price,
                                source=source)
        run['position_amount'] = amount
        run['entry_price'] = float(price)
        run['peak_price'] = float(price)
        run['invested_total'] = (run.get('invested_total') or 0) \
            + dollars
        run['trades'] = (run.get('trades') or 0) + 1
        return {'action': 'buy', 'coin': coin, 'dollars': dollars,
                'amount': amount, 'fee': fee, 'price': price,
                'source': source}
    amount = run.get('position_amount') or 0
    if amount <= 0:
        raise ValueError(
            f"'{strategy['name']}' holds no {coin} position to "
            f"sell.")
    held = (portfolio.get('holdings') or {}).get(coin, 0)
    if held < amount - 1e-12:
        raise ValueError(
            f"Cannot sell the strategy position: it holds "
            f"{_fmt_amount(amount)} {coin} but the portfolio only "
            f"has {_fmt_amount(held)} {coin} available — a manual "
            f"sale or a reserved order has eaten into it. Nothing "
            f"was changed; buy the difference back or cancel the "
            f"reservation, then run the strategy again.")
    dollars = amount * price
    sold, fee = apply_sell(portfolio, coin, dollars, price,
                           source=source)
    run['returned_total'] = (run.get('returned_total') or 0) \
        + (dollars - fee)
    run['trades'] = (run.get('trades') or 0) + 1
    run['position_amount'] = 0.0
    run['entry_price'] = None
    run['peak_price'] = None
    return {'action': 'sell', 'coin': coin, 'dollars': dollars,
            'amount': sold, 'fee': fee, 'price': price,
            'source': source}


def strategy_status(run, current_price):
    """A run's standing: position, strategy P/L, buy-and-hold.

    Strategy P/L is (returned + open position value - invested),
    as dollars and as a percent of everything ever invested.
    Buy-and-hold is the coin's own percent move since the run's
    benchmark price at activation — the "what if I had just held
    the coin instead" comparison over the same period. With no
    current price (fetch failed), price-dependent fields are None
    and the summary says so instead of guessing."""
    amount = run.get('position_amount') or 0
    invested = run.get('invested_total') or 0
    returned = run.get('returned_total') or 0
    benchmark = run.get('benchmark_price')
    position_value = (amount * current_price
                      if current_price is not None else None)
    pnl = pnl_pct = buy_hold_pct = None
    if position_value is not None:
        pnl = returned + position_value - invested
        if invested > 0:
            pnl_pct = pnl / invested * 100
    if current_price is not None and benchmark:
        buy_hold_pct = (current_price / benchmark - 1) * 100
    name = _run_name(run) or 'Unnamed strategy'
    coin = run.get('coin', '')
    if amount > 0:
        holding = (f"holding {_fmt_amount(amount)} {coin}"
                   + (f" worth ${position_value:,.2f}"
                      if position_value is not None else '')
                   + (f" (entry {format_price(run['entry_price'])})"
                      if run.get('entry_price') else ''))
    else:
        holding = 'flat (no open position)'
    if pnl is None:
        pnl_text = 'strategy P/L unavailable (no current price)'
    elif pnl_pct is None:
        pnl_text = (f"strategy P/L ${pnl:+,.2f} "
                    f"(nothing invested yet)")
    else:
        pnl_text = (f"strategy P/L ${pnl:+,.2f} ({pnl_pct:+.2f}% "
                    f"on ${invested:,.2f} invested)")
    if buy_hold_pct is None:
        bh_text = 'buy-and-hold comparison unavailable'
    else:
        bh_text = (f"buy-and-hold {coin} since activation "
                   f"{buy_hold_pct:+.2f}% (benchmark "
                   f"{format_price(benchmark)} -> "
                   f"{format_price(current_price)})")
    summary = (f"'{name}' on {coin}: {holding}; invested "
               f"${invested:,.2f}, returned ${returned:,.2f}; "
               f"{pnl_text}; {bh_text}; "
               f"{run.get('trades') or 0} strategy trade(s)"
               + (f" since {run['started_at']}"
                  if run.get('started_at') else '')
               + '.')
    return {
        'name': name,
        'coin': coin,
        'started_at': run.get('started_at'),
        'benchmark_price': benchmark,
        'current_price': current_price,
        'in_position': amount > 0,
        'position_amount': amount,
        'position_value': position_value,
        'entry_price': run.get('entry_price'),
        'invested_total': invested,
        'returned_total': returned,
        'pnl_dollars': pnl,
        'pnl_pct': pnl_pct,
        'buy_hold_pct': buy_hold_pct,
        'trades': run.get('trades') or 0,
        'summary': summary,
    }
