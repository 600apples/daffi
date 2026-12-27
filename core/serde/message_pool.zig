const std = @import("std");
const serde = @import("../serde.zig");

const ascii = std.ascii;
const Allocator = std.mem.Allocator;
const expect = std.testing.expect;
const Header = serde.Header;
const Metadata = serde.Metadata;
const Message = serde.Message;
const RawMessage = serde.RawMessage;
const MessageFlag = serde.MessageFlag;
const MessageDecoder = serde.MessageDecoder;
const print = std.debug.print;

pub const RecvFreelist = @import("recv_freelist.zig").RecvFreelist;

/// First allocation made for an incoming message body.  Only once the peer
/// has actually sent that much is the buffer grown, so a bare header cannot
/// make us reserve (or charge the budget for) up to 32 MiB.
const INITIAL_RECV_CHUNK: usize = 64 * 1024;

/// Each growth multiplies the frame buffer by this much, up to the declared
/// size: a peer must send 1/RECV_GROWTH of what it makes us hold.  Steps
/// this large keep the reallocs (copies) of a multi-MiB message to a few.
const RECV_GROWTH: usize = 8;

/// Bytes past `INITIAL_RECV_CHUNK` that unfinished frames have allocated,
/// summed over every connection in the process.  A frame that would take the
/// sum past `max_partial_bytes` fails with `error.FrameBudgetExceeded`, which
/// closes its connection: many peers that each start a large message and
/// never finish it must not exhaust memory.  The first chunk of each frame is
/// not counted, so small messages never touch the shared counter.
pub var max_partial_bytes: usize = 1024 * 1024 * 1024;
var partial_bytes: std.atomic.Value(usize) = .init(0);

pub fn partialBytes() usize {
    return partial_bytes.load(.monotonic);
}

pub const MessagePool = struct {
    allocator: Allocator,
    /// Heap-allocated, refcounted.  Live Messages retain it, so CFFI can
    /// still `Message.deinit` after this pool is destroyed.
    freelist: *RecvFreelist,
    // web_connection: ?*WebConnection,

    const Self = @This();

    pub fn init(allocator: Allocator) !*Self {
        const freelist = try RecvFreelist.create(allocator);
        errdefer freelist.release(Message);
        const self = try allocator.create(Self);
        self.* = .{
            .allocator = allocator,
            .freelist = freelist,
            // .web_connection = null,
        };
        return self;
    }

    pub fn deinit(self: *Self) void {
        // if (self.web_connection) |web_connection| web_connection.deinit();
        self.freelist.release(Message);
        self.allocator.destroy(self);
    }

    /// Header + metadata fit here on the stack for a typical RPC. The payload
    /// is never copied into this buffer: it goes out via ``writeParts``
    /// (writev) immediately after the prefix.
    const send_scratch_len: usize = 8 * 1024;

    pub fn sendMessage(
        self: *Self,
        writer: anytype,
        data: []const u8,
        uuid: u16,
        flag: MessageFlag,
        decoder: MessageDecoder,
        is_bytes: bool,
        return_result: bool,
        transmitter: ?[]const u8,
        receiver: ?[]const u8,
        func_name: ?[]const u8,
    ) !void {
        const n = try RawMessage.encodedLen(data, transmitter, receiver, func_name);
        const prefix_len = n - data.len;
        var scratch: [send_scratch_len]u8 = undefined;
        const prefix = if (prefix_len <= scratch.len) scratch[0..prefix_len] else try self.allocator.alloc(u8, prefix_len);
        defer if (prefix_len > scratch.len) self.allocator.free(prefix);
        _ = try RawMessage.encodePrefixInto(prefix, data, uuid, flag, decoder, is_bytes, return_result, transmitter, receiver, func_name);
        try writer.writeParts(prefix, data);
    }

    pub fn createMessage(
        _: *Self,
        allocator: Allocator,
        data: []const u8,
        uuid: u16,
        flag: MessageFlag,
        decoder: MessageDecoder,
        is_bytes: bool,
        return_result: bool,
        transmitter: ?[]const u8,
        receiver: ?[]const u8,
        func_name: ?[]const u8,
    ) ![]u8 {
        return (try RawMessage.create(allocator, data, uuid, flag, decoder, is_bytes, return_result, transmitter, receiver, func_name)).data;
    }

    pub fn sendSynMessage(_: *Self, writer: anytype) !void {
        // Create and send SYN message. This message is used to distinguish between websockets and raw TCP connections.
        const fulfillment: [serde.HEADER_SIZE]u8 = @splat(ascii.control_code.us);
        _ = try writer.write(&fulfillment);
    }

    pub fn receiveWsMessage(self: *Self, reader: anytype) !?*Message {
        const data = (try reader.readNoBuffer()) orelse return null;
        return try self.buildWsMessage(data);
    }

    pub fn buildWsMessage(self: *Self, data: []const u8) !*Message {
        const header = try Header.parse(data);
        if (data.len != @as(usize, serde.HEADER_SIZE) + header.msg_len) return error.LengthMismatch;
        const buf = try self.freelist.allocBuf(data.len);
        errdefer self.freelist.freeBuf(buf);
        @memcpy(buf[0..data.len], data);
        return try Message.createWithCapacity(self.allocator, header, buf[0..data.len], buf.len, self.freelist);
    }
};

