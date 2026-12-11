"""
alerts.py
---------
Sends bot alerts by email only (HTML + plain-text fallback).

Four kinds of mail:
  send_trade_alert(data)   ENTER NOW alert, formatted card with entry/SL/target/RSI
  send_report(subject, text)         daily market report (monospace, keeps columns)
  send_notice(subject, msg, level)   bot status: started, errors, cap reached
  send_alert(subject, message)       plain alert (kept for older code)

Settings come from .env: SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD,
ALERT_EMAIL_TO (comma-separate several addresses).
For Gmail use smtp.gmail.com / 587 and an App Password.
"""

import html
import os
import smtplib
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid

from dotenv import load_dotenv

load_dotenv()

SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
ALERT_EMAIL_TO = [a.strip() for a in os.getenv("ALERT_EMAIL_TO", "").split(",") if a.strip()]

# Verdict keyword -> (background, text colour)
_VERDICT_COLOURS = {
    "CONFIRMED": ("#e6f4ea", "#137333"),
    "STRETCHED": ("#fef7e0", "#b06000"),
    "CAUTION":   ("#fef7e0", "#b06000"),
    "AGAINST":   ("#fce8e6", "#c5221f"),
    "NEUTRAL":   ("#f1f3f4", "#3c4043"),
    "NO DATA":   ("#f1f3f4", "#5f6368"),
}
_LEVEL_COLOURS = {"info": "#1a73e8", "warn": "#b06000", "error": "#c5221f"}


# ---------------------------------------------------------------
# Transport
# ---------------------------------------------------------------
def send_email(subject: str, text: str, html_body: str | None = None,
               priority_high: bool = False) -> bool:
    if not (SMTP_HOST and SMTP_USER and SMTP_PASSWORD and ALERT_EMAIL_TO):
        print("[alerts] Email not configured, skipping.")
        return False
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = ", ".join(ALERT_EMAIL_TO)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    if priority_high:
        msg["X-Priority"] = "1"
        msg["Importance"] = "High"
    msg.attach(MIMEText(text, "plain", "utf-8"))
    if html_body:
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    for attempt in (1, 2):
        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
                server.starttls()
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.sendmail(SMTP_USER, ALERT_EMAIL_TO, msg.as_string())
            return True
        except smtplib.SMTPAuthenticationError as e:
            print(f"[alerts] Email login rejected -- check SMTP_USER / App Password: {e}")
            return False
        except Exception as e:
            print(f"[alerts] Email error (attempt {attempt}): {e}")
    return False


# ---------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------
def _e(v) -> str:
    return html.escape("" if v is None else str(v))


_FOOTER = ("Automated alert from your volume bot. Alerts only, no orders are placed. "
           "Not investment advice -- confirm on the chart before acting.")


def _wrap(inner: str, accent: str, width: int = 560, footer: str = _FOOTER) -> str:
    return f"""<!DOCTYPE html><html><body style="margin:0;padding:16px;background:#f6f8fa;
font-family:Segoe UI,Roboto,Arial,sans-serif;color:#202124;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
 style="max-width:{width}px;margin:0 auto;background:#ffffff;border-radius:10px;
 border-top:5px solid {accent};box-shadow:0 1px 3px rgba(0,0,0,.12);">
<tr><td style="padding:20px 22px;">{inner}</td></tr></table>
<p style="max-width:{width}px;margin:10px auto 0;font-size:11px;color:#80868b;text-align:center;">
{_e(footer)}</p></body></html>"""


def _row(label, value, bold=False):
    w = "600" if bold else "400"
    return (f'<tr><td style="padding:6px 0;color:#5f6368;font-size:13px;width:42%;">{_e(label)}</td>'
            f'<td style="padding:6px 0;font-size:14px;font-weight:{w};">{_e(value)}</td></tr>')


