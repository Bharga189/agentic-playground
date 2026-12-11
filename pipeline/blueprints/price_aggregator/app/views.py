"""HTML rendering. One self-contained document per page, no build step."""

from __future__ import annotations

import html
import time
from typing import Any

from app import project_name
from app.providers import ProviderRegistry

CURRENCY = "$"

_STYLE = """
    :root { color-scheme: light dark; }
    body { font-family: system-ui, sans-serif; margin: 2.5rem auto; max-width: 52rem; padding: 0 1rem; }
    header { display: flex; justify-content: space-between; align-items: baseline; gap: 1rem; }
    h1 { font-size: 1.5rem; margin: 0; }
    h2 { font-size: 1.1rem; margin-top: 2rem; }
    a { color: inherit; }
    table { border-collapse: collapse; width: 100%; margin-top: .75rem; }
    th, td { text-align: left; padding: .5rem .4rem; border-bottom: 1px solid #8884; vertical-align: top; }
    .price { font-variant-numeric: tabular-nums; font-weight: 600; white-space: nowrap; }
    .sku, .hint, .meta { opacity: .65; font-size: .85rem; }
    .search { display: flex; gap: .5rem; margin: 1.25rem 0; }
    .search input { flex: 1; padding: .6rem .7rem; font-size: 1rem; }
    button { padding: .55rem .9rem; font-size: .95rem; cursor: pointer; }
    .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(15rem, 1fr)); gap: .75rem; margin-top: .75rem; }
    .card { border: 1px solid #8884; border-radius: .6rem; padding: .8rem; }
    .card.connected { border-color: #2e9e5b; }
    .card.disabled { opacity: .5; }
    .badge { font-size: .75rem; text-transform: uppercase; letter-spacing: .04em; }
    .ok { color: #2e9e5b; } .warn { color: #c9821a; } .bad { color: #c0392b; }
    tr.out { opacity: .55; }
"""


def money(cents: int, currency: str = CURRENCY) -> str:
    digits = 2 if currency == CURRENCY else 0
    return f"{currency}{cents / 100:,.{digits}f}"


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _ago(epoch: float) -> str:
    if not epoch:
        return "never"
    seconds = max(0, int(time.time() - epoch))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    return f"{seconds // 3600}h ago"


