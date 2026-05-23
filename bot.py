import os
import json
import time
import logging
import threading
import requests

from telegram import (
    ReplyKeyboardMarkup,
    Update
)

from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters
)

# =========================================================
# НАСТРОЙКИ (впишите свои значения)
# =========================================================

BOT_TOKEN = "8666139456:AAGhNrHuihjqvlvmxvpVFkmAM31NsECwpKU"   # <-- ваш токен бота
# <-- ваш chat_id (число, может быть отрицательным)
CHAT_ID = 2113797913

CHECK_INTERVAL = 60

TOKENS_FILE = "tokens.json"
RATIOS_FILE = "ratios.json"

# =========================================================
# LOGGING
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler(
            "bot.log",
            encoding="utf-8"
        ),
        logging.StreamHandler()
    ]
)

logger = logging.getLogger(__name__)

# =========================================================
# STORAGE
# =========================================================

tokens = []
ratio_alerts = []
ratio_triggered = {}
ratio_history_cache = {}
symbol_age_cache = {}

available_symbols = {
    "BINANCE": set(),
    "BYBIT": set()
}

lock = threading.Lock()

# =========================================================
# KEYBOARDS
# =========================================================

main_keyboard = [
    [
        "📋 Список токенов",
        "📈 Соотношения"
    ],
    [
        "❌ Очистить",
        "📖 Помощь"
    ]
]

main_reply_markup = ReplyKeyboardMarkup(
    main_keyboard,
    resize_keyboard=True
)

tokens_keyboard = [
    [
        "➕ Добавить токен",
        "➖ Удалить токен"
    ],
    [
        "⬅️ Назад"
    ]
]

tokens_reply_markup = ReplyKeyboardMarkup(
    tokens_keyboard,
    resize_keyboard=True
)

ratios_keyboard = [
    [
        "➕ Добавить соотношение",
        "➖ Удалить соотношение"
    ],
    [
        "⬅️ Назад"
    ]
]

ratios_reply_markup = ReplyKeyboardMarkup(
    ratios_keyboard,
    resize_keyboard=True
)

# =========================================================
# FILES
# =========================================================


def atomic_save(filename, data):
    temp_file = f"{filename}.tmp"
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(temp_file, filename)


def save_tokens():
    atomic_save(TOKENS_FILE, tokens)


def load_tokens():
    global tokens
    if os.path.exists(TOKENS_FILE):
        with open(TOKENS_FILE, "r", encoding="utf-8") as f:
            tokens = json.load(f)


def save_ratios():
    atomic_save(RATIOS_FILE, ratio_alerts)


def load_ratios():
    global ratio_alerts
    if os.path.exists(RATIOS_FILE):
        with open(RATIOS_FILE, "r", encoding="utf-8") as f:
            ratio_alerts = json.load(f)

# =========================================================
# SYMBOLS
# =========================================================


def load_binance_symbols():
    url = "https://api.binance.com/api/v3/exchangeInfo"
    try:
        response = requests.get(url, timeout=20)
        data = response.json()
        symbols = data.get("symbols", [])
        available_symbols["BINANCE"] = {
            s["symbol"] for s in symbols if s.get("status") == "TRADING"
        }
        logger.info(f"BINANCE symbols: {len(available_symbols['BINANCE'])}")
    except Exception as e:
        logger.error(e)


def load_bybit_symbols():
    url = "https://api.bybit.com/v5/market/instruments-info"
    params = {"category": "spot"}
    try:
        response = requests.get(url, params=params, timeout=20)
        data = response.json()
        result = data.get("result", {})
        symbols = result.get("list", [])
        available_symbols["BYBIT"] = {
            s["symbol"] for s in symbols if s.get("status") == "Trading"
        }
        logger.info(f"BYBIT symbols: {len(available_symbols['BYBIT'])}")
    except Exception as e:
        logger.error(e)