def render_trade_html(d: dict) -> str:
    verdict = d.get("rsi_verdict") or ""
    key = next((k for k in _VERDICT_COLOURS if verdict.startswith(k)), "NO DATA")
    vbg, vfg = _VERDICT_COLOURS[key]
    side_colour = "#137333" if d["option_type"] == "CE" else "#c5221f"

    rsi_section = ""
    if d.get("rsi") is not None:
        rsi_section = f"""
<h3 style="margin:18px 0 6px;font-size:13px;color:#5f6368;text-transform:uppercase;letter-spacing:.5px;">
Momentum ({_e(d.get('rsi_interval', ''))})</h3>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
{_row("RSI(14)", f"{d['rsi']}  (prev {d.get('rsi_prev')})", True)}
{_row("Regime / zone", f"{d.get('rsi_regime')} / {d.get('rsi_zone')}")}
{_row("EMA(20)", f"{d.get('ema')}  (spot {'above' if d.get('above_ema') else 'below'})")}
{_row("Divergence", d.get('divergence') or "none")}
</table>"""
    elif verdict:
        rsi_section = f'<p style="font-size:13px;color:#5f6368;">RSI: unavailable</p>'

    verdict_badge = (f'<div style="margin:14px 0 4px;padding:10px 12px;border-radius:6px;'
                     f'background:{vbg};color:{vfg};font-weight:600;font-size:14px;">'
                     f'RSI verdict: {_e(verdict)}</div>') if verdict else ""

    lot_line = ""
    if d.get("lot_size"):
        lot_line = _row("Lot size / 1 lot cost",
                        f"{d['lot_size']}  /  Rs {d['entry'] * d['lot_size']:,.0f}")

    box_w = "33%" if d.get("target") else "50%"
    target_box = ""
    if d.get("target"):
        target_box = f"""<td style="width:10px;"></td>
<td style="background:#e6f4ea;border-radius:8px;padding:12px;text-align:center;width:33%;">
 <div style="font-size:12px;color:#137333;">{"T1" if d.get("targets") else "TARGET"} (+{_e(d.get('target_pct'))}%)</div>
 <div style="font-size:22px;font-weight:700;color:#137333;">{_e(d['target'])}</div></td>"""

    extra_rows = ""
    if d.get("targets"):
        for k, pct, price, rs in d["targets"]:
            money = f"  (+Rs {rs:,} per lot)" if rs not in (None, "") else ""
            extra_rows += _row(f"Target T{k} (+{pct:.0f}%)", f"{price}{money}", k == 1)
    for k, pts, price, rs in d.get("point_targets") or []:
        money = f"  (+Rs {rs:,} per lot)" if rs not in (None, "") else ""
        extra_rows += _row(f"Point target P{k} (+{pts:g} pts)", f"{price}{money}")
    if d.get("sl_rs_per_lot") not in (None, ""):
        extra_rows += _row("Stoploss per lot", f"Rs {d['sl_rs_per_lot']:,}")
    if d.get("breakout"):
        extra_rows += _row("Breakout", d["breakout"], d["breakout"] == "CONFIRMED")
    if d.get("bid") and d.get("ask"):
        spread = d["ask"] - d["bid"]
        pct = f" ({spread / d['entry'] * 100:.2f}%)" if d.get("entry") else ""
        extra_rows += _row("Bid / Ask / spread", f"{d['bid']} / {d['ask']} / {spread:.2f}{pct}")
        if d.get("lot_size"):
            lot = d.get("depth_lot") or d["lot_size"]
            extra_rows += _row("Depth (bid / ask lots)",
                               f"{(d.get('bid_qty') or 0) // lot} / {(d.get('ask_qty') or 0) // lot}")
    if d.get("slot"):
        extra_rows += _row("Alert slot", d["slot"])

    inner = f"""
<div style="font-size:12px;color:#5f6368;letter-spacing:.5px;text-transform:uppercase;">
{_e(d.get('index'))} volume bot &middot; {_e(d.get('time'))}</div>
<h1 style="margin:6px 0 2px;font-size:24px;">ENTER NOW:
<span style="color:{side_colour};">BUY {_e(d['strike'])}{_e(d['option_type'])}</span></h1>
<div style="font-size:13px;color:#5f6368;">{_e(d['tradingsymbol'])} &middot; expiry {_e(d.get('expiry'))}</div>

<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:16px;">
<tr>
<td style="background:#f1f3f4;border-radius:8px;padding:12px;text-align:center;width:{box_w};">
 <div style="font-size:12px;color:#5f6368;">ENTRY</div>
 <div style="font-size:22px;font-weight:700;">{_e(d['entry'])}</div></td>
<td style="width:10px;"></td>
<td style="background:#fce8e6;border-radius:8px;padding:12px;text-align:center;width:{box_w};">
 <div style="font-size:12px;color:#c5221f;">STOPLOSS (-{_e(d['sl_pct'])}%)</div>
 <div style="font-size:22px;font-weight:700;color:#c5221f;">{_e(d['stoploss'])}</div></td>
{target_box}
</tr></table>
{verdict_badge}

<h3 style="margin:18px 0 6px;font-size:13px;color:#5f6368;text-transform:uppercase;letter-spacing:.5px;">
Why this alert</h3>
<p style="margin:0 0 8px;font-size:14px;">{_e(d.get('note'))}</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
{_row("Move since open", f"{d['move_pct']:+.1f}%", True)}
{_row("Volume today", f"{d['volume']:,}")}
{_row("Spot", f"{d['spot']:.2f}")}
{lot_line}
{extra_rows}
{_row("Active window", "YES" if d.get('window_ok') else "NO")}
{_row("Alerts today", f"{d.get('alert_no')} of {d.get('max_alerts')}")}
</table>
{rsi_section}"""
    return _wrap(inner, side_colour)


