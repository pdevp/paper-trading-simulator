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
import json
import math
import os
import re

import requests

from paper_trade import (FEE_RATE, STARTING_CASH, ema_series, rsi_series,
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
MIN_WINDOW, MAX_WINDOW = 2, 336  # hours: 2h .. 2 weeks


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _clean_window(value, what):
    if not _is_number(value) or int(value) != value:
        raise ValueError(f"{what} window must be a whole number of hours.")
    window = int(value)
    if not MIN_WINDOW <= window <= MAX_WINDOW:
        raise ValueError(f"{what} window must be between {MIN_WINDOW} and "
                         f"{MAX_WINDOW} hours, got {window}.")
    return window


def _clean_condition(raw, where):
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
        condition['window'] = _clean_window(raw.get('window'), indicator)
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
                raw.get('compare_window'), compare)
    return condition


def _clean_percent(raw, field, low, high):
    value = raw.get(field)
    if value is None:
        return None
    if not _is_number(value) or not low < float(value) <= high:
        raise ValueError(f"'{field}' must be a number above {low:g} and "
                         f"at most {high:g}, got {value!r}.")
    return float(value)


def validate_strategy(obj):
    """Validate one AI-proposed strategy; return a cleaned dict.

    Raises ValueError with a clear, fixable message — the lab feeds
    these back to the AI so the next round can correct itself.
    """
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
        'entry': [_clean_condition(c, f"'{name}' entry")
                  for c in entry_raw],
        'exit': [_clean_condition(c, f"'{name}' exit") for c in exit_raw],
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


def _describe_condition(condition):
    def label(indicator, window):
        if indicator == 'price':
            return 'price'
        if indicator == 'rsi':
            return f'RSI({window})'
        if indicator == 'volume_ratio':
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


def describe_strategy(strategy):
    """Plain-English summary of a validated strategy."""
    entry = ' AND '.join(_describe_condition(c) for c in strategy['entry'])
    exits = [_describe_condition(c) for c in strategy['exit']]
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
                      warmup_candles=None):
    """Backtest a validated rule strategy on OHLC candles (hourly).

    Long-only. Entry: ALL entry conditions true at a candle's close ->
    buy position_pct of cash at that close. Exit: ANY exit condition
    true at a close -> sell all at that close. Stop-loss / take-profit
    / trailing stop are checked intra-candle against high/low and fill
    at the trigger price. 0.26% fee each side. Signals only use data
    up to the current candle — no lookahead.

    warmup_candles are earlier candles used ONLY to seed indicators
    (a 336h SMA needs 336 closes before it exists); no trades or
    equity are counted on them. Held-out validation passes the
    development candles here, so a long-window strategy can trade
    from the first held-out candle instead of sitting blind for most
    of the validation period.
    """
    strategy = validate_strategy(strategy)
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
            sharpe = mean / stdev * math.sqrt(24 * 365)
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

RULE_SCHEMA = """\
Each strategy is a JSON object with these fields:
"name" (short string), "entry" (list of conditions, ALL must be true
to buy), "exit" (list of conditions, ANY true sells; may be []),
"stop_loss_pct", "take_profit_pct", "trailing_stop_pct" (numbers
like 8 for 8%, or null), "position_pct" (10-100, % of cash per entry).
Example: {"name": "Dip buyer", "entry": [{"indicator": "rsi", "window": 14, "op": "<", "value": 35}], "exit": [{"indicator": "rsi", "window": 14, "op": ">", "value": 65}], "stop_loss_pct": 8, "take_profit_pct": null, "trailing_stop_pct": null, "position_pct": 75}
A condition is one of:
  {"indicator": "rsi", "window": 14, "op": "<", "value": 35}
  {"indicator": "price", "op": ">", "compare_indicator": "sma", "compare_window": 168}
  {"indicator": "sma", "window": 24, "op": "crosses_above", "compare_indicator": "sma", "compare_window": 168}
  {"indicator": "volume_ratio", "window": 24, "op": ">", "value": 1.5}
Indicators: rsi, sma, ema, price, volume_ratio (volume / its window average).
Operators: "<", ">", "crosses_above", "crosses_below".
Windows are in hours, 2-336. At most 4 entry and 4 exit conditions.
Every strategy needs an exit rule or a stop/take-profit."""