def load_symbols():
    load_binance_symbols()
    load_bybit_symbols()

# =========================================================
# NORMALIZE TOKEN INPUT
# =========================================================


def normalize_token_input(user_input: str) -> str | None:
    """
    Приводит пользовательский ввод к базовому токену (например, BTC).
    Поддерживает форматы:
      - BTC
      - BTC/USDT
      - BTCUSDT
    Отклоняет пары с другими стейблкоинами (USDC, BUSD, TUSD, USDP и т.д.)
    Возвращает нормализованный токен или None при ошибке.
    """
    original = user_input.strip().upper()
    if not original:
        return None

    allowed_stable = {"USDT"}
    all_stable = {"USDT", "USDC", "BUSD", "TUSD", "USDP", "DAI", "FDUSD"}

    if "/" in original:
        base, quote = original.split("/", 1)
        if quote in all_stable:
            if quote not in allowed_stable:
                return None
            return base
        else:
            return None

    for stable in all_stable:
        if original.endswith(stable):
            base = original[:-len(stable)]
            if stable not in allowed_stable:
                return None
            return base

    return original

# =========================================================
# FIRST CANDLE
# =========================================================


def get_first_candle_timestamp(exchange, symbol):
    try:
        if exchange == "BINANCE":
            url = "https://api.binance.com/api/v3/klines"
            response = requests.get(
                url,
                params={"symbol": symbol, "interval": "1w",
                        "limit": 1, "startTime": 0},
                timeout=20
            )
            data = response.json()
            if not data:
                return None
            return int(data[0][0])

        if exchange == "BYBIT":
            url = "https://api.bybit.com/v5/market/kline"
            response = requests.get(
                url,
                params={"category": "spot", "symbol": symbol,
                        "interval": "W", "limit": 1},
                timeout=20
            )
            data = response.json()
            result = data.get("result", {})
            candles = result.get("list", [])
            if not candles:
                return None
            oldest = candles[-1]
            return int(oldest[0])
    except Exception as e:
        logger.error(e)
        return None

# =========================================================
# FIND BEST SYMBOL
# =========================================================


def find_best_symbol(token):
    token = token.upper()
    candidates = [f"{token}USDT", f"1000{token}USDT"]
    found = []

    for symbol in candidates:
        if symbol in available_symbols["BINANCE"]:
            found.append({"exchange": "BINANCE", "symbol": symbol})

    for symbol in candidates:
        if symbol in available_symbols["BYBIT"]:
            found.append({"exchange": "BYBIT", "symbol": symbol})

    if not found:
        return None

    if len(found) == 1:
        return found[0]

    best = None
    best_timestamp = None

    for item in found:
        cache_key = f"{item['exchange']}_{item['symbol']}"
        if cache_key in symbol_age_cache:
            first_timestamp = symbol_age_cache[cache_key]
        else:
            first_timestamp = get_first_candle_timestamp(
                item["exchange"], item["symbol"])
            symbol_age_cache[cache_key] = first_timestamp

        if first_timestamp is None:
            continue

        if best_timestamp is None or first_timestamp < best_timestamp:
            best_timestamp = first_timestamp
            best = item

    return best

# =========================================================
# PRICE
# =========================================================


def get_price(symbol_info):
    if not symbol_info:
        return None

    exchange = symbol_info["exchange"]
    symbol = symbol_info["symbol"]

    try:
        if exchange == "BINANCE":
            url = "https://api.binance.com/api/v3/ticker/price"
            response = requests.get(url, params={"symbol": symbol}, timeout=10)
            data = response.json()
            if "price" not in data:
                return None
            return float(data["price"])

        if exchange == "BYBIT":
            url = "https://api.bybit.com/v5/market/tickers"
            response = requests.get(
                url, params={"category": "spot", "symbol": symbol}, timeout=10)
            data = response.json()
            result = data.get("result", {})
            ticker_list = result.get("list", [])
            if not ticker_list:
                return None
            last_price = ticker_list[0].get("lastPrice")
            if not last_price:
                return None
            return float(last_price)
    except Exception as e:
        logger.error(e)
        return None