def render_call_html(c: dict) -> str:
    act = c.get("action", "STAND ASIDE")
    if c.get("option_type") == "CE":
        accent = "#137333"
    elif c.get("option_type") == "PE":
        accent = "#c5221f"
    else:
        accent = "#5f6368"

    if c.get("entry"):
        lot = c.get("lot_size")
        boxes = f"""
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:14px;">
<tr>
<td style="background:#f1f3f4;border-radius:8px;padding:10px;text-align:center;">
 <div style="font-size:11px;color:#5f6368;">ENTRY</div>
 <div style="font-size:20px;font-weight:700;">{_e(c['entry'])}</div></td>
<td style="width:8px;"></td>
<td style="background:#fce8e6;border-radius:8px;padding:10px;text-align:center;">
 <div style="font-size:11px;color:#c5221f;">STOPLOSS</div>
 <div style="font-size:20px;font-weight:700;color:#c5221f;">{_e(c['stoploss'])}</div></td>
<td style="width:8px;"></td>
<td style="background:#e6f4ea;border-radius:8px;padding:10px;text-align:center;">
 <div style="font-size:11px;color:#137333;">TARGET</div>
 <div style="font-size:20px;font-weight:700;color:#137333;">{_e(c['target'])}</div></td>
</tr></table>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
{_row("Contract", c.get("tradingsymbol"))}
{_row("1 lot cost", f"Rs {c['entry'] * lot:,.0f} ({lot} qty)") if lot else ""}
{_row("Implied volatility", f"{c['iv']}%" if c.get("iv") else "n/a")}
{_row("Time decay", c.get("theta_note") or c.get("decay_note"))}
{_row("Room to run", c.get("room"))}
</table>"""
    else:
        boxes = (f'<p style="margin:14px 0;padding:12px;background:#f1f3f4;border-radius:8px;'
                 f'font-size:14px;">{_e(c.get("reason"))}</p>')

    rows = ""
    for name, score, note in c.get("inputs", []):
        colour = "#137333" if score > 0 else "#c5221f" if score < 0 else "#5f6368"
        rows += (f'<tr><td style="padding:7px 0;font-size:13px;width:34%;vertical-align:top;">'
                 f'<b>{_e(name)}</b><br><span style="color:{colour};font-weight:600;">'
                 f'{score:+d}</span></td>'
                 f'<td style="padding:7px 0;font-size:13px;line-height:1.5;">{_e(note)}</td></tr>')

    news = ""
    if c.get("headlines"):
        items = "".join(
            f'<li style="margin:3px 0;font-size:12px;line-height:1.45;">{_e(h["title"])} '
            f'<span style="color:#80868b;">({_e(h["feed"])}, {h["score"]:+d})</span></li>'
            for h in c["headlines"])
        news = (f'<h3 style="margin:16px 0 4px;font-size:13px;color:#5f6368;'
                f'text-transform:uppercase;letter-spacing:.5px;">Headlines</h3>'
                f'<ul style="margin:0;padding-left:18px;">{items}</ul>')

    inner = f"""
<div style="font-size:12px;color:#5f6368;letter-spacing:.5px;text-transform:uppercase;">
Scheduled call {_e(c.get('slot'))} &middot; {_e(c.get('time'))}</div>
<h1 style="margin:6px 0 2px;font-size:24px;color:{accent};">{_e(act)}</h1>
<div style="font-size:13px;color:#5f6368;">Spot {c.get('spot', 0):.2f} &middot; expiry
{_e(c.get('expiry'))} &middot; combined score {c.get('score', 0):+d}</div>
{boxes}
<h3 style="margin:18px 0 4px;font-size:13px;color:#5f6368;text-transform:uppercase;
letter-spacing:.5px;">What each input says</h3>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>
<p style="margin:12px 0 0;font-size:13px;color:#3c4043;">{_e(c.get('vix_note'))}<br>
<b>Time decay: {_e(c.get('decay_label'))}</b> -- {_e(c.get('decay_note'))}</p>
{news}"""
    return _wrap(inner, accent)