/// Incremental frame decoder: bytes are fed as they arrive and complete
/// messages come out.  The header comes from an untrusted peer, so it is
/// validated before anything is allocated, and the body buffer is sized from
/// it only after `INITIAL_RECV_CHUNK` bytes arrived: a bare header must not
/// make us reserve up to 32 MiB per connection.
pub const FrameDecoder = struct {
    allocator: Allocator,
    /// When set, frame buffers and finished Messages come from this pool.
    freelist: ?*RecvFreelist = null,
    header_buf: [serde.HEADER_SIZE]u8 = undefined,
    header_filled: usize = 0,
    header: Header = undefined,
    /// Whole-frame allocation (capacity).  Logical length is `filled`.
    frame: []u8 = &.{},
    filled: usize = 0,
    /// This frame's share of `partial_bytes`.
    budgeted: usize = 0,

    pub fn init(allocator: Allocator) FrameDecoder {
        return .{ .allocator = allocator };
    }

    pub fn initPooled(allocator: Allocator, freelist: *RecvFreelist) FrameDecoder {
        // Same retain Messages take: a decoder may still free/alloc after
        // MessagePool.deinit if stop's drain order changes.
        freelist.retain();
        return .{ .allocator = allocator, .freelist = freelist };
    }

    pub fn deinit(self: *FrameDecoder) void {
        if (self.frame.len != 0) self.freeFrame(self.frame);
        self.releaseBudget();
        if (self.freelist) |fl| fl.release(Message);
        self.* = undefined;
    }

    fn allocFrame(self: *FrameDecoder, min_len: usize) ![]u8 {
        if (self.freelist) |fl| return try fl.allocBuf(min_len);
        return try self.allocator.alloc(u8, min_len);
    }

    fn reallocFrame(self: *FrameDecoder, new_len: usize) !void {
        if (self.frame.len >= new_len) return;
        if (self.freelist) |fl| {
            self.frame = try fl.reallocBuf(self.frame, self.filled, new_len);
            return;
        }
        self.frame = try self.allocator.realloc(self.frame, new_len);
    }

    fn freeFrame(self: *FrameDecoder, buf: []u8) void {
        if (self.freelist) |fl| {
            fl.freeBuf(buf);
            return;
        }
        self.allocator.free(buf);
    }

    /// Whether a frame has started and not yet finished.
    pub fn partial(self: *const FrameDecoder) bool {
        return self.frame.len != 0 or self.header_filled != 0;
    }

    /// The frame buffer is full but the frame is not: grow it by one step,
    /// charging the budget for the new size before allocating it.
    fn grow(self: *FrameDecoder, total: usize) !void {
        const new_len = @min(total, @max(self.frame.len, INITIAL_RECV_CHUNK / RECV_GROWTH) * RECV_GROWTH);
        try self.chargeBudgetFor(new_len);
        try self.reallocFrame(new_len);
    }

    /// Charge the shared budget for an allocation of `held` bytes.
    fn chargeBudgetFor(self: *FrameDecoder, held: usize) !void {
        if (held <= INITIAL_RECV_CHUNK) return;
        const want = held - INITIAL_RECV_CHUNK;
        if (want <= self.budgeted) return;
        const delta = want - self.budgeted;
        const before = partial_bytes.fetchAdd(delta, .monotonic);
        if (before + delta > max_partial_bytes) {
            _ = partial_bytes.fetchSub(delta, .monotonic);
            return error.FrameBudgetExceeded;
        }
        self.budgeted = want;
    }

    fn releaseBudget(self: *FrameDecoder) void {
        if (self.budgeted == 0) return;
        _ = partial_bytes.fetchSub(self.budgeted, .monotonic);
        self.budgeted = 0;
    }

    /// Consume bytes from the front of `input` until a message is complete
    /// (returned) or `input` is exhausted (null).  Call again with the rest of
    /// `input` to get further messages.
    pub fn next(self: *FrameDecoder, input: *[]const u8) !?*Message {
        if (self.frame.len == 0) {
            const n = @min(input.len, self.header_buf.len - self.header_filled);
            @memcpy(self.header_buf[self.header_filled..][0..n], input.*[0..n]);
            self.header_filled += n;
            input.* = input.*[n..];
            if (self.header_filled < self.header_buf.len) return null;

            self.header = try Header.parse(&self.header_buf);
            const total: usize = @as(usize, serde.HEADER_SIZE) + self.header.msg_len;
            // Prefer a freelist class that already fits `total` so small RPCs
            // skip the INITIAL_RECV_CHUNK → realloc step.
            const want = if (self.freelist != null and RecvFreelist.classFor(total) != null)
                total
            else
                @min(total, INITIAL_RECV_CHUNK);
            self.frame = try self.allocFrame(want);
            @memcpy(self.frame[0..self.header_buf.len], &self.header_buf);
            self.filled = self.header_buf.len;
        }

        const total: usize = @as(usize, serde.HEADER_SIZE) + self.header.msg_len;
        while (self.filled < total) {
            if (input.len == 0) return null;
            // Grow when the allocation is exhausted but the frame is not done.
            // Freelist class capacity may exceed `total`; never copy past it.
            if (self.frame.len < total and self.filled >= self.frame.len) try self.grow(total);
            const room = @min(self.frame.len, total) - self.filled;
            const n = @min(input.len, room);
            @memcpy(self.frame[self.filled..][0..n], input.*[0..n]);
            self.filled += n;
            input.* = input.*[n..];
        }

        return try self.finish();
    }

    /// The unfilled tail of the current body when at least `min` bytes are
    /// still missing, so a large body can be read into place instead of
    /// through a scratch buffer.  Follow with `commit`.
    pub fn directBuffer(self: *FrameDecoder, min: usize) !?[]u8 {
        if (self.frame.len == 0) return null;
        const total: usize = @as(usize, serde.HEADER_SIZE) + self.header.msg_len;
        if (total - self.filled < min) return null;
        if (self.frame.len < total and self.filled >= self.frame.len) try self.grow(total);
        // Cap at both allocation and logical frame end (class capacity may exceed `total`).
        return self.frame[self.filled..@min(self.frame.len, total)];
    }

    /// Account for `n` bytes read into `directBuffer`; returns the message
    /// once its body is complete.
    pub fn commit(self: *FrameDecoder, n: usize) !?*Message {
        self.filled += n;
        if (self.filled < @as(usize, serde.HEADER_SIZE) + self.header.msg_len) return null;
        return try self.finish();
    }

    fn finish(self: *FrameDecoder) !*Message {
        const total: usize = @as(usize, serde.HEADER_SIZE) + self.header.msg_len;
        const capacity = self.frame.len;
        const frame = self.frame[0..total];
        self.frame = &.{};
        self.header_filled = 0;
        self.filled = 0;
        self.releaseBudget();
        errdefer self.freeFrame(if (capacity == 0) frame else frame.ptr[0..capacity]);
        if (self.freelist) |fl| {
            return try Message.createWithCapacity(self.allocator, self.header, frame, capacity, fl);
        }
        // Without a freelist the allocation is exact-sized (`capacity == total`).
        return try Message.create(self.allocator, self.header, frame);
    }
};