# =========================================================
# KLINES
# =========================================================


def get_klines(exchange, symbol):
    try:
        if exchange == "BINANCE":
            url = "https://api.binance.com/api/v3/klines"
            response = requests.get(
                url,
                params={"symbol": symbol, "interval": "1w", "limit": 1000},
                timeout=20
            )
            data = response.json()
            if not isinstance(data, list):
                return None
            return data

        if exchange == "BYBIT":
            url = "https://api.bybit.com/v5/market/kline"
            response = requests.get(
                url,
                params={"category": "spot", "symbol": symbol,
                        "interval": "W", "limit": 1000},
                timeout=20
            )
            data = response.json()
            result = data.get("result", {})
            candles = result.get("list", [])
            normalized = []
            for candle in reversed(candles):
                normalized.append([
                    int(candle[0]),
                    float(candle[1]),
                    float(candle[2]),
                    float(candle[3]),
                    float(candle[4])
                ])
            return normalized
    except Exception as e:
        logger.error(e)
        return None

# =========================================================
# RATIO HISTORY
# =========================================================


def get_ratio_history(token1, token2):
    cache_key = f"{token1}_{token2}"

    if cache_key in ratio_history_cache:
        cached = ratio_history_cache[cache_key]
        if time.time() - cached["updated"] < 86400:
            return cached["data"]

    info1 = find_best_symbol(token1)
    info2 = find_best_symbol(token2)

    if not info1 or not info2:
        return None

    candles1 = get_klines(info1["exchange"], info1["symbol"])
    candles2 = get_klines(info2["exchange"], info2["symbol"])

    if not candles1 or not candles2:
        return None

    try:
        map2 = {}
        for candle in candles2:
            timestamp = int(candle[0])
            high = float(candle[2])
            low = float(candle[3])
            map2[timestamp] = {"high": high, "low": low}

        ratio_highs = []
        ratio_lows = []

        for candle1 in candles1:
            timestamp = int(candle1[0])
            if timestamp not in map2:
                continue

            high1 = float(candle1[2])
            low1 = float(candle1[3])
            high2 = map2[timestamp]["high"]
            low2 = map2[timestamp]["low"]

            if high2 == 0 or low2 == 0:
                continue

            max_ratio = high1 / high2
            min_ratio = low1 / low2

            candle_date = time.strftime(
                "%Y-%m-%d", time.gmtime(timestamp / 1000))

            ratio_highs.append({"date": candle_date, "ratio": max_ratio})
            ratio_lows.append({"date": candle_date, "ratio": min_ratio})

        if not ratio_highs or not ratio_lows:
            return None

        historical_max = max(ratio_highs, key=lambda x: x["ratio"])
        historical_min = min(ratio_lows, key=lambda x: x["ratio"])

        result = {
            "max": historical_max["ratio"],
            "max_date": historical_max["date"],
            "min": historical_min["ratio"],
            "min_date": historical_min["date"]
        }

        ratio_history_cache[cache_key] = {
            "updated": time.time(),
            "data": result
        }

        return result

    except Exception as e:
        logger.error(e)
        return None

# =========================================================
# TELEGRAM SEND
# =========================================================


def send_message(text):
    """Отправляет сообщение на жёстко прописанный CHAT_ID"""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text
    }
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        logger.error(e)

# =========================================================
# MONITOR
# =========================================================


