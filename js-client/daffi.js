'use strict';

/**
 * DaffiClient — browser WebSocket + WASM client for daffi.
 *
 * ─────────────────────────────────────────────────────────────────────────────
 * DISTRIBUTION — loading daffi.js from the CDN
 * ─────────────────────────────────────────────────────────────────────────────
 * Load daffi.js from jsDelivr.  app.wasm is fetched automatically from the
 * same CDN release — you do NOT need to host or specify it yourself.
 *
 *   <!-- Load the JS client (pin to a specific release tag). MessagePack is built in. -->
 *   <script src="https://cdn.jsdelivr.net/gh/600apples/daffi@5.0.0/js-client/daffi.js"></script>
 *
 *   <script>
 *     const client = new DaffiClient("my-app");
 *     client.connect("ws://127.0.0.1:5000").then(conn => console.log(conn));
 *   </script>
 *
 * ─────────────────────────────────────────────────────────────────────────────
 * QUICK START
 * ─────────────────────────────────────────────────────────────────────────────
 *   // Explicit name:
 *   const client = new DaffiClient("my-app");
 *   // Auto-generated name ("localhost-0x3f9a12bc"):
 *   const client = new DaffiClient();
 *
 *   const conn = await client.connect("ws://127.0.0.1:5000");
 *
 *   // Name the service, then call its method
 *   const sum = await conn.rpc("calc", { timeout: 5000 }).add(3, 4);
 *
 *   // Fire-and-forget (no result)
 *   conn.rpc_nowait("calc").log("hello");
 *
 *   // Call every running copy of the service, collect all results
 *   const all = await conn.broadcast("calc", { timeout: 5000 }).add(3, 4);
 *   // → { "myhost-0x3f9a": 7, "myhost-0x81c2": 7 }
 *
 *   // The same calls without repeating the service name
 *   const calc = conn.bind("calc");
 *   await calc.rpc().add(3, 4);
 *
 * ─────────────────────────────────────────────────────────────────────────────
 * DaffiClient([clientName,] [options])
 * ─────────────────────────────────────────────────────────────────────────────
 *   clientName        string   — Unique name for this browser client.
 *                                Optional.  When omitted, a name is generated
 *                                automatically as  "hostname-0x<random32>"
 *                                (e.g. "localhost-0x3f9a12bc"), mirroring the
 *                                auto-naming behaviour of the Python client.
 *
 *   options.autoreconnect  boolean — When true, automatically reconnect to the
 *                                    server after a disconnect.  The first retry
 *                                    happens after reconnectDelay ms; subsequent
 *                                    retries use exponential back-off (capped at
 *                                    60 s).  Default: false.
 *
 *   options.reconnectDelay number (ms) — Base reconnect delay.  Default: 2000.
 *
 *   options.serde     string|number — Format of every call that does not name
 *                              its own (see SERDE below).  When omitted, calls
 *                              use "msgpack" and streams "raw".
 *
 * ─────────────────────────────────────────────────────────────────────────────
 * client.connect(wsUrl, [options]) → Promise<Connection>
 * ─────────────────────────────────────────────────────────────────────────────
 *   Connect to the server and perform the handshake.
 *
 *   wsUrl             string — REQUIRED. WebSocket URL of the daffi Service or
 *                              Router, e.g. "ws://127.0.0.1:5000".  Use
 *                              ``wss://`` (and ``tls=True`` in Python) to
 *                              encrypt and authenticate the channel.
 *
 *   options.authToken string — Shared secret for a server started with
 *                              ``auth_token=``.  Anyone who can read this
 *                              page can read it, so it only keeps out
 *                              clients that were never given the page.
 *                              Requires an explicit clientName.
 *
 * ─────────────────────────────────────────────────────────────────────────────
 * client.addEventHandler(fn)
 * ─────────────────────────────────────────────────────────────────────────────
 *   Subscribe to server-side events.  fn receives an event object:
 *     { type: "connected" | "disconnected" | "evicted", member: string }
 *
 *   "evicted" fires when this client is displaced by a new connection with the
 *   same client name (last-connection-wins).  Autoreconnect is suppressed for this
 *   event — the client is closed intentionally.
 *
 *   Example:
 *     client.addEventHandler(e => console.log(e.type, e.member));
 *
 * ─────────────────────────────────────────────────────────────────────────────
 * Connection  (returned by client.connect())
 * ─────────────────────────────────────────────────────────────────────────────
 *
 *   Every call names the service first; the method is called on what it returns.
 *   Options of all calls:
 *
 *     options.timeout   number (ms)    — Reject if no reply within this time
 *                                        (ignored by the *_nowait calls).
 *     options.serde     string|number  — Serialisation format (see SERDE below).
 *
 *   conn.rpc(serviceName, options?)
 *     Call one running copy of the service and await the result.  If several
 *     copies run, they take turns (round-robin).
 *       const user = await conn.rpc("users").get_user(1);
 *
 *   conn.rpc_nowait(serviceName, options?)
 *     The same, but do not wait for a result.
 *
 *   conn.broadcast(serviceName, options?)
 *     Call EVERY running copy of the service, and no other service.  Awaits
 *     all results and returns { copyId: result, … }; the ids are generated.
 *
 *   conn.broadcast_nowait(serviceName, options?)
 *     The same, but do not wait for results.
 *
 *   conn.stream(serviceName, options?)
 *     Send an iterable chunk by chunk, awaiting the ack of each one.  All
 *     chunks go to the same copy of the service.  Default serde: "raw".
 *       await conn.stream("files").receive_chunk([buf1, buf2]);
 *
 *   conn.stream_nowait(serviceName, options?)
 *     The same without waiting for acks, so chunks can pile up.
 *
 *   conn.bind(serviceName) → BindedConnection
 *     The same six calls without the service name:
 *       const users = conn.bind("users");
 *       await users.rpc({ timeout: 5000 }).get_user(1);
 *
 *   conn.waitForServices(services, options?) → Promise<void>
 *     Wait until every named service is offered by a connected node.
 *
 *     services              string | string[]  — service name(s) to wait for.
 *     options.timeout       number (ms) | null — max wait; null = forever.
 *     options.interval      number (ms)        — poll interval. Default: 200.
 *
 *     Example:
 *       await conn.waitForServices(['users', 'orders'], { timeout: 30000 });
 *
 * ─────────────────────────────────────────────────────────────────────────────
 * SERDE — serialisation formats
 * ─────────────────────────────────────────────────────────────────────────────
 *   "msgpack" | 3  — MessagePack (default for calls).  Compact binary; works with
 *                    JSON-serialisable values plus Uint8Array / bytes.
 *                    Encoder and decoder are built into this file.
 *
 *   "json"    | 1  — JSON.  Works with any JSON-serialisable value.
 *
 *   "raw"     | 0  — OPAQUE / raw bytes.  Pass a single Uint8Array or string;
 *                    receive a Uint8Array (or parsed JSON if the bytes happen
 *                    to be valid JSON).  Use when the Python method expects
 *                    bytes.
 *
 *   Note: PICKLE (2) is Python-only and is not supported in the JS client.
 */