/// Read messages from a blocking connection until it fails or the peer
/// closes it, calling `dispatch(ctx, message)` for each one (it returns
/// false to stop).  Reads in chunks, so a burst of small messages costs one
/// read; a large body is read straight into its own buffer.
pub fn receiveLoop(allocator: Allocator, freelist: ?*RecvFreelist, conn: anytype, ctx: anytype, comptime dispatch: anytype) anyerror!void {
    var decoder = if (freelist) |fl| FrameDecoder.initPooled(allocator, fl) else FrameDecoder.init(allocator);
    defer decoder.deinit();
    var scratch: [recv_scratch_len]u8 = undefined;
    while (true) try receiveOnce(&decoder, conn, &scratch, ctx, dispatch);
}

/// Scratch buffer for `receiveOnce` and `drainReadable`.
pub const recv_scratch_len: usize = 16 * 1024;

/// One blocking read of `receiveLoop`, dispatching every message it completes.
pub fn receiveOnce(decoder: *FrameDecoder, conn: anytype, scratch: []u8, ctx: anytype, comptime dispatch: anytype) anyerror!void {
    if (try decoder.directBuffer(scratch.len)) |dst| {
        const n = try conn.read(dst);
        if (n == 0) return error.EOF;
        if (try decoder.commit(n)) |message| {
            if (!dispatch(ctx, message)) return error.Stopped;
        }
    } else {
        const n = try conn.read(scratch);
        if (n == 0) return error.EOF;
        var input: []const u8 = scratch[0..n];
        while (try decoder.next(&input)) |message| {
            if (!dispatch(ctx, message)) return error.Stopped;
        }
    }
    conn.noteFrameProgress(decoder.partial());
}