def monitor():
    while True:
        try:
            logger.info("Проверка токенов...")
            prices = {}

            with lock:
                current_tokens = list(tokens)

            for token in current_tokens:
                symbol_info = find_best_symbol(token)
                if not symbol_info:
                    continue
                price = get_price(symbol_info)
                if price is None:
                    continue
                prices[token] = price
                logger.info(
                    f"{symbol_info['exchange']} | {symbol_info['symbol']} = {price}")

            with lock:
                current_ratios = list(ratio_alerts)

            for alert in current_ratios:
                token1 = alert["token1"]
                token2 = alert["token2"]
                target = alert["ratio"]

                if token1 not in prices or token2 not in prices:
                    continue

                current_ratio = prices[token1] / prices[token2]
                logger.info(f"{token1}/{token2} = {current_ratio}")

                history = get_ratio_history(token1, token2)
                if history is None:
                    continue

                key = f"{token1}_{token2}_{target}"

                if current_ratio >= target:
                    if key not in ratio_triggered:
                        text = (
                            f"🔥 ДОСТИГНУТО СООТНОШЕНИЕ\n\n"
                            f"{token1} / {token2}\n\n"
                            f"ТЕКУЩЕЕ:\n{current_ratio:.6f}\n\n"
                            f"TARGET:\n{target}\n\n"
                            f"MAX:\n{history['max']:.6f}\n"
                            f"Дата MAX:\n{history['max_date']}\n\n"
                            f"MIN:\n{history['min']:.6f}\n"
                            f"Дата MIN:\n{history['min_date']}"
                        )
                        send_message(text)
                        logger.info(text)
                        ratio_triggered[key] = True
                else:
                    if key in ratio_triggered:
                        del ratio_triggered[key]

            time.sleep(CHECK_INTERVAL)

        except Exception as e:
            logger.error(e)
            time.sleep(10)