const _textEnc = new TextEncoder();
const _textDec = new TextDecoder();

// Compact MessagePack codec matching Python msgpack 1.0 (use_bin_type,
// raw=False).  Covers nil/bool/int/float/str/bin/array/map — enough for
// daffi's [args, kwargs] envelope.
const _mp = (() => {
    const textEnc = _textEnc;
    const textDec = _textDec;

    // Encoding writes into one buffer that doubles when full.
    function encode(value) {
        const w = { buf: new Uint8Array(256), view: null, pos: 0 };
        w.view = new DataView(w.buf.buffer);
        write(w, value);
        return w.buf.subarray(0, w.pos);
    }

    function reserve(w, n) {
        if (w.pos + n <= w.buf.length) return;
        let size = w.buf.length * 2;
        while (size < w.pos + n) size *= 2;
        const next = new Uint8Array(size);
        next.set(w.buf.subarray(0, w.pos));
        w.buf = next;
        w.view = new DataView(next.buffer);
    }
    function u8(w, n) { reserve(w, 1); w.buf[w.pos++] = n; }
    function putUint(w, tag, n, bytes) {
        reserve(w, 1 + bytes);
        const at = w.pos + 1;
        w.buf[w.pos] = tag;
        if (bytes === 1) w.view.setUint8(at, n);
        else if (bytes === 2) w.view.setUint16(at, n);
        else if (bytes === 4) w.view.setUint32(at, n);
        else w.view.setBigUint64(at, BigInt(n));
        w.pos = at + bytes;
    }
    function putInt(w, tag, n, bytes) {
        reserve(w, 1 + bytes);
        const at = w.pos + 1;
        w.buf[w.pos] = tag;
        if (bytes === 1) w.view.setInt8(at, n);
        else if (bytes === 2) w.view.setInt16(at, n);
        else if (bytes === 4) w.view.setInt32(at, n);
        else w.view.setBigInt64(at, BigInt(n));
        w.pos = at + bytes;
    }
    function putBytes(w, bytes) {
        reserve(w, bytes.length);
        w.buf.set(bytes, w.pos);
        w.pos += bytes.length;
    }

    function write(w, v) {
        if (v === null || v === undefined) { u8(w, 0xc0); return; }
        if (v === false) { u8(w, 0xc2); return; }
        if (v === true) { u8(w, 0xc3); return; }
        if (typeof v === 'number') {
            if (Number.isInteger(v) && Number.isSafeInteger(v)) {
                if (v >= 0) {
                    if (v <= 0x7f) u8(w, v);
                    else if (v <= 0xff) putUint(w, 0xcc, v, 1);
                    else if (v <= 0xffff) putUint(w, 0xcd, v, 2);
                    else if (v <= 0xffffffff) putUint(w, 0xce, v, 4);
                    else putUint(w, 0xcf, v, 8);
                } else if (v >= -0x20) {
                    u8(w, v & 0xff);
                } else if (v >= -0x80) {
                    putInt(w, 0xd0, v, 1);
                } else if (v >= -0x8000) {
                    putInt(w, 0xd1, v, 2);
                } else if (v >= -0x80000000) {
                    putInt(w, 0xd2, v, 4);
                } else {
                    putInt(w, 0xd3, v, 8);
                }
                return;
            }
            reserve(w, 9);
            w.buf[w.pos] = 0xcb;
            w.view.setFloat64(w.pos + 1, v);
            w.pos += 9;
            return;
        }
        if (typeof v === 'string') {
            const bytes = textEnc.encode(v);
            headerBin(w, bytes.length, 0xa0, 0xd9, 0xda, 0xdb, true);
            putBytes(w, bytes);
            return;
        }
        if (v instanceof ArrayBuffer) v = new Uint8Array(v);
        if (ArrayBuffer.isView(v) && !(v instanceof DataView)) {
            const bytes = new Uint8Array(v.buffer, v.byteOffset, v.byteLength);
            headerBin(w, bytes.length, 0, 0xc4, 0xc5, 0xc6, false);
            putBytes(w, bytes);
            return;
        }
        if (Array.isArray(v)) {
            headerLen(w, v.length, 0x90, 0xdc, 0xdd, 15);
            for (const item of v) write(w, item);
            return;
        }
        if (typeof v === 'object') {
            const keys = Object.keys(v);
            headerLen(w, keys.length, 0x80, 0xde, 0xdf, 15);
            for (const k of keys) { write(w, k); write(w, v[k]); }
            return;
        }
        throw new TypeError(`msgpack: cannot encode ${typeof v}`);
    }

    function headerBin(w, n, fix, t8, t16, t32, isStr) {
        if (isStr && n <= 31) { u8(w, fix | n); return; }
        if (n <= 0xff) putUint(w, t8, n, 1);
        else if (n <= 0xffff) putUint(w, t16, n, 2);
        else putUint(w, t32, n, 4);
    }
    function headerLen(w, n, fix, t16, t32, fixMax) {
        if (n <= fixMax) u8(w, fix | n);
        else if (n <= 0xffff) putUint(w, t16, n, 2);
        else putUint(w, t32, n, 4);
    }

    function decode(bytes) {
        const buf = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
        const view = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
        let i = 0;
        function need(n) {
            if (i + n > buf.length) throw new RangeError('msgpack: truncated');
        }
        function u(n) {
            need(n);
            let v;
            if (n === 1) v = view.getUint8(i);
            else if (n === 2) v = view.getUint16(i);
            else if (n === 4) v = view.getUint32(i);
            else v = Number(view.getBigUint64(i));
            i += n;
            return v;
        }
        function s(n) {
            need(n);
            let v;
            if (n === 1) v = view.getInt8(i);
            else if (n === 2) v = view.getInt16(i);
            else if (n === 4) v = view.getInt32(i);
            else v = Number(view.getBigInt64(i));
            i += n;
            return v;
        }
        function read() {
            need(1);
            const b = buf[i++];
            if (b <= 0x7f) return b;
            if (b >= 0xe0) return b - 256;
            if (b >= 0xa0 && b <= 0xbf) return str(b & 0x1f);
            if (b >= 0x90 && b <= 0x9f) return arr(b & 0x0f);
            if (b >= 0x80 && b <= 0x8f) return map(b & 0x0f);
            switch (b) {
                case 0xc0: return null;
                case 0xc2: return false;
                case 0xc3: return true;
                case 0xcc: return u(1);
                case 0xcd: return u(2);
                case 0xce: return u(4);
                case 0xcf: return u(8);
                case 0xd0: return s(1);
                case 0xd1: return s(2);
                case 0xd2: return s(4);
                case 0xd3: return s(8);
                case 0xca: { need(4); const v = view.getFloat32(i); i += 4; return v; }
                case 0xcb: { need(8); const v = view.getFloat64(i); i += 8; return v; }
                case 0xd9: return str(u(1));
                case 0xda: return str(u(2));
                case 0xdb: return str(u(4));
                case 0xc4: return bin(u(1));
                case 0xc5: return bin(u(2));
                case 0xc6: return bin(u(4));
                case 0xdc: return arr(u(2));
                case 0xdd: return arr(u(4));
                case 0xde: return map(u(2));
                case 0xdf: return map(u(4));
                default: throw new TypeError(`msgpack: unsupported type 0x${b.toString(16)}`);
            }
        }
        function str(n) {
            need(n);
            const s = textDec.decode(buf.subarray(i, i + n));
            i += n;
            return s;
        }
        function bin(n) {
            need(n);
            const s = buf.slice(i, i + n);
            i += n;
            return s;
        }
        function arr(n) {
            const a = new Array(n);
            for (let k = 0; k < n; k++) a[k] = read();
            return a;
        }
        function map(n) {
            const o = {};
            for (let k = 0; k < n; k++) o[read()] = read();
            return o;
        }
        const value = read();
        return value;
    }

    return { encode, decode };
})();