def render_call_text(c: dict) -> str:
    lines = [f"{c.get('action')}  (scheduled call {c.get('slot')})",
             f"Spot {c.get('spot', 0):.2f} | expiry {c.get('expiry')} | "
             f"combined score {c.get('score', 0):+d}"]
    if c.get("entry"):
        lines += [f"Entry {c['entry']} | SL {c['stoploss']} | Target {c['target']}",
                  f"Contract {c.get('tradingsymbol')}",
                  f"IV {c.get('iv')}% | {c.get('theta_note') or ''}",
                  f"{c.get('room')}"]
    else:
        lines.append(c.get("reason", ""))
    lines.append("")
    for name, score, note in c.get("inputs", []):
        lines.append(f"[{score:+d}] {name}: {note}")
    lines += ["", c.get("vix_note", ""),
              f"Time decay: {c.get('decay_label')} -- {c.get('decay_note')}"]
    if c.get("headlines"):
        lines.append("")
        lines.append("Headlines:")
        lines += [f" - {h['title']} ({h['feed']}, {h['score']:+d})" for h in c["headlines"]]
    return "\n".join(lines)


def send_call(prefix: str, c: dict):
    """Scheduled briefing mail: a CE/PE call or a STAND ASIDE."""
    subject = f"{prefix} {c.get('slot')} call: {c.get('action')} (score {c.get('score', 0):+d})"
    text = render_call_text(c)
    print(f"[CALL] {subject}\n{text}\n")
    send_email(subject, text, render_call_html(c),
               priority_high=bool(c.get("entry")))


def render_notice_html(title: str, message: str, level: str = "info") -> str:
    colour = _LEVEL_COLOURS.get(level, _LEVEL_COLOURS["info"])
    body = "<br>".join(_e(line) for line in message.splitlines())
    inner = (f'<div style="font-size:12px;color:{colour};font-weight:600;text-transform:uppercase;'
             f'letter-spacing:.5px;">{_e(level)} &middot; {datetime.now():%d %b %Y %H:%M:%S}</div>'
             f'<h2 style="margin:6px 0 12px;font-size:19px;">{_e(title)}</h2>'
             f'<div style="font-size:14px;line-height:1.55;">{body}</div>')
    return _wrap(inner, colour)


def render_report_html(title: str, text: str) -> str:
    """Daily report: keep the plain-text layout (aligned columns) in monospace."""
    inner = (f'<h2 style="margin:0 0 12px;font-size:19px;">{_e(title)}</h2>'
             f'<pre style="margin:0;font-family:Consolas,Menlo,monospace;font-size:12.5px;'
             f'line-height:1.45;white-space:pre-wrap;word-break:break-word;">{_e(text)}</pre>')
    return _wrap(inner, "#1a73e8", width=780,
                 footer="Automated daily market report. Not investment advice.")


# ---------------------------------------------------------------
# Public API used by the watcher
# ---------------------------------------------------------------
def send_alert(subject: str, message: str):
    """Plain-text email alert. Kept for older code."""
    print(f"[ALERT] {subject}\n{message}\n")
    send_email(subject, message)


def send_trade_alert(subject: str, text: str, data: dict):
    """ENTER NOW alert: formatted HTML email, high priority."""
    print(f"[ALERT] {subject}\n{text}\n")
    send_email(subject, text, render_trade_html(data), priority_high=True)


def send_notice(subject: str, message: str, level: str = "info"):
    """Bot status mail: started, repeated errors, daily cap reached, stopped."""
    print(f"[NOTICE:{level}] {subject}\n{message}\n")
    send_email(subject, message, render_notice_html(subject, message, level),
               priority_high=(level == "error"))


def send_report(subject: str, text: str) -> bool:
    """Daily market report mail (daily_report.py)."""
    return send_email(subject, text, render_report_html(subject, text))
