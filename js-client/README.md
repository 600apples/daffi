# JavaScript Client

![JS client](js-client.png)

Browser JavaScript client (`daffi.js`) backed by a precompiled WebAssembly module (`app.wasm`) that speaks the native daffi wire protocol over WebSocket.

Both files live in this directory and are also distributed via jsDelivr CDN.

This is an optional companion to the Python library. Python docs do not cover it — everything you need is here.

---

## How it works

1. The browser loads `daffi.js` and fetches `app.wasm`.
2. `DaffiClient.connect()` opens a WebSocket to the Python backend (Service or Router) and performs the daffi handshake through the WASM core.
3. Every call goes through the WASM message builder, is sent over the WebSocket, and the response is decoded back through WASM.

The Python side sees the browser as a regular daffi Client — no special configuration needed.

---

## Loading from CDN

`daffi.js` is hosted on [jsDelivr](https://www.jsdelivr.com/) automatically from the GitHub repository.
`app.wasm` is fetched automatically from the same CDN release — **you do not need to host or specify it yourself.**

```html
<!-- daffi.js client library (pinned to release 5.0.0). MessagePack is built in. -->
<script src="https://cdn.jsdelivr.net/gh/600apples/daffi@5.0.0/js-client/daffi.js"></script>
```

---

## DaffiClient API

### Constructor

```javascript
// Explicit name:
const client = new DaffiClient("my-app", options);

// Auto-generated name (e.g. "localhost-0x3f9a12bc"):
const client = new DaffiClient(options);
```

| Parameter | Type | Default | Description |
|---|---|---|---|
| `clientName` | `string` | `"hostname-0x<random>"` | Unique name for this browser client. When omitted, a name is generated from `location.hostname` and a random suffix. |
| `options.serde` | `string` | — | Format of every call that does not name its own. By default calls use `"msgpack"` and streams `"raw"`. |
| `options.autoreconnect` | `boolean` | `false` | Reconnect automatically when the server drops the link. |
| `options.reconnectDelay` | `number` (ms) | `2000` | Base delay before the first retry. Doubles after each failure, capped at 60 s. |

> **Note:** `app.wasm` is loaded automatically from the CDN release that matches the `daffi.js` version — there is no `wasmPath` option.

### `client.connect(wsUrl, options)` → `Promise<Connection>`

Connects to a Service or Router, performs the daffi handshake and returns a `Connection` object.

```javascript
const conn = await client.connect("ws://127.0.0.1:5000");
```

| Parameter | Type | Default | Description |
|---|---|---|---|
| `wsUrl` | `string` | **required** | WebSocket URL of the Python backend. Use `wss://` with a server that has `tls=True`. |
| `options.authToken` | `string` | `""` | Token of a server started with `auth_token=`. Requires an explicit `clientName`. Anyone who can read the page can read it. |

### `client.stop()`

Close the connection permanently (no auto-reconnect, even if `autoreconnect` is enabled).

```javascript
client.stop();
```

Calls still waiting for a reply are rejected with `"Client stopped"`.
Calling `connect()` again later turns `autoreconnect` back on.

### `client.addEventHandler(fn)`

Subscribe to server-side events. The handler receives `{ type, member }`.
An exception thrown by a handler is logged with `console.error`; the other
handlers still run.

```javascript
client.addEventHandler(event => {
    console.log(event.type, event.member);
    // "connected"    "myhost-0x3f9a01c2"
    // "disconnected" "myhost-0x3f9a01c2"
});
```

### While disconnected

Calls made while the connection is down fail at once with
`Error("Connection is closed")`: the promise of `rpc()`, `broadcast()` and
`stream()` rejects, while `stream_nowait()` and `broadcast_nowait()` throw.
Calls already waiting when the connection drops are rejected with
`"Connection closed unexpectedly"`.

A reply that arrives after its call timed out is dropped.

---

## Connection methods

The calls mirror the Python API. Each names the service first; the method is then called on what that returns.

| Option | Type | Default | Description |
|---|---|---|---|
| `timeout` | `number` (ms) | `null` | Reject if there is no reply within this time. Ignored by the `*_nowait` calls. |
| `serde` | `"json"` \| `"msgpack"` \| `"raw"` | `"msgpack"`, streams `"raw"` | Serialisation format. |

### `conn.rpc(serviceName, options)` — call and wait

Calls one running copy of the service. If several copies run, they take turns.

```javascript
const result = await conn.rpc("calc", { timeout: 5000 }).add(3, 4);
// → 7
```

### `conn.rpc_nowait(serviceName, options)` — call without waiting

```javascript
conn.rpc_nowait("audit").log_event({ page: "/home" });
```

### `conn.broadcast(serviceName, options)` — call every copy

Calls every running copy of the service, and no other service. Resolves to one result per copy; the keys are generated ids.

```javascript
const results = await conn.broadcast("math", { timeout: 5000 }).ping();
// → { "myhost-0x3f9a01c2": "pong", "myhost-0x81c2d4e7": "pong" }
```

### `conn.broadcast_nowait(serviceName, options)` — call every copy without waiting

```javascript
conn.broadcast_nowait("math").notify("shutdown");
```

### `conn.stream(serviceName, options)` — send chunk by chunk

Sends an iterable and waits until each chunk is handled. All chunks go to the same copy of the service.

```javascript
await conn.stream("files").receive_chunk([
    new Uint8Array([0x01, 0x02]),
    new Uint8Array([0x03, 0x04]),
]);
```

`conn.stream_nowait(serviceName, options)` does the same without waiting, so chunks can pile up.

### `conn.bind(serviceName)` — without repeating the name

```javascript
const users = conn.bind("users");
await users.rpc({ timeout: 5000 }).get_user(1);
```

### `conn.waitForServices(services, options)` — wait until services are online

The browser often connects before all Python services are online. `waitForServices()`
resolves once every named service can be called, so the start order does not matter.

```javascript
await conn.waitForServices("calc");
await conn.waitForServices(["users", "orders"], { timeout: 30000 });
```

| Parameter | Type | Default | Description |
|---|---|---|---|
| `services` | `string \| string[]` | — | Service name(s) to wait for. |
| `options.timeout` | `number` (ms) \| `null` | `null` | Longest wait; then the promise rejects. `null` waits forever. |
| `options.interval` | `number` (ms) | `200` | Poll interval. |

---

## Serialisation formats

| `serde` value | Description |
|---|---|
| `"msgpack"` \| `3` | MessagePack (default). Built into `daffi.js`. |
| `"json"` \| `1` | JSON. Works with any JS-serialisable value. |
| `"raw"` \| `0` | OPAQUE. Pass a `Uint8Array` or string; receive raw bytes. |

> **Note:** PICKLE (`2`) is Python-only and is not supported here.

---

## Automatic reconnection

Pass `autoreconnect: true` (and optionally `reconnectDelay`) when you want the
client to reconnect silently after a server restart.  The WASM module is
compiled once and reused — only the WebSocket is replaced on each attempt.

```javascript
const client = new DaffiClient("browser-caller", {
    autoreconnect:  true,   // reconnect automatically after disconnect
    reconnectDelay: 2000,   // first retry after 2 s; then 4 s, 8 s … (max 60 s)
});

const conn = await client.connect("ws://127.0.0.1:6001");

// conn reads the current connNum at call time — after a transparent reconnect
// the same conn object routes through the new connection automatically.
const result = await conn.rpc("calc", { timeout: 5000 }).multiply(6, 7);
```

When a disconnect is detected, `socket.onclose` fires and the scheduler
retries with exponential back-off.  Outstanding RPC promises are rejected
immediately; new calls made after a successful reconnect use the fresh
connection.

Use `client.stop()` to close intentionally — this suppresses the
auto-reconnect loop.

---

## Securing the connection

Confidentiality is delegated to TLS. Run the Python backend with a TLS
`TCPTransport` (`tls=True` plus `cert` / `key`) and connect from the
browser using a `wss://` URL:

```javascript
const client = new DaffiClient("my-app");
const conn   = await client.connect("wss://example.com:5000");
```

The browser will refuse the upgrade unless the server presents a
certificate that chains to a CA the browser already trusts.

Any web page the user opens can try to connect to a WebSocket on their
machine. Limit which pages may connect by setting
`websocket_allowed_origins` on the listening transport after construction;
an upgrade from another `Origin`, or without one, is refused with 403.
Native daffi clients don't use WebSocket and are not affected:

```python
transport = TCPTransport("0.0.0.0", 5000)
transport.websocket_allowed_origins = ["https://app.example.com"]
```

A server started with `auth_token=` also needs the token from the page
(the `authToken` option of `connect()`). It only keeps out clients that don't have it: anyone
who can load the page can read it.

---

## Examples

| Example | Directory | Description |
|---|---|---|
| Service — JSON | `examples/01_service_json/` | Browser calls a Python Service with JSON. |
| Service — MSGPACK | `examples/02_service_msgpack/` | Same, using binary MSGPACK. |
| Router — JSON | `examples/03_router_json/` | Browser → Router → Python service (JSON). |
| Router — MSGPACK | `examples/04_router_msgpack/` | Same, using binary MSGPACK. |
| broadcast() | `examples/05_broadcast/` | Call 3 copies of a service, show all results. |
| broadcast_nowait() | `examples/06_broadcast_nowait/` | The same without waiting for results. |
| waitForServices() | `examples/07_wait_for_services/` | Block until a Python service is online before calling it. |

### Running an example

1. Start the Python backend for the example, e.g.:
   ```bash
   python js-client/examples/01_service_json/1_service.py
   ```
2. Open `js-client/examples/01_service_json/index.html` directly in your browser.

---

## Minimal HTML template

```html
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>daffi demo</title>
  <!-- app.wasm is fetched automatically from the same CDN release -->
  <script src="https://cdn.jsdelivr.net/gh/600apples/daffi@5.0.0/js-client/daffi.js"></script>
</head>
<body>
<script>
(async () => {
  const client = new DaffiClient("browser-client");
  const conn = await client.connect("ws://127.0.0.1:5000");

  const result = await conn.rpc("calc", { timeout: 5000 }).add(3, 4);
  console.log("add(3, 4) =", result);   // 7
})();
</script>
</body>
</html>
```