function _generateClientName() {
    // location.hostname → bare host only ("localhost", "example.com"), no port/protocol.
    const host = (typeof location !== 'undefined' && location.hostname) ? location.hostname : 'browser';
    const bytes = new Uint32Array(1);
    if (typeof crypto !== 'undefined' && crypto.getRandomValues) {
        crypto.getRandomValues(bytes);
    } else {
        bytes[0] = (Math.random() * 0x100000000) >>> 0;
    }
    const suffix = `-0x${bytes[0].toString(16).padStart(8, '0')}`;
    // The handshake refuses a name longer than 64 bytes.
    if (host.length + suffix.length > 64) host = host.slice(0, 64 - suffix.length);
    return host + suffix;
}

// Build an ordered list of candidate URLs to probe for app.wasm.
//
// CDN loads (jsdelivr / unpkg / cdnjs):
//   Only one candidate — app.wasm next to daffi.js on the CDN.
//
// Local dev (any other origin):
//   1. Script-relative  — same directory as daffi.js  (best case)
//   2. Page-relative climb — walk up two parent dirs from the HTML page.
//      This handles JetBrains / VS Code "open in browser" workflows where
//      the HTML sits inside examples/01_.../ but app.wasm is in js-client/.
const _CDN_RE = /^https?:\/\/(?:cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com)\//;

