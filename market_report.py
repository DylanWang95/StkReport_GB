import yfinance as yf
import exchange_calendars
import math
import smtplib
from email.mime.text import MIMEText
from email.header import Header
from email.utils import formataddr
from datetime import date, datetime, timedelta, timezone
import pytz
import os
import sys
from dataclasses import dataclass
from typing import Optional
from history_store import CloseStore

STORE_PATH = os.environ.get('CLOSE_STORE_PATH', 'data/historical_closes.csv')
MARKET_CALENDARS = {
    '^DJI': 'XNYS', '^GSPC': 'XNYS', '^IXIC': 'XNYS',
    '^FTSE': 'XLON', '^FCHI': 'XPAR', '^GDAXI': 'XETR',
}
# European index publication can follow the continuous session close.
CLOSE_BUFFER_MINUTES = {'^FTSE': 5, '^FCHI': 15, '^GDAXI': 20}

def market_close_cutoff(symbol, target_date):
    calendar = exchange_calendars.get_calendar(MARKET_CALENDARS[symbol])
    day = target_date.isoformat()
    if not calendar.is_session(day):
        return None
    return calendar.session_close(day).to_pydatetime() + timedelta(
        minutes=CLOSE_BUFFER_MINUTES.get(symbol, 0)
    )


def delivery_enabled():
    # A date override is for rehearsal, not historical mail or cache backfill.
    return (os.environ.get('SEND_EMAIL', 'true').strip().lower() == 'true'
            and not os.environ.get('INPUT_TEST_DATE', '').strip())

# --- 1. 基础配置 ---
MARKETS = {
    'US': [
        {'symbol': '^DJI',  'name': '道指', 'full_name': '道指', 'tz': 'America/New_York'},
        {'symbol': '^GSPC', 'name': '标普500', 'full_name': '标普500指数', 'tz': 'America/New_York'},
        {'symbol': '^IXIC', 'name': '纳指', 'full_name': '纳指', 'tz': 'America/New_York'}
    ],
    'EU': [
        {'symbol': '^FTSE', 'name': '英国富时', 'full_name': '英国富时100指数', 'country': '英国', 'tz': 'Europe/London'},
        {'symbol': '^FCHI', 'name': '法国CAC',  'full_name': '法国CAC40指数', 'country': '法国', 'tz': 'Europe/Paris'},
        {'symbol': '^GDAXI', 'name': '德国DAX',  'full_name': '德国DAX指数', 'country': '德国', 'tz': 'Europe/Berlin'}
    ]
}

# Allow only a few cents of quote-field/float rounding, not a relative
# 0.10% gap that can change the displayed daily percentage.
PRICE_TOLERANCE_POINTS = 0.03
OFFICIAL_CLOSE_SOURCES = {
    '^FTSE': 'lse_official', '^FCHI': 'euronext_official',
    '^GDAXI': 'deutsche_boerse_official',
}
VERIFIED = 'VERIFIED'
HOLIDAY = 'HOLIDAY'


@dataclass
class MarketRecord:
    index_name: str
    target_date: date
    expected_previous: Optional[date] = None
    hist_t_close: Optional[float] = None
    hist_t1_close: Optional[float] = None
    snap_datetime: Optional[datetime] = None
    snap_last_price: Optional[float] = None
    snap_prev_close: Optional[float] = None
    final_status: str = 'PENDING'
    final_close: Optional[float] = None
    final_previous: Optional[float] = None
    final_change_pct: Optional[float] = None
    final_source: Optional[str] = None
    detail: str = ''


def get_us_eastern_target_date():
    """获取绝对的交易目标日期 (美东锚点)"""
    input_date = os.environ.get('INPUT_TEST_DATE')
    if input_date and input_date.strip():
        try:
            return datetime.strptime(input_date.strip(), "%Y-%m-%d").date()
        except ValueError: pass

    us_eastern = pytz.timezone('US/Eastern')
    now_est = datetime.now(us_eastern)
    target_date = now_est.date()
    
    if now_est.weekday() == 5: target_date -= timedelta(days=1)
    elif now_est.weekday() == 6: target_date -= timedelta(days=2)

    return target_date