/// Reads per readiness event before the event loop moves on to other
/// connections.
pub const max_reads_per_wake = 16;

pub const Drained = union(enum) {
    /// Nothing more to read for now; wait for the next readiness event.
    keep,
    /// `dispatch` asked to stop.
    stopped,
    /// The connection failed or the peer closed it (`error.EOF`).
    failed: anyerror,
};

/// Evented counterpart of `receiveLoop`: read what a readable connection
/// has, calling `dispatch(ctx, message)` for each message, and hand the loop
/// back.  It stops after a short read (the socket is drained; level-triggered
/// polling reports anything newer) or after `max_reads_per_wake` reads, unless
/// the connection holds input no readiness event would report (TLS).
pub fn drainReadable(decoder: *FrameDecoder, conn: anytype, scratch: []u8, ctx: anytype, comptime dispatch: anytype) Drained {
    var reads: usize = 0;
    while (true) {
        const direct = decoder.directBuffer(scratch.len) catch |err| return .{ .failed = err };
        const buf = direct orelse scratch;
        const n = conn.readSome(buf) catch |err| switch (err) {
            error.WouldBlock => return .keep,
            else => return .{ .failed = err },
        };
        if (n == 0) return .{ .failed = error.EOF };
        if (direct != null) {
            const done = decoder.commit(n) catch |err| return .{ .failed = err };
            if (done) |message| {
                if (!dispatch(ctx, message)) return .stopped;
            }
        } else {
            var input: []const u8 = buf[0..n];
            while (true) {
                const message = (decoder.next(&input) catch |err| return .{ .failed = err }) orelse break;
                if (!dispatch(ctx, message)) return .stopped;
            }
        }
        conn.noteFrameProgress(decoder.partial());
        reads += 1;
        if ((n < buf.len or reads >= max_reads_per_wake) and !conn.hasPendingInput()) return .keep;
    }
}

test "FrameDecoder budget refuses a large frame and is returned on close" {
    const allocator = std.testing.allocator;
    const saved = max_partial_bytes;
    defer max_partial_bytes = saved;
    max_partial_bytes = 100 * 1024;
    const before = partialBytes();

    const body = try allocator.alloc(u8, 400 * 1024);
    defer allocator.free(body);
    @memset(body, '1');
    const raw = try RawMessage.create(allocator, body, 3, .REQUEST, .JSON, false, true, "tx", "rx", "fn");
    defer allocator.free(raw.data);

    var first = FrameDecoder.init(allocator);
    var input: []const u8 = raw.data[0 .. INITIAL_RECV_CHUNK + 60 * 1024];
    try std.testing.expectError(error.FrameBudgetExceeded, first.next(&input));
    first.deinit();
    try expect(partialBytes() == before);

    var second = FrameDecoder.init(allocator);
    input = raw.data[0 .. INITIAL_RECV_CHUNK + 60 * 1024];
    try std.testing.expectError(error.FrameBudgetExceeded, second.next(&input));
    second.deinit();
    try expect(partialBytes() == before);

    // Within the budget the whole message still arrives.
    max_partial_bytes = 1024 * 1024;
    var third = FrameDecoder.init(allocator);
    defer third.deinit();
    input = raw.data;
    const msg = (try third.next(&input)).?;
    defer msg.deinit();
    try expect(msg.header.uuid == 3);
    try expect(!third.partial());
    try expect(partialBytes() == before);
}

