from __future__ import annotations

from starlette.requests import Request

from app.ui import page, workspace_links, workspace_url


def _request(host: str = "localhost:8000", scheme: str = "http") -> Request:
    hostname, _, port = host.partition(":")
    server = (hostname, int(port)) if port else (hostname, 80 if scheme == "http" else 443)
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": scheme,
            "path": "/ui",
            "raw_path": b"/ui",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", host.encode())],
            "client": ("127.0.0.1", 1234),
            "server": server,
        }
    )


def test_local_role_workspaces_use_separate_hosts_and_same_port():
    request = _request()

    assert workspace_url(request, "customer") == "http://customer.localhost:8000/ui"
    assert workspace_url(request, "driver") == "http://driver.localhost:8000/ui"
    assert "Open delivery agent workspace in a new tab" in workspace_links(request, ["driver"])


def test_workspace_links_are_configurable_for_deployment(monkeypatch):
    monkeypatch.setenv("CUSTOMER_WORKSPACE_URL", "https://shop.example.test/ignored?x=1")

    assert workspace_url(_request("farmfresh.example.test"), "customer") == "https://shop.example.test/ui"
    assert workspace_url(_request("farmfresh.example.test"), "driver") is None


def test_page_renders_role_switch_link_outside_the_header():
    response = page(
        "Dashboard",
        "<h1>Customer</h1>",
        {
            "full_name": "Customer",
            "role": "customer",
            "csrf": "csrf-token",
            "workspace_session_links": workspace_links(_request(), ["driver"]),
        },
    )

    assert 'href="http://driver.localhost:8000/ui"' in response.body.decode()
    assert 'target="_blank" rel="noopener noreferrer"' in response.body.decode()
    assert 'href="/ui#shop"' in response.body.decode()


def test_non_customer_header_only_links_to_dashboard():
    response = page(
        "Dashboard",
        "<h1>Operations</h1>",
        {
            "full_name": "Operations",
            "role": "operations",
            "csrf": "csrf-token",
            "workspace_session_links": "",
        },
    )
    header = response.body.decode().split("</header>", 1)[0]

    assert 'href="/ui/dashboard"' in header
    assert "Dashboard</a>" in header
    assert 'href="/ui#categories"' not in header
    assert 'href="/ui#shop"' not in header
    assert 'id="cart-link"' not in header
