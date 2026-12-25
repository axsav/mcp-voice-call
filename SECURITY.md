# Security

## Reporting a problem

Please report a vulnerability privately, through GitHub security advisories: on the repository page choose
Security, then Report a vulnerability. Do not open a public issue for it. Say what you found, how to reproduce it and
which version you ran. If you cannot use that form, write to
mcp-voice-call@outlook.com. You will get an answer as soon as the maintainer can give one.

## Threat model (one computer)

What the design protects against, and how:

- **Another machine on the network.** The server publishes one port, on `127.0.0.1` only (`MVC_BIND`). The speech
  services publish no ports. Binding anywhere else is unsupported: the call page is plain HTTP. For other devices, use the network version below.
- **A web page from another site in your browser.** It has no API key, the server sends no CORS headers, and it refuses
  requests whose `Host` is not the configured address or `localhost` (against DNS rebinding).
- **Another local user or process using the API.** Every route except `/health` needs the API key. The key is created
  on first start and written to `data/client.key`. It is never on a command line, in a URL, in a log line or in an error
  message; the client takes only the path of the file. Anyone who can read that file can call the API, so keep the
  folder private to your user. The client sends the key over plain HTTP only to this computer; for any other
  address it needs HTTPS.
- **A server that answers with a bad link.** The client opens in the browser, and shows to you, only a link to the
  call page of the server it is set to. Anything else in the server's answer is dropped and the call fails.
- **A call joined by someone else.** The call page's socket needs a join credential. The browser is opened with a
  one-time ticket that is valid for 60 s and is spent by the page's first message. Tickets and join secrets sit in the
  URL fragment, which the browser never sends in a request, so no server log holds them, and the page removes the
  fragment once it has joined. The server stores only SHA-256 digests and compares them in constant time. After five
  failed joins the call accepts no more. A join becomes final when you click Answer. On Linux and macOS, where every
  user can read every command line, the browser is not started with the link: it is given a file only you can read,
  which leads to the link and is removed after a minute. Under WSL the link is still passed on a command line inside
  the Linux distribution.
- **A microphone left open.** The page stops the microphone track whenever the call ends, whatever the reason. A call
  ends when the agent hangs up, when its session closes, within about 15 s of its client being killed (heartbeat), after
  120 s of a quiet agent, and after 30 minutes at most.
- **Words taken as approval.** What you say on a call is information for the agent, not an approval. The agent is told to
  ask for the explicit go in the session before a merge, a deploy or a production write.
- **Leaks through storage and logs.** No audio and no transcript is stored. Logs are JSON lines with call ids, states,
  timings and error kinds: never text said or heard, caller, reason, keys or secrets. The web server's own line for
  each socket, which carries a path the client chose, is dropped. Core dumps are switched off for every service.

Out of scope on one computer: a malicious process running as you on the same computer, a hostile browser extension, and any
non-loopback deployment other than the network version.

The speech services have no key of their own: they publish no ports and are meant to be reached only by the server,
over the compose network. Where Docker lets the host reach a container's address (Linux), a web page in your browser
could try: the services therefore answer only a request whose `Host` is an IP address or a name no site can have, and
only a body with the content type the server sends, which a page of another site cannot send. Containers you add to
that network are trusted.

## Threat model (network version, optional)

With `compose.network.yaml` the server is also reached from your home network, through a proxy (Caddy):

- **Only the proxy faces the network.** The server's port stays on `127.0.0.1`; the overlay refuses a non-loopback
  `MVC_BIND`. The proxy speaks HTTPS with a certificate from an authority of its own; its private key lives in the
  `caddy-data` volume, which the server never mounts. Over plain HTTP the proxy serves the root certificate and
  nothing else.
- **A device must install the root to trust the server.** Install it only on devices you own, and compare its
  fingerprint on `/setup` (shown on the server's own computer only) with the one the device displays. The root is
  not limited to the server's name: anyone who holds its private key can impersonate any site to those devices, not
  only the server. Keep the volume private, and remove the root from a device you give away. Tapping past the
  browser's warning on Android, without installing the root, trusts whoever answers at that address on your
  network at that moment: install the root on a network you do not fully control.
- **Keys.** Each computer that runs an agent has a key of its own (`mvc-keys add`), and one is revoked at once. Calls
  and sessions answer only to the key that made them. Failed keys and secrets from the network are answered ever more
  slowly, and a right one never is. The page's moves between devices use one-time tickets.
- **A record of what the network asked.** The proxy writes one log line per request from the network: the time, the
  sender's address, the method, the path, the answer's status and the browser's name. It leaves out the headers that
  carry the key and cookies, and no secret is ever in a URL. With it you can see who tried what
  (`docker compose logs caddy`). Docker Desktop shows its own address in place of the sender's.
- **What the network learns.** Without a key, `/health` says only that the server is up; details stay on loopback.
- **Docker Desktop hides the sender's address,** so no rule here depends on it: a request counts as local only if its
  `Host` is a loopback name, and anything through the proxy carries the public one.

Out of scope: anyone who has a key, a hostile device you installed the root on, and a network you do not trust (use a
home network you control).

## What leaves your computer

Listening and speaking run on your GPU or CPU, and no audio goes to an outside service. Models are downloaded once from
Hugging Face. The transcript of what you say reaches the agent's session, and so its model provider, like text you typed.
