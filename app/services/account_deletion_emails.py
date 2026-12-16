"""Branded plain-text and HTML emails for account deletion."""

from html import escape

DELETE_PAGE = "https://emotalker.com/delete-account.html"


def _layout(title: str, inner: str, preheader: str) -> str:
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><title>{escape(title)}</title></head>
<body style="margin:0;padding:0;background:#FFF3E8;font-family:Arial,Helvetica,sans-serif;color:#2A1238">
<div style="display:none;max-height:0;overflow:hidden">{escape(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#FFF3E8;padding:24px 12px"><tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;background:#ffffff;border-radius:20px;overflow:hidden;border:1px solid #F1DFE6">
<tr><td style="background:#1F0E2B;padding:22px 28px">
  <span style="font-size:24px;font-weight:800;color:#FF4D6D;letter-spacing:-.3px">&#10084;&#65039; Emo</span><span style="font-size:24px;font-weight:800;color:#FFF3E8">Talker</span>
</td></tr>
<tr><td style="height:4px;background:linear-gradient(90deg,#FFB020,#FF4D6D,#C2307F);background-color:#FF4D6D;font-size:0;line-height:0">&nbsp;</td></tr>
<tr><td style="padding:28px">{inner}</td></tr>
<tr><td style="padding:18px 28px;background:#FBF4F7;font-size:12px;line-height:1.5;color:#6B5476">
  Someone to talk to, anytime.<br>EmoTalker by BigNext Technologies, Bengaluru, India &middot; <a href="mailto:info@bignext.io" style="color:#C2307F">info@bignext.io</a>
</td></tr></table></td></tr></table></body></html>"""


def code_email(code: str) -> tuple[str, str, str]:
    subject = f"{code} is your EmoTalker account deletion code"
    text = f"""Your EmoTalker account deletion code is {code}

It expires in 10 minutes. Enter it on {DELETE_PAGE} to delete your EmoTalker account.

If you didn't ask to delete your account, ignore this email. Your account is safe and nothing will change.

Questions? Write to info@bignext.io
EmoTalker by BigNext Technologies"""
    inner = f"""<h1 style="margin:0 0 10px;font-size:22px;line-height:1.25;color:#2A1238">Confirm your account deletion</h1>
<p style="margin:0 0 20px;font-size:15px;line-height:1.55;color:#4A3354">Enter this code on the EmoTalker website to delete your account. It expires in <b>10 minutes</b>.</p>
<div style="margin:0 0 22px;padding:18px;border-radius:14px;background:#FFF3E8;border:1px solid #FFD9C2;text-align:center">
  <span style="font-family:'Courier New',monospace;font-size:34px;font-weight:700;letter-spacing:10px;color:#2A1238">{code}</span>
</div>
<p style="margin:0 0 8px;font-size:14px;line-height:1.55;color:#4A3354"><b>Didn't ask for this?</b> Ignore this email. Your account is safe and nothing will change.</p>
<p style="margin:0;font-size:13px;line-height:1.55;color:#6B5476">We'll never ask you for this code by phone or chat.</p>"""
    return subject, text, _layout("Account deletion code", inner, f"Your code is {code}. It expires in 10 minutes.")


def deleted_email() -> tuple[str, str, str]:
    subject = "Your EmoTalker account has been deleted"
    text = f"""Your EmoTalker account has been deleted. You've been signed out on every device and your profile has been removed.

Some records are kept for a limited time for legal, fraud and tax purposes, as explained at {DELETE_PAGE}

If you didn't do this, contact info@bignext.io straight away.
EmoTalker by BigNext Technologies"""
    inner = f"""<h1 style="margin:0 0 10px;font-size:22px;line-height:1.25;color:#2A1238">Your account has been deleted</h1>
<p style="margin:0 0 14px;font-size:15px;line-height:1.55;color:#4A3354">You've been signed out on every device and your profile has been removed from EmoTalker.</p>
<p style="margin:0 0 14px;font-size:14px;line-height:1.55;color:#4A3354">Some records are kept for a limited time for legal, fraud and tax purposes. <a href="{DELETE_PAGE}" style="color:#C2307F">See what we keep and for how long</a>.</p>
<p style="margin:0;font-size:14px;line-height:1.55;color:#4A3354"><b>Didn't do this?</b> Email <a href="mailto:info@bignext.io" style="color:#C2307F">info@bignext.io</a> straight away.</p>"""
    return subject, text, _layout("Account deleted", inner, "Your EmoTalker account has been deleted.")
