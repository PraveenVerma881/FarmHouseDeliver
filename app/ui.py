"""Compact server-rendered role UI. Local OTP delivery is console-only in development."""
from __future__ import annotations

import hashlib
import hmac
import asyncio
import smtplib
import urllib.parse
import urllib.request
from email.message import EmailMessage
import json
import html
import logging
import math
import os
import re
import secrets
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
from app.driver_allocation import (
    ensure_driver_profile,
    release_driver_capacity_for_order,
    respond_to_assignment_atomic,
)
from app.fulfillment import quote_basket, queue_order_route, release_order_offers
from app.geocoding import geocode_address, reverse_geocode_point
from app.cache import delete_keys, get_json, set_json
from app.payments import PaymentProviderError, create_razorpay_order, fetch_razorpay_payment, razorpay_configured, razorpay_key_id, verify_checkout_signature
from app.schemas import PlanningJobCreate
from fastapi import APIRouter, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

log = logging.getLogger("fresh_produce_ui")
router = APIRouter()


def otp_digest(code: str) -> str:
    pepper = os.getenv("SESSION_SECRET") or os.getenv("API_KEY") or "local-development-only"
    return hmac.new(pepper.encode(), code.encode(), hashlib.sha256).hexdigest()


def is_image(content_type: str, data: bytes) -> bool:
    return (
        content_type == "image/jpeg" and data.startswith(b"\xff\xd8\xff")
        or content_type == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n")
        or content_type == "image/webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    )


def valid_quantity(value: Decimal, allow_zero: bool = False) -> bool:
    minimum = Decimal("0") if allow_zero else Decimal("0.001")
    return value.is_finite() and value >= minimum and value.as_tuple().exponent >= -3 and value.adjusted() < 9


def parse_farmer_product_form(form: Any) -> tuple[str, str, str, Decimal, Decimal, date]:
    name = str(form.get("name", "")).strip()[:120]
    category = str(form.get("category", "")).strip()[:80]
    unit = str(form.get("unit", "kg")).strip()[:24]
    if not name:
        raise HTTPException(422, "Enter a product name")
    if not category:
        raise HTTPException(422, "Enter a product category")
    if not unit:
        raise HTTPException(422, "Enter a unit such as kg or bunch")

    try:
        quantity = Decimal(str(form.get("quantity", "")).strip())
    except (InvalidOperation, ValueError):
        raise HTTPException(422, "Available quantity must be a number") from None
    if not valid_quantity(quantity):
        raise HTTPException(422, "Available quantity must be at least 0.001 with no more than 3 decimal places")

    try:
        price = Decimal(str(form.get("price", "")).strip())
    except (InvalidOperation, ValueError):
        raise HTTPException(422, "Price per unit must be a number") from None
    if not price.is_finite() or price <= 0 or price > Decimal("100000") or price.as_tuple().exponent < -2:
        raise HTTPException(422, "Price per unit must be greater than ₹0 and no more than ₹100,000, with up to 2 decimal places")

    try:
        harvest = date.fromisoformat(str(form.get("harvest_date", "")).strip())
    except ValueError:
        raise HTTPException(422, "Choose a valid harvest date") from None
    if harvest < date.today():
        raise HTTPException(422, "Harvest date cannot be before today")
    return name, category, unit, quantity, price, harvest


def esc(value) -> str:
    return html.escape(str(value if value is not None else ""))


def workspace_url(request: Request, role: str) -> str | None:
    setting = f"{role.upper()}_WORKSPACE_URL"
    configured = os.getenv(setting, "").strip()
    if configured:
        parsed = urllib.parse.urlsplit(configured)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise RuntimeError(f"{setting} must be an absolute http(s) URL")
        if os.getenv("APP_ENV") == "production" and parsed.scheme != "https":
            raise RuntimeError(f"{setting} must use https when APP_ENV=production")
        return parsed._replace(path="/ui", query="", fragment="").geturl()

    hostname = (request.url.hostname or "").lower()
    if hostname == "localhost" or hostname.endswith(".localhost") or hostname == "127.0.0.1":
        port = f":{request.url.port}" if request.url.port else ""
        return f"{request.url.scheme}://{role}.localhost{port}/ui"
    return None


def workspace_links(request: Request, roles: list[str]) -> str:
    links = []
    for role in roles:
        url = workspace_url(request, role)
        if url:
            label = {"customer": "customer", "farmer": "farmer", "driver": "delivery agent"}.get(role, role)
            links.append(
                f'<a class="secondary" target="_blank" rel="noopener noreferrer" '
                f'href="{esc(url)}">Open {label} workspace in a new tab ↗</a>'
            )
    return '<div class="workspace-links">' + "".join(links) + "</div>" if links else ""


def page(title: str, body: str, user: dict | None = None, notice: str = "", cart_count: int = 0) -> HTMLResponse:
    if user:
        dashboard_only = user["role"] != "customer"
        identity = f'<span class="identity">{esc(user["full_name"])} <small>{esc(user["role"])}</small></span>'
        if not dashboard_only:
            identity += '<a class="nav-button" href="/ui/dashboard">My dashboard</a>'
        identity += f'<form method="post" action="/ui/logout"><input type="hidden" name="csrf" value="{esc(user["csrf"])}"><button class="nav-button light">Sign out</button></form>'
        session_switch = user.get("workspace_session_links", "")
        brand_url = "/ui/dashboard" if dashboard_only else "/ui"
        if dashboard_only:
            navigation = '<nav class="role-dashboard"><a href="/ui/dashboard">Dashboard</a></nav>'
            cart_link = ""
        else:
            navigation = '<nav><a href="/ui">Home</a><a href="/ui#categories">Categories</a><a href="/ui#shop">Shop</a><a href="/ui#how">How it works</a></nav>'
            cart_link = f'<a class="cart-link" id="cart-link" href="/ui/cart">Cart <b id="cart-count">{cart_count}</b></a>'
    else:
        identity = '<a class="nav-button light" href="/ui/login">Sign in</a>'
        session_switch = ""
        brand_url = "/ui"
        navigation = '<nav><a href="/ui">Home</a><a href="/ui#categories">Categories</a><a href="/ui#shop">Shop</a><a href="/ui#how">How it works</a></nav>'
        cart_link = f'<a class="cart-link" id="cart-link" href="/ui/cart">Cart <b id="cart-count">{cart_count}</b></a>'
    nav = f'''<header class="site-header"><a class="brand" href="{brand_url}"><span class="brand-mark">♧</span><span><b>FarmFresh</b><small>Good food. Good life.</small></span></a>{navigation}<div class="header-actions">{cart_link}{identity}</div></header>'''
    message = f'<div class="notice">{esc(notice)}</div>' if notice else ""
    tracking_css = """
.order-tracking-page{max-width:1120px;margin:12px auto}.tracking-layout{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,.95fr);gap:18px;align-items:start}.tracking-summary,.tracking-side{min-width:0}.tracking-summary section,.tracking-side section{margin:0 0 16px}.tracking-id{display:inline-block;padding:6px 10px;border-radius:20px;background:#eef5e8;color:var(--green);font:600 12px ui-monospace,monospace;overflow-wrap:anywhere}.tracking-items{list-style:none;padding:0;margin:12px 0}.tracking-items li{display:flex;justify-content:space-between;gap:14px;padding:10px 0;border-bottom:1px solid var(--line)}.tracking-money{display:grid;gap:7px}.tracking-money div{display:flex;justify-content:space-between;gap:14px}.tracking-money .grand-total{border-top:1px solid var(--line);padding-top:10px;font-weight:750;color:var(--green)}.tracking-live{border:1px solid #dfe9d7;border-radius:14px;background:linear-gradient(145deg,#fbfcf8,#f0f5e9);padding:22px;min-height:220px}.tracking-live h2{margin-top:0;font-size:23px}.tracking-live p{color:#5d6e5f}.tracking-retry{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:12px}.tracking-retry button{margin:0}.tracking-error{color:#8f3829!important}.radar-wrap{display:grid;place-items:center;padding:8px 0 18px}.radar{--radar-size:160px;position:relative;width:var(--radar-size);height:var(--radar-size);border-radius:50%;background:radial-gradient(circle,rgba(46,108,67,.12),rgba(46,108,67,.025) 70%);transition:width .7s ease,height .7s ease}.radar-ring{position:absolute;inset:8%;border:1px solid rgba(46,108,67,.28);border-radius:50%}.radar-ring:nth-child(2){inset:23%;border-color:rgba(46,108,67,.34)}.radar-ring:nth-child(3){inset:39%;border-color:rgba(46,108,67,.42)}.radar-sweep{position:absolute;inset:0;border-radius:50%;background:conic-gradient(from 0deg,transparent 0 72%,rgba(75,139,82,.2) 85%,transparent 100%);animation:radar-scan 4s linear infinite}.radar-center{position:absolute;left:50%;top:50%;width:13px;height:13px;border:3px solid white;border-radius:50%;background:#c96d42;box-shadow:0 0 0 5px rgba(201,109,66,.18);transform:translate(-50%,-50%);animation:marker-pulse 2s ease-in-out infinite}.radar-legend{display:flex;justify-content:center;gap:18px;flex-wrap:wrap;font-size:12px;color:var(--muted)}.legend-dot{display:inline-block;width:10px;height:10px;border-radius:50%;background:#c96d42;margin-right:6px}.radius-note{display:inline-block;padding:7px 10px;border-radius:20px;background:#e8f1e2;color:#315b39;font-size:12px;font-weight:650}.timeline{list-style:none;margin:0;padding:0}.timeline-step{display:grid;grid-template-columns:30px 1fr;gap:12px;position:relative;padding:0 0 20px}.timeline-step:not(:last-child):before{content:"";position:absolute;left:14px;top:30px;bottom:0;width:2px;background:#dfe6dc}.timeline-icon{z-index:1;display:grid;place-items:center;width:30px;height:30px;border-radius:50%;background:#edf0e9;color:#819083;font-size:13px;font-weight:750}.timeline-step.done .timeline-icon{background:#e2efdc;color:#286641}.timeline-step.current .timeline-icon{background:#286641;color:white;box-shadow:0 0 0 4px #e4efe1}.timeline-step h3{margin:2px 0;font-size:14px}.timeline-step p{margin:0;color:var(--muted);font-size:12px}.assigned-driver{border:1px solid #dfebd8;border-radius:11px;padding:14px;margin-top:10px;background:#fff}.tracking-live .assigned-driver h3{margin:0 0 4px;font-size:16px}.tracking-farms li{padding:7px 0;border-bottom:1px solid var(--line);font-size:13px}.tracking-poll-note{font-size:12px;color:var(--muted)}.tracking-link{display:inline-flex;margin-top:8px}.order-summary-title{margin:4px 0 12px}
@keyframes radar-scan{to{transform:rotate(360deg)}}@keyframes marker-pulse{50%{box-shadow:0 0 0 9px rgba(201,109,66,.08)}}
@media(max-width:850px){.tracking-layout{grid-template-columns:1fr}.order-tracking-page{margin-top:0}.tracking-live{min-height:180px}}
@media(max-width:480px){.tracking-live{padding:17px}.tracking-summary section,.tracking-side section{padding:17px}.radar{--radar-size:145px}.tracking-items li{font-size:13px}}
@media(prefers-reduced-motion:reduce){.radar-sweep,.radar-center{animation:none!important}.radar{transition:none!important}*,*::before,*::after{animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important;scroll-behavior:auto!important}}
"""
    ops_css = """
.ops-section-nav a[aria-current=page]{background:var(--green);border-color:var(--green);color:#fff}
.ops-dashboard-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px;margin:14px 0}
.ops-dashboard-card{display:flex;flex-direction:column;gap:7px;min-height:110px;padding:20px;border:1px solid var(--line);border-radius:14px;background:#fff;box-shadow:0 6px 24px #1a4c2608;color:var(--ink);transition:transform .18s ease,border-color .18s ease}
.ops-dashboard-card:hover{transform:translateY(-2px);border-color:#a9c5a6}
.ops-dashboard-card b{color:var(--green);font-size:17px}
.ops-dashboard-card span{color:var(--muted);font-size:13px}
"""
    return HTMLResponse(f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#164b2e"><title>{esc(title)} · FarmFresh</title><style>
*{{box-sizing:border-box}}:root{{--green:#154c2e;--green2:#2e6c43;--lime:#d8e7ba;--cream:#f8f8f2;--ink:#21342a;--muted:#718073;--line:#e5e9df}}body{{margin:0;background:var(--cream);color:var(--ink);font:15px/1.55 Inter,ui-sans-serif,system-ui,-apple-system,sans-serif}}a{{color:var(--green);text-decoration:none}}button{{font:inherit;cursor:pointer}}.site-header{{height:76px;background:#fff;display:flex;align-items:center;justify-content:space-between;padding:0 max(24px,calc((100vw - 1220px)/2));border-bottom:1px solid #edf0e9;gap:24px;position:sticky;top:0;z-index:5}}.brand{{display:flex;align-items:center;gap:9px;color:var(--green)}}.brand-mark{{display:grid;place-items:center;width:38px;height:38px;background:#eaf2e2;border-radius:50%;font-size:25px}}.brand b{{display:block;font:700 20px Georgia,serif;letter-spacing:-.3px}}.brand small{{display:block;font-size:10px;color:#67796a;line-height:1}}nav{{display:flex;gap:31px}}nav a{{font-size:13px;color:#39473d}}nav a:hover{{color:var(--green2)}}.header-actions{{display:flex;align-items:center;gap:12px}}.identity{{font-size:12px;text-align:right}}.identity small{{display:block;color:var(--muted)}}.cart-link{{font-size:13px;font-weight:650;padding:9px 13px;border:1px solid var(--line);border-radius:25px;transition:transform .2s ease,background-color .2s ease,border-color .2s ease}}.cart-link b{{display:inline-grid;place-items:center;background:var(--green);color:#fff;border-radius:50%;width:21px;height:21px;margin-left:4px}}@keyframes cartPop{{0%{{transform:scale(.85)}}45%{{transform:scale(1.18);box-shadow:0 0 0 8px rgba(21,76,46,.18)}}75%{{transform:scale(.96)}}100%{{transform:scale(1);box-shadow:0 0 0 0 rgba(21,76,46,0)}}}}@keyframes cartBump{{0%{{transform:scale(1)}}50%{{transform:scale(1.08)}}100%{{transform:scale(1)}}}}.cart-link.cart-pop{{animation:cartPop .55s cubic-bezier(.22,1.4,.36,1);background:#eef6eb;border-color:var(--green)}}.cart-link.cart-bump{{animation:cartBump .28s ease}}.cart-toast{{position:fixed;bottom:24px;right:24px;background:var(--green);color:#fff;padding:11px 16px;border-radius:12px;font-size:13px;font-weight:650;box-shadow:0 10px 26px rgba(21,76,46,.24);opacity:0;transform:translateY(14px) scale(.92);pointer-events:none;transition:opacity .22s ease,transform .25s cubic-bezier(.22,1.4,.36,1);z-index:20}}.cart-toast.show{{opacity:1;transform:translateY(0) scale(1)}}.nav-button,.button,.primary{{display:inline-flex;align-items:center;justify-content:center;gap:8px;border:0;background:var(--green);color:#fff;border-radius:9px;padding:11px 18px;font-weight:650;font-size:13px}}.nav-button.light{{background:#fff;color:var(--green);border:1px solid #d8e1d5}}header form{{margin:0}}main{{max-width:1220px;margin:26px auto 70px;padding:0 24px}}h1,h2,h3{{color:var(--green)}}h1{{font:700 clamp(34px,4vw,56px)/1.04 Georgia,serif;letter-spacing:-1.5px}}h2{{font:700 27px/1.2 Georgia,serif;margin:12px 0}}h3{{font-size:18px}}p{{margin:8px 0}}.muted,small{{color:var(--muted)}}section,.card{{background:#fff;border:1px solid var(--line);border-radius:15px;padding:21px;margin:14px 0;box-shadow:0 6px 24px #1a4c2608}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:16px}}label{{display:block;font-size:13px;font-weight:650;margin:12px 0 5px}}input,select,textarea{{width:100%;padding:12px;border:1px solid #d7dfd4;border-radius:9px;background:#fff;font:inherit}}input[type=checkbox]{{width:auto}}button{{margin-top:10px}}button:not(.nav-button),.primary{{background:var(--green);color:white;border:0;border-radius:9px;padding:12px 17px;font-weight:650}}button:hover,.primary:hover{{background:#27633d}}table{{width:100%;border-collapse:collapse;background:white}}td,th{{padding:11px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}}th{{font-size:12px;color:#5c6d5f}}.notice{{max-width:1170px;margin:18px auto 0;padding:12px 18px;border-radius:10px;background:#e5f2e4;color:var(--green)}}.error{{background:#fff0ed;color:#9b3326;padding:12px;border-radius:9px}}.hero{{display:grid;grid-template-columns:1fr 1fr;min-height:420px;background:#f2f3e9;border-radius:20px;overflow:hidden;margin-top:24px}}.hero-copy{{padding:52px 46px;align-self:center}}.eyebrow{{text-transform:uppercase;letter-spacing:2px;font-size:11px;color:#688047;font-weight:750}}.hero-copy h1{{margin:15px 0;color:#173f27}}.hero-copy p{{max-width:420px;color:#667367;font-size:16px;margin:0 0 22px}}.hero-actions{{display:flex;gap:11px;flex-wrap:wrap}}.secondary{{display:inline-flex;align-items:center;border:1px solid #cad4c6;border-radius:9px;padding:11px 18px;color:var(--green);background:#fff;font-size:13px;font-weight:650}}.hero-photo{{min-height:420px;background:#e5e9da;position:relative}}.hero-photo img{{width:100%;height:100%;position:absolute;inset:0;object-fit:cover}}.hero-note{{position:absolute;bottom:20px;left:20px;background:#fff;padding:12px 16px;border-radius:12px;box-shadow:0 8px 20px #0002;font-weight:650;color:var(--green)}}.trust-row{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;padding:20px 5px;color:#526650;font-size:13px}}.trust-row span{{display:flex;align-items:center;gap:9px}}.section-head{{text-align:center;margin:52px auto 23px}}.section-head .eyebrow{{font-size:10px}}.category-grid{{display:grid;grid-template-columns:repeat(5,1fr);gap:14px}}.category-card{{background:#fff;border:1px solid var(--line);border-radius:14px;overflow:hidden;color:var(--ink);transition:.18s transform}}.category-card:hover,.product-card:hover{{transform:translateY(-3px)}}.category-card img{{width:100%;height:135px;object-fit:cover}}.category-card div{{padding:12px 14px}}.category-card b{{display:block;font-size:13px}}.category-card small{{font-size:11px}}.product-grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:15px}}.product-card{{background:#fff;border:1px solid var(--line);border-radius:14px;overflow:hidden;transition:.18s transform}}.product-card img{{width:100%;height:160px;object-fit:cover;background:#eff3e8}}.product-info{{padding:15px}}.product-info h3{{margin:0;font:700 18px Georgia,serif}}.product-info p{{font-size:12px;color:var(--muted)}}.stock{{display:inline-block;color:#39744a;background:#eef5e8;padding:4px 8px;border-radius:20px;font-size:10px;font-weight:700;margin:5px 0}}.add-row{{display:flex;gap:8px;align-items:center}}.add-row input{{width:74px;padding:9px}}.add-row button{{margin:0;flex:1;padding:10px}}.how-grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}}.how-card{{padding:19px;border-radius:12px;background:#f7f8f2}}.how-card b{{color:var(--green)}}.site-footer{{background:var(--green);color:#eff5e9;padding:26px max(24px,calc((100vw - 1220px)/2));display:flex;justify-content:space-between;font-size:12px}}.form-narrow{{max-width:580px;margin:50px auto}}.form-narrow>section{{padding:30px}}.address-options{{display:flex;gap:10px;align-items:center;flex-wrap:wrap}}.address-options button{{margin:0}}.location-status{{font-size:12px;color:var(--green)}}
.cart-item{{display:flex;justify-content:space-between;gap:12px;align-items:center;border-bottom:1px solid var(--line);padding:14px 0}}.cart-item small{{display:block}}.cart-qty{{display:flex;align-items:center;gap:8px;width:135px}}.cart-qty input{{width:95px}}.sub-check{{font-size:12px;display:flex;align-items:center;gap:6px}}.sub-check input{{width:auto}}.checkout-layout{{display:grid;grid-template-columns:minmax(0,2fr) minmax(230px,1fr);gap:18px}}.checkout-layout aside{{align-self:start;position:sticky;top:95px}}@media(max-width:850px){{nav{{display:none}}.site-header{{padding:0 16px}}.hero{{grid-template-columns:1fr}}.hero-copy{{padding:38px 25px}}.hero-photo{{min-height:290px}}.category-grid{{grid-template-columns:repeat(2,1fr)}}.product-grid{{grid-template-columns:repeat(2,1fr)}}.trust-row{{grid-template-columns:1fr}}.how-grid{{grid-template-columns:1fr}}.checkout-layout{{grid-template-columns:1fr}}.checkout-layout aside{{position:static}}}}@media(max-width:480px){{.identity{{display:none}}main{{padding:0 14px}}.category-grid{{grid-template-columns:1fr 1fr}}.product-grid{{grid-template-columns:1fr 1fr;gap:9px}}.product-card img{{height:120px}}.product-info{{padding:10px}}}}
{tracking_css}{ops_css}.workspace-links{{display:flex;justify-content:center;gap:10px;flex-wrap:wrap;max-width:1220px;margin:12px auto 0;padding:0 24px}}.workspace-links a{{font-size:12px;padding:8px 12px}}.ops-heading{{margin:22px 0 14px}}.ops-heading h1{{font-size:40px;margin:4px 0}}.ops-section-nav{{display:flex;gap:8px;flex-wrap:wrap;margin:15px 0 20px}}.ops-section-nav a{{padding:8px 12px;border:1px solid var(--line);border-radius:20px;background:#fff;font-size:12px;font-weight:650}}.ops-status-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px}}.ops-kpi{{display:flex;justify-content:space-between;align-items:center;padding:13px 15px;border:1px solid var(--line);border-radius:12px;background:#fff}}.ops-kpi small{{text-transform:capitalize}}.ops-kpi b{{font-size:22px;color:var(--green)}}.ops-order-head{{display:flex;justify-content:space-between;gap:12px;align-items:flex-start}}.ops-order-head h3{{margin:4px 0}}.ops-order-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:4px 16px}}.ops-order-grid p{{margin:5px 0;overflow-wrap:anywhere}}.ops-details{{margin-top:12px;padding-top:10px;border-top:1px solid var(--line)}}.ops-details summary{{cursor:pointer;color:var(--green);font-weight:700}}.ops-tools{{margin-top:24px}}@media(max-width:850px){{.workspace-links{{margin:8px auto}}nav.role-dashboard{{display:flex;gap:4px}}.site-header{{gap:10px}}}}@media(max-width:480px){{.ops-heading h1{{font-size:32px}}.ops-section-nav{{gap:6px}}.ops-order-head{{display:block}}.site-header{{gap:8px;padding:0 10px}}.role-dashboard a{{font-size:12px;padding:7px}}}}
</style></head><body>{nav}{message}{session_switch}<main>{body}</main><div id="cart-toast" class="cart-toast" role="status" aria-live="polite"></div><footer class="site-footer"><span>FarmFresh · Fresh from local farms</span><span>Good food, delivered with care.</span></footer></body></html>''')


def get_pool(request: Request) -> asyncpg.Pool:
    return request.app.state.db_pool


def csrf_for(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        request.session["csrf"] = token
    return token


def check_csrf(request: Request, form) -> None:
    expected = request.session.get("csrf")
    supplied = form.get("csrf", "")
    if not expected or not secrets.compare_digest(expected, str(supplied)):
        raise HTTPException(403, "Invalid form token; reload and retry")


def login_view(request: Request, notice: str = "") -> HTMLResponse:
    csrf = csrf_for(request)
    csrf_value = esc(csrf)
    error = f'<p class="error" role="alert">{esc(notice)}</p>' if notice else ''
    role_links = workspace_links(request, ["customer", "farmer", "driver"])
    body = f'''<div class="form-narrow"><p class="eyebrow">Your fresh food account</p><h1 style="font-size:38px">Welcome to FarmFresh</h1><p class="muted">Sign in with the email and phone number registered to your account. Phone format: +911234567890.</p>{error}<section><h2>Sign in</h2><form method="post" action="/ui/login"><input type="hidden" name="csrf" value="{csrf_value}"><label>Email</label><input required type="email" name="email"><label>Phone number</label><input required type="tel" name="phone" placeholder="+911234567890"><button class="primary">Continue</button></form><h3>Using different roles in separate tabs?</h3><p class="muted">Open each workspace in its own tab; each workspace keeps a separate sign-in.</p>{role_links}</section><section><h2>Create a customer account</h2><p>Shop produce, place orders, and follow delivery progress.</p><form method="post" action="/ui/register"><input type="hidden" name="csrf" value="{csrf_value}"><input type="hidden" name="role" value="customer"><label>Your name</label><input required name="full_name" maxlength="120"><label>Email</label><input required type="email" name="email"><label>Phone number</label><input required type="tel" name="phone" maxlength="16" placeholder="+911234567890"><button class="primary">Create customer account</button></form></section><section><h2>Join as a farm or delivery partner</h2><p class="muted">Applications are reviewed by FarmFresh operations before the account is activated.</p><details><summary><b>Register as a farmer</b></summary><p class="muted">Register your farm location. Once approved, you can publish produce and manage stock.</p><form method="post" action="/ui/register"><input type="hidden" name="csrf" value="{csrf_value}"><input type="hidden" name="role" value="farmer"><label>Your name</label><input name="full_name" maxlength="120" required><label>Email</label><input type="email" name="email" required><label>Phone number</label><input type="tel" name="phone" maxlength="16" placeholder="+911234567890" required><label>Farm name</label><input name="farm_name" maxlength="160" required><label>Farm address</label><textarea name="farm_address" maxlength="500" required></textarea><p class="muted">Farm pin is required for delivery routing. Enter coordinates or use this device's location.</p><div class="grid"><div><label>Farm latitude</label><input id="farmer_lat" name="latitude" type="number" step="any" min="-90" max="90"></div><div><label>Farm longitude</label><input id="farmer_lon" name="longitude" type="number" step="any" min="-180" max="180"></div></div><button type="button" class="secondary" onclick="fillSignupLocation('farmer_lat','farmer_lon','farmer_location_status')">Use farm's current location</button><span id="farmer_location_status" class="location-status" aria-live="polite"></span><button class="primary">Submit farmer application</button></form></details><details><summary><b>Register as a delivery agent</b></summary><p class="muted">After approval, set or update your dispatch location from the driver dashboard to receive nearby route offers.</p><form method="post" action="/ui/register"><input type="hidden" name="csrf" value="{csrf_value}"><input type="hidden" name="role" value="driver"><label>Your name</label><input name="full_name" maxlength="120" required><label>Email</label><input type="email" name="email" required><label>Phone number</label><input type="tel" name="phone" maxlength="16" placeholder="+911234567890" required><label>Customer display name (optional)</label><input name="customer_display_name" maxlength="80" placeholder="Shown only after you accept a delivery"><p class="muted">You may provide a starting location now, or set it later after approval.</p><div class="grid"><div><label>Latitude (optional)</label><input id="driver_signup_lat" name="latitude" type="number" step="any" min="-90" max="90"></div><div><label>Longitude (optional)</label><input id="driver_signup_lon" name="longitude" type="number" step="any" min="-180" max="180"></div></div><button type="button" class="secondary" onclick="fillSignupLocation('driver_signup_lat','driver_signup_lon','driver_signup_location_status')">Use current location</button><span id="driver_signup_location_status" class="location-status" aria-live="polite"></span><button class="primary">Submit delivery-agent application</button></form></details></section><p class="muted">Platform owner? <a href="/ui/setup">First-time owner setup</a></p><p><a href="/ui">← Continue browsing</a></p></div><script>function fillSignupLocation(latId,lonId,statusId){{const s=document.getElementById(statusId);if(!navigator.geolocation){{s.textContent="This browser cannot read your location. Enter coordinates instead.";return}}if(!window.isSecureContext){{s.textContent="Browser location needs HTTPS (localhost works during development).";return}}s.textContent="Waiting for location permission…";navigator.geolocation.getCurrentPosition(p=>{{document.getElementById(latId).value=p.coords.latitude.toFixed(6);document.getElementById(lonId).value=p.coords.longitude.toFixed(6);s.textContent="Location filled in."}},e=>{{s.textContent=e.code===1?"Location permission denied. Enter coordinates instead.":"Location unavailable. Try again or enter coordinates."}},{{timeout:20000,maximumAge:60000,enableHighAccuracy:true}})}}</script>'''
    return page("Sign in", body, cart_count=len(request.session.get("cart", {})))


async def issue_challenge(request: Request, user_id: UUID) -> None:
    if os.getenv("APP_ENV") == "production" and not os.getenv("SESSION_SECRET"):
        raise HTTPException(503, "Configure SESSION_SECRET before enabling production sign-in")
    code = f"{secrets.randbelow(1_000_000):06d}"
    pool = get_pool(request)
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM login_challenges WHERE created_at < now()-interval '30 days'")
        recent = await conn.fetchval("SELECT count(*) FROM login_challenges WHERE user_id=$1 AND created_at>now()-interval '10 minutes'", user_id)
        had_wrong_code = await conn.fetchval("SELECT EXISTS(SELECT 1 FROM login_challenges WHERE user_id=$1 AND created_at>now()-interval '10 minutes' AND attempts>0)", user_id)
        # Wrong-code recovery bypasses the normal resend threshold, including
        # after replacement codes. A higher hard cap still limits provider abuse.
        if recent >= 10 or (recent >= 3 and not had_wrong_code):
            raise HTTPException(429, "Too many login codes requested. Wait ten minutes and try again.")
        await conn.execute("UPDATE login_challenges SET consumed_at=now() WHERE user_id=$1 AND consumed_at IS NULL", user_id)
        await conn.execute("INSERT INTO login_challenges(user_id,code_hash,expires_at) VALUES($1,$2,now()+interval '10 minutes')", user_id, otp_digest(code))
    user = await pool.fetchrow("SELECT email,phone FROM platform_users WHERE id=$1", user_id)
    smtp_host = os.getenv("SMTP_HOST")
    twilio_sid = os.getenv("TWILIO_ACCOUNT_SID")
    if smtp_host and twilio_sid and os.getenv("SMTP_FROM") and os.getenv("TWILIO_AUTH_TOKEN") and os.getenv("TWILIO_FROM"):
        try:
            await asyncio.to_thread(_deliver_codes, user["email"], user["phone"], code)
        except Exception as exc:
            log.warning("Login code delivery failed (%s)", type(exc).__name__)
            if os.getenv("APP_ENV", "development") == "development":
                # Keep the just-created challenge active: the code printed below
                # is the development fallback the user must be able to verify.
                log.warning("LOCAL DEVELOPMENT OTP for user %s: %s (valid 10 minutes)", user_id, code)
            else:
                async with pool.acquire() as conn:
                    await conn.execute("UPDATE login_challenges SET consumed_at=now() WHERE user_id=$1 AND consumed_at IS NULL", user_id)
                raise HTTPException(503, "Could not send the sign-in code. Check the SMTP and SMS provider settings, then retry.") from exc
    elif os.getenv("APP_ENV", "development") == "development":
        log.warning("LOCAL DEVELOPMENT OTP for user %s: %s (valid 10 minutes)", user_id, code)
    else:
        async with pool.acquire() as conn:
            await conn.execute("UPDATE login_challenges SET consumed_at=now() WHERE user_id=$1 AND consumed_at IS NULL", user_id)
        raise HTTPException(503, "Configure SMTP and SMS credentials before enabling sign-in outside development")
    request.session["pending_user"] = str(user_id)


def _deliver_codes(email: str, phone: str, code: str) -> None:
    message = EmailMessage()
    message["Subject"] = "Fresh Produce sign-in code"
    message["From"] = os.environ["SMTP_FROM"]
    message["To"] = email
    message.set_content(f"Your Fresh Produce sign-in code is {code}. It expires in 10 minutes.")
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "587")), timeout=10) as client:
        client.starttls()
        if os.getenv("SMTP_USERNAME"):
            client.login(os.environ["SMTP_USERNAME"], os.environ["SMTP_PASSWORD"])
        client.send_message(message)
    data = urllib.parse.urlencode({"To": phone, "From": os.environ["TWILIO_FROM"], "Body": f"Fresh Produce sign-in code: {code}. Expires in 10 minutes."}).encode()
    req = urllib.request.Request(f"https://api.twilio.com/2010-04-01/Accounts/{os.environ['TWILIO_ACCOUNT_SID']}/Messages.json", data=data)
    import base64
    auth = base64.b64encode(f"{os.environ['TWILIO_ACCOUNT_SID']}:{os.environ['TWILIO_AUTH_TOKEN']}".encode()).decode()
    req.add_header("Authorization", f"Basic {auth}")
    with urllib.request.urlopen(req, timeout=10) as response:
        if response.status >= 300:
            raise RuntimeError("SMS provider rejected the login code")


def code_view(request: Request, message: str = "Enter the six-digit code printed in the API server terminal.") -> HTMLResponse:
    csrf = csrf_for(request)
    resend = '<form method="post" action="/ui/resend-code"><input type="hidden" name="csrf" value="' + esc(csrf) + '"><button class="secondary" type="submit">Send me a new code</button></form>' if request.session.get("pending_user") else ''
    return page("Verify sign-in", f'''<h1>Verify your sign-in</h1><section><p>{esc(message)}</p><form method="post" action="/ui/verify"><input type="hidden" name="csrf" value="{esc(csrf)}"><label>One-time code</label><input required name="code" inputmode="numeric" pattern="[0-9]{{6}}" maxlength="6"><button>Verify and continue</button></form>{resend}<p class="muted">Code expires after 10 minutes.</p></section>''')


@router.post("/ui/resend-code")
async def resend_login_code(request: Request):
    form = await request.form(); check_csrf(request, form)
    pending_user = request.session.get("pending_user")
    if not pending_user:
        return login_view(request, "Your sign-in session expired. Enter your email and phone to start again.")
    try:
        user_id = UUID(str(pending_user))
    except ValueError:
        request.session.pop("pending_user", None)
        return login_view(request, "Your sign-in session expired. Enter your email and phone to start again.")
    await issue_challenge(request, user_id)
    return code_view(request, "A new sign-in code was sent. Use the newest code; previous codes no longer work.")


@router.get("/ui", response_class=HTMLResponse)
async def home(request: Request):
    user=await current_user(request)
    cache=request.app.state.cache
    products=await get_json(cache,"catalog:home:v1")
    if products is None:
        async with get_pool(request).acquire() as conn:
            rows=await conn.fetch("""SELECT p.id,p.name,p.category,p.default_unit,
            coalesce(sum(o.available_quantity) FILTER(WHERE o.status='available' AND o.harvest_date>=CURRENT_DATE AND EXISTS(SELECT 1 FROM platform_users u WHERE u.farm_id=o.farm_id AND u.role IN ('farmer','vendor') AND u.is_active)),0)::numeric stock,
            min(o.unit_price_paise) FILTER(WHERE o.status='available' AND o.harvest_date>=CURRENT_DATE AND o.available_quantity>0 AND EXISTS(SELECT 1 FROM platform_users u WHERE u.farm_id=o.farm_id AND u.role IN ('farmer','vendor') AND u.is_active)) price_paise,
            (SELECT fp.id FROM produce_offers po JOIN farm_photos fp ON fp.farm_id=po.farm_id WHERE po.product_id=p.id AND po.status='available' ORDER BY fp.created_at DESC LIMIT 1) photo_id
            FROM products p LEFT JOIN produce_offers o ON o.product_id=p.id WHERE p.status='active' GROUP BY p.id ORDER BY p.name LIMIT 16""")
        products=[dict(row) for row in rows]
        await set_json(cache,"catalog:home:v1",products,20)
    csrf=csrf_for(request)
    def asset(category):
        category=str(category or '').lower()
        if any(word in category for word in ('fruit','apple','berry')): return 'fruits.jpg'
        if any(word in category for word in ('dairy','egg','milk')): return 'dairy.jpg'
        if any(word in category for word in ('grain','pulse','rice','wheat')): return 'grains.jpg'
        if any(word in category for word in ('pantry','oil','spice')): return 'pantry.jpg'
        return 'vegetables.jpg'
    categories=[('Vegetables','Fresh from the soil','vegetables.jpg'),('Fruits','Sweet & seasonal','fruits.jpg'),('Dairy & Eggs','Farm fresh','dairy.jpg'),('Grains & Pulses','Everyday goodness','grains.jpg'),('Pantry Staples','Kitchen essentials','pantry.jpg')]
    category_cards=''.join(f'<a class="category-card" href="#shop"><img src="/ui-assets/images/{img}" alt="{esc(name)}"><div><b>{esc(name)}</b><small>{esc(sub)}</small></div></a>' for name,sub,img in categories)
    product_cards=''
    for p in products:
        img=f'/ui/photos/{esc(p["photo_id"])}' if p['photo_id'] else f'/ui-assets/images/{asset(p["category"])}'
        stock=float(p['stock'] or 0)
        stock_badge=f'<span class="stock">{stock:g} {esc(p["default_unit"])} available</span>' if stock>0 else '<span class="stock">Ask your local farm</span>'
        price=f'<p class="price">From ₹{int(p["price_paise"])/100:.2f} / {esc(p["default_unit"])}</p>' if p['price_paise'] is not None else '<p class="price">Price confirmed by farm</p>'
        product_cards+=f'''<article class="product-card"><img src="{img}" alt="Fresh {esc(p["name"])}"><div class="product-info"><small>{esc(p["category"])}</small><h3>{esc(p["name"])}</h3>{price}<p>Freshly sourced · Sold by {esc(p["default_unit"])}</p>{stock_badge}<form class="add-row" method="post" action="/ui/cart/add"><input type="hidden" name="csrf" value="{esc(csrf)}"><input type="hidden" name="product_id" value="{esc(p["id"])}"><input type="number" name="quantity" min="0.001" step="0.001" value="1" aria-label="Quantity"><button type="submit">Add to cart</button></form></div></article>'''
    if not product_cards:
        product_cards='<div class="card"><b>We are setting up the farm shelves.</b><p>Fresh products will show here soon.</p></div>'
    cart_script = '''<script>
(function(){
  let toastTimer = null;
  function showToast(msg){
    const toast = document.getElementById('cart-toast');
    if(!toast) return;
    toast.textContent = msg;
    toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove('show'), 2200);
  }
  function animateCart(isFirst){
    const link = document.getElementById('cart-link');
    if(!link) return;
    link.classList.remove('cart-pop', 'cart-bump');
    void link.offsetWidth;
    link.classList.add(isFirst ? 'cart-pop' : 'cart-bump');
  }
  document.querySelectorAll('form.add-row').forEach(form => {
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = form.querySelector('button');
      const countEl = document.getElementById('cart-count');
      const prevCount = parseInt(countEl ? countEl.textContent : '0', 10) || 0;
      const origText = btn ? btn.textContent : '';
      if(btn){ btn.disabled = true; btn.textContent = 'Adding...'; }
      try {
        const res = await fetch('/ui/cart/add', {
          method: 'POST',
          body: new FormData(form),
          headers: { 'X-Requested-With': 'fetch', 'Accept': 'application/json' }
        });
        const data = await res.json().catch(() => ({}));
        if(!res.ok){
          showToast(data.detail || 'Could not add item to cart');
          if(btn){ btn.disabled = false; btn.textContent = origText; }
          return;
        }
        const nextCount = Number(data.cart_count || 0);
        if(countEl) countEl.textContent = String(nextCount);
        const isFirst = prevCount === 0 && nextCount > 0;
        animateCart(isFirst);
        showToast(isFirst ? 'Added first item to cart!' : 'Added to cart');
        if(btn){
          btn.textContent = 'Added ✓';
          setTimeout(() => { btn.disabled = false; btn.textContent = origText; }, 900);
        }
      } catch (_err) {
        showToast('Network error; please try again');
        if(btn){ btn.disabled = false; btn.textContent = origText; }
      }
    });
  });
})();
</script>'''
    body=f'''<section class="hero"><div class="hero-copy"><span class="eyebrow">Good food, closer to home</span><h1>Farm fresh.<br>Feel good.</h1><p>Seasonal produce from local farms, brought to your doorstep with care.</p><div class="hero-actions"><a class="primary" href="#shop">Shop fresh <span>→</span></a><a class="secondary" href="#categories">Explore categories</a></div><div class="trust-row"><span>🌿 Fresh from farms</span><span>🚚 Planned for your area</span><span>♻️ Thoughtfully sourced</span></div></div><div class="hero-photo"><img src="/ui-assets/images/produce-hero.jpg" alt="A colorful selection of fresh vegetables"><div class="hero-note">🌱 Picked with care</div></div></section><section id="categories"><div class="section-head"><span class="eyebrow">Shop by category</span><h2>Good things, grown nearby</h2><p class="muted">Choose what sounds good today.</p></div><div class="category-grid">{category_cards}</div></section><section id="shop"><div class="section-head"><span class="eyebrow">From local farms</span><h2>Fresh picks for your table</h2><p class="muted">Add what you need. Sign in when you are ready to order.</p></div><div class="product-grid">{product_cards}</div></section><section id="how"><div class="section-head"><span class="eyebrow">Simple from start to doorstep</span><h2>How FarmFresh works</h2></div><div class="how-grid"><div class="how-card"><b>1 · Pick your fresh food</b><p>Browse produce available through local farms.</p></div><div class="how-card"><b>2 · Add your delivery place</b><p>Share your location or enter an address and landmark.</p></div><div class="how-card"><b>3 · We plan the delivery</b><p>Our team coordinates farm supply and delivery routes.</p></div></div></section>{cart_script}'''
    count=len(request.session.get('cart',{}))
    return page("Farm fresh delivered",body,user,cart_count=count)


def session_cart(request: Request) -> dict[str, str]:
    cart=request.session.get('cart',{})
    return cart if isinstance(cart,dict) else {}


@router.post("/ui/cart/add")
async def cart_add(request: Request):
    form=await request.form(); check_csrf(request,form)
    try:
        product=UUID(str(form['product_id'])); quantity=Decimal(str(form['quantity']))
    except Exception: raise HTTPException(422,'Choose a valid product and quantity')
    if not valid_quantity(quantity): raise HTTPException(422,'Quantity must be positive and up to three decimal places')
    async with get_pool(request).acquire() as conn:
        exists=await conn.fetchval("SELECT EXISTS(SELECT 1 FROM products WHERE id=$1 AND status='active')",product)
    if not exists: raise HTTPException(404,'Product not found')
    cart=session_cart(request)
    key=str(product)
    new_quantity=Decimal(cart.get(key,'0'))+quantity
    if key not in cart and len(cart)>=20: raise HTTPException(422,'Your cart can contain up to 20 products')
    if not valid_quantity(new_quantity): raise HTTPException(422,'That quantity is too large')
    cart[key]=str(new_quantity); request.session['cart']=cart
    if request.headers.get('x-requested-with') == 'fetch' or 'application/json' in request.headers.get('accept', ''):
        return JSONResponse({'ok': True, 'cart_count': len(cart), 'item_quantity': cart[key]})
    return RedirectResponse('/ui#shop',303)


@router.get("/ui/cart",response_class=HTMLResponse)
async def cart_page(request: Request):
    user=await current_user(request); cart=session_cart(request); csrf=csrf_for(request)
    rows=[]
    if cart:
        async with get_pool(request).acquire() as conn:
            rows=await conn.fetch("SELECT id,name,default_unit FROM products WHERE id=ANY($1::uuid[]) AND status='active' ORDER BY name",[UUID(k) for k in cart])
    inputs=''.join(f'<div class="cart-item"><div><b>{esc(p["name"])}</b><small> · {esc(p["default_unit"])}</small></div><div class="cart-qty"><input aria-label="{esc(p["name"])} quantity" type="number" name="qty_{esc(p["id"])}" min="0" step="0.001" value="{esc(cart.get(str(p["id"]),"0"))}"><span>{esc(p["default_unit"])}</span></div></div>' for p in rows)
    if not rows:
        body='<div class="form-narrow"><section><h1 style="font-size:38px">Your cart is empty</h1><p class="muted">Add something fresh from the shop.</p><a class="primary" href="/ui#shop">Browse produce</a></section></div>'
    else:
        body=f'''<div class="form-narrow"><span class="eyebrow">Your selections</span><h1 style="font-size:40px">Shopping cart</h1><section><form method="post" action="/ui/cart/update"><input type="hidden" name="csrf" value="{esc(csrf)}">{inputs}<button class="secondary">Update quantities</button></form><p class="muted">Prices are confirmed by the platform after farm sourcing.</p><div class="hero-actions"><a class="secondary" href="/ui#shop">Continue shopping</a><a class="primary" href="/ui/checkout">Continue to delivery →</a></div></section></div>'''
    return page('Your cart',body,user,cart_count=len(cart))


@router.post("/ui/cart/update")
async def cart_update(request: Request):
    form=await request.form(); check_csrf(request,form); updated={}
    for product_id in session_cart(request):
        value=str(form.get(f'qty_{product_id}','0')).strip()
        try: qty=Decimal(value)
        except InvalidOperation: raise HTTPException(422,'Enter valid quantities')
        if qty==0: continue
        if not valid_quantity(qty): raise HTTPException(422,'Quantity must be positive and up to three decimal places')
        updated[product_id]=str(qty)
    request.session['cart']=updated
    return RedirectResponse('/ui/cart',303)


@router.get("/ui/checkout",response_class=HTMLResponse)
async def checkout(request: Request, notice: str = ""):
    user=await current_user(request)
    if not user:
        request.session['after_login']='checkout'
        return login_view(request,'Sign in or create a customer account to finish your order. Your cart will be kept.')
    if user['role']!='customer': return RedirectResponse('/ui/dashboard?notice=Customer+account+needed+to+checkout',303)
    cart=session_cart(request)
    if not cart: return RedirectResponse('/ui/cart',303)
    async with get_pool(request).acquire() as conn:
        products=await conn.fetch("SELECT id,name,default_unit FROM products WHERE id=ANY($1::uuid[]) AND status='active' ORDER BY name",[UUID(k) for k in cart])
    lines=''.join(f'<div class="cart-item"><div><b>{esc(p["name"])}</b><small> · {esc(cart.get(str(p["id"])))} {esc(p["default_unit"])}</small></div><input type="hidden" name="qty_{esc(p["id"])}" value="{esc(cart.get(str(p["id"])))}"><label class="sub-check"><input type="checkbox" name="substitute_{esc(p["id"])}"> Allow a similar replacement</label></div>' for p in products)
    csrf=esc(csrf_for(request))
    online_option='<option value="razorpay">Card / UPI (Razorpay)</option>' if razorpay_configured() else ''
    online_note='Online payment opens securely through Razorpay when your driver starts delivery.' if online_option else 'Online payment is unavailable until Razorpay credentials are configured.'
    body='''<div class="checkout-layout"><div><span class="eyebrow">Almost there</span><h1 style="font-size:40px">Where should we bring it?</h1><section><form method="post" action="/ui/customer/order"><input type="hidden" name="csrf" value="__CSRF__"><input type="hidden" id="latitude" name="lat"><input type="hidden" id="longitude" name="lon"><label>Delivery address or landmark</label><textarea id="delivery_address" name="delivery_address" rows="3" placeholder="Building, street, area, city, postal code or landmark"></textarea><div class="address-options"><button type="button" class="secondary" onclick="resolveAddress()">Find address</button><button type="button" class="secondary" onclick="useMyLocation()">◎ Use my current location</button><span id="location_status" class="location-status" aria-live="polite">Enter an address and choose Find address, or share your current location.</span></div><p class="muted">Delivery time is planned from farm availability and route planning.</p><div id="basket_estimate" class="card muted" aria-live="polite">Add a delivery location to see an estimated total and arrival time.</div><label>Payment method</label><select name="payment_method" required><option value="cash_on_delivery">Cash on delivery</option>__ONLINE_OPTION__</select><p class="muted">__ONLINE_NOTE__ Cash collection will be confirmed after delivery.</p><h3>Your items</h3>__LINES__<button class="primary" type="submit">Place my order</button></form></section></div><aside class="card"><h2>Good choice.</h2><p>We’ll ask nearby vendors to confirm the items, then build the route and offer it to a driver.</p><a href="/ui/cart">Edit your cart</a></aside></div><script>
const addressField=document.getElementById('delivery_address'),latField=document.getElementById('latitude'),lonField=document.getElementById('longitude'),locationStatus=document.getElementById('location_status'),estimateBox=document.getElementById('basket_estimate'),csrfToken=document.querySelector('input[name="csrf"]').value;
let resolvedAddress='';
async function updateEstimate(){const lat=latField.value,lon=lonField.value;if(!lat||!lon){estimateBox.textContent='Location found. Add a routable address or pin to estimate delivery.';return}estimateBox.textContent='Calculating your estimate…';try{const r=await fetch('/ui/estimate?lat='+encodeURIComponent(lat)+'&lon='+encodeURIComponent(lon));const q=await r.json();if(!r.ok)throw new Error(q.detail||'Estimate unavailable');const money=n=>'₹'+(n/100).toFixed(2);const rows='Produce: '+money(q.items_paise)+' · Platform fee: '+money(q.platform_fee_paise)+' · Delivery & driver fee: '+money(q.delivery_fee_paise);estimateBox.textContent=rows+(q.total_paise===null?' · Final total after stock and vendor price confirmation.':' · Estimated total: '+money(q.total_paise))+(q.eta_minutes?' · About '+q.eta_minutes+' min if vendors confirm.':'')+' · '+q.provider+(q.missing.length?' · Supply check: '+q.missing.join('; '):'')}catch(e){estimateBox.textContent='Estimate unavailable: '+e.message}}
async function resolveAddress(){const address=addressField.value.trim();if(!address){locationStatus.textContent='Enter a complete address first.';addressField.focus();return}locationStatus.textContent='Finding that address…';const data=new URLSearchParams({address,csrf:csrfToken});try{const r=await fetch('/ui/location/resolve',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:data});const result=await r.json();if(!r.ok)throw new Error(result.detail||'Address lookup failed');latField.value=result.latitude;lonField.value=result.longitude;resolvedAddress=address;locationStatus.textContent='Address found. Check the pin and estimated total below.';await updateEstimate()}catch(e){latField.value='';lonField.value='';resolvedAddress='';locationStatus.textContent=e.message}}
function useMyLocation(){if(!navigator.geolocation){locationStatus.textContent='This browser does not provide location. Enter your address and choose Find address.';return}if(!window.isSecureContext){locationStatus.textContent='Browser location needs HTTPS. Open this site over HTTPS or use localhost during development.';return}locationStatus.textContent='Waiting for location permission…';navigator.geolocation.getCurrentPosition(async p=>{latField.value=p.coords.latitude;lonField.value=p.coords.longitude;locationStatus.textContent='Location pin added (about '+Math.round(p.coords.accuracy)+' m accuracy). Looking up the street address…';await updateEstimate();try{const data=new URLSearchParams({lat:latField.value,lon:lonField.value,csrf:csrfToken});const r=await fetch('/ui/location/reverse',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:data});const result=await r.json();if(!r.ok)throw new Error(result.detail||'Reverse address lookup unavailable');if(!addressField.value.trim())addressField.value=result.address;locationStatus.textContent='Location and street address found. Add an apartment or landmark if helpful.'}catch(e){locationStatus.textContent='Location pin added. '+e.message+' Add a street address or landmark before ordering.'}},err=>{const messages={1:'Location permission was denied. Allow location in your browser settings, or enter your address.',2:'Your device could not determine its location. Try again outdoors or enter your address.',3:'Location request timed out. Try again or enter your address.'};locationStatus.textContent=messages[err.code]||'Location could not be read. Enter your address instead.'},{enableHighAccuracy:true,timeout:20000,maximumAge:60000})}
addressField.addEventListener('input',()=>{if(resolvedAddress&&addressField.value.trim()!==resolvedAddress){latField.value='';lonField.value='';resolvedAddress='';locationStatus.textContent='Address changed. Choose Find address again to update the delivery pin.'}});
</script>'''.replace('__CSRF__', csrf).replace('__LINES__', lines).replace('__ONLINE_OPTION__',online_option).replace('__ONLINE_NOTE__',online_note)
    return page('Delivery details',body,user,notice=notice,cart_count=len(cart))


@router.get("/ui/estimate")
async def customer_estimate(request: Request, lat: float, lon: float):
    user=await current_user(request)
    if not user or user['role']!='customer': raise HTTPException(401,'Sign in required')
    if not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180:
        raise HTTPException(422,'Invalid location')
    async with get_pool(request).acquire() as conn:
        quote=await quote_basket(conn,session_cart(request),lat,lon)
    return quote


@router.get("/ui/customer/orders/{order_id}/tracking")
async def customer_order_tracking(request: Request, order_id: UUID):
    user=await current_user(request)
    if not user or user['role']!='customer': raise HTTPException(401,'Sign in required')
    async with get_pool(request).acquire() as conn:
        payload=await load_customer_order_tracking(conn,user["id"],order_id)
    if payload is None: raise HTTPException(404,'Order not found')
    if payload["approximate_location"] is None:
        return JSONResponse(
            {"detail":"Approximate live location is not available yet."},
            headers={"Cache-Control":"no-store"},
        )
    return JSONResponse(
        {"approximate_location":payload["approximate_location"]},
        headers={"Cache-Control":"no-store"},
    )


@router.get("/ui/customer/order-progress")
async def customer_orders_progress(request: Request):
    user=await current_user(request)
    if not user or user['role']!='customer': raise HTTPException(401,'Sign in required')
    async with get_pool(request).acquire() as conn:
        orders=await conn.fetch("""SELECT o.id,o.status,o.driver_allocation_status,o.estimated_total_paise,o.items_subtotal_paise,o.platform_fee_paise,
            o.delivery_fee_paise,o.payment_status,o.estimated_delivery_minutes,pj.status planning_status,
            (SELECT dp.customer_display_name FROM driver_task_assignments a
             JOIN route_stops anchor ON anchor.task_id=a.task_id
             JOIN driver_profiles dp ON dp.driver_id=a.driver_id
             WHERE a.status IN ('accepted','completed')
               AND EXISTS(SELECT 1 FROM route_stops rs WHERE rs.planning_job_id=anchor.planning_job_id
                          AND rs.vehicle_id=anchor.vehicle_id AND rs.order_id=o.id AND rs.stop_type='delivery')
             ORDER BY a.created_at DESC LIMIT 1) assigned_driver_name
            FROM orders o LEFT JOIN planning_jobs pj ON pj.id=o.planning_job_id
            WHERE o.customer_id=$1 ORDER BY o.created_at DESC LIMIT 20""",user['id'])
        commitments=[]
        if orders:
            commitments=await conn.fetch("""SELECT vc.order_id,f.name farm_name,p.name product_name,
                vc.requested_quantity,vc.unit,vc.status,vc.confirmed_quantity
                FROM vendor_commitments vc JOIN farms f ON f.id=vc.farm_id JOIN products p ON p.id=vc.product_id
                WHERE vc.order_id=ANY($1::uuid[]) ORDER BY vc.created_at,vc.id""",[o['id'] for o in orders])
    by_order={}
    for row in commitments:
        by_order.setdefault(row['order_id'],[]).append({
            'farm_name':row['farm_name'],'product_name':row['product_name'],
            'requested_quantity':str(row['requested_quantity']),'unit':row['unit'],
            'status':row['status'],'confirmed_quantity':str(row['confirmed_quantity']) if row['confirmed_quantity'] is not None else None,
        })
    result=[]
    for order in orders:
        driver_confirmed = order['driver_allocation_status'] == 'accepted' or order['status'] in {'dispatched', 'delivered'}
        result.append({
            'id':str(order['id']),'status':order['status'],
            'driver_allocation_status':order['driver_allocation_status'],
            'planning_status':order['planning_status'],
            'assigned_driver_name':order['assigned_driver_name'] if driver_confirmed else None,
            'total_paise':int(order['estimated_total_paise']) if order['estimated_total_paise'] is not None else None,
            'items_paise':int(order['items_subtotal_paise']) if order['items_subtotal_paise'] is not None else None,
            'platform_paise':int(order['platform_fee_paise'] or 0) if order['items_subtotal_paise'] is not None else None,
            'delivery_paise':int(order['delivery_fee_paise'] or 0) if order['items_subtotal_paise'] is not None else None,
            'payment_status':order['payment_status'],
            'eta_minutes':order['estimated_delivery_minutes'] if driver_confirmed else None,
            'vendors':by_order.get(order['id'],[]),
        })
    return JSONResponse({'orders':result},headers={'Cache-Control':'no-store'})


async def load_customer_order_tracking(
    connection: asyncpg.Connection,
    customer_id: UUID,
    order_id: UUID,
) -> dict[str, Any] | None:
    order=await connection.fetchrow(
        """
        SELECT o.id,o.status,o.driver_allocation_status,o.driver_eligible_count,
               o.driver_search_radius_m,o.delivery_address,
               o.estimated_total_paise,o.items_subtotal_paise,o.platform_fee_paise,
               o.delivery_fee_paise,o.payment_method,o.payment_status,
               o.estimated_delivery_minutes,o.created_at,
               (o.delivery_point IS NOT NULL) AS has_delivery_location,
               pj.status AS planning_status,
               (SELECT count(DISTINCT rs.vehicle_id)::int FROM route_stops rs
                WHERE rs.planning_job_id=o.planning_job_id AND rs.order_id=o.id
                  AND rs.stop_type='delivery') AS delivery_route_count
        FROM orders o
        LEFT JOIN planning_jobs pj ON pj.id=o.planning_job_id
        WHERE o.id=$1 AND o.customer_id=$2
        """,
        order_id,
        customer_id,
    )
    if not order:
        return None
    items=await connection.fetch(
        """
        SELECT p.name,ol.quantity,ol.unit
        FROM order_lines ol JOIN products p ON p.id=ol.product_id
        WHERE ol.order_id=$1 ORDER BY p.name,ol.id
        """,
        order_id,
    )
    farms=await connection.fetch(
        """
        SELECT f.name AS farm_name,p.name AS product_name,vc.requested_quantity,
               vc.confirmed_quantity,vc.unit,vc.status
        FROM vendor_commitments vc
        JOIN farms f ON f.id=vc.farm_id
        JOIN products p ON p.id=vc.product_id
        WHERE vc.order_id=$1
        ORDER BY vc.created_at,vc.id
        """,
        order_id,
    )
    route_progress=await connection.fetchrow(
        """
        SELECT
            count(*) FILTER (WHERE rs.stop_type='pickup')::int AS pickup_total,
            count(*) FILTER (WHERE rs.stop_type='pickup' AND rs.status='picked_up')::int AS pickup_completed,
            count(*) FILTER (WHERE rs.stop_type='delivery')::int AS delivery_total,
            count(*) FILTER (WHERE rs.stop_type='delivery' AND rs.status='delivered')::int AS delivery_completed,
            (SELECT max(e.occurred_at)
             FROM delivery_events e JOIN route_stops delivered_stop ON delivered_stop.id=e.route_stop_id
             WHERE delivered_stop.order_id=$1 AND e.event_type='delivered') AS delivered_at
        FROM route_stops rs
        WHERE rs.order_id=$1
        """,
        order_id,
    )
    assignments=await connection.fetch(
        """
        SELECT a.status,a.created_at,
               dp.customer_display_name,v.vehicle_type
        FROM driver_task_assignments a
        JOIN route_stops anchor ON anchor.task_id=a.task_id
        LEFT JOIN driver_profiles dp ON dp.driver_id=a.driver_id
        LEFT JOIN vehicles v ON v.id=dp.vehicle_id
        WHERE EXISTS (
            SELECT 1 FROM route_stops delivery_stop
            WHERE delivery_stop.planning_job_id=anchor.planning_job_id
              AND delivery_stop.vehicle_id=anchor.vehicle_id
              AND delivery_stop.order_id=$1
              AND delivery_stop.stop_type='delivery'
        )
        ORDER BY a.created_at,a.id
        """,
        order_id,
    )
    approximate_location=None
    if any(row["status"] in {"accepted","completed"} for row in assignments):
        approximate_location=await connection.fetchrow(
            """
            SELECT ST_Y(l.location::geometry) AS latitude,
                   ST_X(l.location::geometry) AS longitude,l.updated_at
            FROM route_stops delivery_stop
            JOIN route_stops anchor
              ON anchor.planning_job_id=delivery_stop.planning_job_id
             AND anchor.vehicle_id=delivery_stop.vehicle_id
            JOIN driver_task_assignments a
              ON a.task_id=anchor.task_id AND a.status='accepted'
            JOIN driver_live_locations l
              ON l.driver_id=a.driver_id AND l.assignment_id=a.id
            WHERE delivery_stop.order_id=$1 AND delivery_stop.stop_type='delivery'
              AND delivery_stop.status NOT IN ('delivered','failed')
              AND l.updated_at>now()-interval '90 seconds'
            ORDER BY l.updated_at DESC LIMIT 1
            """,
            order_id,
        )
    payload=build_customer_tracking_payload(
        dict(order),
        [dict(row) for row in items],
        [dict(row) for row in farms],
        dict(route_progress),
        [dict(row) for row in assignments],
        dict(approximate_location) if approximate_location else None,
    )
    stage,title,detail=customer_tracking_state(payload)
    payload["stage"]=stage
    payload["message"]=title
    payload["detail"]=detail
    payload["timeline"]=customer_tracking_timeline(payload)
    return payload


@router.get("/ui/customer/orders/{order_id}/status")
async def customer_order_status_api(request: Request, order_id: UUID):
    user=await current_user(request)
    if not user or user["role"]!="customer": raise HTTPException(401,"Sign in required")
    async with get_pool(request).acquire() as conn:
        payload=await load_customer_order_tracking(conn,user["id"],order_id)
    if payload is None: raise HTTPException(404,"Order not found")
    return JSONResponse(payload,headers={"Cache-Control":"no-store"})


def order_status_poll_interval_ms() -> int:
    try:
        configured=int(os.getenv("ORDER_STATUS_POLL_INTERVAL_MS","7000"))
    except ValueError:
        configured=7000
    return max(5000,min(30000,configured))


def render_customer_tracking_timeline(payload: dict[str, Any]) -> str:
    icons={"done":"✓","current":"•","upcoming":"○"}
    return ''.join(
        f'<li class="timeline-step {esc(step["state"])}" data-timeline-step="{esc(step["id"])}" {"aria-current=step" if step["state"]=="current" else ""}>'
        f'<span class="timeline-icon" aria-hidden="true">{icons.get(step["state"],"○")}</span>'
        f'<div><h3>{esc(step["label"])}</h3></div></li>'
        for step in payload["timeline"]
    )


def render_customer_tracking_panel(payload: dict[str, Any]) -> str:
    stage,title,detail=customer_tracking_state(payload)
    search_html=''
    if stage=="searching":
        if payload["route"]["has_delivery_location"]:
            search_html=(
                '<div class="radar-wrap"><div class="radar" role="img" aria-label="Animated search centered on your delivery location">'
                '<span class="radar-ring"></span><span class="radar-ring"></span><span class="radar-ring"></span>'
                '<span class="radar-sweep"></span><span class="radar-center"></span></div>'
                '<div class="radar-legend"><span><i class="legend-dot"></i>Your delivery location</span><span>Searching nearby</span></div></div>'
            )
        else:
            search_html='<p class="radius-note">A delivery location pin is not available yet. The route will be searched when one is confirmed.</p>'
        radius=payload["route"]["search_radius_km"]
        if radius is not None:
            search_html+=f'<p><span class="radius-note">Latest search reached {esc(radius)} km</span></p>'
        count=payload["route"]["eligible_driver_count"]
        if count is not None:
            if count:
                search_html+=f'<p class="muted">Latest search found {esc(count)} eligible delivery partner{"s" if count != 1 else ""}.</p>'
    driver_html=''
    if stage in {"driver_assigned","pickup_in_progress","picked_up"}:
        for driver in payload["assignment"]["drivers"]:
            name=esc(driver["display_name"] or "Your delivery partner")
            vehicle=esc((driver["vehicle_type"] or "").replace("_"," ").title())
            driver_html+=f'<article class="assigned-driver"><h3>{name}</h3>{f"<p>{vehicle}</p>" if vehicle else ""}</article>'
        if payload["eta_minutes"] is not None:
            driver_html+=f'<p class="radius-note">Confirmed estimate: about {esc(payload["eta_minutes"])} minutes</p>'
        driver_html+='<a class="primary tracking-link" href="#live-tracking">Track delivery ↓</a>'
        if payload["approximate_location"]:
            driver_html+='<p class="muted">An approximate live position is available below.</p>'
        else:
            driver_html+='<p class="muted">Live location is not being shared yet. Delivery progress will continue to update here.</p>'
    if stage=="delivered":
        delivered_at=payload["delivery"]["delivered_at"]
        if delivered_at:
            driver_html=f'<p class="radius-note">Delivered at {esc(delivered_at)}</p>'
    progress=''
    delivery=payload["delivery"]
    if delivery["pickup_total"]:
        progress+=f'<p class="muted">Farm pickups completed: {delivery["pickup_completed"]} of {delivery["pickup_total"]}</p>'
    if delivery["delivery_total"]:
        progress+=f'<p class="muted">Delivery stops completed: {delivery["delivery_completed"]} of {delivery["delivery_total"]}</p>'
    return (
        f'<section class="tracking-live" id="assignment-panel" aria-live="polite" aria-atomic="true" data-stage="{esc(stage)}">'
        f'<span class="eyebrow">Live delivery status</span><h2>{esc(title)}</h2><p>{esc(detail)}</p>'
        f'<div class="tracking-dynamic">{search_html}{driver_html}{progress}</div></section>'
    )


def render_customer_tracking_script(payload: dict[str, Any], poll_ms: int) -> str:
    initial_json=json.dumps(payload,ensure_ascii=False,default=str).replace("<","\\u003c").replace(">","\\u003e").replace("&","\\u0026")
    return f'''<script>
(()=>{{
const root=document.querySelector("[data-order-tracking]"),initial={initial_json};
const panel=document.getElementById("assignment-panel"),timeline=document.getElementById("order-timeline");
const pollNote=document.getElementById("tracking-poll-note"),retryButton=document.getElementById("tracking-retry");
const statusUrl=root.dataset.statusUrl,pollInterval={poll_ms};
let timer=null,controller=null,failures=0,stopped=false,polling=false,lastRendered=null,previousSearchRadius=null;
const el=(tag,cls,text)=>{{const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined)n.textContent=text;return n}};
function renderRadar(data,host){{
 if(!data.route.has_delivery_location){{host.append(el("p","radius-note","A delivery location pin is not available yet. The route will be searched when one is confirmed."));return}}
 const wrap=el("div","radar-wrap"),radar=el("div","radar");radar.setAttribute("role","img");radar.setAttribute("aria-label","Animated search centered on your delivery location");
 ["radar-ring","radar-ring","radar-ring","radar-sweep","radar-center"].forEach(c=>radar.append(el("span",c)));
 updateRadarSize(data,radar);
 wrap.append(radar);const legend=el("div","radar-legend");legend.append(el("span","", "Your delivery location"),el("span","","Searching nearby"));wrap.append(legend);host.append(wrap)
}}
function updateRadarSize(data,radar){{
 const radius=data.route.search_radius_km;
 if(radius!==null&&radius!==undefined){{const size=Math.max(145,Math.min(220,145+Number(radius)*1.5));radar.style.setProperty("--radar-size",size+"px")}}
}}
function appendSearchDetails(data,dynamic){{
 const radius=data.route.search_radius_km;
 if(radius!==null&&radius!==undefined)dynamic.append(el("p","radius-note","Latest search reached "+radius+" km"));
 const count=data.route.eligible_driver_count;
 if(count!==null&&count!==undefined&&count>0)dynamic.append(el("p","muted","Latest search found "+count+" eligible delivery partner"+(count===1?"":"s")+"."));
}}
function render(data){{
 const signature=JSON.stringify(data);if(signature===lastRendered)return;lastRendered=signature;
 const radius=data.route.search_radius_km;
 const radiusExpanded=data.stage==="searching"&&radius!==null&&radius!==undefined&&previousSearchRadius!==null&&Number(radius)>Number(previousSearchRadius);
 if(radius!==null&&radius!==undefined)previousSearchRadius=Number(radius);
 const detailText=radiusExpanded?"No nearby partner matched the earlier search. We’re checking a wider area now.":data.detail;
 const state=data.stage,detail=el("p","",detailText),sameSearch=state==="searching"&&panel.dataset.stage==="searching";
 let dynamic;
 if(sameSearch){{
  panel.children[1].textContent=data.message;panel.children[2].textContent=detailText;
  dynamic=panel.querySelector(".tracking-dynamic");
  const radarWrap=dynamic.querySelector(".radar-wrap");
  Array.from(dynamic.children).forEach(child=>{{if(child!==radarWrap)child.remove()}});
  if(radarWrap)updateRadarSize(data,radarWrap.querySelector(".radar"));
  else renderRadar(data,dynamic);
  appendSearchDetails(data,dynamic);
 }}else{{
  dynamic=el("div","tracking-dynamic");panel.dataset.stage=state;
  panel.replaceChildren(el("span","eyebrow","Live delivery status"),el("h2","",data.message),detail,dynamic);
  if(state==="searching"){{renderRadar(data,dynamic);appendSearchDetails(data,dynamic)}}
  if(state==="driver_assigned"||state==="pickup_in_progress"||state==="picked_up"){{
   for(const driver of data.assignment.drivers){{
    const card=el("article","assigned-driver"),name=el("h3","",driver.display_name||"Your delivery partner");
    card.append(name);if(driver.vehicle_type)card.append(el("p","",driver.vehicle_type.replace(/_/g," ")));dynamic.append(card)
   }}
   if(data.eta_minutes!==null&&data.eta_minutes!==undefined)dynamic.append(el("p","radius-note","Confirmed estimate: about "+data.eta_minutes+" minutes"));
   const track=el("a","primary tracking-link","Track delivery ↓");track.href="#live-tracking";dynamic.append(track);
   if(data.approximate_location)dynamic.append(el("p","muted","An approximate live position is available below."));
   else dynamic.append(el("p","muted","Live location is not being shared yet. Delivery progress will continue to update here."));
  }}
  if(state==="delivered"&&data.delivery.delivered_at)dynamic.append(el("p","radius-note","Delivered at "+data.delivery.delivered_at));
  if(data.delivery.pickup_total)dynamic.append(el("p","muted","Farm pickups completed: "+data.delivery.pickup_completed+" of "+data.delivery.pickup_total));
  if(data.delivery.delivery_total)dynamic.append(el("p","muted","Delivery stops completed: "+data.delivery.delivery_completed+" of "+data.delivery.delivery_total));
 }}
 for(const step of data.timeline){{
  const item=timeline.querySelector('[data-timeline-step="'+step.id+'"]');if(!item)continue;
  item.className="timeline-step "+step.state;
  if(step.state==="current")item.setAttribute("aria-current","step");else item.removeAttribute("aria-current");
  const icon=item.querySelector(".timeline-icon");if(icon)icon.textContent=step.state==="done"?"✓":step.state==="current"?"•":"○";
  const heading=item.querySelector("h3");if(heading)heading.textContent=step.label
 }}
 updateApproximateLocation(data.approximate_location);
 updateFarmAvailability(data.supply.farms);
 const total=document.getElementById("tracking-total");
 if(total)total.textContent=data.order.total_paise===null?"Price confirmed after vendor response":"₹"+(data.order.total_paise/100).toFixed(2);
 const payment=document.getElementById("payment-status");
 if(payment)payment.textContent=(data.order.payment_method||"Payment").replace(/_/g," ")+" · "+(data.order.payment_status||"pending");
}}
function updateFarmAvailability(farms){{
 const list=document.getElementById("tracking-farms");list.replaceChildren();
 if(!farms.length){{list.append(el("li","muted","Farm confirmations will appear here."));return}}
 for(const farm of farms){{
  const item=el("li"),name=el("b","",farm.farm_name);
  item.append(name,document.createTextNode(" · "+farm.product_name+" · "+farm.quantity+" "+farm.unit+" · "+farm.status.replace(/_/g," ").replace(/\\b\\w/g,c=>c.toUpperCase())));
  list.append(item)
 }}
}}
function updateApproximateLocation(location){{
 const box=document.getElementById("approximate-location");box.replaceChildren();
 if(!location){{box.append(el("p","muted","Approximate live location will appear here after your delivery partner shares it."));return}}
 const p=el("p","muted","Approximate position updated "+new Date(location.updated_at).toLocaleTimeString());
 const map=el("a","secondary","View approximate map");const url=new URL("https://www.openstreetmap.org/");
 url.searchParams.set("mlat",String(location.latitude));url.searchParams.set("mlon",String(location.longitude));
 url.hash="map=13/"+location.latitude+"/"+location.longitude;map.href=url.href;map.target="_blank";map.rel="noopener noreferrer";
 box.append(p,map)
}}
function schedule(delay){{if(stopped)return;clearTimeout(timer);timer=setTimeout(poll,delay)}}
async function poll(){{
 if(stopped||polling)return;if(document.hidden){{schedule(pollInterval);return}}
 polling=true;controller=new AbortController();
 try{{
  const response=await fetch(statusUrl,{{cache:"no-store",signal:controller.signal}});
  const data=await response.json();if(!response.ok)throw new Error(data.detail||"Status update failed");
  failures=0;render(data);pollNote.textContent="Live updates are on.";retryButton.hidden=true;
  if(data.order.status==="delivered"||data.order.status==="cancelled"){{stop();return}}
  schedule(pollInterval)
 }}catch(error){{
  if(error.name==="AbortError")return;failures++;
  pollNote.textContent="We couldn’t refresh your delivery status. Retrying shortly.";
  retryButton.hidden=false;schedule(Math.min(30000,pollInterval*Math.pow(2,Math.min(failures,2))))
 }}finally{{polling=false;controller=null}}
}}
function stop(){{stopped=true;clearTimeout(timer);if(controller)controller.abort();document.removeEventListener("visibilitychange",visibilityChange)}}
function visibilityChange(){{if(document.hidden)clearTimeout(timer);else if(!stopped)poll()}}
retryButton.addEventListener("click",()=>{{clearTimeout(timer);poll()}})
document.addEventListener("visibilitychange",visibilityChange);window.addEventListener("pagehide",stop,{{once:true}});
render(initial);pollNote.textContent="Live updates are on.";poll()
}})();
</script>'''


def render_customer_tracking_page(payload: dict[str, Any]) -> str:
    order=payload["order"]
    items=''.join(
        f'<li><span>{esc(item["name"])}</span><b>{esc(item["quantity"])} {esc(item["unit"])}</b></li>'
        for item in payload["items"]
    ) or '<li class="muted">No line items were recorded.</li>'
    money=lambda amount: "—" if amount is None else f'₹{int(amount)/100:.2f}'
    farms=''.join(
        f'<li><b>{esc(farm["farm_name"])}</b> · {esc(farm["product_name"])} · '
        f'{esc(farm["quantity"])} {esc(farm["unit"])} · {esc(farm["status"].replace("_"," ").title())}</li>'
        for farm in payload["supply"]["farms"]
    ) or '<li class="muted">Farm confirmations will appear here.</li>'
    timeline=render_customer_tracking_timeline(payload)
    panel=render_customer_tracking_panel(payload)
    delivery=payload["delivery"]
    live_location='<p class="muted">Approximate live location will appear here after your delivery partner shares it.</p>'
    if payload["approximate_location"]:
        point=payload["approximate_location"]
        map_url=f'https://www.openstreetmap.org/?mlat={esc(point["latitude"])}&mlon={esc(point["longitude"])}#map=13/{esc(point["latitude"])}/{esc(point["longitude"])}'
        live_location=f'<p class="muted">Approximate position updated {esc(point["updated_at"])}</p><a class="secondary" target="_blank" rel="noopener noreferrer" href="{map_url}">View approximate map</a>'
    poll_ms=order_status_poll_interval_ms()
    script=render_customer_tracking_script(payload,poll_ms)
    return (
        f'<div class="order-tracking-page" data-order-tracking data-status-url="/ui/customer/orders/{esc(order["id"])}/status" data-poll-ms="{poll_ms}">'
        '<div class="section-head"><span class="eyebrow">Order confirmation</span><h1 style="font-size:clamp(34px,4vw,48px)">Your order is in good hands.</h1>'
        f'<p class="muted">Order placed · {esc(order["created_at"])}</p><code class="tracking-id">Order ID {esc(order["id"])}</code></div>'
        '<div class="tracking-layout"><div class="tracking-summary">'
        '<section><span class="eyebrow">Your order</span><h2 class="order-summary-title">Order summary</h2><ul class="tracking-items">'
        +items+'</ul><h3>Delivery address</h3><p>'+esc(order["delivery_address"] or "Address not available")+'</p>'
        '<div class="tracking-money"><div><span>Produce</span><b>'+money(order["items_paise"])+'</b></div>'
        '<div><span>Platform fee</span><b>'+money(order["platform_paise"])+'</b></div>'
        '<div><span>Delivery &amp; driver</span><b>'+money(order["delivery_paise"])+'</b></div>'
        '<div class="grand-total"><span>Total</span><b id="tracking-total">'+money(order["total_paise"])+'</b></div></div>'
        f'<p id="payment-status" class="muted">{esc((order["payment_method"] or "Payment").replace("_"," ").title())} · {esc(order["payment_status"] or "pending")}</p></section>'
        '<section><h2>Farm availability</h2><ul id="tracking-farms" class="tracking-farms">'+farms+'</ul></section></div>'
        '<div class="tracking-side">'+panel+'<section><h2>Order progress</h2><ol id="order-timeline" class="timeline" aria-label="Order progress">'
        +timeline+'</ol><p id="tracking-poll-note" class="tracking-poll-note" role="status" aria-live="polite">Loading the latest status…</p>'
        '<div class="tracking-retry"><button id="tracking-retry" class="secondary" type="button" hidden>Retry status update</button><a class="secondary" href="/ui/dashboard">My orders</a></div></section>'
        '<section id="live-tracking"><h2>Delivery tracking</h2><p class="muted">Driver locations are approximate and appear only after a delivery partner accepts your route.</p>'
        '<div id="approximate-location">'+live_location+'</div>'
        f'<p class="muted">Pickup progress: {delivery["pickup_completed"]} of {delivery["pickup_total"]} · Delivery progress: {delivery["delivery_completed"]} of {delivery["delivery_total"]}</p>'
        '</section></div></div></div>'+script
    )


@router.get("/ui/customer/orders/{order_id}", response_class=HTMLResponse)
async def customer_order_detail(request: Request, order_id: UUID):
    user=await current_user(request)
    if not user or user["role"]!="customer":
        request.session["after_login"]=f"order:{order_id}"
        return login_view(request,"Sign in as the customer who placed this order to view its delivery status.")
    async with get_pool(request).acquire() as conn:
        payload=await load_customer_order_tracking(conn,user["id"],order_id)
    if payload is None: raise HTTPException(404,"Order not found")
    return page("Order tracking",render_customer_tracking_page(payload),user,cart_count=len(session_cart(request)))


@router.get("/ui/login", response_class=HTMLResponse)
async def login(request: Request):
    return login_view(request)


@router.get("/ui/setup", response_class=HTMLResponse)
async def first_owner_setup(request: Request, notice: str = ""):
    """Create the first operations account from the browser, without SQL."""
    pool = get_pool(request)
    if await pool.fetchval("SELECT EXISTS(SELECT 1 FROM platform_users WHERE role='operations')"):
        return RedirectResponse('/ui/login', 303)
    csrf = esc(csrf_for(request))
    key_field = '<label>Owner setup key</label><input name="setup_key" type="password" required>' if os.getenv('APP_ENV') == 'production' else ''
    body = f'''<div class="form-narrow"><span class="eyebrow">First time setup</span><h1 style="font-size:40px">Create your platform owner</h1><p class="muted">This one-time account manages farms, products, and team access.</p>{f'<p class="error">{esc(notice)}</p>' if notice else ''}<section><form method="post" action="/ui/setup"><input type="hidden" name="csrf" value="{csrf}"><label>Your name</label><input name="full_name" maxlength="120" required><label>Email</label><input name="email" type="email" required><label>Phone in international format</label><input name="phone" type="tel" placeholder="+911234567890" required>{key_field}<button>Create owner account</button></form></section><p><a href="/ui">← Back to the shop</a></p></div>'''
    return page('Platform setup', body)


@router.post("/ui/setup")
async def create_first_owner(request: Request):
    form = await request.form(); check_csrf(request, form)
    name = str(form.get('full_name', '')).strip()[:120]
    email = str(form.get('email', '')).strip().lower()
    phone = str(form.get('phone', '')).strip()
    setup_key = str(form.get('setup_key', ''))
    expected_key = os.getenv('OWNER_SETUP_KEY')
    if os.getenv('APP_ENV') == 'production' and (not expected_key or not secrets.compare_digest(setup_key, expected_key)):
        return await first_owner_setup(request, 'The owner setup key is missing or incorrect. Configure OWNER_SETUP_KEY and try again.')
    if not name or '@' not in email or not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        return await first_owner_setup(request, 'Enter your name, email, and phone in international format.')
    pool = get_pool(request)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(641932701)")
                if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM platform_users WHERE role='operations')"):
                    return RedirectResponse('/ui/login?notice=Owner+setup+is+already+complete', 303)
                row = await conn.fetchrow("INSERT INTO platform_users(full_name,email,phone,role) VALUES($1,$2,$3,'operations') RETURNING id", name, email, phone)
    except asyncpg.UniqueViolationError:
        return await first_owner_setup(request, 'That email or phone is already registered.')
    await issue_challenge(request, row['id'])
    return code_view(request, 'Owner account created. Enter the six-digit code printed in the API server terminal.')


@router.post("/ui/login")
async def start_login(request: Request):
    form = await request.form(); check_csrf(request, form)
    email = str(form.get("email", "")).strip().lower(); phone = str(form.get("phone", "")).strip()
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        return login_view(request, "Enter the phone number in international format, for example +911234567890.")
    async with get_pool(request).acquire() as conn:
        user = await conn.fetchrow("SELECT id FROM platform_users WHERE lower(email)=$1 AND phone=$2 AND is_active", email, phone)
    if user is None:
        return login_view(request, "No active account matches that email and phone. Check the details or create a customer account.")
    await issue_challenge(request, user["id"])
    return code_view(request, "Enter the six-digit code sent to your registered email and phone. In local development, check the API terminal if provider delivery is unavailable.")


@router.post("/ui/register")
async def register(request: Request):
    form = await request.form(); check_csrf(request, form)
    name = str(form.get("full_name", "")).strip()[:120]
    email = str(form.get("email", "")).strip().lower()
    phone = str(form.get("phone", "")).strip()[:32]
    role = str(form.get("role", "customer"))
    if not name or "@" not in email or not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        return login_view(request, "Enter your name, valid email, and phone in international format such as +911234567890.")
    if role not in {"customer", "farmer", "driver"}:
        raise HTTPException(422, "Choose a supported account type")

    if role == "customer":
        async with get_pool(request).acquire() as conn:
            try:
                row = await conn.fetchrow("INSERT INTO platform_users(full_name,email,phone,role) VALUES($1,$2,$3,'customer') RETURNING id", name, email, phone)
            except asyncpg.UniqueViolationError:
                return login_view(request, "An account already uses that email or phone. Sign in instead.")
        await issue_challenge(request, row["id"])
        return code_view(request, "Customer account created. Enter the six-digit code printed in the API server terminal.")

    latitude = longitude = None
    raw_latitude = str(form.get("latitude", "")).strip()
    raw_longitude = str(form.get("longitude", "")).strip()
    if raw_latitude or raw_longitude:
        try:
            latitude, longitude = float(raw_latitude), float(raw_longitude)
            if not math.isfinite(latitude) or not math.isfinite(longitude) or not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
                raise ValueError()
        except ValueError:
            return login_view(request, "Enter both valid location coordinates, or leave both blank.")

    farm_name = str(form.get("farm_name", "")).strip()[:160]
    farm_address = str(form.get("farm_address", "")).strip()[:500]
    if role == "farmer":
        if not farm_name or not farm_address:
            return login_view(request, "Farmer applications need a farm name and address.")
        if latitude is None:
            try:
                point = await geocode_address(farm_address, request.app.state.cache)
            except Exception as exc:
                log.warning("Farmer application address lookup failed (%s)", type(exc).__name__)
                point = None
            if point:
                latitude, longitude = point
        if latitude is None or longitude is None:
            return login_view(request, "We could not locate that farm address. Enter the farm coordinates or use the device location button.")

    display_name = str(form.get("customer_display_name", "")).strip()[:80] or None
    pool = get_pool(request)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                farm_id = None
                if role == "farmer":
                    farm_id = await conn.fetchval(
                        """
                        INSERT INTO farms (name, address, location, status)
                        VALUES ($1, $2, ST_SetSRID(ST_MakePoint($3, $4), 4326)::geography, 'paused')
                        RETURNING id
                        """,
                        farm_name,
                        farm_address,
                        longitude,
                        latitude,
                    )
                row = await conn.fetchrow(
                    """
                    INSERT INTO platform_users (full_name, email, phone, role, farm_id, is_active)
                    VALUES ($1, $2, $3, $4, $5, false)
                    RETURNING id
                    """,
                    name,
                    email,
                    phone,
                    role,
                    farm_id,
                )
                if role == "driver":
                    await ensure_driver_profile(conn, row["id"], full_name=name)
                    await conn.execute(
                        """
                        UPDATE driver_profiles
                        SET customer_display_name = $2,
                            home_location = CASE WHEN $3::double precision IS NULL THEN home_location
                                ELSE ST_SetSRID(ST_MakePoint($4, $3), 4326)::geography END,
                            updated_at = now()
                        WHERE driver_id = $1
                        """,
                        row["id"],
                        display_name,
                        latitude,
                        longitude,
                    )
    except asyncpg.UniqueViolationError:
        return login_view(request, "An account already uses that email or phone. Sign in instead.")

    role_title = "Farmer" if role == "farmer" else "Delivery-agent"
    return page(
        "Application received",
        f'<div class="form-narrow"><section><span class="eyebrow">{role_title} application</span><h1 style="font-size:38px">Application submitted</h1><p>FarmFresh operations will review your details. You can sign in once your account is approved.</p><p class="muted">The application is pending review; it cannot publish stock or receive delivery offers yet.</p><a class="primary" href="/ui">Back to FarmFresh</a></section></div>',
    )


@router.post("/ui/verify")
async def verify(request: Request):
    form = await request.form(); check_csrf(request, form)
    user_id = request.session.get("pending_user"); code = str(form.get("code", ""))
    if not user_id or len(code) != 6 or not code.isdigit():
        return code_view(request, "Invalid or expired verification request. Start again.")
    pool = get_pool(request)
    async with pool.acquire() as conn:
        async with conn.transaction():
            challenge = await conn.fetchrow("SELECT id,code_hash,expires_at,attempts FROM login_challenges WHERE user_id=$1 AND consumed_at IS NULL ORDER BY created_at DESC LIMIT 1 FOR UPDATE", UUID(user_id))
            if challenge is None or challenge["expires_at"] < datetime.now(timezone.utc) or challenge["attempts"] >= 5:
                return code_view(request, "This code expired or reached its attempt limit. Send a new code below to continue.")
            digest = otp_digest(code)
            if not secrets.compare_digest(digest, challenge["code_hash"]):
                await conn.execute("UPDATE login_challenges SET attempts=attempts+1 WHERE id=$1", challenge["id"])
                return code_view(request, "That code is incorrect. Try again; five attempts are allowed.")
            user = await conn.fetchrow("SELECT id,full_name,email,phone,role,farm_id FROM platform_users WHERE id=$1 AND is_active", UUID(user_id))
            if user is None:
                return login_view(request, "Account is inactive.")
            await conn.execute("UPDATE login_challenges SET consumed_at=now() WHERE id=$1", challenge["id"])
    cart=request.session.get("cart",{})
    after_login=request.session.get("after_login")
    request.session.clear()
    if cart: request.session["cart"]=cart
    request.session["user_id"] = str(user["id"])
    request.session["csrf"] = secrets.token_urlsafe(24)
    destination="/ui/checkout" if after_login=="checkout" else "/ui/dashboard"
    if isinstance(after_login,str) and after_login.startswith("order:") and user["role"]=="customer":
        try:
            destination=f"/ui/customer/orders/{UUID(after_login[6:])}"
        except ValueError:
            pass
    return RedirectResponse(destination, status_code=303)


async def current_user(request: Request):
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    async with get_pool(request).acquire() as conn:
        row = await conn.fetchrow("SELECT id,full_name,email,phone,role,farm_id FROM platform_users WHERE id=$1 AND is_active", UUID(user_id))
    if not row:
        request.session.clear(); return None
    data = dict(row); data["csrf"] = csrf_for(request)
    workspace_roles = {
        "customer": ["farmer", "driver"],
        "farmer": ["customer", "driver"],
        "driver": ["customer", "farmer"],
        "operations": ["customer", "farmer", "driver"],
    }.get(data["role"], [])
    data["workspace_session_links"] = workspace_links(request, workspace_roles)
    return data


def form_csrf(user):
    return f'<input type="hidden" name="csrf" value="{esc(user["csrf"])}">'


def table(rows, columns):
    if not rows: return '<p class="muted">No records yet.</p>'
    head = ''.join(f'<th>{esc(label)}</th>' for _, label in columns)
    body = ''.join('<tr>'+''.join(f'<td>{esc(row.get(key))}</td>' for key,_ in columns)+'</tr>' for row in rows)
    return f'<div style="overflow:auto"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def customer_order_status_label(status: str, allocation_status: str | None = None, planning_status: str | None = None, driver_name: str | None = None) -> str:
    if status == 'planning':
        if allocation_status == 'accepted':
            return f'Driver {driver_name} accepted your delivery. Preparing pickup.' if driver_name else 'Driver accepted your delivery. Preparing pickup.'
        if allocation_status == 'offered':
            return 'A delivery partner has been found. Waiting for acceptance before pickup.'
        if allocation_status in {'searching', 'pending_driver'}:
            return 'Route planning complete. Searching for a nearby driver.'
        if planning_status == 'succeeded':
            return 'Route planning complete. Searching for a nearby driver.'
        return 'Farm supply confirmed. Planning your delivery route.'
    return {
        'received':'Order received. We’re checking farm availability.',
        'sourcing':'We’re matching your order to farm stock.',
        'confirmed':'Farm supply confirmed. Queuing route planning.',
        'dispatched':'Your order has been picked up and is on the way.',
        'delivered':'Your order has been delivered.',
        'cancelled':'This order was cancelled.',
        'needs_review':'Our team is checking availability or delivery details and will update this order.',
    }.get(status,'We’re processing your order.')


def build_customer_tracking_payload(
    order: dict[str, Any],
    items: list[dict[str, Any]],
    farms: list[dict[str, Any]],
    route_progress: dict[str, Any],
    assignments: list[dict[str, Any]],
    approximate_location: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create the customer-safe view; intentionally omit driver IDs, exact GPS, and allocation internals."""
    status = str(order["status"])
    allocation_status = str(order.get("driver_allocation_status") or "not_started")
    accepted = [a for a in assignments if a["status"] in {"accepted", "completed"}]
    offered_count = sum(a["status"] == "offered" for a in assignments)
    declined_count = sum(a["status"] == "declined" for a in assignments)
    expired_count = sum(a["status"] == "expired" for a in assignments)
    latest_offer_status = assignments[-1]["status"] if assignments else None
    has_location = bool(order.get("has_delivery_location"))
    route_count = int(order.get("delivery_route_count") or 0)
    driver_status = (
        "accepted" if accepted else
        "offer_pending" if offered_count else
        "reassigning" if declined_count or expired_count else
        "searching" if allocation_status in {"searching", "pending_driver", "failed"} else
        "not_started"
    )
    radius_m = order.get("driver_search_radius_m")
    search_active = driver_status in {"searching", "reassigning"}
    search_radius_km = (
        round(float(radius_m) / 1000, 1)
        if search_active and radius_m is not None and route_count == 1
        else None
    )
    eligible_count = (
        int(order.get("driver_eligible_count") or 0)
        if search_active and radius_m is not None and route_count == 1 and status == "planning"
        else None
    )
    supply_confirmed = status in {"confirmed", "planning", "dispatched", "delivered"}
    eta = order.get("estimated_delivery_minutes") if (accepted or status in {"dispatched", "delivered"}) else None
    drivers = [
        {
            "display_name": a.get("customer_display_name"),
            "vehicle_type": a.get("vehicle_type"),
        }
        for a in accepted
    ]
    approximate = None
    if approximate_location and accepted:
        approximate = {
            "latitude": round(float(approximate_location["latitude"]), 2),
            "longitude": round(float(approximate_location["longitude"]), 2),
            "updated_at": approximate_location["updated_at"].isoformat()
            if hasattr(approximate_location["updated_at"], "isoformat")
            else str(approximate_location["updated_at"]),
        }
    return {
        "order": {
            "id": str(order["id"]),
            "status": status,
            "created_at": order["created_at"].isoformat()
            if hasattr(order["created_at"], "isoformat")
            else str(order["created_at"]),
            "delivery_address": order.get("delivery_address") or "",
            "total_paise": int(order["estimated_total_paise"]) if order.get("estimated_total_paise") is not None else None,
            "items_paise": int(order["items_subtotal_paise"]) if order.get("items_subtotal_paise") is not None else None,
            "platform_paise": int(order.get("platform_fee_paise") or 0),
            "delivery_paise": int(order.get("delivery_fee_paise") or 0),
            "payment_method": order.get("payment_method"),
            "payment_status": order.get("payment_status"),
        },
        "items": [
            {"name": str(item["name"]), "quantity": str(item["quantity"]), "unit": str(item["unit"])}
            for item in items
        ],
        "supply": {
            "status": "confirmed" if supply_confirmed else "review" if status == "needs_review" else "checking",
            "farms": [
                {
                    "farm_name": str(farm["farm_name"]),
                    "product_name": str(farm["product_name"]),
                    "quantity": str(farm["confirmed_quantity"] if farm.get("confirmed_quantity") is not None else farm["requested_quantity"]),
                    "unit": str(farm["unit"]),
                    "status": str(farm["status"]),
                }
                for farm in farms
            ],
        },
        "route": {
            "status": order.get("planning_status"),
            "has_delivery_location": has_location,
            "search_radius_km": search_radius_km,
            "eligible_driver_count": eligible_count,
        },
        "assignment": {
            "status": driver_status,
            "active_offer_count": offered_count,
            "declined_offer_count": declined_count,
            "expired_offer_count": expired_count,
            "latest_offer_status": latest_offer_status,
            "drivers": drivers,
        },
        "delivery": {
            "pickup_total": int(route_progress.get("pickup_total") or 0),
            "pickup_completed": int(route_progress.get("pickup_completed") or 0),
            "delivery_total": int(route_progress.get("delivery_total") or 0),
            "delivery_completed": int(route_progress.get("delivery_completed") or 0),
            "delivered_at": route_progress.get("delivered_at").isoformat()
            if hasattr(route_progress.get("delivered_at"), "isoformat")
            else route_progress.get("delivered_at"),
        },
        "eta_minutes": int(eta) if eta is not None else None,
        "approximate_location": approximate,
    }


def customer_tracking_state(payload: dict[str, Any]) -> tuple[str, str, str]:
    order = payload["order"]
    assignment = payload["assignment"]
    route = payload["route"]
    status = order["status"]
    if status == "delivered":
        return "delivered", "Delivered", "Your order has been delivered. Thank you for supporting local farms."
    if status == "cancelled":
        return "cancelled", "Order cancelled", "This order was cancelled."
    if status == "needs_review":
        return "needs_review", "Our team is reviewing your order", "We’ll update you when the farm or delivery details are resolved."
    if status == "dispatched":
        return "picked_up", "Your order has been picked up", "Your delivery is on its way."
    if assignment["status"] == "accepted" and payload["delivery"]["pickup_completed"] > 0:
        return "pickup_in_progress", "Your order is being picked up", "Your delivery partner is collecting your items from the farms."
    if assignment["status"] == "accepted":
        return "driver_assigned", "Delivery partner confirmed", "Your delivery partner accepted the route. We’ll show delivery progress as the order moves."
    if assignment["status"] == "offer_pending":
        if assignment["declined_offer_count"] or assignment["expired_offer_count"]:
            return "offer_pending", "Waiting for another delivery partner to accept", "An earlier offer was not accepted. We’re arranging another available partner."
        return "offer_pending", "Waiting for a delivery partner to accept", "A route offer has been sent. Your order is not assigned until a partner accepts."
    if assignment["status"] in {"searching", "reassigning"}:
        if assignment["status"] == "reassigning":
            return "searching", "Finding another delivery partner", "An earlier offer was not accepted. We’re checking for another available partner."
        if route["eligible_driver_count"] == 0:
            return "searching", "Finding your delivery partner", "No available delivery partners matched the latest search. We’ll keep checking automatically."
        if route["search_radius_km"] is not None:
            return "searching", "Finding your delivery partner", "Looking for available delivery partners near your delivery location."
        return "searching", "Finding your delivery partner", "Looking for available delivery partners near your delivery location."
    if status in {"confirmed", "planning"} and route["status"] in {"queued", "running", None}:
        if not route["has_delivery_location"]:
            return "route_planning", "Confirming your delivery location", "Your order is saved while the delivery location is prepared for route planning."
        return "route_planning", "Planning your delivery route", "Farm supply is confirmed. We’re preparing a route before searching for a delivery partner."
    if payload["supply"]["status"] == "confirmed":
        return "route_planning", "Planning your delivery route", "Farm supply is confirmed. We’re preparing a route for your order."
    return "supply", "Confirming farm availability", "We’re checking that the farms can provide your selected items."


def customer_tracking_timeline(payload: dict[str, Any]) -> list[dict[str, str]]:
    stage, _, _ = customer_tracking_state(payload)
    status = payload["order"]["status"]
    route_done = payload["route"]["status"] == "succeeded" or payload["assignment"]["status"] in {
        "offer_pending", "accepted"
    } or status in {"dispatched", "delivered"}
    supply_done = payload["supply"]["status"] == "confirmed"
    driver_done = payload["assignment"]["status"] == "accepted" or status in {"dispatched", "delivered"}
    pickup_total = payload["delivery"]["pickup_total"]
    pickup_completed = payload["delivery"]["pickup_completed"]
    pickup_started = pickup_completed > 0
    pickup_done = status in {"dispatched", "delivered"} or (
        pickup_total > 0 and pickup_completed >= pickup_total
    )
    delivered = status == "delivered"
    pickup_label = (
        "Picked up" if pickup_done else
        "Your order is being picked up" if pickup_started else
        "Waiting for farm pickup"
    )
    steps = [
        ("order_placed", "Order placed", "done"),
        ("farm_supply", "Farm supply confirmed" if supply_done else "Confirming farm availability", "done" if supply_done else "current" if stage == "supply" else "upcoming"),
        ("route_planning", "Delivery route", "done" if route_done else "current" if stage == "route_planning" else "upcoming"),
        ("driver", "Delivery partner", "done" if driver_done else "current" if stage in {"searching", "offer_pending"} else "upcoming"),
        ("pickup", pickup_label, "done" if pickup_done else "current" if driver_done else "upcoming"),
        ("delivered", "Delivered", "done" if delivered else "current" if pickup_done else "upcoming"),
    ]
    return [{"id": key, "label": label, "state": state} for key, label, state in steps]


@router.get("/ui/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, notice: str = "", section: str = "overview"):
    user = await current_user(request)
    if not user: return RedirectResponse("/ui/login", status_code=303)
    pool = get_pool(request)
    async with pool.acquire() as conn:
        if user["role"] == "customer":
            orders = await conn.fetch("""SELECT o.id,o.status,o.driver_allocation_status,o.delivery_address,o.estimated_total_paise,o.items_subtotal_paise,o.platform_fee_paise,o.delivery_fee_paise,o.payment_method,o.payment_status,o.estimated_delivery_minutes,o.created_at,pj.status planning_status,
                (SELECT dp.customer_display_name FROM driver_task_assignments a JOIN route_stops rs ON rs.task_id=a.task_id JOIN driver_profiles dp ON dp.driver_id=a.driver_id
                 WHERE rs.order_id=o.id AND a.status IN ('accepted','completed') ORDER BY a.created_at DESC LIMIT 1) assigned_driver_name
                FROM orders o LEFT JOIN planning_jobs pj ON pj.id=o.planning_job_id
                WHERE o.customer_id=$1 ORDER BY o.created_at DESC LIMIT 20""", user["id"])
            commitments_by_order={}
            if orders:
                commitments=await conn.fetch("""SELECT vc.order_id,f.name farm_name,p.name product_name,vc.requested_quantity,vc.unit,
                    vc.status,vc.confirmed_quantity
                    FROM vendor_commitments vc JOIN farms f ON f.id=vc.farm_id JOIN products p ON p.id=vc.product_id
                    WHERE vc.order_id=ANY($1::uuid[]) ORDER BY vc.created_at,vc.id""",[o['id'] for o in orders])
                for commitment in commitments:
                    commitments_by_order.setdefault(commitment['order_id'],[]).append(commitment)
            order_cards=''
            for o in orders:
                cancel=''
                if o['status'] in {'received','sourcing','confirmed'}:
                    cancel=f'<form method="post" action="/ui/customer/cancel">{form_csrf(user)}<input type="hidden" name="id" value="{esc(o["id"])}"><button class="secondary">Cancel</button></form>'
                driver_confirmed = o['driver_allocation_status'] == 'accepted' or o['status'] in {'dispatched', 'delivered'}
                price=f'₹{int(o["estimated_total_paise"])/100:.2f} estimated' if o['estimated_total_paise'] is not None else 'Price confirmed after vendor response'
                eta=f'About {int(o["estimated_delivery_minutes"])} minutes' if (driver_confirmed and o['estimated_delivery_minutes'] is not None) else 'Delivery ETA will be confirmed once a driver accepts'
                breakdown=(f'Produce ₹{int(o["items_subtotal_paise"])/100:.2f} · Platform ₹{int(o["platform_fee_paise"] or 0)/100:.2f} · Delivery & driver ₹{int(o["delivery_fee_paise"] or 0)/100:.2f}' if o['items_subtotal_paise'] is not None else 'Fee breakdown unavailable for this older order')
                payment_action='Cash on delivery · '+('collected' if o['payment_status']=='paid' else 'due on delivery')
                if o['payment_method']=='razorpay' and o['payment_status'] in {'pending','failed'}:
                    if o['status']=='dispatched' and o['estimated_total_paise']:
                        payment_action=f'<button type="button" onclick="payOrder(\'{esc(o["id"])}\')">Pay ₹{int(o["estimated_total_paise"])/100:.2f} online</button>'
                    else:
                        payment_action='Online payment opens when your driver starts delivery.'
                elif o['payment_method']=='razorpay':
                    payment_action='Online payment · '+('paid' if o['payment_status']=='paid' else o['payment_status'])
                payment_html=payment_action if '<button' in payment_action else esc(payment_action)
                progress=customer_order_status_label(o['status'], o['driver_allocation_status'], o['planning_status'], o['assigned_driver_name'])
                farm_rows=commitments_by_order.get(o['id'],[])
                if farm_rows:
                    farm_progress=''.join(f'<li><b>{esc(c["farm_name"])}</b> · {esc(c["product_name"])}: {esc(c["confirmed_quantity"] if c["confirmed_quantity"] is not None else c["requested_quantity"])} {esc(c["unit"])} · {"Stock reserved" if c["status"]=="confirmed" else "Checking availability" if c["status"]=="requested" else "Unavailable; our team is reviewing options"}</li>' for c in farm_rows)
                    farms_html='<details><summary class="farm-summary">Farm stock · '+str(sum(1 for c in farm_rows if c['status']=='confirmed'))+'/'+str(len(farm_rows))+' reserved</summary><ul class="farm-list">'+farm_progress+'</ul></details>'
                elif o['status']=='needs_review':
                    farms_html='<p class="muted farm-list">We couldn’t automatically match every item to a farm. Our team is checking stock and delivery details.</p>'
                else:
                    farms_html='<p class="muted farm-list">Farm requests will appear here as soon as matching offers are found.</p>'
                tracking_html=f'<a class="secondary order-track-link" href="/ui/customer/orders/{esc(o["id"])}">View delivery status →</a>'
                order_cards+=f'<article class="card order-card" data-order-progress="{esc(o["id"])}"><div><small>Order · {esc(str(o["id"])[-8:])}</small><h3 class="order-status">{esc(progress)}</h3><p>{esc(o["delivery_address"] or "Delivery place pending")}</p><b class="order-total">Total: {price}</b><p class="order-breakdown">{breakdown}</p><p>{payment_html}</p><p class="order-eta">{eta}</p><h4>Farm availability</h4><div class="farm-list">{farms_html}</div>{tracking_html}<small>{esc(o["created_at"])}</small></div>{cancel}</article>'
            if not order_cards: order_cards='<p class="muted">No orders yet. Your cart is ready when you are.</p>'
            body='<div class="section-head"><span class="eyebrow">Your account</span><h1 style="font-size:40px">My orders</h1><p class="muted">Orders use current farm stock and delivery routes are planned automatically.</p><a class="primary" href="/ui#shop">Shop fresh →</a></div><section><h2>Order history</h2>'+order_cards+'</section>'
            if razorpay_configured():
                body+='<script src="https://checkout.razorpay.com/v1/checkout.js"></script><script>async function payOrder(id){const csrf='+json.dumps(user['csrf'])+';try{const init=await fetch(`/ui/customer/orders/${id}/payment-intent`,{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body:new URLSearchParams({csrf})});const data=await init.json();if(!init.ok)throw new Error(data.detail||"Could not start payment");const checkout=new Razorpay({key:data.key_id,amount:data.amount,currency:data.currency,name:"FarmFresh",description:"Produce order payment",order_id:data.provider_order_id,handler:async response=>{const body=new URLSearchParams({csrf,razorpay_order_id:response.razorpay_order_id,razorpay_payment_id:response.razorpay_payment_id,razorpay_signature:response.razorpay_signature});const verified=await fetch(`/ui/customer/orders/${id}/payment-verify`,{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body});const result=await verified.json();if(!verified.ok)throw new Error(result.detail||"Payment verification failed");alert(result.message);location.reload()},modal:{ondismiss:()=>{}},theme:{color:"#286641"}});checkout.open()}catch(error){alert(error.message)}}</script>'
            if user.get('role')=='customer':
                body+='<script>const orderStatusLabels={received:"Order received. We’re checking farm availability.",sourcing:"We’re matching your order to farm stock.",confirmed:"Farm supply confirmed. Queuing route planning.",planning:"Route planning complete. Searching for a nearby driver.",dispatched:"Your order has been picked up and is on the way.",delivered:"Your order has been delivered.",cancelled:"This order was cancelled.",needs_review:"Our team is checking availability or delivery details and will update this order."};function formatOrderProgress(o){if(o.status==="planning"){if(o.driver_allocation_status==="offered")return "A delivery partner has been found. Waiting for acceptance before pickup.";if(o.driver_allocation_status==="accepted")return o.assigned_driver_name?`Driver ${o.assigned_driver_name} accepted your delivery. Preparing pickup.`:"Driver accepted your delivery. Preparing pickup.";if(["searching","pending_driver"].includes(o.driver_allocation_status)||o.planning_status==="succeeded")return "Route planning complete. Searching for a nearby driver.";return "Farm supply confirmed. Planning your delivery route."}return orderStatusLabels[o.status]||"We’re processing your order."}const orderMoney=n=>"₹"+(n/100).toFixed(2);async function refreshOrderProgress(){try{const r=await fetch("/ui/customer/order-progress",{cache:"no-store"});if(!r.ok)return;const data=await r.json();for(const o of data.orders){const card=document.querySelector(`[data-order-progress="${o.id}"]`);if(!card)continue;const heading=card.querySelector(".order-status");if(heading)heading.textContent=formatOrderProgress(o);const eta=card.querySelector(".order-eta");if(eta)eta.textContent=(o.eta_minutes!==null&&o.eta_minutes!==undefined)?"About "+o.eta_minutes+" minutes":"Delivery ETA will be confirmed once a driver accepts";const total=card.querySelector(".order-total");if(total)total.textContent="Total: "+(o.total_paise===null?"Price confirmed after vendor response":orderMoney(o.total_paise)+(o.payment_status==="paid"?" · paid":" · estimated"));const breakdown=card.querySelector(".order-breakdown");if(breakdown&&o.items_paise!==null)breakdown.textContent="Produce "+orderMoney(o.items_paise)+" · Platform "+orderMoney(o.platform_paise||0)+" · Delivery & driver "+orderMoney(o.delivery_paise||0);const box=card.querySelector(".farm-list");if(!box)continue;if(o.vendors.length){const details=document.createElement("details"),summary=document.createElement("summary"),list=document.createElement("ul");summary.className="farm-summary";const confirmed=o.vendors.filter(v=>v.status==="confirmed").length;summary.textContent="Farm stock · "+confirmed+"/"+o.vendors.length+" reserved";for(const v of o.vendors){const item=document.createElement("li"),name=document.createElement("b");name.textContent=v.farm_name;item.append(name,document.createTextNode(" · "+v.product_name+": "+(v.confirmed_quantity||v.requested_quantity)+" "+v.unit+" · "+(v.status==="confirmed"?"Stock reserved":v.status==="requested"?"Checking availability":"Unavailable; our team is reviewing options")));list.append(item)}details.append(summary,list);box.replaceChildren(details)}else if(o.status==="needs_review"){box.textContent="We couldn’t automatically match every item to a farm. Our team is checking stock and delivery details."}else{box.textContent="Farm requests will appear here as soon as matching offers are found."}}}refreshOrderProgress();setInterval(refreshOrderProgress,5000)</script>'
        elif user["role"] in {"farmer","vendor"}:
            if not user["farm_id"]:
                body='<h1>Farmer dashboard</h1><p class="error">This account is not linked to a farm yet. Ask an operations user to link your account using platform_users.farm_id.</p>'
            else:
                farm=await conn.fetchrow("SELECT id,name,address,status FROM farms WHERE id=$1",user["farm_id"])
                parcels=await conn.fetch("SELECT id,name,round(ST_Area(shape::geography)::numeric,1) area_sq_m FROM land_parcels WHERE farm_id=$1 ORDER BY name",user["farm_id"])
                products=await conn.fetch("SELECT id,name,default_unit FROM products WHERE status='active' ORDER BY name")
                product_opts=''.join(f'<option value="{esc(p["id"])}" data-unit="{esc(p["default_unit"])}">{esc(p["name"])} ({esc(p["default_unit"])})</option>' for p in products)
                offers=await conn.fetch("SELECT o.id,p.name,o.available_quantity,o.unit,o.unit_price_paise,o.harvest_date,o.quality_grade,o.status FROM produce_offers o JOIN products p ON p.id=o.product_id WHERE o.farm_id=$1 ORDER BY o.harvest_date DESC LIMIT 100",user["farm_id"])
                commits=await conn.fetch("SELECT vc.id,vc.order_id,p.name product_name,vc.delivery_date,vc.requested_quantity,vc.unit,vc.ready_by,vc.status FROM vendor_commitments vc JOIN products p ON p.id=vc.product_id WHERE vc.farm_id=$1 ORDER BY vc.created_at DESC LIMIT 50",user["farm_id"])
                photos=await conn.fetch("SELECT id,caption,created_at FROM farm_photos WHERE farm_id=$1 ORDER BY created_at DESC LIMIT 20",user["farm_id"])
                photo_list=''.join(f'<li><a href="/ui/photos/{esc(p["id"])}">{esc(p["caption"] or "Farm photo")}</a> · {esc(p["created_at"])}</li>' for p in photos) or '<li>No photos uploaded yet.</li>'
                offer_cards=''
                for o in offers:
                    withdraw=''
                    if o['status']=='available':
                        withdraw=f'<form method="post" action="/ui/farmer/withdraw">{form_csrf(user)}<input type="hidden" name="id" value="{esc(o["id"])}"><button class="secondary">Pause this offer</button></form>'
                    offer_cards+=f'<article class="card"><h3>{esc(o["name"])}</h3><p>{esc(o["available_quantity"])} {esc(o["unit"])} left to sell · harvest {esc(o["harvest_date"])}</p><span class="stock">₹{int(o["unit_price_paise"])/100:.2f} / {esc(o["unit"])}</span><p>{esc(o["status"].title())}</p><form method="post" action="/ui/farmer/offer/update">{form_csrf(user)}<input type="hidden" name="id" value="{esc(o["id"])}"><label>Available unreserved stock ({esc(o["unit"])})</label><input name="quantity" type="number" min="0" step="0.001" value="{esc(o["available_quantity"])}" required><label>Price per unit (₹)</label><input name="price" type="number" min="0.01" step="0.01" value="{int(o["unit_price_paise"])/100:.2f}" required><button class="secondary">Save stock and price</button></form>{withdraw}</article>'
                if not offer_cards: offer_cards='<p>No offers yet. Add your first fresh item below.</p>'
                commitment_cards=''
                for c in commits:
                    response=''
                    if c['status']=='requested':
                        response=f'<form method="post" action="/ui/farmer/commitment">{form_csrf(user)}<input type="hidden" name="id" value="{esc(c["id"])}"><label>Your response</label><select name="status"><option value="confirmed">I can provide this</option><option value="shortfall">I can provide less</option><option value="rejected">I cannot provide it</option></select><label>Quantity you can provide</label><input name="quantity" type="number" min="0" step="0.001"><label>When will it be ready?</label><input name="ready_at" type="datetime-local"><button>Send response</button></form>'
                    commitment_cards+=f'<article class="card"><small>{"Customer order · "+esc(str(c["order_id"])[-8:]) if c["order_id"] else "Platform request"}</small><h3>{esc(c["product_name"])}</h3><p>{esc(c["requested_quantity"])} {esc(c["unit"])} requested · needed {esc(c["ready_by"])}</p><b>{esc(c["status"].title())}</b>{response}</article>'
                if not commitment_cards: commitment_cards='<p class="muted">No stock reservations yet. Customers can order available offers linked to this farm. Keep your quantities and prices current so the storefront shows accurate availability.</p>'
                body = (
                    '<div class="section-head"><span class="eyebrow">Your farm space</span><h1 style="font-size:40px">Hello, ' + esc(user["full_name"].split()[0]) + '</h1><p>Manage your harvest and farm requests.</p></div><section><h2>Farm profile</h2>' + table([dict(farm)] if farm else [], [('name','Farm'),('address','Address'),('status','Status')]) + '<h3>Your land</h3>' + table([dict(r) for r in parcels], [('name','Parcel'),('area_sq_m','Area m²')]) + '</section>'
                    '<section><h2>Your produce</h2><p class="muted">Keep these quantities and prices current. Checkout reserves stock automatically, so you don’t need to approve each order.</p><div class="grid">' + offer_cards + '</div>' +
                    '</section><section><h2>Recent FarmFresh orders</h2><p class="muted">Orders reserve the stock shown above automatically. You don’t need to approve each one.</p><div class="grid">' + commitment_cards + '</div></section><section><h2>Upload farm photo</h2><form method="post" enctype="multipart/form-data" action="/ui/farmer/photo">' + form_csrf(user) +
                    '<label>Image (JPEG, PNG, WebP; max 8 MiB)</label><input name="file" type="file" accept="image/jpeg,image/png,image/webp" required>'
                    '<label>Caption</label><input name="caption" maxlength="240"><button>Upload</button></form><h3>Farm gallery</h3><ul>' + photo_list + '</ul></section>'
                    '<section><h2>Add a produce offer</h2><p class="muted">Set your price and available stock. Customers can order published stock directly.</p><form method="post" action="/ui/farmer/offer">' + form_csrf(user) +
                    f'<label>Product</label><select name="product_id" required>{product_opts}</select><label>Available quantity (in the product unit)</label><input type="number" name="quantity" min="0.001" step="0.001" required>'
                    '<label>Price per unit (₹)</label><input name="price" type="number" min="0.01" max="100000" step="0.01" required><p class="muted">Quantity supports up to 3 decimal places; price supports up to 2. Harvest date must be today or later.</p>' + f'<label>Harvest date</label><input name="harvest_date" type="date" min="{date.today().isoformat()}" required>'
                    '<label>Ready at (optional)</label><input name="ready_at" type="datetime-local"><button>Publish offer</button></form></section>'
                    '<section><h2>Add a new product</h2><form method="post" action="/ui/farmer/product">' + form_csrf(user) +
                    '<label>Product name</label><input name="name" maxlength="120" required><label>Category</label><input name="category" maxlength="80" required><label>Unit</label><input name="unit" value="kg" maxlength="24" required><label>Available quantity</label><input name="quantity" type="number" min="0.001" step="0.001" required><label>Price per unit (₹)</label><input name="price" type="number" min="0.01" max="100000" step="0.01" required><p class="muted">Quantity supports up to 3 decimal places; price supports up to 2. Harvest date must be today or later.</p>' + f'<label>Harvest date</label><input name="harvest_date" type="date" min="{date.today().isoformat()}" required><button>Add product and publish offer</button></form></section>'
                )
        elif user["role"] == "driver":
            driver_profile = await conn.fetchrow(
                """
                SELECT ST_Y(home_location::geometry) AS home_lat,
                       ST_X(home_location::geometry) AS home_lon,
                       customer_display_name
                FROM driver_profiles
                WHERE driver_id = $1
                """,
                user["id"],
            )
            home_lat = esc(driver_profile["home_lat"]) if driver_profile and driver_profile["home_lat"] is not None else ""
            home_lon = esc(driver_profile["home_lon"]) if driver_profile and driver_profile["home_lon"] is not None else ""
            customer_display_name = esc(driver_profile["customer_display_name"]) if driver_profile else ""
            assigns=await conn.fetch("""SELECT a.id assignment_id,a.task_id,a.status assignment_status,a.compensation_cents,a.created_at,a.expires_at,
                a.distance_metres,a.duration_minutes,a.search_radius_m,
                coalesce(a.planning_job_id,s.planning_job_id) planning_job_id,s.vehicle_id
                FROM driver_task_assignments a JOIN route_stops s ON s.task_id=a.task_id
                WHERE a.driver_id=$1 ORDER BY CASE WHEN a.status='offered' THEN 0 WHEN a.status='accepted' THEN 1 ELSE 2 END, a.created_at DESC LIMIT 50""",user["id"])
            pending_offer_ids=','.join(sorted(str(a['assignment_id']) for a in assigns if a['assignment_status']=='offered'))
            pending_cards=''
            assignment_cards=''
            for assignment in assigns:
                stops=await conn.fetch("""SELECT rs.id stop_id,rs.stop_type,rs.sequence_number,rs.order_id,rs.arrival_minute,
                    ST_Y(rs.location::geometry) latitude,ST_X(rs.location::geometry) longitude,rs.status,
                    NOT EXISTS(SELECT 1 FROM route_stops pu WHERE pu.order_id=rs.order_id AND pu.stop_type='pickup' AND pu.status<>'picked_up') delivery_ready,
                    (SELECT string_agg(DISTINCT f.name, ', ') FROM vendor_commitments vc JOIN farms f ON f.id=vc.farm_id WHERE vc.order_id=rs.order_id) farm_names,
                    o.delivery_address
                    FROM route_stops rs LEFT JOIN orders o ON o.id=rs.order_id
                    WHERE rs.planning_job_id=$1 AND rs.vehicle_id=$2 ORDER BY rs.sequence_number""",assignment['planning_job_id'],assignment['vehicle_id'])
                stop_list=''
                for stop in stops:
                    lat=esc(stop['latitude']); lon=esc(stop['longitude'])
                    map_link=f'<a class="secondary" target="_blank" rel="noopener" href="https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=16/{lat}/{lon}">Map</a>'
                    event_form=''
                    if assignment['assignment_status']=='accepted':
                        if stop['stop_type']=='pickup':
                            if stop['status']=='picked_up':
                                event_form='<p class="stock">Pickup confirmed</p>'
                            else:
                                event_form=f'<form method="post" action="/ui/driver/event">{form_csrf(user)}<input type="hidden" name="id" value="{esc(stop["stop_id"])}"><input type="hidden" name="event" value="picked_up"><button>Confirm pickup</button></form>'
                        elif stop['stop_type']=='delivery':
                            if stop['status']=='delivered':
                                event_form='<p class="stock">Delivery complete</p>'
                            elif stop['delivery_ready']:
                                event_form=f'<form method="post" action="/ui/driver/event">{form_csrf(user)}<input type="hidden" name="id" value="{esc(stop["stop_id"])}"><input type="hidden" name="event" value="delivered"><button>Mark order delivered</button></form>'
                            else:
                                event_form='<p class="muted">Confirm all farm pickups before marking this delivery complete.</p>'
                        if stop['status'] not in {'delivered','failed','quality_rejected'}:
                            event_form+=f'<form method="post" action="/ui/driver/event">{form_csrf(user)}<input type="hidden" name="id" value="{esc(stop["stop_id"])}"><input type="hidden" name="event" value="failed"><button class="secondary">Report unable to complete</button></form>'
                    stop_label = esc(stop["farm_names"] or "Farm pickup") if stop["stop_type"] == "pickup" else esc(stop["delivery_address"] or f'Order {str(stop["order_id"])[-8:] if stop["order_id"] else ""}')
                    stop_list+=f'<article class="how-card"><b>Stop {esc(stop["sequence_number"]+1)} · {esc(stop["stop_type"].title())}</b><p>{stop_label} · about {esc(stop["arrival_minute"])} min</p><p>Status: {esc(stop["status"].replace("_"," ").title())} {map_link}</p>{event_form}</article>'
                dist_km = f'{int(assignment["distance_metres"])/1000:.1f} km' if assignment['distance_metres'] is not None else 'Distance pending'
                dur_min = f'{int(assignment["duration_minutes"])} min' if assignment['duration_minutes'] is not None else 'Duration pending'
                expiry_line = f'<p class="muted">Offer expires: {esc(assignment["expires_at"])}</p>' if assignment['assignment_status']=='offered' and assignment['expires_at'] else ''
                response_form=''
                if assignment['assignment_status']=='offered':
                    response_form=f'<form method="post" action="/ui/driver/response">{form_csrf(user)}<input type="hidden" name="id" value="{esc(assignment["assignment_id"])}"><button name="status" value="accepted">Accept this route</button><button class="secondary" name="status" value="declined">Decline</button></form>'
                live_share=''
                if assignment['assignment_status']=='accepted':
                    live_share=f'<button type="button" onclick="startDriverTracking(\'{esc(assignment["assignment_id"])}\')">Start live location sharing</button><button class="secondary" type="button" onclick="stopDriverTracking()">Stop sharing</button><span id="driver_tracking_status" class="location-status" aria-live="polite">Location is off until you start sharing.</span>'
                card_html=f'<article class="card"><small>Route offer · {esc(str(assignment["assignment_id"])[-8:])}</small><h3>₹{int(assignment["compensation_cents"])/100:.2f} compensation</h3><p><b>{dist_km}</b> · <b>{dur_min}</b> · Status: {esc(assignment["assignment_status"].replace("_"," ").title())}</p>{expiry_line}{live_share}<div class="grid">{stop_list}</div>{response_form}</article>'
                if assignment['assignment_status']=='offered':
                    pending_cards += card_html
                else:
                    assignment_cards += card_html
            if not pending_cards: pending_cards='<p class="muted">No pending route offers right now.</p>'
            if not assignment_cards: assignment_cards='<p class="muted">No accepted or past delivery jobs yet.</p>'
            body = (
                '<div class="section-head"><span class="eyebrow">Your delivery day</span><h1 style="font-size:40px">Driver jobs</h1><p>Review pending offers, check pickup farms and delivery stops, and tap what happened.</p></div>'
                '<section><h2>Dispatch location</h2><p class="muted">Set your starting location so the system can find you for nearby routes. This is separate from live location sharing, which you can start after accepting a route.</p>'
                '<form method="post" action="/ui/driver/home-location">' + form_csrf(user) +
                f'<label>Latitude</label><input id="driver_home_lat" name="latitude" type="number" step="any" min="-90" max="90" value="{home_lat}" required>'
                f'<label>Longitude</label><input id="driver_home_lon" name="longitude" type="number" step="any" min="-180" max="180" value="{home_lon}" required>'
                '<button type="button" class="secondary" onclick="setDriverHomeLocation()">Use current location</button> <button type="submit">Save dispatch location</button>'
                '<span id="driver_home_status" class="location-status" aria-live="polite"></span></form>'
                '<form method="post" action="/ui/driver/profile">' + form_csrf(user) +
                f'<label>Customer display name (optional)</label><input name="customer_display_name" maxlength="80" value="{customer_display_name}">'
                '<p class="muted">Only shown to your customer after you accept their route. Leave blank to use “Your delivery partner”.</p><button class="secondary">Save profile</button></form></section>'
                '<section id="driver-pending-offers" data-offer-ids="' + esc(pending_offer_ids) + '"><h2>Pending route offers</h2><p id="driver-offer-status" class="muted" aria-live="polite">Checking for new offers automatically.</p><div class="grid">' + pending_cards + '</div></section>'
                '<section><h2>Your routes</h2><div class="grid">' + assignment_cards + '</div></section>'
            )
            body+='<script>(()=>{const section=document.getElementById("driver-pending-offers");if(!section)return;const initial=(section.dataset.offerIds||"").split(",").filter(Boolean).sort().join(",");const status=document.getElementById("driver-offer-status");let timer=null,controller=null,stopped=false,polling=false;function schedule(delay){if(!stopped&&!document.hidden)timer=setTimeout(poll,delay)}async function poll(){if(stopped||polling||document.hidden)return;polling=true;controller=new AbortController();try{const response=await fetch("/ui/driver/offers/status",{cache:"no-store",signal:controller.signal});const data=await response.json();if(!response.ok)throw new Error(data.detail||"Offer refresh failed");const current=(data.offer_ids||[]).slice().sort().join(",");if(current!==initial){status.textContent="A delivery offer changed. Refreshing your dashboard.";window.location.reload();return}status.textContent="Checking for new offers automatically.";schedule(5000)}catch(error){if(error.name!=="AbortError"){status.textContent="Could not refresh delivery offers. Retrying shortly.";schedule(15000)}}finally{polling=false;controller=null}}function visibilityChange(){if(document.hidden){clearTimeout(timer)}else if(!stopped){clearTimeout(timer);poll()}}function stop(){stopped=true;clearTimeout(timer);if(controller)controller.abort();document.removeEventListener("visibilitychange",visibilityChange)}document.addEventListener("visibilitychange",visibilityChange);window.addEventListener("pagehide",stop,{once:true});schedule(5000)})();</script>'
            body+='<script>function setDriverHomeLocation(){const s=document.getElementById("driver_home_status");if(!navigator.geolocation){s.textContent="This browser cannot read your location.";return}if(!window.isSecureContext){s.textContent="Browser location needs HTTPS (localhost works for development).";return}s.textContent="Waiting for GPS permission…";navigator.geolocation.getCurrentPosition(p=>{document.getElementById("driver_home_lat").value=p.coords.latitude.toFixed(6);document.getElementById("driver_home_lon").value=p.coords.longitude.toFixed(6);s.textContent="Location filled in. Save it to receive nearby route offers."},e=>{s.textContent=e.code===1?"Location permission denied. Allow it in browser settings or enter coordinates.":"GPS unavailable; try again or enter coordinates."},{timeout:20000,maximumAge:60000,enableHighAccuracy:true})}const driverTrackingCsrf='+json.dumps(user['csrf'])+';let driverWatch=null;let lastDriverPing=0;function startDriverTracking(assignmentId){const s=document.getElementById("driver_tracking_status");if(!navigator.geolocation){s.textContent="This browser cannot share location.";return}if(!window.isSecureContext){s.textContent="Live location needs HTTPS (localhost works for development).";return}if(driverWatch!==null)navigator.geolocation.clearWatch(driverWatch);s.textContent="Waiting for GPS permission…";driverWatch=navigator.geolocation.watchPosition(async p=>{if(Date.now()-lastDriverPing<10000)return;lastDriverPing=Date.now();const body=new URLSearchParams({csrf:driverTrackingCsrf,assignment_id:assignmentId,latitude:p.coords.latitude,longitude:p.coords.longitude,accuracy:p.coords.accuracy});try{const r=await fetch("/ui/driver/location",{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body});const data=await r.json();if(!r.ok)throw new Error(data.detail||"Location update failed");s.textContent="Sharing live location · accuracy about "+Math.round(p.coords.accuracy)+" m."}catch(e){s.textContent=e.message}},e=>{s.textContent=e.code===1?"Location permission denied. Allow it in browser settings to share with your customer.":"GPS unavailable; try again outdoors."},{timeout:20000,maximumAge:5000,enableHighAccuracy:true})}function stopDriverTracking(){if(driverWatch!==null)navigator.geolocation.clearWatch(driverWatch);driverWatch=null;const s=document.getElementById("driver_tracking_status");if(s)s.textContent="Location sharing stopped."}</script>'
        else:
            if section not in {"overview", "orders", "logistics", "people", "reports"}:
                raise HTTPException(422, "Unknown operations dashboard section")
            counts=await conn.fetch("SELECT status,count(*)::int count FROM orders GROUP BY status ORDER BY status") if section == "overview" else []
            orders=await conn.fetch("""SELECT o.id,o.status,o.driver_allocation_status,o.driver_allocation_attempts,o.driver_eligible_count,o.driver_search_radius_m,o.driver_allocation_failure_reason,
                o.delivery_address,o.estimated_total_paise,o.items_subtotal_paise,o.platform_fee_paise,o.delivery_fee_paise,o.payment_method,o.payment_status,o.estimated_delivery_minutes,o.created_at,(o.delivery_point IS NOT NULL) location_pinned,
                customer.full_name customer_name,
                (SELECT string_agg(p.name||' '||ol.quantity||' '||ol.unit,', ' ORDER BY p.name) FROM order_lines ol JOIN products p ON p.id=ol.product_id WHERE ol.order_id=o.id) items,
                (SELECT count(*)::int FROM vendor_commitments vc WHERE vc.order_id=o.id) vendor_count,
                (SELECT count(*)::int FROM vendor_commitments vc WHERE vc.order_id=o.id AND vc.status='confirmed') confirmed_count,
                (SELECT string_agg(f.name||': '||p.name||' ('||vc.status||')',', ' ORDER BY f.name,p.name)
                 FROM vendor_commitments vc JOIN farms f ON f.id=vc.farm_id JOIN products p ON p.id=vc.product_id
                 WHERE vc.order_id=o.id) supplier_summary,
                (SELECT string_agg(u.full_name||' · ₹'||to_char(a.compensation_cents/100.0,'FM999999990.00')||' · '||a.status||coalesce(' (exp '||to_char(a.expires_at,'HH24:MI:SS')||')',''),', ' ORDER BY a.created_at)
                 FROM driver_task_assignments a JOIN route_stops rs ON rs.task_id=a.task_id JOIN platform_users u ON u.id=a.driver_id
                 WHERE rs.order_id=o.id) driver_offers,
                (SELECT u.full_name FROM driver_task_assignments a JOIN route_stops rs ON rs.task_id=a.task_id JOIN platform_users u ON u.id=a.driver_id
                 WHERE rs.order_id=o.id AND a.status IN ('accepted','completed') ORDER BY a.created_at DESC LIMIT 1) assigned_driver,
                (SELECT a.expires_at FROM driver_task_assignments a JOIN route_stops rs ON rs.task_id=a.task_id
                 WHERE rs.order_id=o.id AND a.status='offered' ORDER BY a.created_at DESC LIMIT 1) offer_expires_at,
                pj.status planning_status,pj.error planning_error
                FROM orders o JOIN platform_users customer ON customer.id=o.customer_id
                LEFT JOIN planning_jobs pj ON pj.id=o.planning_job_id ORDER BY o.created_at DESC LIMIT 50""") if section == "orders" else []
            jobs=await conn.fetch("SELECT id,status,error,created_at FROM planning_jobs ORDER BY created_at DESC LIMIT 20") if section == "logistics" else []
            farms=await conn.fetch("SELECT id,name FROM farms WHERE status='active' ORDER BY name LIMIT 100") if section == "people" else []
            demand=await conn.fetch("WITH daily AS (SELECT ol.product_id,ol.unit,date_trunc('day',o.created_at)::date d,sum(ol.quantity) qty FROM orders o JOIN order_lines ol ON ol.order_id=o.id WHERE o.status<>'cancelled' AND o.created_at>=now()-interval '28 days' GROUP BY ol.product_id,ol.unit,date_trunc('day',o.created_at)::date), pairs AS (SELECT DISTINCT product_id,unit FROM daily), calendar AS (SELECT generate_series(CURRENT_DATE-27,CURRENT_DATE,interval '1 day')::date d) SELECT p.name,pair.unit,round(avg(coalesce(d.qty,0))::numeric,2) daily_mean,round(stddev_pop(coalesce(d.qty,0))::numeric,2) daily_variability FROM pairs pair CROSS JOIN calendar c JOIN products p ON p.id=pair.product_id LEFT JOIN daily d ON d.product_id=pair.product_id AND d.unit=pair.unit AND d.d=c.d GROUP BY p.name,pair.unit ORDER BY daily_mean DESC LIMIT 20") if section == "reports" else []
            upcoming=await conn.fetch("SELECT p.name,vc.status,count(*)::int requests,coalesce(sum(vc.confirmed_quantity),0)::numeric confirmed_qty FROM vendor_commitments vc JOIN products p ON p.id=vc.product_id WHERE vc.delivery_date BETWEEN CURRENT_DATE AND CURRENT_DATE+7 GROUP BY p.name,vc.status ORDER BY p.name") if section == "reports" else []
            route_counts=await conn.fetch("SELECT status,count(*)::int stop_count FROM route_stops WHERE updated_at>=now()-interval '7 days' GROUP BY status ORDER BY status") if section == "logistics" else []
            users=await conn.fetch("""SELECT u.id,u.full_name,u.email,u.phone,u.role,u.is_active,u.farm_id,
                f.name farm_name,f.status farm_status,dp.is_available,dp.active_task_count,v.vehicle_type,
                (SELECT count(*)::int FROM orders o WHERE o.customer_id=u.id) customer_order_count
                FROM platform_users u
                LEFT JOIN farms f ON f.id=u.farm_id
                LEFT JOIN driver_profiles dp ON dp.driver_id=u.id
                LEFT JOIN vehicles v ON v.id=dp.vehicle_id
                WHERE u.role IN ('customer','farmer','driver')
                ORDER BY u.created_at DESC LIMIT 100""") if section == "people" else []
            insights=''.join(f'<article class="ops-kpi"><small>{esc(r["status"].replace("_"," "))}</small><b>{r["count"]}</b></article>' for r in counts)
            account_cards=''
            for account in users:
                relink=''
                details = ""
                role_label = {"customer": "Customer", "farmer": "Farmer", "driver": "Delivery agent"}.get(account["role"], account["role"].title())
                account_state = "Active" if account["is_active"] else "Pending approval" if account["role"] in {"farmer", "driver"} else "Inactive"
                if account['role'] == 'farmer':
                    farm_name=esc(account['farm_name'] or 'No farm linked')
                    choices=''.join(f'<option value="{esc(f["id"])}" {"selected" if account["farm_id"]==f["id"] else ""}>{esc(f["name"])}</option>' for f in farms)
                    details=f'<p><b>Farm:</b> {farm_name} · {esc(account["farm_status"] or "not linked")}</p>'
                    relink=f'<details class="ops-details"><summary>Change farm link</summary><form method="post" action="/ui/operations/users/{esc(account["id"])}/farm">{form_csrf(user)}<label>Farm</label><select name="farm_id" required>{choices}</select><button class="secondary">Save farm link</button></form></details>'
                elif account['role'] == 'customer':
                    details=f'<p><b>Orders:</b> {account["customer_order_count"]}</p>'
                elif account['role'] == 'driver':
                    active_routes = int(account["active_task_count"] or 0)
                    availability = "On an active route" if active_routes else "Available for offers" if account["is_available"] else "Unavailable" if account["is_available"] is not None else "Profile not set up"
                    vehicle = f' · {esc(account["vehicle_type"])}' if account["vehicle_type"] else ""
                    details=f'<p><b>Dispatch:</b> {availability}{vehicle} · {active_routes} active route(s)</p>'
                approval=''
                if not account['is_active'] and account['role'] in {'farmer','driver'}:
                    approval=f'<form method="post" action="/ui/operations/users/{esc(account["id"])}/approve">{form_csrf(user)}<button>Approve {esc(account["role"])} application</button></form>'
                account_cards+=f'<article class="card"><small>{role_label} · {account_state}</small><h3>{esc(account["full_name"])}</h3><p>{esc(account["email"])} · {esc(account["phone"])}</p>{details}{relink}{approval}</article>'
            if not account_cards: account_cards='<p class="muted">No customers, farmers, or delivery agents yet.</p>'
            order_cards=''
            for o in orders:
                price=f'₹{int(o["estimated_total_paise"])/100:.2f} estimated' if o['estimated_total_paise'] is not None else 'Price pending vendor offer'
                eta=f'~{int(o["estimated_delivery_minutes"])} min' if o['estimated_delivery_minutes'] is not None else 'ETA pending location/route'
                supply=f'{o["confirmed_count"]}/{o["vendor_count"]} vendors confirmed'
                driver_summary=esc(o['driver_offers']) if o['driver_offers'] else 'No offers sent yet'
                assigned_driver_str = esc(o['assigned_driver']) if o['assigned_driver'] else 'Unassigned'
                alloc_status = esc(o['driver_allocation_status'] or 'not_started')
                alloc_attempts = int(o['driver_allocation_attempts'] or 0)
                eligible_cnt = int(o['driver_eligible_count'] or 0)
                radius_str = f'{int(o["driver_search_radius_m"])/1000:.1f} km' if o['driver_search_radius_m'] else 'n/a'
                expiry_str = esc(o['offer_expires_at']) if o['offer_expires_at'] else 'n/a'
                failure_str = f'<p class="error">Allocation note: {esc(o["driver_allocation_failure_reason"])}</p>' if o['driver_allocation_failure_reason'] else ''
                supplier_summary = esc(o['supplier_summary']) if o['supplier_summary'] else 'No farm offers were reserved for this order'
                planning=(f'Route: {o["planning_status"]}' if o['planning_status'] else 'Route: waiting for vendor confirmations')
                if o['planning_error']: planning+=f' · {esc(o["planning_error"])}'
                pin_form=''
                if not o['location_pinned'] and o['delivery_address']:
                    pin_form=f'<form method="post" action="/ui/operations/order-location">{form_csrf(user)}<input type="hidden" name="id" value="{esc(o["id"])}"><label>Confirm delivery address</label><input name="address" value="{esc(o["delivery_address"])}" required><button class="secondary">Find address and continue routing</button></form>'
                breakdown=(f'Produce ₹{int(o["items_subtotal_paise"])/100:.2f} · Platform ₹{int(o["platform_fee_paise"] or 0)/100:.2f} · Delivery & driver ₹{int(o["delivery_fee_paise"] or 0)/100:.2f}' if o['items_subtotal_paise'] is not None else 'Fee breakdown unavailable for this older order')
                payment_form=''
                if o['status']=='delivered' and o['payment_method']=='cash_on_delivery' and o['payment_status']=='pending':
                    payment_form=f'<form method="post" action="/ui/operations/orders/{esc(o["id"])}/cash-collected">{form_csrf(user)}<button class="secondary">Confirm cash collected</button></form>'
                payment_method = "Cash on delivery" if o['payment_method'] == 'cash_on_delivery' else "Online payment"
                order_cards+=f'<article class="card ops-order-card"><div class="ops-order-head"><div><small>Order · {esc(str(o["id"])[-8:])} · {esc(o["created_at"])}</small><h3>{esc(o["status"].replace("_"," ").title())}</h3></div><b class="stock">{price}</b></div><div class="ops-order-grid"><p><b>Customer</b><br>{esc(o["customer_name"])}</p><p><b>Items</b><br>{esc(o["items"] or "No line items")}</p><p><b>Deliver to</b><br>{esc(o["delivery_address"] or "Address pending")}</p><p><b>Payment</b><br>{payment_method} · {esc(o["payment_status"])}</p><p><b>Fee breakdown</b><br>{breakdown}</p><p><b>Farm supply</b><br>{supply}</p><p><b>Driver</b><br>{assigned_driver_str}</p><p><b>Delivery estimate</b><br>{eta}</p></div><details class="ops-details"><summary>Farm supply and driver allocation details</summary><p><b>Farm commitments:</b> {supplier_summary}</p><p>{esc(planning)}</p><p>Allocation: <b>{alloc_status}</b> · {eligible_cnt} eligible · {radius_str} search radius · {alloc_attempts} attempt(s)</p><p>Offer expiry: {expiry_str}</p><p>Offer history: {driver_summary}</p>{failure_str}</details>{payment_form}{pin_form}</article>'
            if not order_cards: order_cards='<p>No customer orders yet.</p>'
            demo_tools = ''
            if os.getenv("APP_ENV") != "production":
                demo_tools = (
                    '<details class="ops-tools"><summary>Development tools</summary><form method="post" action="/ui/operations/simulate">' + form_csrf(user) +
                '<label>Farms</label><input name="farms" type="number" value="5" min="1" max="100">'
                '<label>Offers per farm</label><input name="offers" type="number" value="3" min="1" max="20">'
                '<label>Seed</label><input name="seed" type="number" value="42"><button>Generate demo data</button></form></details>'
                )
            operations_sections = [
                ("overview", "Overview"),
                ("orders", "Customer orders"),
                ("logistics", "Delivery logistics"),
                ("people", "People & applications"),
                ("reports", "Reports"),
            ]
            section_links = []
            for key, label in operations_sections:
                current = ' aria-current="page"' if section == key else ""
                section_links.append(f'<a href="/ui/dashboard?section={key}"{current}>{label}</a>')
            section_nav = '<div class="ops-section-nav" aria-label="Operations dashboard sections">' + ''.join(section_links) + '</div>'
            heading = (
                '<div class="ops-heading"><span class="eyebrow">Manage FarmFresh</span>'
                '<h1>Operations</h1><p class="muted">Review orders, delivery progress, and role applications.</p></div>'
                + section_nav
            )
            if section == "overview":
                section_cards = (
                    '<div class="ops-dashboard-grid">'
                    '<a class="ops-dashboard-card" href="/ui/dashboard?section=orders"><b>Customer orders</b><span>Review payments, farm confirmations, and assigned drivers.</span></a>'
                    '<a class="ops-dashboard-card" href="/ui/dashboard?section=logistics"><b>Delivery logistics</b><span>Monitor route planning, driver search, and delivery stops.</span></a>'
                    '<a class="ops-dashboard-card" href="/ui/dashboard?section=people"><b>People & applications</b><span>Manage customers and approve farmer or delivery-agent applications.</span></a>'
                    '<a class="ops-dashboard-card" href="/ui/dashboard?section=reports"><b>Reports</b><span>Review recent demand and upcoming farm commitments.</span></a>'
                    '</div>'
                )
                body = heading + '<section><h2>Order status overview</h2><div class="ops-status-grid">' + insights + '</div></section>' + section_cards + demo_tools
            elif section == "orders":
                body = heading + '<section><h2>Customer orders</h2><p class="muted">Order, payment, farm supply, and assigned delivery partner.</p><div class="grid">' + order_cards + '</div></section>'
            elif section == "logistics":
                body = heading + '<section><h2>Delivery logistics</h2><p class="muted">The route worker plans after farm confirmations, then searches for an available delivery agent and sends an offer. An offer is not an assignment until accepted.</p>' + table([dict(r) for r in jobs], [('status','Route status'),('error','Attention needed'),('created_at','Created')]) + '<h3>Route stops updated in the last 7 days</h3>' + table([dict(r) for r in route_counts], [('status','Status'),('stop_count','Stops')]) + '</section>'
            elif section == "people":
                body = heading + '<section><h2>Customers, farmers & delivery agents</h2><p class="muted">Customers place orders; farmers manage their own farms and produce; delivery agents receive offers after approval.</p><div class="grid">' + account_cards + '</div></section>'
            else:
                body = heading + '<section><h2>Demand & fulfillment reports</h2><p class="muted">Demand values are a historical baseline, not a trained forecast.</p>' + table([dict(r) for r in demand], [('name','Produce'),('unit','Unit'),('daily_mean','Daily mean'),('daily_variability','Variability')]) + '<h3>Farm commitments due in 7 days</h3>' + table([dict(r) for r in upcoming], [('name','Produce'),('status','Status'),('requests','Requests'),('confirmed_qty','Confirmed quantity')]) + '</section>'
    return page("Dashboard", body, user, notice)


@router.get("/ui/search", response_class=HTMLResponse)
async def search(request: Request, product_id: UUID, quantity: float, lat: float, lon: float):
    user=await current_user(request)
    if not user or user["role"]!="customer": return RedirectResponse("/ui/login",303)
    if not math.isfinite(quantity) or quantity<=0 or not -90<=lat<=90 or not -180<=lon<=180:
        raise HTTPException(422,"Enter a positive quantity and valid coordinates")
    async with get_pool(request).acquire() as conn:
        rows=await conn.fetch("""WITH origin AS(SELECT ST_SetSRID(ST_MakePoint($1,$2),4326)::geography p) SELECT f.name farm,o.id offer_id,o.available_quantity,o.unit,o.harvest_date,o.quality_grade,ST_Distance(f.location,origin.p)::int distance_m,(SELECT id FROM farm_photos WHERE farm_id=f.id ORDER BY created_at DESC LIMIT 1) photo_id FROM farms f JOIN produce_offers o ON o.farm_id=f.id CROSS JOIN origin WHERE f.status='active' AND o.status='available' AND o.harvest_date>=CURRENT_DATE AND o.product_id=$3 AND o.available_quantity >= $4 AND ST_DWithin(f.location,origin.p,25000) ORDER BY distance_m LIMIT 50""",lon,lat,product_id,quantity)
    cards = ''
    for r in rows:
        photo = f'<img alt="Farm photo" style="max-width:220px;max-height:150px" src="/ui/photos/{esc(r["photo_id"])}">' if r["photo_id"] else ''
        cards += f'<article class="card">{photo}<h2>{esc(r["farm"])}</h2><p>{esc(r["available_quantity"])} {esc(r["unit"])} · harvest {esc(r["harvest_date"])} · {esc(r["distance_m"])} m away</p><p>Quality grade: {esc(r["quality_grade"] or "Not checked")}</p></article>'
    if not cards:
        cards = '<p>No nearby farms matched this product and quantity.</p>'
    body='<h1>Nearby produce</h1><div class="grid">'+cards+'</div><p><a href="/ui/dashboard">Back to dashboard</a></p>'
    return page("Farm search",body,user)


@router.get("/ui/photos/{photo_id}")
async def ui_photo(request: Request, photo_id: UUID):
    from fastapi.responses import Response
    user=await current_user(request)
    if not user: return RedirectResponse('/ui/login',303)
    async with get_pool(request).acquire() as conn:
        row=await conn.fetchrow("SELECT content_type,data FROM farm_photos WHERE id=$1",photo_id)
    if not row: raise HTTPException(404,'Photo not found')
    return Response(bytes(row['data']),media_type=row['content_type'],headers={'Cache-Control':'private, max-age=300','X-Content-Type-Options':'nosniff'})


async def form_user(request, form, role=None):
    check_csrf(request,form); user=await current_user(request)
    if not user: raise HTTPException(401,"Sign in required")
    if role and user["role"] not in role: raise HTTPException(403,"Not authorized")
    return user


@router.post("/ui/customer/order")
async def customer_order(request: Request):
    form=await request.form(); user=await form_user(request,form,{"customer"})
    payment_method=str(form.get('payment_method','cash_on_delivery'))
    if payment_method not in {'cash_on_delivery','razorpay'} or (payment_method=='razorpay' and not razorpay_configured()):
        raise HTTPException(422,'Choose an available payment method')
    try:
        lat=float(form['lat']) if form.get('lat') else None
        lon=float(form['lon']) if form.get('lon') else None
        if (lat is None)!=(lon is None): raise ValueError()
        if lat is not None and (not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180): raise ValueError()
        address=str(form.get('delivery_address','')).strip()[:500]
        if lat is None and address:
            try:
                point=await geocode_address(address,request.app.state.cache)
                if point: lat,lon=point
            except Exception as exc:
                log.warning('Configured address lookup failed (%s)',type(exc).__name__)
                if os.getenv('APP_ENV') == 'production':
                    return RedirectResponse('/ui/checkout?notice=Address+lookup+failed.+Check+the+address+or+use+your+current+location',303)
        if lat is not None and not address:
            try: address=await reverse_geocode_point(lat,lon,request.app.state.cache) or ''
            except Exception as exc:
                log.warning('Configured reverse geocoder failed (%s)',type(exc).__name__)
                if os.getenv('APP_ENV') == 'production':
                    return RedirectResponse('/ui/checkout?notice=Could+not+find+a+street+address.+Enter+your+address+or+try+again',303)
        if not address and lat is None: raise ValueError()
        if not address: address='GPS location'
    except Exception: return RedirectResponse('/ui/checkout?notice=Add+an+address+or+allow+location',303)
    if os.getenv('APP_ENV') == 'production' and (lat is None or address == 'GPS location'):
        return RedirectResponse('/ui/checkout?notice=Find+your+address+or+share+your+current+location+and+add+a+street+address',303)
    lines=[]
    cart=session_cart(request)
    if not cart: raise HTTPException(422,'Your cart is empty')
    async with get_pool(request).acquire() as conn:
        products=await conn.fetch("SELECT id,default_unit FROM products WHERE status='active' AND id=ANY($1::uuid[])",[UUID(k) for k in cart])
    if len(products)!=len(cart): raise HTTPException(409,'An item in your cart is no longer available; remove it and try again')
    for product in products:
        try: qty=Decimal(cart.get(str(product["id"]),'0'))
        except InvalidOperation: raise HTTPException(422,'Enter valid product quantities')
        if not qty.is_finite() or qty<=0 or qty.as_tuple().exponent < -3 or qty.adjusted() >= 9:
            raise HTTPException(422,'Quantity must fit numeric(12,3) and be non-negative')
        lines.append((product['id'],qty,product['default_unit'],bool(form.get(f'substitute_{product["id"]}'))))
    if not lines: raise HTTPException(422,'Choose at least one product quantity')
    order_id=uuid4(); key='ui-'+secrets.token_urlsafe(18)
    hash_payload=json.dumps({"lines":[[str(x[0]),str(x[1]),x[3]] for x in lines],"address":address,"lat":lat,"lon":lon},sort_keys=True,separators=(',',':'))
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            cart={str(product):str(qty) for product,qty,_,_ in lines}
            quote=await quote_basket(conn,cart,lat,lon,lock=True)
            if quote['missing']:
                message='Stock is not available for every item: '+'; '.join(quote['missing'])+'. Update your cart and try again.'
                return RedirectResponse('/ui/checkout?notice='+urllib.parse.quote(message),303)
            if not quote['all_priced']:
                message='A farm has not set a price for every item. Please try again after the vendor updates its offer.'
                return RedirectResponse('/ui/checkout?notice='+urllib.parse.quote(message),303)
            has_commitments=any(plan['selected'] for plan in quote['plans'])
            stock_complete=has_commitments and not quote['missing']
            initial_status='confirmed' if stock_complete else 'needs_review'
            await conn.execute("INSERT INTO orders(id,customer_id,status,delivery_point,delivery_address,delivery_window,estimated_total_paise,items_subtotal_paise,platform_fee_paise,delivery_fee_paise,payment_method,payment_status,estimated_delivery_minutes,estimated_route_distance_m,idempotency_key,request_hash) VALUES($1,$2,$3,CASE WHEN $4::double precision IS NULL THEN NULL ELSE ST_SetSRID(ST_MakePoint($5,$4),4326)::geography END,$6,NULL,$7,$8,$9,$10,$11,'pending',$12,$13,$14,$15)",order_id,user['id'],initial_status,lat,lon,address,quote['total_paise'],quote['items_paise'],quote['platform_fee_paise'],quote['delivery_fee_paise'],payment_method,quote['eta_minutes'],quote['distance_metres'],key,hashlib.sha256(hash_payload.encode()).hexdigest())
            plan_by_product={plan['product_id']:plan for plan in quote['plans']}
            for product,qty,unit,substitute in lines:
                line_id=await conn.fetchval("INSERT INTO order_lines(order_id,product_id,quantity,unit,allow_substitution) VALUES($1,$2,$3,$4,$5) RETURNING id",order_id,product,qty,unit,substitute)
                plan=plan_by_product[product]
                for picked in plan['selected']:
                    offer=picked['offer']; take=picked['quantity']; commitment_id=uuid4()
                    changed=await conn.execute("UPDATE produce_offers SET available_quantity=available_quantity-$2,status=CASE WHEN available_quantity-$2<=0 THEN 'committed' ELSE status END WHERE id=$1 AND available_quantity >= $2",offer['offer_id'],take)
                    if changed!='UPDATE 1': raise HTTPException(409,'Produce availability changed; please review your cart and try again')
                    ckey=f'order:{order_id}:offer:{offer["offer_id"]}:line:{line_id}'
                    digest=hashlib.sha256(f'{order_id}:{line_id}:{offer["offer_id"]}:{take}'.encode()).hexdigest()
                    await conn.execute("""INSERT INTO vendor_commitments(id,farm_id,product_id,delivery_date,requested_quantity,confirmed_quantity,unit,ready_by,confirmed_ready_at,status,idempotency_key,request_hash,order_id,order_line_id,offer_id)
                        VALUES($1,$2,$3,CURRENT_DATE,$4,$4,$5,coalesce($6,now()+interval '6 hours'),coalesce($6,now()+interval '6 hours'),'confirmed',$7,$8,$9,$10,$11)""",
                        commitment_id,offer['farm_id'],product,take,unit,offer['ready_at'],ckey,digest,order_id,line_id,offer['offer_id'])
            if initial_status=='confirmed':
                await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'received','confirmed','Stock reserved from the vendor’s current inventory')",order_id)
                if lat is not None:
                    await queue_order_route(conn,order_id)
            else:
                await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'received','needs_review','No vendor offers are currently available')",order_id)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.received',$2::jsonb)",order_id,json.dumps({'order_id':str(order_id),'status':initial_status}))
    request.session['cart']={}
    return RedirectResponse(f'/ui/customer/orders/{order_id}',303)


@router.post("/ui/customer/orders/{order_id}/payment-intent")
async def customer_payment_intent(request: Request, order_id: UUID):
    form=await request.form(); user=await form_user(request,form,{"customer"})
    if not razorpay_configured(): raise HTTPException(503,'Online payments are not configured')
    pool=get_pool(request)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                order=await conn.fetchrow("SELECT status,payment_method,payment_status,estimated_total_paise FROM orders WHERE id=$1 AND customer_id=$2 FOR UPDATE",order_id,user['id'])
                if not order: raise HTTPException(404,'Order not found')
                if order['payment_method']!='razorpay': raise HTTPException(409,'This order was placed with a different payment method')
                if order['status']!='dispatched': raise HTTPException(409,'Online payment opens when your driver starts delivery and the final route fee is known')
                if order['payment_status']=='paid': raise HTTPException(409,'This order is already paid')
                amount=int(order['estimated_total_paise'] or 0)
                if amount<=0: raise HTTPException(409,'The order has no final payable amount yet')
                existing=await conn.fetchrow("SELECT provider_order_id,amount_paise,currency FROM payment_transactions WHERE order_id=$1 AND status IN ('created','failed')",order_id)
                if existing:
                    if int(existing['amount_paise'])!=amount: raise HTTPException(409,'Order total changed; contact platform support before paying')
                    provider_order_id=existing['provider_order_id']; currency=existing['currency']
                    await conn.execute("UPDATE orders SET payment_status='pending' WHERE id=$1 AND payment_status='failed'",order_id)
                else:
                    try: remote=await create_razorpay_order(amount,str(order_id))
                    except PaymentProviderError as exc: raise HTTPException(502,str(exc)) from exc
                    provider_order_id=remote['id']; currency=remote.get('currency','INR')
                    await conn.execute("INSERT INTO payment_transactions(id,order_id,provider,provider_order_id,amount_paise,currency,status) VALUES($1,$2,'razorpay',$3,$4,$5,'created')",uuid4(),order_id,provider_order_id,amount,currency)
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(409,'Payment is already being initialized; refresh and try again') from exc
    return JSONResponse({'key_id':razorpay_key_id(),'provider_order_id':provider_order_id,'amount':amount,'currency':currency})


@router.post("/ui/customer/orders/{order_id}/payment-verify")
async def customer_payment_verify(request: Request, order_id: UUID):
    form=await request.form(); user=await form_user(request,form,{"customer"})
    payment_id=str(form.get('razorpay_payment_id','')).strip()
    callback_order_id=str(form.get('razorpay_order_id','')).strip()
    signature=str(form.get('razorpay_signature','')).strip()
    async with get_pool(request).acquire() as conn:
        txn=await conn.fetchrow("SELECT t.provider_order_id,t.amount_paise,t.currency,o.payment_status FROM payment_transactions t JOIN orders o ON o.id=t.order_id WHERE t.order_id=$1 AND o.customer_id=$2",order_id,user['id'])
    if not txn or not payment_id or callback_order_id!=txn['provider_order_id'] or not verify_checkout_signature(txn['provider_order_id'],payment_id,signature):
        raise HTTPException(400,'Payment signature could not be verified')
    try: payment=await fetch_razorpay_payment(payment_id)
    except PaymentProviderError as exc: raise HTTPException(502,str(exc)) from exc
    if payment.get('order_id')!=txn['provider_order_id'] or int(payment.get('amount',-1))!=int(txn['amount_paise']) or payment.get('currency')!=txn['currency']:
        raise HTTPException(400,'Payment details do not match this order')
    if payment.get('status')!='captured':
        return JSONResponse({'status':'pending','message':'Payment is awaiting the provider’s capture confirmation.'},status_code=202)
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            await conn.execute("UPDATE payment_transactions SET provider_payment_id=$2,status='captured',updated_at=now() WHERE order_id=$1",order_id,payment_id)
            await conn.execute("UPDATE orders SET payment_status='paid',updated_at=now() WHERE id=$1 AND payment_status<>'paid'",order_id)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload,idempotency_key,request_hash) VALUES('order',$1,'order.payment_captured',$2::jsonb,$3,$4) ON CONFLICT(idempotency_key) DO NOTHING",order_id,json.dumps({'order_id':str(order_id),'provider':'razorpay'}),f'payment-captured:{order_id}',hashlib.sha256(str(order_id).encode()).hexdigest())
    return JSONResponse({'status':'paid','message':'Payment verified successfully.'})


@router.post("/v1/payments/razorpay/webhook")
async def razorpay_webhook(request: Request):
    raw=await request.body()
    signature=request.headers.get('X-Razorpay-Signature','')
    event_id=request.headers.get('X-Razorpay-Event-Id') or hashlib.sha256(raw).hexdigest()
    from app.payments import verify_webhook_signature
    if not verify_webhook_signature(raw,signature): raise HTTPException(400,'Invalid payment webhook signature')
    try: payload=json.loads(raw); event_type=str(payload['event']); data=payload.get('payload',{})
    except Exception: raise HTTPException(400,'Invalid payment webhook payload')
    entity=None
    if event_type.startswith('payment.'):
        entity=(data.get('payment') or {}).get('entity')
    elif event_type=='refund.processed':
        entity=(data.get('refund') or {}).get('entity')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            inserted=await conn.fetchval("INSERT INTO payment_webhook_events(event_id,event_type) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING event_id",event_id,event_type)
            if not inserted: return {'received':True,'duplicate':True}
            txn=None
            if entity and event_type=='refund.processed':
                txn=await conn.fetchrow("SELECT order_id,amount_paise FROM payment_transactions WHERE provider_payment_id=$1 FOR UPDATE",entity.get('payment_id'))
            elif entity:
                txn=await conn.fetchrow("SELECT order_id,amount_paise FROM payment_transactions WHERE provider_order_id=$1 FOR UPDATE",entity.get('order_id'))
            if txn and event_type=='payment.captured' and int(entity.get('amount',-1))==int(txn['amount_paise']):
                await conn.execute("UPDATE payment_transactions SET provider_payment_id=$2,status='captured',updated_at=now() WHERE order_id=$1",txn['order_id'],entity.get('id'))
                await conn.execute("UPDATE orders SET payment_status='paid',updated_at=now() WHERE id=$1",txn['order_id'])
                await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload,idempotency_key,request_hash) VALUES('order',$1,'order.payment_captured',$2::jsonb,$3,$4) ON CONFLICT(idempotency_key) DO NOTHING",txn['order_id'],json.dumps({'order_id':str(txn['order_id']),'provider':'razorpay'}),f'payment-captured:{txn["order_id"]}',hashlib.sha256(str(txn['order_id']).encode()).hexdigest())
            elif txn and event_type=='payment.failed':
                await conn.execute("UPDATE payment_transactions SET provider_payment_id=$2,status='failed',updated_at=now() WHERE order_id=$1",txn['order_id'],entity.get('id'))
                await conn.execute("UPDATE orders SET payment_status='failed',updated_at=now() WHERE id=$1 AND payment_status='pending'",txn['order_id'])
            elif txn and event_type=='refund.processed' and int(entity.get('amount',0))>=int(txn['amount_paise']):
                await conn.execute("UPDATE payment_transactions SET status='refunded',updated_at=now() WHERE order_id=$1",txn['order_id'])
                await conn.execute("UPDATE orders SET payment_status='refunded',updated_at=now() WHERE id=$1",txn['order_id'])
            await conn.execute("UPDATE payment_webhook_events SET processed_at=now() WHERE event_id=$1",event_id)
    return {'received':True}


@router.post("/ui/location/resolve")
async def resolve_ui_location(request: Request):
    form=await request.form(); check_csrf(request,form)
    address=' '.join(str(form.get('address','')).split())[:500]
    if len(address)<5:
        return JSONResponse({'detail':'Enter a more complete delivery address.'},status_code=422)
    if not os.getenv('GEOCODER_URL','').strip():
        return JSONResponse({'detail':'Address lookup is not configured yet. Set GEOCODER_URL in .env, restart the app, or use your current location.'},status_code=503)
    try:
        point=await geocode_address(address,request.app.state.cache)
    except Exception as exc:
        log.warning('Address lookup provider failed (%s)',type(exc).__name__)
        return JSONResponse({'detail':'Address lookup service failed. Check the address or try your current location.'},status_code=502)
    if not point:
        return JSONResponse({'detail':'We could not match that address. Add the district, city, and postal code, or share your current location.'},status_code=404)
    return JSONResponse({'latitude':point[0],'longitude':point[1]})


@router.post("/ui/location/reverse")
async def reverse_ui_location(request: Request):
    form=await request.form(); check_csrf(request,form)
    try:
        lat=float(form.get('lat','')); lon=float(form.get('lon',''))
        if not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180: raise ValueError()
    except (TypeError,ValueError):
        return JSONResponse({'detail':'The browser location pin was invalid. Try sharing location again.'},status_code=422)
    if not os.getenv('GEOCODER_URL','').strip() and not os.getenv('GEOCODER_REVERSE_URL','').strip():
        return JSONResponse({'detail':'Reverse address lookup is not configured. Add a street address or landmark.'},status_code=503)
    try: address=await reverse_geocode_point(lat,lon,request.app.state.cache)
    except Exception as exc:
        log.warning('Reverse geocoder failed (%s)',type(exc).__name__)
        return JSONResponse({'detail':'Reverse address lookup failed. Add a street address or landmark.'},status_code=502)
    if not address:
        return JSONResponse({'detail':'No street address was found near this pin. Add a street address or landmark.'},status_code=404)
    return JSONResponse({'address':address})


@router.post("/ui/customer/cancel")
async def customer_cancel(request: Request):
    form=await request.form(); user=await form_user(request,form,{"customer"})
    try: oid=UUID(str(form['id']))
    except Exception: raise HTTPException(422,'Invalid order ID')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            old=await conn.fetchval("SELECT status FROM orders WHERE id=$1 AND customer_id=$2 FOR UPDATE",oid,user['id'])
            if old is None: raise HTTPException(404,'Order not found')
            if old not in {'received','sourcing','confirmed'}: raise HTTPException(409,'This order can no longer be cancelled from the customer portal')
            await conn.execute("UPDATE orders SET status='cancelled',updated_at=now() WHERE id=$1",oid)
            await release_order_offers(conn,oid)
            await release_driver_capacity_for_order(conn,oid,'cancelled')
            await conn.execute("UPDATE vendor_commitments SET status='cancelled',updated_at=now() WHERE order_id=$1 AND status IN ('requested','confirmed')",oid)
            await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,$2,'cancelled','Customer requested cancellation')",oid,old)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.cancelled',$2::jsonb)",oid,'{"order_id":"'+str(oid)+'"}')
    return RedirectResponse('/ui/dashboard?notice=Order+cancellation+recorded',303)


@router.post("/ui/farmer/commitment")
async def farmer_commitment(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    try:
        cid=UUID(str(form['id'])); state=str(form['status']); quantity=Decimal(str(form['quantity'])) if form.get('quantity') else None
        ready=datetime.fromisoformat(str(form['ready_at'])) if form.get('ready_at') else None
        if ready and ready.tzinfo is None: ready=ready.replace(tzinfo=timezone(timedelta(hours=5,minutes=30)))
        if state not in {'confirmed','shortfall','rejected'}: raise ValueError()
        if state in {'confirmed','shortfall'} and (quantity is None or not valid_quantity(quantity,True) or ready is None): raise ValueError()
    except Exception: raise HTTPException(422,'Check commitment response fields')
    async with get_pool(request).acquire() as conn:
        if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
        async with conn.transaction():
            row=await conn.fetchrow("UPDATE vendor_commitments SET status=$3,confirmed_quantity=$4,confirmed_ready_at=$5,response_note='Farmer portal response',updated_at=now() WHERE id=$1 AND farm_id=$2 AND status='requested' RETURNING id,order_id,offer_id,requested_quantity",cid,user['farm_id'],state,quantity,ready)
            if not row: raise HTTPException(404,'Request not found or already answered')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('vendor_commitment',$1,'vendor.commitment_responded',$2::jsonb)",cid,'{"commitment_id":"'+str(cid)+'","status":"'+state+'"}')
            if row['offer_id']:
                release=Decimal(row['requested_quantity'])-(quantity or Decimal(0))
                if release>0:
                    await conn.execute("UPDATE produce_offers SET available_quantity=available_quantity+$2,status='available' WHERE id=$1",row['offer_id'],release)
            if row['order_id']:
                await queue_order_route(conn,row['order_id'])
    return RedirectResponse('/ui/dashboard?notice=Commitment+response+saved',303)


@router.post("/ui/farmer/photo")
async def farmer_photo(request: Request, file: UploadFile=File(...), caption: str=Form(default=""), csrf: str=Form(...)):
    form={"csrf":csrf}; user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    if file.content_type not in {'image/jpeg','image/png','image/webp'}: raise HTTPException(415,'Upload JPEG, PNG, or WebP')
    data=await file.read(8*1024*1024+1)
    if not data or len(data)>8*1024*1024: raise HTTPException(413,'Photo limit is 8 MiB')
    if not is_image(file.content_type,data): raise HTTPException(415,'File contents do not match the selected image type')
    async with get_pool(request).acquire() as conn:
        await conn.execute("INSERT INTO farm_photos(farm_id,content_type,caption,data) VALUES($1,$2,$3,$4)",user['farm_id'],file.content_type,caption[:240],data)
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Photo+uploaded',303)


@router.post("/ui/farmer/offer")
async def farmer_offer(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    try:
        product=UUID(str(form['product_id'])); quantity=Decimal(str(form['quantity'])); harvest=datetime.fromisoformat(str(form['harvest_date'])).date()
        price=Decimal(str(form['price']))
        ready=datetime.fromisoformat(str(form['ready_at'])) if form.get('ready_at') else None
        if not valid_quantity(quantity) or not price.is_finite() or price<=0 or price>Decimal('100000') or harvest<datetime.now().date(): raise ValueError()
        if ready and ready.tzinfo is None: ready=ready.replace(tzinfo=timezone(timedelta(hours=5,minutes=30)))
    except Exception: raise HTTPException(422,'Check product, quantity, date, and readiness fields')
    async with get_pool(request).acquire() as conn:
        product_row=await conn.fetchrow("SELECT default_unit FROM products WHERE id=$1 AND status='active'",product)
        if not product_row: raise HTTPException(422,'Choose an active product')
        offer_id=uuid4()
        async with conn.transaction():
            await conn.execute("INSERT INTO produce_offers(id,farm_id,product_id,available_quantity,unit,unit_price_paise,harvest_date,ready_at,status) VALUES($1,$2,$3,$4,$5,$6,$7,$8,'available')",offer_id,user['farm_id'],product,quantity,product_row['default_unit'],int(price*100),harvest,ready)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.offer_created',$2::jsonb)",offer_id,'{"offer_id":"'+str(offer_id)+'"}')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Produce+offer+published',303)


@router.post("/ui/farmer/offer/update")
async def farmer_offer_update(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    try:
        offer_id=UUID(str(form['id'])); quantity=Decimal(str(form['quantity'])); price=Decimal(str(form['price']))
        if not quantity.is_finite() or quantity<0 or quantity.as_tuple().exponent < -3 or quantity.adjusted()>=9:
            raise ValueError()
        if not price.is_finite() or price<=0 or price>Decimal('100000') or price.as_tuple().exponent < -2:
            raise ValueError()
    except Exception: raise HTTPException(422,'Enter valid stock and a price with up to two decimal places')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            changed=await conn.fetchval("""UPDATE produce_offers SET available_quantity=$3,unit_price_paise=$4,
                status=CASE WHEN $3>0 THEN 'available' ELSE 'unavailable' END
                WHERE id=$1 AND farm_id=$2 RETURNING id""",offer_id,user['farm_id'],quantity,int(price*100))
            if not changed: raise HTTPException(404,'Offer not found for your farm')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.offer_stock_updated',$2::jsonb)",offer_id,json.dumps({'offer_id':str(offer_id),'available_quantity':str(quantity)}))
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Stock+and+price+updated',303)


@router.post("/ui/farmer/product")
async def farmer_product_create(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    name,category,unit,quantity,price,harvest=parse_farmer_product_form(form)
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            product_id=await conn.fetchval("INSERT INTO products(name,category,default_unit,max_transit_minutes) VALUES($1,$2,$3,720) ON CONFLICT(name) DO UPDATE SET status='active' RETURNING id",name,category,unit)
            offer_id=uuid4()
            await conn.execute("INSERT INTO produce_offers(id,farm_id,product_id,available_quantity,unit,unit_price_paise,harvest_date,status) VALUES($1,$2,$3,$4,$5,$6,$7,'available')",offer_id,user['farm_id'],product_id,quantity,unit,int(price*100),harvest)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.offer_created',$2::jsonb)",offer_id,json.dumps({'offer_id':str(offer_id),'product_id':str(product_id)}))
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Product+and+offer+published',303)


@router.post("/ui/farmer/withdraw")
async def farmer_withdraw_offer(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    try: offer=UUID(str(form['id']))
    except Exception: raise HTTPException(422,'Invalid offer ID')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            row=await conn.fetchrow("UPDATE produce_offers SET status='unavailable' WHERE id=$1 AND farm_id=$2 AND status='available' RETURNING id",offer,user['farm_id'])
            if not row: raise HTTPException(404,'Available offer not found for your farm')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.offer_withdrawn',$2::jsonb)",offer,'{"offer_id":"'+str(offer)+'"}')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Offer+withdrawn',303)


@router.post("/ui/driver/response")
async def driver_response(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    try: aid=UUID(str(form['id'])); state=str(form['status'])
    except Exception: raise HTTPException(422,'Invalid assignment ID')
    if state not in {'accepted','declined'}: raise HTTPException(422,'Invalid response')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            try:
                await respond_to_assignment_atomic(
                    conn,
                    assignment_id=aid,
                    new_status=state,
                    driver_id=user['id'],
                )
            except KeyError as exc:
                raise HTTPException(404,'Assignment not found') from exc
            except ValueError as exc:
                raise HTTPException(409,str(exc)) from exc
    return RedirectResponse('/ui/dashboard?notice=Assignment+response+saved',303)


@router.get("/ui/driver/offers/status")
async def driver_offer_status(request: Request):
    user = await current_user(request)
    if not user:
        raise HTTPException(401, "Sign in required")
    if user["role"] != "driver":
        raise HTTPException(403, "Driver account required")
    async with get_pool(request).acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT a.id
            FROM driver_task_assignments a
            JOIN route_stops s ON s.task_id = a.task_id
            WHERE a.driver_id = $1 AND a.status = 'offered'
            ORDER BY a.created_at DESC
            LIMIT 50
            """,
            user["id"],
        )
    return JSONResponse(
        {"offer_ids": [str(row["id"]) for row in rows]},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/ui/driver/home-location")
async def driver_home_location(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    try:
        lat=float(form["latitude"]); lon=float(form["longitude"])
        if not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180:
            raise ValueError()
    except (KeyError,TypeError,ValueError):
        raise HTTPException(422,"Enter valid latitude and longitude")
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            await ensure_driver_profile(conn,user["id"],full_name=user["full_name"])
            await conn.execute(
                """
                UPDATE driver_profiles
                SET home_location=ST_SetSRID(ST_MakePoint($3,$2),4326)::geography,
                    updated_at=now()
                WHERE driver_id=$1
                """,
                user["id"],lat,lon,
            )
    return RedirectResponse("/ui/dashboard?notice=Dispatch+location+saved",303)


@router.post("/ui/driver/profile")
async def driver_profile_update(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    display_name=str(form.get("customer_display_name","")).strip()[:80] or None
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            await ensure_driver_profile(conn,user["id"],full_name=user["full_name"])
            await conn.execute(
                """
                UPDATE driver_profiles
                SET customer_display_name=$2, updated_at=now()
                WHERE driver_id=$1
                """,
                user["id"],
                display_name,
            )
    return RedirectResponse("/ui/dashboard?notice=Driver+profile+saved",303)


@router.post("/ui/driver/location")
async def driver_live_location(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    try:
        assignment_id=UUID(str(form['assignment_id']))
        lat=float(form['latitude']); lon=float(form['longitude']); accuracy=float(form.get('accuracy','0'))
        if not all(math.isfinite(v) for v in (lat,lon,accuracy)) or not -90<=lat<=90 or not -180<=lon<=180 or not 0<=accuracy<=10000: raise ValueError()
    except (KeyError,TypeError,ValueError): raise HTTPException(422,'Invalid driver location')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            assignment=await conn.fetchrow("""SELECT a.id,anchor.planning_job_id,anchor.vehicle_id FROM driver_task_assignments a
                JOIN route_stops anchor ON anchor.task_id=a.task_id
                WHERE a.id=$1 AND a.driver_id=$2 AND a.status='accepted'
                AND EXISTS(SELECT 1 FROM route_stops s WHERE s.planning_job_id=anchor.planning_job_id AND s.vehicle_id=anchor.vehicle_id AND s.status NOT IN ('delivered','failed'))""",assignment_id,user['id'])
            if not assignment: raise HTTPException(403,'No active accepted route is linked to this driver')
            order_ids=await conn.fetch("SELECT DISTINCT order_id FROM route_stops WHERE planning_job_id=$1 AND vehicle_id=$2 AND order_id IS NOT NULL AND stop_type='delivery' AND status NOT IN ('delivered','failed')",assignment['planning_job_id'],assignment['vehicle_id'])
            await conn.execute("""INSERT INTO driver_live_locations(driver_id,assignment_id,location,accuracy_metres,updated_at)
                VALUES($1,$2,ST_SetSRID(ST_MakePoint($3,$4),4326)::geography,$5,now())
                ON CONFLICT(driver_id) DO UPDATE SET assignment_id=EXCLUDED.assignment_id,location=EXCLUDED.location,accuracy_metres=EXCLUDED.accuracy_metres,updated_at=now()""",user['id'],assignment_id,lon,lat,accuracy)
            updated_at=datetime.now(timezone.utc).isoformat()
            tracking={'latitude':lat,'longitude':lon,'accuracy_metres':accuracy,'updated_at':updated_at}
            for item in order_ids:
                await set_json(request.app.state.cache,f"tracking:order:{item['order_id']}",tracking,45)
    return JSONResponse({'status':'sharing','updated_at':updated_at})


@router.post("/ui/driver/event")
async def driver_event(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    try: sid=UUID(str(form['id'])); event=str(form['event'])
    except Exception: raise HTTPException(422,'Invalid stop/event')
    if event not in {'arrived','picked_up','delivered','failed','quality_rejected'}: raise HTTPException(422,'Invalid event')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            row=await conn.fetchrow("""SELECT s.id,s.order_id,s.planning_job_id,s.vehicle_id,s.stop_type,s.status FROM route_stops s
                JOIN driver_task_assignments a ON a.driver_id=$2 AND a.status='accepted'
                JOIN route_stops anchor ON anchor.task_id=a.task_id AND anchor.planning_job_id=s.planning_job_id AND anchor.vehicle_id=s.vehicle_id
                WHERE s.id=$1""",sid,user['id'])
            if not row: raise HTTPException(404,'Assigned stop not found')
            if row['status'] in {'delivered','failed','quality_rejected'}:
                raise HTTPException(409,'This stop is already complete')
            if event=='picked_up' and row['stop_type']!='pickup':
                raise HTTPException(409,'Only a farm pickup stop can be confirmed as picked up')
            if event=='delivered':
                if row['stop_type']!='delivery':
                    raise HTTPException(409,'Only a delivery stop can be marked delivered')
                pickups_left=await conn.fetchval(
                    "SELECT count(*) FROM route_stops WHERE order_id=$1 AND stop_type='pickup' AND status<>'picked_up'",
                    row['order_id'],
                )
                if pickups_left:
                    raise HTTPException(409,'Confirm all farm pickups before marking this delivery complete')
            key='ui-'+secrets.token_urlsafe(18); eid=uuid4()
            await conn.execute("INSERT INTO delivery_events(id,route_stop_id,idempotency_key,request_hash,event_type,occurred_at,note) VALUES($1,$2,$3,$4,$5,now(),$6)",eid,sid,key,hashlib.sha256(f'{sid}:{event}:{form.get("note","")}'.encode()).hexdigest(),event,str(form.get('note',''))[:500])
            await conn.execute("UPDATE route_stops SET status=$2,updated_at=now() WHERE id=$1",sid,event)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('route_stop',$1,'delivery.event_recorded',$2::jsonb)",sid,'{"event_id":"'+str(eid)+'","event_type":"'+event+'"}')
            if event=='picked_up' and row['order_id']:
                pickups_left=await conn.fetchval(
                    "SELECT count(*) FROM route_stops WHERE order_id=$1 AND stop_type='pickup' AND status<>'picked_up'",
                    row['order_id'],
                )
                old=None
                if not pickups_left:
                    old=await conn.fetchval("UPDATE orders SET status='dispatched',updated_at=now() WHERE id=$1 AND status='planning' RETURNING status",row['order_id'])
                if old:
                    await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'planning','dispatched','Driver confirmed pickup')",row['order_id'])
                    await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.dispatched',$2::jsonb)",row['order_id'],json.dumps({'order_id':str(row['order_id'])}))
            if event=='delivered' and row['order_id']:
                remains=await conn.fetchval("SELECT count(*) FROM route_stops WHERE order_id=$1 AND stop_type='delivery' AND status<>'delivered'",row['order_id'])
                if remains==0:
                    old=await conn.fetchval("UPDATE orders SET status='delivered',updated_at=now() WHERE id=$1 AND status='dispatched' RETURNING status",row['order_id'])
                    if old:
                        await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'dispatched','delivered','All delivery stops completed')",row['order_id'])
                        await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.delivered',$2::jsonb)",row['order_id'],'{"order_id":"'+str(row['order_id'])+'"}')
                    await release_driver_capacity_for_order(conn,row['order_id'],'completed')
            if event=='failed' and row['order_id']:
                await release_driver_capacity_for_order(conn,row['order_id'],'cancelled')
    return RedirectResponse('/ui/dashboard?notice=Stop+event+recorded',303)


@router.post("/ui/operations/simulate")
async def operations_simulate(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try: farms=max(1,min(100,int(form['farms']))); offers=max(1,min(20,int(form['offers']))); seed=int(form['seed'])
    except Exception: raise HTTPException(422,'Invalid simulation values')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            product_count=await conn.fetchval("SELECT count(*) FROM products WHERE status='active'")
            if not product_count: raise HTTPException(409,'Add active products before generating demo data')
            frows=await conn.fetch("INSERT INTO farms(name,location) SELECT 'Demo Farm '||$1||'-'||n,ST_SetSRID(ST_MakePoint(77.0+((n*7919+$2)%1000)/10000.0,28.0+((n*3571+$2)%1000)/10000.0),4326)::geography FROM generate_series(1,$3) n RETURNING id",str(seed),seed,farms)
            ids=[r['id'] for r in frows]
            await conn.execute("INSERT INTO produce_offers(farm_id,product_id,available_quantity,unit,unit_price_paise,harvest_date,quality_grade) SELECT f.id,p.id,20+((g*37+$1)%181),p.default_unit,5000+((g*137+$1)%15000),CURRENT_DATE+((g*13+$1)%7)::int,'A' FROM unnest($2::uuid[]) WITH ORDINALITY f(id,fi) CROSS JOIN generate_series(1,$3) g CROSS JOIN LATERAL(SELECT id,default_unit FROM products WHERE status='active' ORDER BY id OFFSET ((f.fi+g+$1)%$4) LIMIT 1)p",seed,ids,offers,product_count)
    return RedirectResponse('/ui/dashboard?notice=Demo+farms+and+offers+created',303)


@router.post("/ui/operations/planning")
async def operations_planning(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try:
        raw=json.loads(str(form['payload']))
        payload=PlanningJobCreate.model_validate(raw)
    except Exception as exc:
        raise HTTPException(422,f'Invalid planning payload: {str(exc)[:500]}')
    job_id=uuid4(); key='ui-'+secrets.token_urlsafe(18)
    serialized=json.dumps(payload.model_dump(mode='json'),sort_keys=True,separators=(',',':'))
    digest=hashlib.sha256(serialized.encode()).hexdigest()
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            await conn.execute("INSERT INTO planning_jobs(id,status,idempotency_key,request_hash,payload) VALUES($1,'queued',$2,$3,$4::jsonb)",job_id,key,digest,serialized)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('planning_job',$1,'planning.requested',$2::jsonb)",job_id,'{"planning_job_id":"'+str(job_id)+'"}')
    return RedirectResponse('/ui/dashboard?notice=Planning+job+queued',303)


@router.post("/ui/operations/api-call", response_class=HTMLResponse)
async def operations_api_call(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    kind=str(form.get('kind',''))
    paths={'pay-quotes':'/v1/operations/pay-quotes','driver-allocations':'/v1/operations/driver-allocations'}
    if kind not in paths: raise HTTPException(422,'Unsupported operations action')
    try: payload=json.loads(str(form['payload']))
    except json.JSONDecodeError: raise HTTPException(422,'Request must be valid JSON')
    api_key=os.environ.get('API_KEY')
    if not api_key: raise HTTPException(503,'API_KEY is not configured')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=request.app),base_url='http://internal',timeout=15) as client:
        response=await client.post(paths[kind],json=payload,headers={'X-API-Key':api_key,'Idempotency-Key':'ui-'+secrets.token_urlsafe(18)})
    try: result=json.dumps(response.json(),indent=2,default=str)
    except Exception: result=response.text
    return page('Operations result',f'<h1>{esc(kind.replace("-"," ").title())} result</h1><section><p>HTTP {response.status_code}</p><pre style="white-space:pre-wrap;overflow-wrap:anywhere">{esc(result)}</pre><a href="/ui/dashboard">Back to operations</a></section>',await current_user(request))


@router.post("/ui/operations/order-status")
async def operations_order_status(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try: oid=UUID(str(form['id'])); target=str(form['status'])
    except Exception: raise HTTPException(422,'Invalid order/status')
    allowed={'received':{'sourcing','cancelled','needs_review'},'sourcing':{'confirmed','cancelled','needs_review'},'confirmed':{'planning','cancelled','needs_review'},'planning':{'dispatched','cancelled','needs_review'},'dispatched':{'delivered','needs_review'},'needs_review':{'sourcing','confirmed','planning','cancelled'}}
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            old=await conn.fetchval("SELECT status FROM orders WHERE id=$1 FOR UPDATE",oid)
            if old is None: raise HTTPException(404,'Order not found')
            if target not in allowed.get(old,set()): raise HTTPException(409,f'Invalid order transition {old} -> {target}')
            await conn.execute("UPDATE orders SET status=$2,updated_at=now() WHERE id=$1",oid,target)
            await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,$2,$3,$4)",oid,old,target,str(form.get('note',''))[:500])
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,$2,$3::jsonb)",oid,'order.'+target,'{"order_id":"'+str(oid)+'"}')
    return RedirectResponse('/ui/dashboard?notice=Order+status+updated',303)


@router.post("/ui/operations/order-location")
async def operations_order_location(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    try:
        oid=UUID(str(form['id'])); address=str(form.get('address','')).strip()[:500]
        if not address: raise ValueError()
    except Exception: raise HTTPException(422,'Enter a valid order ID and delivery address')
    try:
        point=await geocode_address(address,request.app.state.cache)
    except (ValueError, httpx.HTTPError) as exc:
        log.warning("Operations delivery address lookup failed (%s)",type(exc).__name__)
        return RedirectResponse('/ui/dashboard?section=orders&notice=Address+lookup+failed.+Check+GEOCODER_URL+in+.env',303)
    if not point:
        return RedirectResponse('/ui/dashboard?section=orders&notice=Address+not+found.+Enter+a+full+street,+city,+and+postal+code',303)
    lat,lon=point
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            changed=await conn.fetchval("UPDATE orders SET delivery_address=$2,delivery_point=ST_SetSRID(ST_MakePoint($3,$4),4326)::geography,updated_at=now() WHERE id=$1 RETURNING id",oid,address,lon,lat)
            if not changed: raise HTTPException(404,'Order not found')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.delivery_location_added',$2::jsonb)",oid,json.dumps({"order_id":str(oid),"latitude":lat,"longitude":lon}))
            await queue_order_route(conn,oid)
    return RedirectResponse('/ui/dashboard?section=orders&notice=Delivery+pin+saved',303)


@router.post("/ui/operations/orders/{order_id}/cash-collected")
async def operations_cash_collected(request: Request, order_id: UUID):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            changed=await conn.fetchval("UPDATE orders SET payment_status='paid',updated_at=now() WHERE id=$1 AND status='delivered' AND payment_method='cash_on_delivery' AND payment_status='pending' RETURNING id",order_id)
            if not changed: raise HTTPException(409,'Only delivered cash-on-delivery orders awaiting collection can be marked paid')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.cash_collected',$2::jsonb)",order_id,json.dumps({'order_id':str(order_id),'confirmed_by':str(user['id'])}))
    return RedirectResponse('/ui/dashboard?section=orders&notice=Cash+collection+recorded',303)


@router.post("/ui/operations/quality")
async def operations_quality(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try: offer=UUID(str(form['id'])); passed=str(form['passed'])=='true'; grade=str(form['grade'])[:40]; inspector=str(form['inspector'])[:120]
    except Exception: raise HTTPException(422,'Invalid check')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            exists=await conn.fetchval("SELECT EXISTS(SELECT 1 FROM produce_offers WHERE id=$1)",offer)
            if not exists: raise HTTPException(404,'Offer not found')
            await conn.execute("INSERT INTO quality_checks(offer_id,grade,passed,inspector,notes) VALUES($1,$2,$3,$4,$5)",offer,grade,passed,inspector,str(form.get('notes',''))[:1000])
            if not passed: await conn.execute("UPDATE produce_offers SET status='unavailable' WHERE id=$1",offer)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.quality_checked',$2::jsonb)",offer,'{"offer_id":"'+str(offer)+'","passed":'+str(passed).lower()+'}')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Quality+check+saved',303)


@router.post("/ui/operations/commitment")
async def operations_commitment(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try:
        farm=UUID(str(form['farm_id'])); product=UUID(str(form['product_id'])); qty=Decimal(str(form['quantity'])); day=datetime.fromisoformat(str(form['date'])).date(); ready=datetime.fromisoformat(str(form['ready_by']));
        if ready.tzinfo is None: ready=ready.replace(tzinfo=timezone(timedelta(hours=5,minutes=30)))
        if not valid_quantity(qty): raise ValueError()
    except Exception: raise HTTPException(422,'Check commitment fields')
    async with get_pool(request).acquire() as conn:
        cid=uuid4(); key='ui-'+secrets.token_urlsafe(18); digest=hashlib.sha256(f'{farm}:{product}:{day}:{qty}'.encode()).hexdigest()
        async with conn.transaction():
            await conn.execute("INSERT INTO vendor_commitments(id,farm_id,product_id,delivery_date,requested_quantity,unit,ready_by,status,idempotency_key,request_hash) VALUES($1,$2,$3,$4,$5,$6,$7,'requested',$8,$9)",cid,farm,product,day,qty,str(form['unit'])[:24],ready,key,digest)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('vendor_commitment',$1,'vendor.commitment_requested',$2::jsonb)",cid,'{"commitment_id":"'+str(cid)+'"}')
    return RedirectResponse('/ui/dashboard?notice=Commitment+request+created',303)


@router.post("/ui/operations/users")
async def operations_user_create(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    name=str(form.get('full_name','')).strip()[:120]; email=str(form.get('email','')).strip().lower(); phone=str(form.get('phone','')).strip()
    role=str(form.get('role',''))
    if not name or '@' not in email or not re.fullmatch(r"\+[1-9][0-9]{7,14}",phone) or role not in {'farmer','vendor','driver','operations'}:
        raise HTTPException(422,'Enter a name, valid email, international phone, and role')
    farm_id=UUID(str(form['farm_id'])) if form.get('farm_id') else None
    if role in {'farmer','vendor'} and not farm_id: raise HTTPException(422,'Farmer and vendor accounts must be linked to a farm')
    if role not in {'farmer','vendor'}: farm_id=None
    async with get_pool(request).acquire() as conn:
        try:
            new_user=await conn.fetchrow("INSERT INTO platform_users(full_name,email,phone,role,farm_id) VALUES($1,$2,$3,$4,$5) RETURNING id",name,email,phone,role,farm_id)
        except asyncpg.UniqueViolationError:
            raise HTTPException(409,'That email or phone is already registered')
        except asyncpg.CheckViolationError as exc:
            raise HTTPException(409,'The database role constraint is out of date. Apply migrations/007_vendor_role_constraint.sql, then retry.') from exc
        if role=='driver':
            await ensure_driver_profile(conn, new_user['id'], full_name=name)
            ready=await conn.fetch("SELECT id FROM orders WHERE status='confirmed' AND planning_job_id IS NULL AND delivery_point IS NOT NULL ORDER BY created_at LIMIT 100")
            for item in ready:
                try: await queue_order_route(conn,item['id'])
                except Exception: log.exception('Could not queue confirmed order %s after driver onboarding',item['id'])
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Role+account+created',303)


@router.post("/ui/operations/users/{account_id}/approve")
async def operations_user_approve(request: Request, account_id: UUID):
    form=await request.form(); await form_user(request,form,{"operations"})
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            account=await conn.fetchrow(
                "SELECT id,role,farm_id,is_active FROM platform_users WHERE id=$1 FOR UPDATE",
                account_id,
            )
            if not account:
                raise HTTPException(404,"Account not found")
            if account["is_active"]:
                raise HTTPException(409,"This account is already active")
            if account["role"] not in {"farmer","driver"}:
                raise HTTPException(409,"Only farmer and delivery-agent applications can be approved here")
            if account["role"]=="farmer":
                if not account["farm_id"]:
                    raise HTTPException(409,"This farmer application has no registered farm")
                changed=await conn.execute(
                    "UPDATE farms SET status='active' WHERE id=$1 AND status='paused'",
                    account["farm_id"],
                )
                if changed!="UPDATE 1":
                    raise HTTPException(409,"The farm is not waiting for approval")
            else:
                await ensure_driver_profile(conn,account["id"])
            await conn.execute(
                "UPDATE platform_users SET is_active=true WHERE id=$1",
                account_id,
            )
    return RedirectResponse("/ui/dashboard?section=people&notice=Application+approved",303)


@router.post("/ui/operations/users/{account_id}/farm")
async def operations_user_farm_update(request: Request, account_id: UUID):
    form=await request.form(); await form_user(request,form,{"operations"})
    try: farm_id=UUID(str(form.get('farm_id','')))
    except (TypeError,ValueError): raise HTTPException(422,'Choose a valid farm')
    async with get_pool(request).acquire() as conn:
        exists=await conn.fetchval("SELECT EXISTS(SELECT 1 FROM farms WHERE id=$1 AND status='active')",farm_id)
        if not exists: raise HTTPException(422,'Choose an active farm')
        result=await conn.execute("UPDATE platform_users SET farm_id=$2 WHERE id=$1 AND role IN ('farmer','vendor')",account_id,farm_id)
        if result=='UPDATE 0': raise HTTPException(404,'Farmer or vendor account not found')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?section=people&notice=Farm+link+updated',303)


@router.post("/ui/operations/farm")
async def operations_farm_create(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    name=str(form.get('name','')).strip()[:160]
    address=str(form.get('address','')).strip()[:500]
    try:
        lat=float(form.get('lat','')) if form.get('lat') else None
        lon=float(form.get('lon','')) if form.get('lon') else None
        if (lat is None)!=(lon is None): raise ValueError()
    except (TypeError,ValueError): raise HTTPException(422,'Invalid farm location')
    if lat is None and address:
        try: point=await geocode_address(address,request.app.state.cache)
        except Exception as exc: raise HTTPException(422,'Farm address lookup failed; check GEOCODER_URL or use the device location') from exc
        if point: lat,lon=point
    if not name or not address or lat is None or lon is None or not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180:
        raise HTTPException(422,'Enter the farm address and either allow this device location or configure GEOCODER_URL to look up addresses')
    async with get_pool(request).acquire() as conn:
        await conn.execute("INSERT INTO farms(name,address,location) VALUES($1,$2,ST_SetSRID(ST_MakePoint($3,$4),4326)::geography)",name,address,lon,lat)
    return RedirectResponse('/ui/dashboard?notice=Farm+created',303)


@router.post("/ui/operations/product")
async def operations_product_create(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    name=str(form.get('name','')).strip()[:120]
    category=str(form.get('category','')).strip()[:80]
    unit=str(form.get('unit','')).strip()[:24]
    try: transit=int(form.get('transit','240'))
    except (TypeError,ValueError): raise HTTPException(422,'Enter a valid maximum transit time')
    if not name or not category or not unit or transit<1 or transit>10080:
        raise HTTPException(422,'Enter product details and a transit time between 1 and 10080 minutes')
    async with get_pool(request).acquire() as conn:
        try: await conn.execute("INSERT INTO products(name,category,default_unit,max_transit_minutes) VALUES($1,$2,$3,$4)",name,category,unit,transit)
        except asyncpg.UniqueViolationError: raise HTTPException(409,'A product with that name already exists')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Product+created',303)


@router.post("/ui/logout")
async def logout(request: Request):
    form=await request.form(); check_csrf(request,form); request.session.clear()
    return RedirectResponse('/ui/login',303)
