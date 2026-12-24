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
import datetime
import json
import math
import os
import re
import statistics

import requests

from paper_trade import (DEFAULT_COINS, FEE_RATE, STARTING_CASH,
                         ema_series, fetch_candles, rsi_series,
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

INDICATORS = ('rsi', 'sma', 'ema', 'price', 'volume_ratio')
OPERATORS = ('<', '>', 'crosses_above', 'crosses_below')
# Indicators that take a window; 'price' does not.
WINDOWED = ('rsi', 'sma', 'ema', 'volume_ratio')
MIN_WINDOW = 2
MAX_WINDOW = 336  # hourly cap (2 weeks); see INTERVALS for daily

# Candle intervals the lab can run on. Windows are always counted in
# candles; only the unit words, the window cap, and the Sharpe
# annualization change. Daily mode gets ~720 candles from Kraken
# (~2 years, several market regimes) instead of ~30 days hourly, so
# the window cap is 200 days (the classic SMA200) — the development
# slice is ~504 candles either way.
INTERVALS = {
    'hourly': {'unit': 'hours', 'unit_singular': 'hour',
               'max_window': 336, 'periods_per_year': 24 * 365,
               'kraken_minutes': 60},
    'daily': {'unit': 'days', 'unit_singular': 'day',
              'max_window': 200, 'periods_per_year': 365,
              'kraken_minutes': 1440},
}


def normalize_interval(interval):
    """'hourly' or 'daily' (default hourly); LabError otherwise."""
    name = str(interval or 'hourly').strip().lower()
    if name not in INTERVALS:
        raise LabError(f"Unknown lab interval '{interval}'. "
                       f"Choose 'hourly' or 'daily'.")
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
        if indicator == 'volume_ratio' and not 0 < value <= 20:
            raise ValueError(f"{where}: volume_ratio value must be "
                             f"0-20, got {value:g}.")
        condition['value'] = value
    else:
        compare = str(raw['compare_indicator']).strip().lower()
        if compare not in INDICATORS:
            raise ValueError(f"{where}: unknown compare_indicator "
                             f"'{raw['compare_indicator']}'.")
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
        if indicator == 'volume_ratio':
            # The average is over the condition's own window, in
            # candles — say so in the interval's unit.
            if normalize_interval(interval) == 'daily':
                return f'volume vs its {window}-day average'
            return f'volume vs its {window}h average'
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
                sell(stop, i, 'stop-loss')
            elif trail is not None and candle['low'] <= trail:
                sell(trail, i, 'trailing stop')
            elif take is not None and candle['high'] >= take:
                sell(take, i, 'take-profit')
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
    money out-of-sample or its drawdown blew up (more than double
    the in-sample drawdown, and at least 10 points worse). Merely
    trailing buy-and-hold on unseen data is NOT overfitting — a
    capital-preservation strategy that stays positive with small
    drawdown in both periods is doing its job even when holding
    would have made more."""
    if in_sample['return_pct'] <= 0:
        return None
    reasons = []
    if out_of_sample['return_pct'] < 0:
        reasons.append('lost money out-of-sample')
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
    if interval == 'daily':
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
Indicators: rsi, sma, ema, price, volume_ratio (volume / its window average).
Operators: "<", ">", "crosses_above", "crosses_below".
Note: crosses_above/crosses_below fire ONLY on the single candle where the cross happens and suit slow trend entries (one entry per signal). ">" / "<" state entries (e.g. sma 50 ">" sma 200, "already above") can enter any time the state holds, but they re-buy immediately after a stop-loss/trailing-stop exit while it still holds, causing churn (many trades and fees) — prefer crosses for slow trend; if you use a state entry, avoid tight stops or accept many trades.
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
    if interval == 'daily':
        span = f"~{len(candles) / 365:.1f} years"
        vol_label = 'Daily'
    else:
        span = f"~{len(candles) / 24:.0f} days"
        vol_label = 'Hourly'
    return (f"{coin}, {len(candles)} {interval} candles "
            f"({span}) of development data. "
            f"Price {closes[0]:g} -> {closes[-1]:g} ({change:+.1f}%). "
            f"{vol_label} volatility ~{vol:.2f}%. "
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

    results: [{'coin', 'return_pct', 'buy_hold_pct', ...}, ...].
    Returns None for an empty list. 'beat' counts coins where the
    strategy's return beat that coin's buy-and-hold."""
    if not results:
        return None
    returns = [r['return_pct'] for r in results]
    worst = min(results, key=lambda r: r['return_pct'])
    return {
        'coins': [r['coin'] for r in results],
        'median_return_pct': statistics.median(returns),
        'worst_coin': worst['coin'],
        'worst_return_pct': worst['return_pct'],
        'beat_buy_hold': sum(1 for r in results
                             if r['return_pct'] > r['buy_hold_pct']),
        'positive': sum(1 for r in results if r['return_pct'] > 0),
        'total': len(results),
    }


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
    lines = [f"    multi-coin ({coins}): "
             f"median {summary['median_return_pct']:+.1f}%, "
             f"worst {summary['worst_coin']} "
             f"{summary['worst_return_pct']:+.1f}%, "
             f"beat B&H {summary['beat_buy_hold']}/{summary['total']}, "
             f"positive {summary['positive']}/{summary['total']}"]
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
            coin_map=None):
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
        lines.extend(format_multi_coin(entry.get('multi_coin')))
    if result['invalid']:
        lines.append(f"({len(result['invalid'])} invalid proposal(s) "
                     f"were rejected and fed back to the AI.)")
    lines.append("Past backtest performance does not predict future "
                 "results — especially the in-sample column.")
    return lines


# ---------- saved strategies (in portfolio.json) ----------

def save_strategy(portfolio, entry):
    """Save a leaderboard entry (or bare strategy) into the portfolio.

    entry: a run_lab leaderboard entry or a strategy dict. Replaces a
    saved strategy with the same name. Returns the saved record.
    """
    portfolio.setdefault('strategies', [])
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
    portfolio['strategies'] = [s for s in portfolio['strategies']
                               if s.get('name') != record['name']]
    portfolio['strategies'].append(record)
    return record


def list_strategies(portfolio):
    portfolio.setdefault('strategies', [])
    return list(portfolio['strategies'])


def delete_strategy(portfolio, name_or_index):
    """Delete a saved strategy by name or 1-based index; return it."""
    portfolio.setdefault('strategies', [])
    strategies = portfolio['strategies']
    if isinstance(name_or_index, int) or str(name_or_index).isdigit():
        index = int(name_or_index) - 1
        if not 0 <= index < len(strategies):
            raise ValueError(f"No saved strategy #{name_or_index}.")
        return strategies.pop(index)
    for i, record in enumerate(strategies):
        if record.get('name') == name_or_index:
            return strategies.pop(i)
    raise ValueError(f"No saved strategy named '{name_or_index}'.")