test "FrameDecoder charges the budget only for what a frame has allocated" {
    const allocator = std.testing.allocator;
    const saved = max_partial_bytes;
    defer max_partial_bytes = saved;
    max_partial_bytes = 1024 * 1024;
    const before = partialBytes();

    // Headers claiming 32 MiB each: none of them costs budget.
    var header: [serde.HEADER_SIZE]u8 = undefined;
    (try Header.create(1, .REQUEST, .JSON, false, true, 32 * 1024 * 1024 - 1, 8)).toBytes(&header);
    var idle: [64]FrameDecoder = undefined;
    for (&idle) |*d| {
        d.* = FrameDecoder.init(allocator);
        var input: []const u8 = &header;
        try expect((try d.next(&input)) == null);
    }
    defer for (&idle) |*d| d.deinit();
    try expect(partialBytes() == before);

    // Past the first chunk the buffer grows one step, and only that is charged.
    const body = try allocator.alloc(u8, 2 * 1024 * 1024);
    defer allocator.free(body);
    @memset(body, '1');
    const raw = try RawMessage.create(allocator, body, 3, .REQUEST, .JSON, false, true, "tx", "rx", "fn");
    defer allocator.free(raw.data);
    var decoder = FrameDecoder.init(allocator);
    defer decoder.deinit();
    var input: []const u8 = raw.data[0 .. INITIAL_RECV_CHUNK + 1];
    try expect((try decoder.next(&input)) == null);
    try std.testing.expectEqual(before + INITIAL_RECV_CHUNK * (RECV_GROWTH - 1), partialBytes());
    // The next step would pass the 1 MiB budget.
    input = raw.data[INITIAL_RECV_CHUNK + 1 .. INITIAL_RECV_CHUNK * RECV_GROWTH + 1];
    try std.testing.expectError(error.FrameBudgetExceeded, decoder.next(&input));
}

test "FrameDecoder reassembles messages split at arbitrary points" {
    const allocator = std.testing.allocator;
    const payload = "hello evented world";
    const raw1 = try RawMessage.create(allocator, payload, 7, .REQUEST, .PICKLE, false, true, "tx", "rx", "fn");
    defer allocator.free(raw1.data);
    const raw2 = try RawMessage.create(allocator, "second", 8, .REQUEST, .PICKLE, false, true, "tx", "rx", "fn");
    defer allocator.free(raw2.data);
    const stream = try std.mem.concat(allocator, u8, &.{ raw1.data, raw2.data });
    defer allocator.free(stream);

    for (1..stream.len + 1) |step| {
        var decoder = FrameDecoder.init(allocator);
        defer decoder.deinit();
        var got: usize = 0;
        var offset: usize = 0;
        while (offset < stream.len) : (offset += step) {
            var chunk: []const u8 = stream[offset..@min(stream.len, offset + step)];
            while (try decoder.next(&chunk)) |msg| {
                defer msg.deinit();
                try expect(msg.header.uuid == 7 + got);
                got += 1;
            }
        }
        try expect(got == 2);
    }
}

const FakeReadable = struct {
    data: []const u8,
    /// Most bytes one read returns.
    chunk: usize,
    pos: usize = 0,
    reads: usize = 0,
    /// Reads after which `hasPendingInput` still says yes.
    pending: usize = 0,

    fn readSome(self: *FakeReadable, buf: []u8) anyerror!usize {
        self.reads += 1;
        if (self.pos == self.data.len) return error.WouldBlock;
        const n = @min(buf.len, self.chunk, self.data.len - self.pos);
        @memcpy(buf[0..n], self.data[self.pos..][0..n]);
        self.pos += n;
        return n;
    }
    fn noteFrameProgress(_: *FakeReadable, _: bool) void {}
    fn hasPendingInput(self: *FakeReadable) bool {
        if (self.pending == 0) return false;
        self.pending -= 1;
        return true;
    }
};

const Received = struct {
    count: usize = 0,
    body_len: usize = 0,

    fn dispatch(self: *Received, message: *Message) bool {
        self.count += 1;
        self.body_len = message.getData().len;
        message.deinit();
        return true;
    }
};