# =========================================================
# START
# =========================================================


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Приветственное сообщение (без сохранения пользователей)"""
    text = (
        "🤖 Multi Exchange Ratio Bot\n\n"
        "Биржи:\n"
        "• Binance\n"
        "• Bybit\n\n"
        "Бот автоматически выбирает биржу "
        "с самой длинной историей торгов."
    )
    await update.message.reply_text(text, reply_markup=main_reply_markup)

# =========================================================
# HELP
# =========================================================


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "📖 ПОМОЩЬ\n\n"
        "Добавление токена:\n"
        "• BTC\n"
        "• BTC/USDT\n"
        "• BTCUSDT\n\n"
        "Добавление соотношения:\n"
        "BTC ETH 20\n\n"
        "Удаление соотношения:\n"
        "Нажмите «➖ Удалить соотношение»,\n"
        "затем введите номер из списка.\n\n"
        "Это означает:\n"
        "BTC / ETH >= 20"
    )
    await update.message.reply_text(text)

# =========================================================
# TOKEN LIST (COMPACT)
# =========================================================


async def list_tokens(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not tokens:
        await update.message.reply_text("Список токенов пуст", reply_markup=tokens_reply_markup)
        return

    text = f"📋 ТОКЕНЫ ({len(tokens)})\n\n"
    for token in tokens:
        symbol_info = find_best_symbol(token)
        if not symbol_info:
            continue
        price = get_price(symbol_info)
        if price is None:
            continue
        text += f"• {token} | {symbol_info['exchange']} | {price:.8f}\n"

    await update.message.reply_text(text, reply_markup=tokens_reply_markup)

# =========================================================
# RATIO LIST
# =========================================================


async def list_ratios(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not ratio_alerts:
        await update.message.reply_text("Список ratio пуст", reply_markup=ratios_reply_markup)
        return

    text = "📈 СООТНОШЕНИЯ\n\n"
    for ratio in ratio_alerts:
        token1 = ratio["token1"]
        token2 = ratio["token2"]

        info1 = find_best_symbol(token1)
        info2 = find_best_symbol(token2)

        if not info1 or not info2:
            continue

        price1 = get_price(info1)
        price2 = get_price(info2)

        if price1 is None or price2 is None:
            continue

        current_ratio = price1 / price2
        history = get_ratio_history(token1, token2)

        if history is None:
            continue

        distance_to_max = 0
        if history["max"] != 0:
            distance_to_max = (
                (history["max"] - current_ratio) / history["max"]) * 100

        distance_from_min = 0
        if history["min"] != 0:
            distance_from_min = (
                (current_ratio - history["min"]) / history["min"]) * 100

        status = "🟢" if current_ratio >= ratio["ratio"] else "🔹"

        max_date = history["max_date"][2:]
        min_date = history["min_date"][2:]

        text += (
            f"{status} {token1}/{token2}\n"
            f"📊 {current_ratio:.4f} | 🎯 {ratio['ratio']}\n"
            f"⬆️ MAX {history['max']:.4f} ({distance_to_max:.1f}%)\n"
            f"📅 {max_date}\n"
            f"⬇️ MIN {history['min']:.4f} (+{distance_from_min:.1f}%)\n"
            f"📅 {min_date}\n"
            f"🏦 {info1['exchange']}\n\n"
        )

    await update.message.reply_text(text, reply_markup=ratios_reply_markup)

# =========================================================
# REMOVE TOKEN (simple, remove last)
# =========================================================


async def remove_last_token(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with lock:
        if not tokens:
            await update.message.reply_text("Список токенов пуст")
            return
        removed = tokens.pop()
        save_tokens()

    await update.message.reply_text(f"❌ Удалён:\n{removed}")

# =========================================================
# REMOVE RATIO (with selection by number)
# =========================================================


async def remove_ratio_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with lock:
        if not ratio_alerts:
            await update.message.reply_text("Список ratio пуст")
            return

        lines = []
        for i, alert in enumerate(ratio_alerts, start=1):
            lines.append(
                f"{i}. {alert['token1']} / {alert['token2']} >= {alert['ratio']}")
        text = "📋 Выберите номер соотношения для удаления:\n\n" + \
            "\n".join(lines)

    context.user_data['waiting_for_ratio_remove'] = True
    await update.message.reply_text(text)


async def process_ratio_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        index = int(update.message.text.strip()) - 1
    except ValueError:
        await update.message.reply_text("❌ Пожалуйста, введите число (номер соотношения).")
        context.user_data.pop('waiting_for_ratio_remove', None)
        return

    with lock:
        if index < 0 or index >= len(ratio_alerts):
            await update.message.reply_text("❌ Неверный номер. Попробуйте ещё раз.")
            context.user_data.pop('waiting_for_ratio_remove', None)
            return

        removed = ratio_alerts.pop(index)
        save_ratios()

    await update.message.reply_text(
        f"❌ Удалено:\n\n{removed['token1']} / {removed['token2']} >= {removed['ratio']}"
    )
    context.user_data.pop('waiting_for_ratio_remove', None)

# =========================================================
# CLEAR
# =========================================================


async def clear_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with lock:
        tokens.clear()
        ratio_alerts.clear()
        save_tokens()
        save_ratios()

    await update.message.reply_text("❌ Всё очищено", reply_markup=main_reply_markup)

# =========================================================
# MESSAGE HANDLER
# =========================================================


async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_text = update.message.text.strip()
    text = raw_text.upper()

    # Если ожидаем ввод номера для удаления соотношения
    if context.user_data.get('waiting_for_ratio_remove'):
        await process_ratio_remove(update, context)
        return

    # Меню
    if text == "📖 ПОМОЩЬ":
        await help_command(update, context)
        return
    if text == "📋 СПИСОК ТОКЕНОВ":
        await list_tokens(update, context)
        return
    if text == "📈 СООТНОШЕНИЯ":
        await list_ratios(update, context)
        return
    if text == "⬅️ НАЗАД":
        await update.message.reply_text("Главное меню", reply_markup=main_reply_markup)
        return
    if text == "❌ ОЧИСТИТЬ":
        await clear_all(update, context)
        return

    # Подменю токенов
    if text == "➕ ДОБАВИТЬ ТОКЕН":
        await update.message.reply_text("Введите токен:\n\nBTC, BTC/USDT или BTCUSDT")
        return
    if text == "➖ УДАЛИТЬ ТОКЕН":
        await remove_last_token(update, context)
        return

    # Подменю соотношений
    if text == "➕ ДОБАВИТЬ СООТНОШЕНИЕ":
        await update.message.reply_text("Введите:\n\nBTC ETH 20")
        return
    if text == "➖ УДАЛИТЬ СООТНОШЕНИЕ":
        await remove_ratio_start(update, context)
        return

    parts = text.split()

    # Добавление соотношения
    if len(parts) == 3:
        token1 = parts[0]
        token2 = parts[1]
        try:
            ratio = float(parts[2])
        except ValueError:
            await update.message.reply_text("Ошибка числа")
            return

        info1 = find_best_symbol(token1)
        info2 = find_best_symbol(token2)

        if not info1:
            await update.message.reply_text(f"Монета не найдена:\n{token1}")
            return
        if not info2:
            await update.message.reply_text(f"Монета не найдена:\n{token2}")
            return
        if ratio <= 0:
            await update.message.reply_text("Ratio должен быть > 0")
            return

        with lock:
            for existing in ratio_alerts:
                if (existing["token1"] == token1 and existing["token2"] == token2 and existing["ratio"] == ratio):
                    await update.message.reply_text("Такое ratio уже есть")
                    return
            ratio_alerts.append(
                {"token1": token1, "token2": token2, "ratio": ratio})
            save_ratios()

        await update.message.reply_text(f"✅ Добавлено\n\n{token1} / {token2} >= {ratio}")
        return

    # Добавление токена (нормализация)
    if len(parts) == 1:
        token_raw = raw_text
        normalized = normalize_token_input(token_raw)
        if normalized is None:
            await update.message.reply_text(
                "❌ Неверный формат или не-USDT пара.\n\n"
                "Используйте:\n"
                "• BTC\n"
                "• BTC/USDT\n"
                "• BTCUSDT"
            )
            return

        token = normalized.upper()

        forbidden = [
            "📖 ПОМОЩЬ", "📋 СПИСОК ТОКЕНОВ", "📈 СООТНОШЕНИЯ",
            "❌ ОЧИСТИТЬ", "⬅️ НАЗАД", "➕ ДОБАВИТЬ ТОКЕН",
            "➖ УДАЛИТЬ ТОКЕН", "➕ ДОБАВИТЬ СООТНОШЕНИЕ", "➖ УДАЛИТЬ СООТНОШЕНИЕ"
        ]
        if token in forbidden:
            return

        with lock:
            if token in tokens:
                await update.message.reply_text("Токен уже добавлен")
                return

        symbol_info = find_best_symbol(token)
        if not symbol_info:
            await update.message.reply_text(f"Монета не найдена:\n{token}")
            return

        price = get_price(symbol_info)
        if price is None:
            await update.message.reply_text("Ошибка получения цены")
            return

        with lock:
            if len(tokens) >= 100:
                await update.message.reply_text("Максимум 100 токенов")
                return
            tokens.append(token)
            save_tokens()

        await update.message.reply_text(
            f"✅ Добавлен\n\n"
            f"Биржа: {symbol_info['exchange']}\n"
            f"Symbol: {symbol_info['symbol']}\n"
            f"Цена: {price}"
        )
        return

    await update.message.reply_text("Неверная команда")

# =========================================================
# MAIN
# =========================================================


def main():
    logger.info("Загрузка symbols...")
    load_symbols()

    load_tokens()
    load_ratios()

    logger.info("Запуск monitor...")
    thread = threading.Thread(target=monitor)
    thread.daemon = True
    thread.start()

    logger.info("Запуск telegram...")
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(MessageHandler(filters.TEXT, message_handler))

    logger.info("Бот запущен")
    app.run_polling()


if __name__ == "__main__":
    main()