def _layout(title: str, body: str, user: str | None) -> str:
    account = (
        f'<span class="meta">{_e(user)}</span> · <a href="/logout">Sign out</a>'
        if user
        else '<a href="/login">Sign in</a>'
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{_e(title)} · {_e(project_name())}</title>
  <style>{_STYLE}</style>
</head>
<body>
  <header>
    <h1><a href="/" style="text-decoration:none">{_e(project_name())}</a></h1>
    <div class="meta">{account}</div>
  </header>
  {body}
  <p class="meta">Prices come from signed webhooks and from the public search pages of the website apps you connect. Those pages are rendered read-only, without their scripts.</p>
</body>
</html>
"""


def index_page(
    user: str | None,
    cards: list[dict[str, Any]],
    items: list[dict[str, Any]],
) -> str:
    if user:
        search = """
  <form class="search" method="get" action="/search">
    <input type="search" name="q" placeholder="Search an item: milk, bread, eggs…" required />
    <button type="submit">Compare prices</button>
  </form>"""
    else:
        search = '<p class="hint"><a href="/login">Sign in</a> to compare prices across the apps you have connected.</p>'

    rendered_cards = []
    for card in cards:
        classes = "card"
        if card["connected"]:
            classes += " connected"
        if not card["enabled"]:
            classes += " disabled"
        site = ""
        if card.get("home_url"):
            site = f' · <a href="/providers/{_e(card["id"])}/render">View site</a>'
            detail = f"live website · ~{int(card['eta_minutes'])} min"
        else:
            detail = (
                f"{_e(card['items'])} items · ~{int(card['eta_minutes'])} min"
                f" · updated {_ago(card['updated_at'])}"
            )
        if not card["enabled"]:
            action = '<span class="badge bad">disabled in allowlist</span>'
            status = "not searched"
        elif card["connected"]:
            action = (
                f'<form method="post" action="/providers/{_e(card["id"])}/disconnect">'
                '<button type="submit">Disconnect</button></form>'
            )
            status = '<span class="badge ok">connected</span>'
        elif user:
            action = (
                f'<form method="post" action="/providers/{_e(card["id"])}/connect">'
                '<button type="submit">Connect</button></form>'
            )
            status = '<span class="badge warn">not connected</span>'
        else:
            action = ""
            status = '<span class="badge warn">sign in to connect</span>'
        rendered_cards.append(
            f"""    <div class="{classes}">
      <div><strong>{_e(card['name'])}</strong></div>
      <div class="meta">{detail}{site}</div>
      <div style="margin-top:.6rem">{status} {action}</div>
    </div>"""
        )

    item_rows = "".join(
        f"<tr><td>{int(item['id'])}</td><td>{_e(item['name'])}</td></tr>" for item in items
    ) or '<tr><td colspan="2" class="meta">No tracked items yet.</td></tr>'

    body = f"""
  <h2>Search one item, see every price</h2>
  {search}
  <h2>Allowed apps</h2>
  <div class="cards">
{chr(10).join(rendered_cards) or '    <p class="meta">No providers configured.</p>'}
  </div>
  <h2>Tracked items</h2>
  <table><thead><tr><th>ID</th><th>Item</th></tr></thead><tbody>{item_rows}</tbody></table>
"""
    return _layout("Compare", body, user)


def _offer_row(row: dict[str, Any], registry: ProviderRegistry) -> str:
    """One offer line: webhook apps get a radio button, live websites a link."""
    provider_id = row["provider_id"]
    currency = registry.currency(provider_id)
    if row.get("url"):
        choose = (
            f'<a href="{_e(row["url"])}" target="_blank" rel="noopener noreferrer">Open</a>'
        )
        app = f'{_e(registry.name(provider_id))}<br /><span class="badge warn">live site</span>'
        sku = "from their search page"
    else:
        choose = (
            f'<input type="radio" name="choice" value="{_e(provider_id)}|{_e(row["sku"])}|'
            f'{int(row["price_cents"])}" {"disabled" if not row["in_stock"] else "required"} />'
        )
        app = _e(registry.name(provider_id))
        sku = _e(row["sku"])
    return f"""        <tr class="{'out' if not row['in_stock'] else ''}">
          <td>{choose}</td>
          <td>{app}</td>
          <td>{_e(row['name'])}<br /><span class="sku">{sku}</span></td>
          <td class="price">{money(row['price_cents'], currency)}</td>
          <td>{'in stock' if row['in_stock'] else 'out of stock'}</td>
          <td class="meta">~{int(registry.eta_minutes(provider_id))} min<br />{_ago(row['updated_at'])}</td>
        </tr>"""


def results_page(
    query: str,
    rows: list[dict[str, Any]],
    registry: ProviderRegistry,
    errors: dict[str, str],
    user: str | None,
    quiet: list[str] | None = None,
) -> str:
    if rows:
        offered = "".join(_offer_row(row, registry) for row in rows)
        table = f"""
  <form method="post" action="/orders">
    <table>
      <thead><tr><th></th><th>App</th><th>Item</th><th>Price</th><th>Stock</th><th>Delivery</th></tr></thead>
      <tbody>
{offered}
      </tbody>
    </table>
    <p style="margin-top:1rem"><button type="submit">Place order with the selected app</button></p>
  </form>"""
    else:
        table = '<p class="meta">No allowed app has a matching item right now.</p>'

    error_block = ""
    if errors:
        entries = "".join(
            f"<li>{_e(registry.name(pid))}: {_e(message)}</li>" for pid, message in errors.items()
        )
        error_block = f'<p class="bad">Some apps could not be searched:</p><ul class="meta">{entries}</ul>'

    quiet_block = ""
    if quiet:
        quiet_block = (
            f'<p class="meta">No matching offer came back from {_e(", ".join(quiet))}.</p>'
        )

    body = f"""
  <h2>{len(rows)} offer{'s' if len(rows) != 1 else ''} for “{_e(query)}”</h2>
  <p class="meta"><a href="/">← new search</a></p>
  {error_block}
  {table}
  {quiet_block}
  <p class="meta">Webhook apps can be ordered here; live website rows open that app's own result page.</p>
"""
    return _layout(f"Prices for {query}", body, user)


def order_page(order: dict[str, Any], registry: ProviderRegistry, user: str | None) -> str:
    eta = f"~{int(order['eta_minutes'])} minutes" if order.get("eta_minutes") is not None else "pending"
    body = f"""
  <h2>Order {_e(order['id'])}</h2>
  <table>
    <tr><th>App</th><td>{_e(registry.name(order['provider_id']))}</td></tr>
    <tr><th>Item</th><td>{_e(order['name'])} <span class="sku">{_e(order['sku'])}</span></td></tr>
    <tr><th>Price</th><td class="price">{money(order['price_cents'])}</td></tr>
    <tr><th>Status</th><td><strong>{_e(order['status'])}</strong></td></tr>
    <tr><th>Delivery</th><td>{_e(eta)}</td></tr>
  </table>
  <p class="meta">Status updates arrive from the app by webhook.</p>
  <p><a href="/">← back to search</a></p>
"""
    return _layout(f"Order {order['id']}", body, user)


def render_page(
    entry: dict[str, Any],
    frame_url: str,
    searchable: bool,
    query: str,
    user: str | None,
) -> str:
    provider_id = _e(entry["id"])
    site = _e(entry.get("home_url") or "")
    search = ""
    if searchable:
        search = f"""
  <form class="search" method="get" action="/providers/{provider_id}/render">
    <input type="search" name="q" placeholder="Search inside {_e(entry['name'])}…" value="{_e(query)}" />
    <button type="submit">Search this site</button>
  </form>"""
    body = f"""
  <h2>{_e(entry['name'])} — live site</h2>
  <p class="meta">{site} · rendered read-only, scripts disabled ·
    <a href="{site}" target="_blank" rel="noopener noreferrer">open the real site</a></p>
  {search}
  <iframe src="{_e(frame_url)}" title="{_e(entry['name'])}" sandbox="allow-forms allow-popups"
    referrerpolicy="no-referrer"
    style="width:100%;height:36rem;border:1px solid #8884;border-radius:.6rem;background:#fff"></iframe>
  <p class="meta"><a href="/">← back to search</a></p>
"""
    return _layout(f"{entry['name']} live", body, user)


def login_page(notice: str = "") -> str:
    message = f'<p class="bad">{_e(notice)}</p>' if notice else ""
    body = f"""
  <h2>Sign in</h2>
  {message}
  <form method="post" action="/login">
    <p><label>Email<br /><input type="email" name="email" required autofocus /></label></p>
    <p><label>Password<br /><input type="password" name="password" required /></label></p>
    <p><button type="submit">Sign in</button></p>
  </form>
  <p class="meta">Demo account: demo@shop.test / hunter2!</p>
"""
    return _layout("Sign in", body, None)


def error_page(status: int, message: str, user: str | None = None) -> str:
    body = f"""
  <h2>{status}</h2>
  <p>{_e(message)}</p>
  <p><a href="/">← back</a></p>
"""
    return _layout(str(status), body, user)
