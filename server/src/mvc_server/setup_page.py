"""The setup page (/setup): how to trust the network version's certificate authority on each device.

It is rendered here, with no script and no style, so the page's strict content-security policy holds. The root
certificate is read from the proxy's plain-HTTP listener; its private key, in the proxy's volume, is never mounted."""
import hashlib
import ssl
from html import escape

import httpx
import segno

FETCH_TIMEOUT_S = 3.0


async def read_fingerprint(caddy_url: str, transport: "httpx.AsyncBaseTransport | None" = None) -> "str | None":
    """The root certificate's SHA-256 fingerprint as AA:BB:..., or None when the proxy cannot be reached or does not
    give a certificate."""
    try:
        async with httpx.AsyncClient(transport=transport, timeout=FETCH_TIMEOUT_S) as client:
            r = await client.get(caddy_url.rstrip("/") + "/root.crt")
        r.raise_for_status()
        der = ssl.PEM_cert_to_DER_cert(r.text.strip())
    except (httpx.HTTPError, ValueError):
        return None
    return ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())


def render(public_host: str, cert_port: int, fingerprint: "str | None") -> str:
    """The page. `public_host` is the host of MVC_PUBLIC_URL (no port); `fingerprint` None means the certificate
    could not be read."""
    root_url = f"http://{public_host}:{cert_port}/root.crt"
    if fingerprint is None:
        top = ("<p>The certificate could not be read from the proxy. Check that it is running "
               "(<code>docker compose ps caddy</code>), then reload this page.</p>")
    else:
        qr = segno.make(root_url, error="m", micro=False).svg_inline(scale=5, border=2, dark="#000", light="#fff")
        top = (f"<p>Scan with the phone's camera, or open <code>{escape(root_url)}</code> on the device.</p>\n{qr}\n"
               f"<p>Certificate fingerprint (SHA-256), to compare with the certificate's details:</p>\n"
               f"<p><code>{escape(fingerprint)}</code></p>")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Set up a device - mcp-voice-call</title></head>
<body>
<h1>Set up a device for the network version</h1>
<p>A device must trust this server's certificate authority once. Then the call page opens with no warning.</p>
<p>A device that trusts this authority accepts any site it vouches for, not only this server. Install it only on
devices you own, and keep the server's <code>caddy-data</code> volume private: it holds the authority's key.</p>
{top}
<h2>iPhone</h2>
<ol>
<li>Scan the code and open the link in Safari. Allow the download.</li>
<li>Settings, Profile Downloaded, Install.</li>
<li><strong>Then Settings, General, About, Certificate Trust Settings: turn the root on. Without this step the
call page is still refused.</strong></li>
</ol>
<h2>Android</h2>
<ul>
<li>Open the call link and tap Advanced, then Proceed. Or</li>
<li>install the root, so the warning does not come back: Settings, Security, Encryption and credentials, Install a
certificate, CA certificate.</li>
</ul>
<h2>Another computer</h2>
<ul>
<li>Download <code>root.crt</code> from the link above.</li>
<li>Put its path in the plugin's <code>ca_file</code> setting, so the agent's client trusts the server.</li>
<li>Install it in the system or browser trust store so the call page opens without a warning: Windows, run
<code>certutil -addstore -user Root root.crt</code>; macOS, open it in Keychain Access and set Always Trust; Linux,
copy it to <code>/usr/local/share/ca-certificates/</code> and run <code>sudo update-ca-certificates</code>
(Firefox has its own store: Settings, Privacy and Security, Certificates, View Certificates, Authorities, Import).</li>
</ul>
<p>Give the server's computer a fixed address in your router. If the address changes, set the new
<code>MVC_PUBLIC_URL</code> and restart: the root stays the same, so devices need no new setup.</p>
</body></html>
"""