fn framesOf(allocator: Allocator, body_len: usize, count: usize) ![]u8 {
    const body = try allocator.alloc(u8, body_len);
    defer allocator.free(body);
    @memset(body, 'x');
    const raw = try RawMessage.create(allocator, body, 1, .REQUEST, .OPAQUE, true, false, "tx", "rx", "fn");
    defer allocator.free(raw.data);
    const all = try allocator.alloc(u8, raw.data.len * count);
    for (0..count) |i| @memcpy(all[i * raw.data.len ..][0..raw.data.len], raw.data);
    return all;
}

test "drainReadable yields the loop after max_reads_per_wake full reads" {
    const allocator = std.testing.allocator;
    const data = try framesOf(allocator, 100, 1000);
    defer allocator.free(data);
    var conn = FakeReadable{ .data = data, .chunk = 1024 };
    var decoder = FrameDecoder.init(allocator);
    defer decoder.deinit();
    var scratch: [1024]u8 = undefined;
    var got = Received{};
    try expect(drainReadable(&decoder, &conn, &scratch, &got, Received.dispatch) == .keep);
    try std.testing.expectEqual(@as(usize, max_reads_per_wake), conn.reads);
    try expect(conn.pos < data.len);
}

test "drainReadable stops after a short read without another recv" {
    const allocator = std.testing.allocator;
    const data = try framesOf(allocator, 100, 3);
    defer allocator.free(data);
    var conn = FakeReadable{ .data = data, .chunk = 1024 };
    var decoder = FrameDecoder.init(allocator);
    defer decoder.deinit();
    var scratch: [1024]u8 = undefined;
    var got = Received{};
    try expect(drainReadable(&decoder, &conn, &scratch, &got, Received.dispatch) == .keep);
    try std.testing.expectEqual(@as(usize, 1), conn.reads);
    try std.testing.expectEqual(@as(usize, 3), got.count);
}

test "drainReadable keeps reading while the connection holds pending input" {
    const allocator = std.testing.allocator;
    const data = try framesOf(allocator, 100, 3);
    defer allocator.free(data);
    // Short reads, as from a TLS session with decrypted bytes left over.
    var conn = FakeReadable{ .data = data, .chunk = 50, .pending = 1000 };
    var decoder = FrameDecoder.init(allocator);
    defer decoder.deinit();
    var scratch: [1024]u8 = undefined;
    var got = Received{};
    try expect(drainReadable(&decoder, &conn, &scratch, &got, Received.dispatch) == .keep);
    try std.testing.expectEqual(@as(usize, 3), got.count);
}

test "drainReadable reads a large body in place" {
    const allocator = std.testing.allocator;
    const data = try framesOf(allocator, 3 * INITIAL_RECV_CHUNK, 1);
    defer allocator.free(data);
    var conn = FakeReadable{ .data = data, .chunk = 1 << 20 };
    var decoder = FrameDecoder.init(allocator);
    defer decoder.deinit();
    var scratch: [1024]u8 = undefined;
    var got = Received{};
    while (got.count == 0) {
        try expect(drainReadable(&decoder, &conn, &scratch, &got, Received.dispatch) == .keep);
    }
    try std.testing.expectEqual(@as(usize, 3 * INITIAL_RECV_CHUNK), got.body_len);
    // One small read for the header, then the body straight into place.
    try expect(conn.reads <= 4);
}

test "FrameDecoder freelist recycles buffer and Message shell" {
    const allocator = std.testing.allocator;
    const freelist = try RecvFreelist.create(allocator);
    defer freelist.release(Message);

    const payload = "freelist-rpc";
    const raw = try RawMessage.create(allocator, payload, 42, .REQUEST, .OPAQUE, true, false, "tx", "rx", "fn");
    defer allocator.free(raw.data);

    var decoder = FrameDecoder.initPooled(allocator, freelist);
    defer decoder.deinit();

    var input: []const u8 = raw.data;
    const msg1 = (try decoder.next(&input)).?;
    try expect(msg1.freelist == freelist);
    try expect(msg1.data_capacity >= msg1.data.len);
    const buf_ptr = msg1.data.ptr;
    const shell_ptr: *anyopaque = msg1;
    msg1.deinit();

    try expect(freelist.msg_len == 1);
    try expect(freelist.buf_len[0] + freelist.buf_len[1] + freelist.buf_len[2] == 1);

    input = raw.data;
    const msg2 = (try decoder.next(&input)).?;
    defer msg2.deinit();
    try expect(msg2 == @as(*Message, @ptrCast(@alignCast(shell_ptr))));
    try expect(msg2.data.ptr == buf_ptr);
    try expect(std.mem.eql(u8, msg2.getData(), payload));
}