def valid_price(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def agrees(a, b):
    return abs(a - b) <= PRICE_TOLERANCE_POINTS + 1e-9


def agrees_with_previous_quote(dated_price, quoted_previous):
    # Yahoo's previous-close snapshot sometimes rounds to tenths, even when
    # the dated daily bar gives cents. Compare at that precision, but never
    # use the rounded quote itself as the denominator.
    tolerance = 0.05 if quoted_previous == round(quoted_previous, 1) else PRICE_TOLERANCE_POINTS
    return abs(dated_price - quoted_previous) <= tolerance + 1e-9


def is_official(symbol, row):
    return row is not None and OFFICIAL_CLOSE_SOURCES.get(symbol) == row['source']


def process_market(market_info, target_date, close_store=None, *, now_utc=None):
    """Require a final price for T, and a price tied to the exact T-1 session."""
    symbol = market_info['symbol']
    market_tz = pytz.timezone(market_info['tz'])
    rec = MarketRecord(market_info['name'], target_date)

    def finish(status, detail=''):
        rec.final_status, rec.detail = status, detail
        print(f"[{symbol}] {status} T={target_date} T-1={rec.expected_previous} "
              f"报价时间={rec.snap_datetime} 收盘={rec.final_close} "
              f"昨收={rec.final_previous} 来源={rec.final_source} {detail}")
        return rec

    now_utc = now_utc or datetime.now(timezone.utc)
    cutoff = market_close_cutoff(symbol, target_date)
    if cutoff is None:
        return finish(HOLIDAY, '交易所日历休市')
    if now_utc < cutoff:
        return finish('PENDING', '尚未到正式收盘取数时间')

    calendar = exchange_calendars.get_calendar(MARKET_CALENDARS[symbol])
    previous = calendar.previous_session(target_date.isoformat()).date()
    rec.expected_previous = previous
    rows = close_store.rows if close_store is not None else {}
    stored_today = rows.get((symbol, target_date))
    stored_prev = rows.get((symbol, previous))
    ticker = yf.Ticker(symbol)

    # Fetch exactly the session range; a skipped daily row is never substituted
    # by the immediately preceding available row.
    try:
        daily = ticker.history(start=previous, end=target_date + timedelta(days=1),
                               auto_adjust=False, prepost=False)
        if not daily.empty:
            prices = {}
            for ts, raw in daily['Close'].items():
                local_ts = ts.astimezone(market_tz) if ts.tzinfo is not None else ts
                day = local_ts.date()
                if day in prices:
                    raise ValueError(f'日线交易日重复: {day}')
                prices[day] = valid_price(raw)
            rec.hist_t_close = prices.get(target_date)
            rec.hist_t1_close = prices.get(previous)
    except Exception as exc:
        print(f"[{symbol}] 日线不可用: {exc}")

    try:
        quote = ticker.info
        trade_ts = quote.get('regularMarketTime')
        if trade_ts is not None:
            rec.snap_datetime = datetime.fromtimestamp(trade_ts, timezone.utc).astimezone(market_tz)
            if rec.snap_datetime.date() == target_date and cutoff <= rec.snap_datetime <= now_utc:
                rec.snap_last_price = valid_price(quote.get('regularMarketPrice'))
                rec.snap_prev_close = valid_price(quote.get('regularMarketPreviousClose'))
    except Exception as exc:
        print(f"[{symbol}] 常规报价不可用: {exc}")

    # A date-only daily bar might have been generated while trading was active.
    # A previously audited exchange close is the only fallback without a
    # post-cutoff regular quote; legacy Yahoo cache entries cannot qualify.
    if is_official(symbol, stored_today):
        close, source = stored_today['close'], stored_today['source']
        if rec.snap_last_price is not None and not agrees(close, rec.snap_last_price):
            return finish('MISMATCH_ERROR', '正式收盘价与收盘后报价不一致')
    elif rec.snap_last_price is not None:
        close, source = rec.snap_last_price, 'yahoo_post_close'
        if rec.hist_t_close is not None and not agrees(close, rec.hist_t_close):
            return finish('MISMATCH_ERROR', '日线与收盘后报价不一致')
    else:
        return finish('PENDING', '缺当日收盘后报价或已核验的交易所正式收盘价')

    if stored_today is not None and not agrees(close, stored_today['close']):
        return finish('MISMATCH_ERROR', '当日底库与已确认收盘价冲突，需核验修正')

    dated_prev = rec.hist_t1_close
    quote_prev = rec.snap_prev_close
    # Some quote windows roll previousClose to today's close after the bell.
    # Do not use such a value to override a price backed by the exact date.
    if quote_prev is not None and agrees(quote_prev, close):
        quote_prev = None
    if stored_prev is not None:
        prior = stored_prev['close']
        if ((dated_prev is not None and not agrees(prior, dated_prev))
                or (quote_prev is not None and not agrees_with_previous_quote(prior, quote_prev))):
            return finish('PREV_CLOSE_UNVERIFIED',
                          f'昨收冲突：底库={prior}，有日期的日线={dated_prev}，常规昨收={quote_prev}')
        if (dated_prev is None and not is_official(symbol, stored_prev)
                and not (stored_prev['source'] == 'yahoo_post_close'
                         and quote_prev is not None and agrees_with_previous_quote(prior, quote_prev))):
            return finish('PREV_CLOSE_UNVERIFIED', '底库昨收缺少足够证据')
    elif dated_prev is not None:
        prior = dated_prev
        if quote_prev is not None and not agrees_with_previous_quote(prior, quote_prev):
            return finish('PREV_CLOSE_UNVERIFIED', '上一个交易日日线与常规昨收冲突')
    else:
        return finish('PREV_CLOSE_UNVERIFIED', '缺少上一个交易日的确切收盘价')

    rec.final_close, rec.final_source = close, source
    rec.final_previous = prior
    rec.final_change_pct = (close - prior) / prior
    return finish(VERIFIED)


def format_change_text(name, change_amt, change_pct):
    displayed = f"{abs(change_pct)*100:.2f}"
    if displayed == "0.00":
        return f"{name}收平"
    status = "收涨" if change_pct > 0 else "收跌"
    return f"{name}{status}{displayed}%"

def main():
    if os.environ.get('NO_SEND_REASON'):
        print(f"📭 本次仅打印、不发信：{os.environ['NO_SEND_REASON']}")
    target_date = get_us_eastern_target_date()
    date_str_cn = f"{target_date.year}年{target_date.month}月{target_date.day}日"
    
    print(f"\n🚀 === 自动化日报生成流水线启动 | 美东锚点: {target_date} ===")
    
    now_utc = datetime.now(timezone.utc)
    market_list = MARKETS['US'] + MARKETS['EU']
    not_ready = []
    for market in market_list:
        cutoff = market_close_cutoff(market['symbol'], target_date)
        if cutoff is not None and now_utc < cutoff:
            not_ready.append(f"{market['symbol']} {cutoff.isoformat()}")
    if not_ready:
        print("⏳ 尚未到正式收盘取数时间，本次不生成日报、不写底库、不发信："
              + "；".join(not_ready))
        return

    send_email_enabled = delivery_enabled()
    report_data = []
    global_blocking_flag = False
    close_store = CloseStore(STORE_PATH)
    records = []
    
    # --- 1. 处理美股 ---
    us_phrases = []
    us_closed_count = 0
    for m in MARKETS['US']:
        rec = process_market(m, target_date, close_store, now_utc=now_utc)
        records.append((m, rec))
        
        if rec.final_status not in (VERIFIED, HOLIDAY):
            global_blocking_flag = True
            
        if rec.final_status == VERIFIED:
            change_amt = rec.final_close - rec.final_previous
            text = format_change_text(m['full_name'], change_amt, rec.final_change_pct)
            us_phrases.append(text)
            color = "#ff0000" if change_amt > 0 else "#008000"
            report_data.append([m['full_name'], f"{rec.final_close:,.2f}", f"{change_amt:+.2f}", f"{rec.final_change_pct*100:+.2f}%", color])
        elif rec.final_status == "HOLIDAY":
            us_closed_count += 1
            report_data.append([m['full_name'], "-", "-", "因节假日休市", "gray"])

    us_summary = "美股因节假日休市" if us_closed_count == len(MARKETS['US']) else "美股" + "，".join(us_phrases)

    # --- 2. 处理欧股 ---
    eu_phrases = []
    eu_closed_count = 0
    for m in MARKETS['EU']:
        rec = process_market(m, target_date, close_store, now_utc=now_utc)
        records.append((m, rec))
        
        if rec.final_status not in (VERIFIED, HOLIDAY):
            global_blocking_flag = True
            
        if rec.final_status == VERIFIED:
            change_amt = rec.final_close - rec.final_previous
            text = format_change_text(m['full_name'], change_amt, rec.final_change_pct)
            eu_phrases.append(text)
            color = "#ff0000" if change_amt > 0 else "#008000"
            report_data.append([m['full_name'], f"{rec.final_close:,.2f}", f"{change_amt:+.2f}", f"{rec.final_change_pct*100:+.2f}%", color])
        elif rec.final_status == "HOLIDAY":
            eu_closed_count += 1
            eu_phrases.append(f"{m['country']}因节假日休市")
            report_data.append([m['full_name'], "-", "-", "因节假日休市", "gray"])

    eu_summary = "欧洲方面因节假日休市" if eu_closed_count == len(MARKETS['EU']) else "欧洲方面，" + "，".join(eu_phrases)

    # --- 3. 熔断与全局拦截 ---
    if global_blocking_flag:
        print("\n" + "❌"*20)
        print("🚨 触发全局熔断！收盘数据缺失、价格冲突或上一交易日无法确认，已主动阻断发信防止错误数据外发。")
        print("❌"*20 + "\n")
        sys.exit(1)

    if send_email_enabled:
        for market, rec in records:
            if rec.final_status == VERIFIED:
                close_store.add_if_missing(market['symbol'], target_date,
                                           rec.final_close, rec.final_source)
        close_store.save()

    if us_closed_count + eu_closed_count == len(MARKETS['US']) + len(MARKETS['EU']):
        print(f"\n💤 结论: {target_date} 全球主要市场均因节假日休市，跳过邮件发送流程。")
        return

    # --- 4. 生成最终文案并发送 ---
    final_text = f"境外股市运行情况。当地时间{date_str_cn}，{us_summary}。{eu_summary}。"
    
    print("\n" + "="*40)
    print("📝 最终报表摘要 (准备发信)：")
    print(final_text)
    print("="*40 + "\n")

    subject = f"境外股市运行情况-{date_str_cn}"
    
    if not send_email_enabled:
        print("🧪 TEST MODE：报表计算与数据校验已完成，本次不写底库、不发送邮件。")
        print(f"🧪 原本邮件主题：{subject}")
        return
    
    send_email_html(subject, final_text, report_data, date_str_cn)

def send_email_html(subject, summary, table_rows, date_str):
    sender = os.environ.get('MAIL_USERNAME', '').strip()
    password = os.environ.get('MAIL_PASSWORD', '').strip()
    smtp_server = os.environ.get('MAIL_SERVER', '').strip()
    
    if not sender or not password or not smtp_server:
        message = "发信配置不完整：需要 MAIL_USERNAME、MAIL_PASSWORD 和 MAIL_SERVER。"
        print(f"❌ {message}")
        if os.environ.get('GITHUB_ACTIONS') == 'true':
            raise RuntimeError(message)
        print("⚠️ 本地测试模式：跳过发信。")
        return

    receivers_str = os.environ.get('MAIL_RECEIVER', '')
    receivers = [r.strip() for r in receivers_str.split(',') if r.strip()]
    if not receivers:
        raise RuntimeError("发信配置错误：MAIL_RECEIVER 不能为空。")
    smtp_port = int(os.environ.get('MAIL_PORT', 587))

    email_body = f"<div style=\"font-family: Arial, sans-serif; color: #333; line-height: 1.8;\"><p>{summary}</p></div>"
    msg = MIMEText(email_body, 'html', 'utf-8')
    msg['From'] = formataddr(("境外股市情况", sender))
    msg['To'] = ",".join(receivers)
    msg['Subject'] = Header(subject, 'utf-8')

    try:
        print(f"📧 连接 {smtp_server}:{smtp_port} 并发送至 {len(receivers)} 个订阅者...")
        server = smtplib.SMTP(smtp_server, smtp_port, timeout=30)
        server.starttls()
        server.login(sender, password)
        refused = server.sendmail(sender, receivers, msg.as_string())
        # SMTP 接受任何收件人即记录，避免部分发送失败后重跑造成重复邮件。
        if len(refused) < len(receivers) and os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
                output.write('mail_sent=true\n')
        try:
            server.quit()
        except Exception as cleanup_error:
            print(f"⚠️ SMTP已接受邮件，关闭连接失败：{cleanup_error}")
        if refused:
            raise RuntimeError(f"部分发送失败：{len(refused)} 位收件人被SMTP拒绝。")
        print("✅ 邮件群发成功（SMTP已接受）！")
    except Exception as e:
        print(f"❌ 发信失败: {e}")
        raise

if __name__ == "__main__":
    main()