const _WASM_CANDIDATES = (() => {
    const s = document.currentScript;
    const scriptSrc = s && s.src;

    // CDN: single canonical URL
    if (scriptSrc && _CDN_RE.test(scriptSrc))
        return [ new URL('app.wasm', scriptSrc).href ];

    const seen = new Set();
    const list = [];
    const add  = u => { if (!seen.has(u)) { seen.add(u); list.push(u); } };

    // 1. Script-relative (most reliable for proper dev servers)
    if (scriptSrc) add(new URL('app.wasm', scriptSrc).href);

    // 2. Walk up from the current page URL
    let base = new URL('.', location.href);
    for (let i = 0; i < 3; i++) {
        add(new URL('app.wasm', base).href);
        const up = new URL('..', base);
        if (up.href === base.href) break;
        base = up;
    }

    return list;
})();

// _loadWasm() returns a compiled WebAssembly.Module.
// It probes _WASM_CANDIDATES in order, skipping URLs that return a
// non-OK status or an empty body (some IDE servers do this for .wasm).
async function _loadWasm() {
    const errors = [];
    for (const url of _WASM_CANDIDATES) {
        try {
            // compileStreaming is fastest; it needs Content-Type: application/wasm.
            // If it fails (wrong MIME type or IDE quirk) fall through to arrayBuffer.
            let buf = null;
            try {
                const m = await WebAssembly.compileStreaming(fetch(url));
                return m;   // success
            } catch (_) { /* try arrayBuffer below */ }

            const r = await fetch(url, { cache: 'no-store' });
            if (!r.ok) { errors.push(`${url} → HTTP ${r.status}`); continue; }
            buf = await r.arrayBuffer();
            if (!buf.byteLength) { errors.push(`${url} → empty body`); continue; }
            return await WebAssembly.compile(buf);  // success
        } catch (e) {
            errors.push(`${url} → ${e.message}`);
        }
    }
    throw new TypeError(
        `app.wasm could not be loaded. Tried:\n  ${errors.join('\n  ')}\n` +
        `Tip: run  python3 js-client/serve.py  from the project root.`);
}

function _serdeId(serde) {
    switch (serde) {
        case 'json':    case 1: return 1;
        case 'raw':     case 0: return 0;
        case 'msgpack': case 3: return 3;
        default: throw new Error(`Unknown serde "${serde}". Use "json", "raw", or "msgpack".`);
    }
}