test "FrameDecoder freelist does not swallow the next frame into spare capacity" {
    const allocator = std.testing.allocator;
    const freelist = try RecvFreelist.create(allocator);
    defer freelist.release(Message);

    const raw1 = try RawMessage.create(allocator, "one", 1, .REQUEST, .OPAQUE, true, false, "tx", "rx", "fn");
    defer allocator.free(raw1.data);
    const raw2 = try RawMessage.create(allocator, "two-two", 2, .REQUEST, .OPAQUE, true, false, "tx", "rx", "fn");
    defer allocator.free(raw2.data);
    const stream = try std.mem.concat(allocator, u8, &.{ raw1.data, raw2.data });
    defer allocator.free(stream);

    var decoder = FrameDecoder.initPooled(allocator, freelist);
    defer decoder.deinit();
    var input: []const u8 = stream;
    const a = (try decoder.next(&input)).?;
    defer a.deinit();
    const b = (try decoder.next(&input)).?;
    defer b.deinit();
    try expect(a.header.uuid == 1);
    try expect(b.header.uuid == 2);
    try expect(std.mem.eql(u8, a.getData(), "one"));
    try expect(std.mem.eql(u8, b.getData(), "two-two"));
    try expect(input.len == 0);
}

/// Allocator that hands the most recently freed `RecvFreelist`-sized slot back
/// on the next matching alloc — so a test can reclaim the freelist object and
/// observe a use-after-free write from a late `Message.deinit`.
const FreelistSlotReuse = struct {
    parent: Allocator,
    freed: ?[]u8 = null,

    fn allocator(self: *FreelistSlotReuse) Allocator {
        return .{ .ptr = self, .vtable = &.{
            .alloc = alloc,
            .resize = resize,
            .remap = remap,
            .free = free,
        } };
    }

    fn alloc(ctx: *anyopaque, len: usize, alignment: std.mem.Alignment, ret_addr: usize) ?[*]u8 {
        const self: *FreelistSlotReuse = @ptrCast(@alignCast(ctx));
        if (self.freed) |slot| {
            if (slot.len == len and alignment.compare(.lte, .of(RecvFreelist))) {
                self.freed = null;
                return slot.ptr;
            }
        }
        return self.parent.rawAlloc(len, alignment, ret_addr);
    }

    fn resize(ctx: *anyopaque, buf: []u8, alignment: std.mem.Alignment, new_len: usize, ret_addr: usize) bool {
        const self: *FreelistSlotReuse = @ptrCast(@alignCast(ctx));
        return self.parent.rawResize(buf, alignment, new_len, ret_addr);
    }

    fn remap(ctx: *anyopaque, buf: []u8, alignment: std.mem.Alignment, new_len: usize, ret_addr: usize) ?[*]u8 {
        const self: *FreelistSlotReuse = @ptrCast(@alignCast(ctx));
        return self.parent.rawRemap(buf, alignment, new_len, ret_addr);
    }

    fn free(ctx: *anyopaque, buf: []u8, alignment: std.mem.Alignment, ret_addr: usize) void {
        const self: *FreelistSlotReuse = @ptrCast(@alignCast(ctx));
        if (buf.len == @sizeOf(RecvFreelist) and alignment.compare(.gte, .of(RecvFreelist))) {
            if (self.freed) |prev| self.parent.rawFree(prev, .of(RecvFreelist), ret_addr);
            @memset(buf, 0xA5); // poison — live freelist fields must not stay like this
            self.freed = buf;
            return;
        }
        self.parent.rawFree(buf, alignment, ret_addr);
    }
};