def _data_summary(coin, candles):
    closes = [c['close'] for c in candles]
    change = (closes[-1] / closes[0] - 1) * 100
    returns = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
    mean = sum(returns) / len(returns) if returns else 0.0
    variance = (sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
                if len(returns) > 1 else 0.0)
    hourly_vol = math.sqrt(variance) * 100
    return (f"{coin}, {len(candles)} hourly candles "
            f"(~{len(candles) / 24:.0f} days) of development data. "
            f"Price {closes[0]:g} -> {closes[-1]:g} ({change:+.1f}%). "
            f"Hourly volatility ~{hourly_vol:.2f}%. "
            f"Buy-and-hold over this period returns about {change:+.1f}% "
            f"before fees. Fees are 0.26% per trade.")


def _round_prompt(goal, coin, dev_candles, history, proposals):
    lines = [
        f"Goal: {goal}",
        f"Market data: {_data_summary(coin, dev_candles)}",
        "",
        RULE_SCHEMA,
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


def run_lab(goal, coin, candles, backend='ollama', rounds=3,
            proposals_per_round=6, chat_fn=None, progress=None):
    """Run the propose -> backtest -> feedback loop.

    candles: full hourly candle list; first 70% is development data,
    last 30% is held out for validation. chat_fn(backend, messages)
    returns AI text (defaults to chat()). progress(line) receives
    human-readable updates. Returns a dict with the leaderboard
    (best first; the top 5 strategies that actually traded carry
    out-of-sample results + overfit flag), per-round records, and
    split info including the in-sample buy-and-hold return.
    """
    if len(candles) < 100:
        raise LabError(f"Need at least 100 hourly candles for the lab, "
                       f"got {len(candles)}.")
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
             'in_sample_buy_hold_pct': in_sample_bh}

    def report(line):
        if progress:
            progress(line)

    report(f"Strategy Lab: {coin}, goal: {goal}")
    report(f"Development data: {len(dev)} hourly candles; "
           f"held-out validation: {len(held_out)} candles the AI "
           f"never sees.")
    history = []       # every proposal, valid or not, in order
    seen_keys = set()  # canonical keys of strategies already tried
    round_records = []
    for round_no in range(1, rounds + 1):
        report(f"Round {round_no}/{rounds}: asking "
               f"{BACKEND_LABELS.get(str(backend).lower(), backend)} "
               f"for {proposals_per_round} strategies...")
        messages = [
            {'role': 'system',
             'content': 'You are a quantitative trading strategy '
                        'designer. You propose rule-based strategies '
                        'as JSON only. The app backtests them; be '
                        'diverse and learn from results.'},
            {'role': 'user',
             'content': _round_prompt(goal, coin, dev, history,
                                      proposals_per_round)},
        ]
        # A reply that won't parse (or parses to nothing) earns up to
        # two corrective re-asks; models usually fix formatting when
        # told exactly what broke. Backend errors still propagate.
        raw_strategies, parse_error = None, None
        for attempt in range(3):
            text = chat_fn(backend, messages)
            try:
                parsed = parse_strategies(text)
            except LabError as e:
                parse_error = str(e)
            else:
                if parsed:
                    raw_strategies = parsed
                    break
                parse_error = "The AI returned an empty strategy list."
            if attempt < 2:
                report(f"  The reply didn't parse ({parse_error}) — "
                       f"asking again (retry {attempt + 1} of 2)...")
                messages = messages + [
                    {'role': 'assistant',
                     'content': str(text or '')[:4000]},
                    {'role': 'user',
                     'content': f"That reply could not be parsed: "
                                f"{parse_error} Reply with ONLY a JSON "
                                f"array of exactly "
                                f"{proposals_per_round} strategy "
                                f"objects. No markdown fences, no "
                                f"comments, no trailing commas, double "
                                f"quotes only, no prose before or "
                                f"after."},
                ]
        round_entries = []
        if raw_strategies is None:
            # Record and move on: later rounds (and whatever is
            # already on the leaderboard) still count.
            entry = {'name': f'Round {round_no} reply',
                     'strategy': None,
                     'error': f"AI reply did not parse after 3 "
                              f"attempts: {parse_error}",
                     'round': round_no}
            report(f"  ✗ Round {round_no}: reply never parsed — "
                   f"moving on.")
            history.append(entry)
            round_records.append({'round': round_no,
                                  'entries': [entry],
                                  'error': entry['error']})
            continue
        for raw in raw_strategies[:proposals_per_round]:
            name = (str(raw.get('name') or 'Unnamed')[:60]
                    if isinstance(raw, dict) else 'Unnamed')
            try:
                strategy = validate_strategy(raw)
                key = _strategy_key(strategy)
                if key in seen_keys:
                    raise ValueError(
                        'duplicate of a strategy already tried '
                        '(same rules, name ignored) — propose '
                        'something different')
                seen_keys.add(key)
            except ValueError as e:
                entry = {'name': name, 'strategy': None, 'error': str(e),
                         'round': round_no}
                report(f"  ✗ {name}: invalid — {e}")
            else:
                result = backtest_strategy(dev, strategy)
                entry = {'name': strategy['name'], 'strategy': strategy,
                         'description': describe_strategy(strategy),
                         'in_sample': result,
                         'score': score_result(result),
                         'round': round_no, 'error': None}
                report(f"  • {strategy['name']}: "
                       f"{result['return_pct']:+.2f}% in-sample, "
                       f"{result['max_drawdown_pct']:.1f}% max drawdown, "
                       f"{result['trade_count']} trades")
            history.append(entry)
            round_entries.append(entry)
        round_records.append({'round': round_no, 'entries': round_entries})

    leaderboard = sorted((e for e in history if not e.get('error')),
                         key=lambda e: e['score'], reverse=True)
    if not leaderboard:
        # Finish gracefully with the recorded errors rather than
        # throwing away the whole run.
        report("No valid strategies this run — see the errors above. "
               "Try again or switch backend/model.")
        return {
            'goal': goal, 'coin': coin, 'backend': backend,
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
        # from the first held-out candle. Without this a 168h+ window
        # is blind for most (336h: all) of the ~217 held-out candles.
        oos = backtest_strategy(held_out, entry['strategy'],
                                warmup_candles=dev)
        entry['out_of_sample'] = oos
        entry['overfit_reason'] = overfit_reason(entry['in_sample'],
                                                 oos)
        entry['overfit'] = entry['overfit_reason'] is not None
        flag = '  ⚠ OVERFIT?' if entry['overfit'] else ''
        report(f"  {entry['name']}: {oos['return_pct']:+.2f}% "
               f"out-of-sample (buy & hold {oos['buy_hold_pct']:+.2f}%)"
               f"{flag}")
    return {
        'goal': goal, 'coin': coin, 'backend': backend,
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
    lines = [f"Strategy Lab — {result['coin']} — goal: {result['goal']}",
             f"Developed on {result['split']['dev_candles']} hourly "
             f"candles, validated on {result['split']['held_out_candles']} "
             f"held-out candles. Ranked by return minus half the max "
             f"drawdown; fees included.{bh_text} Strategies that "
             f"never traded rank last and are not validated."]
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
        strategy = validate_strategy(entry['strategy'])
        record = {'name': strategy['name'], 'strategy': strategy,
                  'description': describe_strategy(strategy),
                  'coin': entry.get('coin'),
                  'in_sample_pct': (entry.get('in_sample') or {})
                  .get('return_pct'),
                  'out_of_sample_pct': (entry.get('out_of_sample') or {})
                  .get('return_pct'),
                  'overfit': bool(entry.get('overfit'))}
    else:
        strategy = validate_strategy(entry)
        record = {'name': strategy['name'], 'strategy': strategy,
                  'description': describe_strategy(strategy),
                  'coin': None, 'in_sample_pct': None,
                  'out_of_sample_pct': None, 'overfit': False}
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