function DaffiClient(clientName, options) {
    // Allow DaffiClient(options) — clientName omitted entirely.
    if (clientName !== null && typeof clientName === 'object') { options = clientName; clientName = undefined; }
    options = options || {};
    this.clientName     = clientName || _generateClientName();
    this.wsUrl          = null;  // set by connect()
    this.wasmPath       = _WASM_CANDIDATES[0];  // informational; actual load probes all candidates
    this.autoreconnect  = options.autoreconnect  || false;
    this.reconnectDelay = options.reconnectDelay != null ? options.reconnectDelay : 2000;
    this.authToken      = '';    // set by connect()
    const _named        = Boolean(clientName);
    this.serde          = options.serde != null ? _serdeId(options.serde) : null;
    // uuid → waiter of a call still expecting its reply.  A reply with no
    // waiter (its call timed out, or nobody made it) is dropped, never kept.
    this.pendingMessages = {};
    this.eventHandlers   = [];
    this.closed = true;
    const self = this;

    // Compiled WASM module reused across reconnects (avoids re-fetching wasm).
    let _module = null;
    // Single WASM instance shared across reconnects so memory helpers remain valid.
    let _wasmExports    = null;
    let _memory         = null;
    // Current active WebSocket.  Handlers of any other socket ignore events.
    let _socket = null;
    // Set to true when stop() is called so reconnect loop does not restart.
    let _intentionalClose = false;
    // Bumped by connect() and stop(): a reconnect scheduled before either
    // gives up.
    let _epoch = 0;
    // Reconnect attempt counter; reset to 0 after a successful connect.
    let _reconnectAttempt = 0;
    // True while a reconnect setTimeout is pending or _connectSocket is running.
    // Prevents duplicate retry chains.
    let _reconnecting = false;
    // Set by _sendToSocket when the socket could not take a frame.
    let _sendFailed = false;
    // Parsed member list and the wasm membersVersion() it was read at.
    let _membersCache = null;
    let _membersVersion = 0;

    const _decodeString = (ptr, len) =>
        _textDec.decode(new Uint8Array(_memory.buffer, ptr, len));

    // Buffers cross into wasm as [ptr, len]: payloads may contain NUL
    // bytes, and wasm frees them by length.
    const _encodeBuffer = (buf) => {
        const len = buf.byteLength;
        const ptr = _wasmExports.allocUint8(len);
        new Uint8Array(_memory.buffer, ptr, len).set(buf);
        return [ptr, len];
    };

    const _encodeString = (str) => _encodeBuffer(_textEnc.encode(str));

    /** The failure an export reported (it returned null, or -1 for numbers). */
    const _wasmError = () => new Error(
        _decodeString(_wasmExports.lastErrorPtr(), _wasmExports.lastErrorLen()).trim());

    // An OPAQUE reply is parsed as JSON only if its first byte can start a
    // JSON value; binary chunks skip the UTF-8 decode and the parse attempt.
    const _JSON_START = new Set(Array.from('{["-0123456789tfn', c => c.charCodeAt(0)));
    const _mayBeJson = (bytes) => {
        let i = 0;
        if (bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf) i = 3;  // BOM
        while (i < bytes.length && (bytes[i] === 0x20 || bytes[i] === 0x09 || bytes[i] === 0x0a || bytes[i] === 0x0d)) i++;
        return i < bytes.length && _JSON_START.has(bytes[i]);
    };

    // decoder: 0=OPAQUE, 1=JSON, 2=PICKLE(unsupported in JS), 3=MSGPACK.
    // Decoding is synchronous and copies what it returns, so no view into
    // wasm memory outlives the call.
    const _decodePayload = (ptr, len, decoder) => {
        const bytes = new Uint8Array(_memory.buffer, ptr, len);
        if (decoder === 3) {
            const decoded = _mp.decode(bytes);
            // Python serialises return value as [[result], {}]
            return Array.isArray(decoded) ? decoded[0][0] : decoded;
        }
        if (decoder === 0) {
            if (_mayBeJson(bytes)) {
                try { return JSON.parse(_textDec.decode(bytes)); } catch (_) { /* binary */ }
            }
            return bytes.slice();
        }
        return JSON.parse(_textDec.decode(bytes));
    };

    const _initWasm = async () => {
        if (_wasmExports) return; // already done

        if (!_module) _module = await _loadWasm();

        // The module defines and exports its own memory.  Always go through
        // `_memory.buffer`: it is replaced whenever the memory grows.
        // The callbacks below must not throw: an exception would unwind the
        // wasm frames without their cleanup.
        const { exports } = await WebAssembly.instantiate(_module, {
            env: {
                // Only reached from a Zig panic, which is not recoverable.
                _throwError(ptr, len) { throw new Error(_decodeString(ptr, len)); },
                _consoleLog(ptr, len)  { console.log(_decodeString(ptr, len));   },
            },
            window: {
                // Always uses _socket so reconnect transparently replaces the socket.
                _sendToSocket(ptr, len) {
                    const ws = _socket;
                    if (ws && ws.readyState === WebSocket.OPEN) {
                        try {
                            // send() copies the bytes before it returns.
                            ws.send(new Uint8Array(_memory.buffer, ptr, len));
                            return;
                        } catch (err) {
                            console.error('[daffi] send failed:', err);
                        }
                    }
                    _sendFailed = true;
                },

                _storeMessage(ptr, len, uuid, isError, decoder) {
                    try {
                        const waiter = self.pendingMessages[uuid];
                        if (!waiter) return;
                        delete self.pendingMessages[uuid];
                        if (waiter.timeoutId) clearTimeout(waiter.timeoutId);
                        let message;
                        try {
                            message = _decodePayload(ptr, len, decoder);
                        } catch (err) {
                            waiter.reject(`Could not decode the reply: ${err.message}`);
                            return;
                        }
                        if (isError) {
                            const args = message && message.args;
                            const errText = (Array.isArray(args) && Array.isArray(args[0]))
                                ? `Remote exception: "${args[0][0]}(${args[0][2]})"`
                                : String(message);
                            waiter.reject(errText);
                        } else {
                            waiter.resolve(message);
                        }
                    } catch (err) {
                        console.error('[daffi] failed to handle a reply:', err);
                    }
                },

                _triggerEvent(ptr, len) {
                    let event;
                    try {
                        event = JSON.parse(_decodeString(ptr, len));
                    } catch (err) {
                        console.error('[daffi] could not decode an event:', err);
                        return;
                    }
                    if (event.type === 'disconnected') {
                        for (const [uuid, msgData] of Object.entries(self.pendingMessages)) {
                            if (msgData.receiver === event.member) {
                                if (msgData.timeoutId) clearTimeout(msgData.timeoutId);
                                delete self.pendingMessages[uuid];
                                msgData.reject(`"${event.member}" disconnected`);
                            }
                        }
                    } else if (event.type === 'evicted') {
                        // This client was evicted — a new connection with the same
                        // client name took over its slot.  Do not autoreconnect; surface
                        // the error to all in-flight callers and close intentionally.
                        _intentionalClose = true;
                        self.closed = true;
                        const msg = `Evicted: a new connection with client name "${self.clientName}" took over this slot.`;
                        _rejectAllPending(msg);
                        if (_socket) _socket.close();
                    }
                    for (const h of self.eventHandlers) {
                        try { h(event); } catch (err) { console.error('[daffi] event handler failed:', err); }
                    }
                },
            },
        });

        _wasmExports = exports;
        _memory = exports.memory;
    };

    /** Reject every waiter: initClient resets the u16 uuid counter, so a
     *  waiter kept across a reconnect could take another call's reply. */
    const _rejectAllPending = (reason) => {
        const waiters = Object.values(self.pendingMessages);
        self.pendingMessages = {};
        for (const msgData of waiters) {
            if (msgData.timeoutId) clearTimeout(msgData.timeoutId);
            try { msgData.reject(reason); } catch (_) {}
        }
    };

    /** Wait for the reply to `uuid`.  Registered before control returns to
     *  the event loop, so the reply cannot arrive first. */
    const _expect = (uuid, timeout, receiver) => new Promise((resolve, reject) => {
        const previous = self.pendingMessages[uuid];
        if (previous) {
            // The u16 uuid came round while that call was still waiting.
            if (previous.timeoutId) clearTimeout(previous.timeoutId);
            previous.reject('Request id reused before its reply arrived');
        }
        const waiter = { resolve, reject, timeoutId: null, receiver, uuid };
        if (timeout) {
            waiter.timeoutId = setTimeout(() => {
                if (self.pendingMessages[uuid] !== waiter) return;
                // Its late reply then finds no waiter and is dropped.
                delete self.pendingMessages[uuid];
                reject('Operation timed out');
            }, timeout);
        }
        self.pendingMessages[uuid] = waiter;
    });

    const _ensureOpen = () => {
        if (self.closed || !_socket || _socket.readyState !== WebSocket.OPEN) {
            throw new Error('Connection is closed');
        }
    };

    /** Members from the native layer, re-read only when a frame changed them. */
    const _fetchMembers = () => {
        const { getAvailableMembers, membersVersion, free } = _wasmExports;
        const version = membersVersion();
        if (_membersCache !== null && version === _membersVersion) return _membersCache;
        const ptr = getAvailableMembers(self.connNum);
        if (!ptr) throw _wasmError();
        const len = new Uint8Array(_memory.buffer, ptr).indexOf(0);
        const json = _decodeString(ptr, len);
        free(ptr, len + 1);
        _membersCache = JSON.parse(json).members || [];
        _membersVersion = version;
        return _membersCache;
    };

    /** Names of the connected nodes that offer `method` (a full name). */
    const _nodesOffering = (method) => _fetchMembers()
        .filter(m => m.name !== self.clientName && m.methods && m.methods.includes(method))
        .map(m => m.name);

    // method → turns taken.  Each method has its own: the one counter in wasm
    // would skip copies when calls to other services come in between.
    const _turns = new Map();

    /** The copy of the service whose turn it is, or '' if there is no choice. */
    const _nextNode = (method) => {
        const nodes = _nodesOffering(method);
        if (nodes.length < 2) return '';
        const turn = _turns.get(method) || 0;
        _turns.set(method, turn + 1);
        return nodes[turn % nodes.length];
    };

    const _scheduleReconnect = () => {
        if (_intentionalClose || !self.autoreconnect) return;
        if (_reconnecting) return;
        _reconnecting = true;
        _reconnectAttempt += 1;
        const epoch = _epoch;
        const delay = Math.min(self.reconnectDelay * Math.pow(2, _reconnectAttempt - 1), 60000);
        console.log(`[daffi] connection lost — reconnecting in ${(delay / 1000).toFixed(1)} s…`);
        setTimeout(() => {
            if (_intentionalClose || epoch !== _epoch) { _reconnecting = false; return; }
            _connectSocket()
                .then(() => { _reconnecting = false; })
                .catch((err) => {
                    console.warn(`[daffi] reconnect failed: ${err}`);
                    _reconnecting = false;
                    if (epoch === _epoch) _scheduleReconnect();
                });
        }, delay);
    };

    /** Sends to one node: `receiver`, or if that is '' the one wasm picks for
     *  the first message.  Later messages follow it. */
    class Handler {
        constructor(receiver, timeout, serde, returnResult) {
            this.receiver     = receiver;
            this.timeout      = timeout;
            this.serde        = serde;       // 0=OPAQUE, 1=JSON, 3=MSGPACK
            this.returnResult = returnResult;
        }

        get connNum() { return self.connNum; }

        /** Send one call.  Throws when it cannot be sent; returns the reply
         *  promise, or null for a fire-and-forget call. */
        send(prop, args) {
            _ensureOpen();
            const { sendMessage, freeSendResult } = _wasmExports;
            let bytes;
            if (this.serde === 1) {
                bytes = _textEnc.encode(JSON.stringify({ args, kwargs: {} }));
            } else if (this.serde === 3) {
                bytes = _mp.encode([args, {}]);
            } else {
                // OPAQUE — single buffer or string
                if (args.length !== 1) throw new Error('OPAQUE serde expects exactly one argument.');
                bytes = args[0] instanceof Uint8Array ? args[0] : _textEnc.encode(args[0]);
            }

            // sendMessage takes ownership of all three buffers, also on failure.
            const payload  = _encodeBuffer(bytes);
            const receiver = _encodeString(this.receiver);
            const funcName = _encodeString(prop);
            _sendFailed = false;
            const msgPtr = sendMessage(...payload, ...receiver, ...funcName, this.serde, this.returnResult, this.connNum);
            if (!msgPtr) throw _wasmError();

            const view           = new DataView(_memory.buffer, msgPtr, 16);
            const uuid           = view.getUint32(0, true);
            const ptrLen         = view.getUint32(4, true);
            const ptr            = view.getUint32(8, true);
            const isJsonFlag     = view.getUint32(12, true);
            const actualReceiver = _decodeString(ptr, ptrLen);
            freeSendResult(msgPtr);
            if (_sendFailed) throw new Error('Connection is closed');

            this.receiver = actualReceiver;
            if (!this.returnResult) return null;
            const reply = _expect(uuid, this.timeout, actualReceiver);
            // JSON payload is {args:[result], kwargs:{}} — unwrap args[0]
            return (isJsonFlag && this.serde === 1) ? reply.then(raw => raw.args[0]) : reply;
        }
    }

    const _iterate = (value) =>
        (value != null && typeof value[Symbol.iterator] === 'function') ? value : [value];

    const _pickSerde = (given, fallback) => {
        if (given != null) return _serdeId(given);
        return self.serde !== null ? self.serde : _serdeId(fallback);
    };

    /** An object on which every property is a method of the service; calling
     *  it runs `call(fullName, args)`. */
    const _methods = (serviceName, call) => {
        if (typeof serviceName !== 'string' || !serviceName) {
            throw new Error('serviceName must be a non-empty string');
        }
        if (self.closed) throw new Error('Connection is closed');
        return new Proxy({}, {
            get(_, method) {
                // `await` looks for `then` on whatever it is given.
                if (typeof method !== 'string' || method === 'then') return undefined;
                return (...args) => call(`${serviceName}.${method}`, args);
            },
        });
    };

    // Connection does NOT store connNum — calls always read self.connNum so that
    // a transparent reconnect is invisible to existing Connection objects.
    // Every call is described at the top of this file.
    class Connection {
        rpc(serviceName, options) {
            const { timeout = null, serde } = options || {};
            const format = _pickSerde(serde, 'msgpack');
            return _methods(serviceName, async (method, args) => {
                _ensureOpen();
                return new Handler(_nextNode(method), timeout, format, true).send(method, args);
            });
        }

        /** The Promise has no result; it is rejected if the call cannot be sent. */
        rpc_nowait(serviceName, options) {
            const format = _pickSerde((options || {}).serde, 'msgpack');
            return _methods(serviceName, async (method, args) => {
                _ensureOpen();
                return new Handler(_nextNode(method), null, format, false).send(method, args);
            });
        }

        broadcast(serviceName, options) {
            const { timeout = null, serde } = options || {};
            const format = _pickSerde(serde, 'msgpack');
            return _methods(serviceName, async (method, args) => {
                _ensureOpen();
                const nodes = _nodesOffering(method);
                if (nodes.length === 0) throw new Error(`No connected node offers "${method}"`);
                return Object.fromEntries(await Promise.all(nodes.map(async (node) =>
                    [node, await new Handler(node, timeout, format, true).send(method, args)])));
            });
        }

        /** Throws if a call cannot be sent. */
        broadcast_nowait(serviceName, options) {
            const format = _pickSerde((options || {}).serde, 'msgpack');
            return _methods(serviceName, (method, args) => {
                _ensureOpen();
                for (const node of _nodesOffering(method)) {
                    new Handler(node, null, format, false).send(method, args);
                }
            });
        }

        stream(serviceName, options) {
            const { timeout = null, serde } = options || {};
            const format = _pickSerde(serde, 'raw');
            return _methods(serviceName, async (method, [chunks]) => {
                _ensureOpen();
                const h = new Handler(_nextNode(method), timeout, format, true);
                for (const chunk of _iterate(chunks)) await h.send(method, [chunk]);
            });
        }

        /** Throws if a chunk cannot be sent. */
        stream_nowait(serviceName, options) {
            const format = _pickSerde((options || {}).serde, 'raw');
            return _methods(serviceName, (method, [chunks]) => {
                _ensureOpen();
                const h = new Handler(_nextNode(method), null, format, false);
                for (const chunk of _iterate(chunks)) h.send(method, [chunk]);
            });
        }

        bind(serviceName) {
            return new BindedConnection(this, serviceName);
        }

        /**
         * Return the list of currently connected members from the native layer.
         * Each entry: { name: string, methods: string[] | null }
         */
        _members() {
            return _fetchMembers();
        }

        /** Wait until every named service is offered by a connected node. */
        async waitForServices(services, options) {
            options = options || {};
            const wanted   = Array.isArray(services) ? services : [services];
            const timeout  = options.timeout  != null ? options.timeout  : null;
            const interval = options.interval != null ? options.interval : 200;
            const deadline = timeout !== null ? Date.now() + timeout : null;
            while (true) {
                if (self.closed) throw new Error('Connection is closed');
                const offered = this._members().flatMap(m => m.methods || []);
                const missing = wanted.filter(
                    name => !offered.some(method => method.slice(0, method.lastIndexOf('.')) === name));
                if (missing.length === 0) return;
                if (deadline !== null && Date.now() >= deadline) {
                    throw new Error(`Timed out waiting for services: ${missing.join(', ')}`);
                }
                await new Promise(r => setTimeout(r, interval));
            }
        }
    }

    /** A connection bound to one service, see conn.bind(). */
    class BindedConnection {
        constructor(conn, serviceName) {
            if (typeof serviceName !== 'string' || !serviceName) {
                throw new Error('serviceName must be a non-empty string');
            }
            this._conn = conn;
            this.serviceName = serviceName;
        }

        rpc(options)              { return this._conn.rpc(this.serviceName, options); }
        rpc_nowait(options)       { return this._conn.rpc_nowait(this.serviceName, options); }
        broadcast(options)        { return this._conn.broadcast(this.serviceName, options); }
        broadcast_nowait(options) { return this._conn.broadcast_nowait(this.serviceName, options); }
        stream(options)           { return this._conn.stream(this.serviceName, options); }
        stream_nowait(options)    { return this._conn.stream_nowait(this.serviceName, options); }
    }

    /** Stop listening to `ws` and close it.  A socket given up on must not
     *  feed frames into, or close, the connection that replaced it. */
    const _discardSocket = (ws) => {
        ws.onopen = ws.onerror = ws.onclose = ws.onmessage = null;
        if (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN) {
            try { ws.close(); } catch (_) {}
        }
    };

    /** The established connection on `ws` ended. */
    const _onLost = (ws) => {
        if (ws !== _socket) return;
        _socket = null;
        self.closed = true;
        _membersCache = null;
        _rejectAllPending('Connection closed unexpectedly');
        _scheduleReconnect();
    };

    const _connectSocket = async () => {
        await _initWasm();

        const { initClient, sendHandshake } = _wasmExports;

        if (_socket) _discardSocket(_socket);
        const ws = new WebSocket(self.wsUrl);
        ws.binaryType = 'arraybuffer';
        _socket = ws;

        ws.onmessage = (event) => {
            if (ws !== _socket) return;
            const frame = _encodeBuffer(new Uint8Array(event.data));
            if (_wasmExports.parseAndStoreMessage(...frame, self.connNum) !== 0) {
                console.error(`[daffi] dropped a frame: ${_wasmError().message}`);
            }
        };

        try {
            // Wait for the socket to open.  Reject immediately on error or early
            // close rather than polling so errors surface straight away.
            await new Promise((resolve, reject) => {
                const timer = setTimeout(() => {
                    reject(new Error(
                        `WebSocket open timeout (8 s) — is the daffi server running at ${self.wsUrl}?`));
                }, 8000);

                ws.onopen = () => {
                    clearTimeout(timer);
                    resolve();
                };

                ws.onerror = () => {
                    clearTimeout(timer);
                    reject(new Error(
                        `WebSocket connection failed for ${self.wsUrl} — ` +
                        `verify the daffi server is running and reachable`));
                };

                ws.onclose = (ev) => {
                    clearTimeout(timer);
                    reject(new Error(
                        `WebSocket closed before open (code ${ev.code}) — ` +
                        `target: ${self.wsUrl}`));
                };
            });
            ws.onopen = null;
            ws.onerror = null;
            // Until the handshake completes, a close only fails this attempt.
            ws.onclose = () => {
                if (ws === _socket) _rejectAllPending('Connection closed during the handshake');
            };

            // Drop any leftover pending map before uuid counter resets.
            _rejectAllPending('Connection reset');
            _membersCache = null;
            // Free any previous WASM slot so it doesn't accumulate across reconnects.
            if (self.connNum != null) {
                try { _wasmExports.stopClient(self.connNum); } catch (_) {}
                self.connNum = null;
            }
            const token = self.authToken ? _encodeString(self.authToken) : [0, 0];
            // Numeric exports return -1 on failure.
            const connNum = initClient(..._encodeString(self.clientName), ...token);
            if (connNum < 0) throw _wasmError();
            self.connNum  = connNum;
            const hsUuid  = sendHandshake(connNum);
            if (hsUuid < 0) throw _wasmError();
            const hsResult = await _expect(hsUuid, 5000, '');
            if (ws !== _socket) throw new Error('Connection attempt superseded');
            ws.onclose = () => _onLost(ws);
            self.closed = false;
            console.log(`[daffi] "${self.clientName}" connected. type: ${hsResult.meta.type}`);
            _reconnectAttempt = 0; // reset counter on success
            return new Connection();
        } catch (err) {
            if (ws === _socket) {
                _socket = null;
                self.closed = true;
            }
            _discardSocket(ws);
            throw err;
        }
    };

    // ── Public API ────────────────────────────────────────────────────────────

    /** Connect to the server at `wsUrl` and return a Connection. */
    this.connect = async (wsUrl, options) => {
        const { authToken = '' } = options || {};
        if (typeof wsUrl !== 'string' || !wsUrl) {
            throw new Error('[daffi] connect() needs the WebSocket URL, e.g. "ws://127.0.0.1:5000"');
        }
        if (authToken && !_named) {
            throw new Error('[daffi] options.authToken requires an explicit client name');
        }
        self.wsUrl     = wsUrl;
        self.authToken = authToken;
        _intentionalClose = false;
        _epoch += 1;
        return _connectSocket();
    };

    /** Gracefully close the connection (will not auto-reconnect). */
    this.stop = () => {
        _intentionalClose = true;
        _epoch += 1;
        self.closed = true;
        _membersCache = null;
        const ws = _socket;
        _socket = null;
        if (ws) _discardSocket(ws);
        _rejectAllPending('Client stopped');
    };

    /** Subscribe to server events (connected / disconnected / etc.). */
    this.addEventHandler = (fn) => self.eventHandlers.push(fn);
}