test "CFFI late Message.deinit: refcounted freelist vs pre-fix pool-owned UAF" {
    // getMessage* acquires, pops, releases users; stop() can then msgpool.deinit
    // while taskTuple/responseTuple still hold the Message and defer deinit.
    //
    // Pre-fix: freelist lived inside MessagePool → late deinit was UAF.
    // Now: Message retains the heap freelist until its own deinit.
    const backing = std.testing.allocator;
    const payload = "cffi-late-deinit";
    const raw = try RawMessage.create(backing, payload, 9, .REQUEST, .OPAQUE, true, false, "tx", "rx", "fn");
    defer backing.free(raw.data);

    // ── NEW: Message.deinit after MessagePool.deinit stays valid ────────────
    {
        const pool = try MessagePool.init(backing);
        const freelist = pool.freelist;
        try expect(freelist.refcount.load(.monotonic) == 1);

        var decoder = FrameDecoder.initPooled(backing, freelist);
        defer decoder.deinit();
        var input: []const u8 = raw.data;
        const msg = (try decoder.next(&input)).?;
        try expect(msg.freelist == freelist);
        try expect(freelist.refcount.load(.monotonic) == 3); // pool + decoder + message

        pool.deinit(); // CFFI release → stop → msgpool.deinit
        try expect(freelist.refcount.load(.monotonic) == 2); // decoder + message
        // Freelist is still alive — recycling must work (would UAF if destroyed).
        const probe = try freelist.allocBuf(64);
        freelist.freeBuf(probe);
        try expect(std.mem.eql(u8, msg.getData(), payload));
        msg.deinit(); // taskTuple defer — drops last retain, frees freelist
    }

    // ── OLD: Message holds freelist with no retain; pool destroy frees it ───
    // Reconstruct the pre-fix lifetime and show late deinit writes into a
    // recycled freelist slot (the UAF the retain fix prevents).
    {
        var reuse_state: FreelistSlotReuse = .{ .parent = backing };
        defer if (reuse_state.freed) |slot| {
            // Slot was held for aliasing, not returned to the testing allocator.
            backing.rawFree(slot, .of(RecvFreelist), @returnAddress());
        };
        const allocator = reuse_state.allocator();

        const freelist = try RecvFreelist.create(allocator);
        const buf = try freelist.allocBuf(raw.data.len);
        @memcpy(buf[0..raw.data.len], raw.data);
        const header = try Header.parse(raw.data);
        // Shell from the plain heap; freelist pointer set WITHOUT retain —
        // same lifetime as when the freelist was embedded in MessagePool.
        const msg = try backing.create(Message);
        msg.* = .{
            .header = header,
            .data = buf[0..raw.data.len],
            .allocator = backing,
            .data_capacity = buf.len,
            .freelist = freelist,
        };
        try msg.metadata.initFromMetadataFromStr(msg.getMetadata());
        try expect(freelist.refcount.load(.monotonic) == 1);

        const dangling: *RecvFreelist = freelist;
        freelist.release(Message); // MessagePool.deinit with no Message retain
        try expect(reuse_state.freed != null);

        // Reclaim the freelist object address (deterministic with FreelistSlotReuse).
        const decoy = try RecvFreelist.create(allocator);
        defer decoy.release(Message);
        try expect(decoy == dangling);
        try expect(decoy.refcount.load(.monotonic) == 1);
        try expect(decoy.msg_len == 0);
        try expect(decoy.buf_len[0] + decoy.buf_len[1] + decoy.buf_len[2] == 0);
        // Hold an extra ref so Message.deinit's freelist.release does not
        // destroy decoy before we can inspect the UAF writes.
        decoy.retain();

        // Pre-fix bug: taskTuple still calls Message.deinit → freeBuf /
        // releaseMessage on the destroyed freelist (here: the decoy).
        msg.deinit();
        // UAF write landed on the reclaimed slot: buffer and shell were pushed.
        try expect(decoy.msg_len == 1);
        try expect(decoy.buf_len[0] + decoy.buf_len[1] + decoy.buf_len[2] == 1);
    }
}

test "FrameDecoder retain keeps the freelist after MessagePool.deinit" {
    const backing = std.testing.allocator;
    const payload = "decoder-outlives-pool";
    const raw = try RawMessage.create(backing, payload, 4, .REQUEST, .OPAQUE, true, false, "tx", "rx", "fn");
    defer backing.free(raw.data);

    const pool = try MessagePool.init(backing);
    const freelist = pool.freelist;
    var decoder = FrameDecoder.initPooled(backing, freelist);
    try expect(freelist.refcount.load(.monotonic) == 2); // pool + decoder

    // Header only: decoder holds a class buffer from the freelist.
    var input: []const u8 = raw.data[0..serde.HEADER_SIZE];
    try expect((try decoder.next(&input)) == null);
    try expect(decoder.partial());

    pool.deinit();
    try expect(freelist.refcount.load(.monotonic) == 1);
    // Would UAF here if the decoder had not retained.
    input = raw.data[serde.HEADER_SIZE..];
    const msg = (try decoder.next(&input)).?;
    try expect(std.mem.eql(u8, msg.getData(), payload));
    msg.deinit();
    decoder.deinit();
}
