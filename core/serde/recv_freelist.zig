const std = @import("std");
const Allocator = std.mem.Allocator;
const misc = @import("../misc.zig");
const Mutex = misc.Mutex;

/// Buffers for frames larger than any class of `RecvFreelist`, kept for reuse
/// by all connections of the process.  malloc gives memory of this size back
/// to the system on every free, and each page of the next buffer then faults
/// in again: for a 1 MiB frame that takes longer than the transfer.
const LargeCache = struct {
    mutex: Mutex = .{},
    len: [class_sizes.len]usize = @splat(0),
    buffers: [class_sizes.len][max_per_class][*]u8 = undefined,
    /// Total size of what is in `buffers`.
    held: usize = 0,

    /// Powers of two: a buffer is at most twice as large as its frame.
    const class_sizes = [_]usize{ 128 << 10, 256 << 10, 512 << 10, 1 << 20, 2 << 20, 4 << 20, 8 << 20, 16 << 20 };
    const max_per_class = 16;
    /// What an idle process may hold on to: as much as the largest message.
    const max_held = 32 << 20;

    fn sizeFor(len: usize) ?usize {
        for (class_sizes) |size| if (len <= size) return size;
        return null;
    }

    fn take(self: *LargeCache, size: usize) ?[]u8 {
        const ci = std.mem.indexOfScalar(usize, &class_sizes, size) orelse return null;
        self.mutex.lock();
        defer self.mutex.unlock();
        if (self.len[ci] == 0) return null;
        self.len[ci] -= 1;
        self.held -= size;
        return self.buffers[ci][self.len[ci]][0..size];
    }

    /// Keep `buf`.  False if it is the caller's to free.
    fn put(self: *LargeCache, buf: []u8) bool {
        const ci = std.mem.indexOfScalar(usize, &class_sizes, buf.len) orelse return false;
        self.mutex.lock();
        defer self.mutex.unlock();
        if (self.len[ci] == max_per_class or self.held + buf.len > max_held) return false;
        self.buffers[ci][self.len[ci]] = buf.ptr;
        self.len[ci] += 1;
        self.held += buf.len;
        return true;
    }
};

var large_cache: LargeCache = .{};

/// Another thread may have held the lock at the fork: the child starts empty.
pub fn resetLargeCacheAfterFork() void {
    large_cache = .{};
}

fn largeCacheFor(allocator: Allocator) ?*LargeCache {
    // Its buffers move between freelists, so they need one allocator.
    if (misc.is_wasm or allocator.vtable != std.heap.c_allocator.vtable) return null;
    return &large_cache;
}

/// Serializers allocate a few buffers per message, up to about twice its size.
/// glibc gives such memory back to the system on every free until the program
/// has freed one larger block, and `LargeCache` keeps the blocks that would
/// have been it.  So free one here; it is never touched and costs no memory.
fn keepFreedMemory(size: usize) void {
    if (misc.is_wasm) return;
    const block = std.c.malloc(std.math.clamp(4 * size, 4 << 20, 16 << 20));
    std.mem.doNotOptimizeAway(block); // or the compiler drops the pair
    std.c.free(block);
}

/// Thread-safe size-class freelist for receive-side frame buffers and message
/// shells.  Heap-allocated and refcounted: a `Message` may outlive its
/// `MessagePool` (CFFI dequeues, releases the entry, then `taskTuple` /
/// `responseTuple` still call `Message.deinit`), so the freelist must stay
/// alive until the last Message releases it.
///
/// Bounded fixed stacks (not `ArrayList`): Zig's ArrayList `SafetyLock` is a
/// single-threaded debug check and races under concurrent freelist use even
/// when an external mutex serialises the logical operations.
///
/// Buffers larger than the biggest class come from `LargeCache`, if there is
/// one, or from the allocator directly.
pub const RecvFreelist = struct {
    allocator: Allocator,
    large: ?*LargeCache = null,
    /// MessagePool holds one ref; each live Message that points here holds one.
    refcount: std.atomic.Value(usize) = .init(1),
    mutex: Mutex = .{},
    buf_len: [class_sizes.len]usize = @splat(0),
    buffers: [class_sizes.len][max_per_class]?[]u8 = @splat(@splat(null)),
    /// Recycled `Message` shells (`*anyopaque` avoids a cycle with message.zig).
    msg_len: usize = 0,
    messages: [max_messages]?*anyopaque = @splat(null),

    /// Capacities that cover typical RPC frames and `INITIAL_RECV_CHUNK`.
    pub const class_sizes = [_]usize{ 4 * 1024, 16 * 1024, 64 * 1024 };
    pub const max_per_class: usize = 64;
    pub const max_messages: usize = 128;

    pub fn create(allocator: Allocator) !*RecvFreelist {
        const self = try allocator.create(RecvFreelist);
        self.* = .{ .allocator = allocator, .large = largeCacheFor(allocator) };
        return self;
    }

    pub fn retain(self: *RecvFreelist) void {
        _ = self.refcount.fetchAdd(1, .monotonic);
    }

    /// Drop one ref.  When the last ref is gone, cached buffers/shells are
    /// freed and `self` is destroyed — safe after MessagePool is gone.
    pub fn release(self: *RecvFreelist, comptime MessageT: type) void {
        if (self.refcount.fetchSub(1, .release) != 1) return;
        _ = self.refcount.load(.acquire);
        self.destroyCached(MessageT);
        const allocator = self.allocator;
        allocator.destroy(self);
    }

    fn destroyCached(self: *RecvFreelist, comptime MessageT: type) void {
        self.mutex.lock();
        defer self.mutex.unlock();
        for (&self.buffers, &self.buf_len) |*slot, *n| {
            var i: usize = 0;
            while (i < n.*) : (i += 1) {
                if (slot[i]) |buf| self.allocator.free(buf);
                slot[i] = null;
            }
            n.* = 0;
        }
        var i: usize = 0;
        while (i < self.msg_len) : (i += 1) {
            if (self.messages[i]) |ptr| {
                self.allocator.destroy(@as(*MessageT, @ptrCast(@alignCast(ptr))));
                self.messages[i] = null;
            }
        }
        self.msg_len = 0;
    }

    /// Smallest class that fits `len`, or null when `len` exceeds every class.
    pub fn classFor(len: usize) ?usize {
        for (class_sizes, 0..) |sz, i| {
            if (len <= sz) return i;
        }
        return null;
    }

    /// Allocate a buffer of at least `min_len` bytes.  The returned slice length
    /// is the capacity (a class size, or exact `min_len` when unpooled).
    pub fn allocBuf(self: *RecvFreelist, min_len: usize) ![]u8 {
        if (classFor(min_len)) |ci| {
            self.mutex.lock();
            if (self.buf_len[ci] > 0) {
                self.buf_len[ci] -= 1;
                const buf = self.buffers[ci][self.buf_len[ci]].?;
                self.buffers[ci][self.buf_len[ci]] = null;
                self.mutex.unlock();
                return buf;
            }
            self.mutex.unlock();
            return try self.allocator.alloc(u8, class_sizes[ci]);
        }
        const size = self.largeSize(min_len) orelse return try self.allocator.alloc(u8, min_len);
        if (self.large.?.take(size)) |buf| return buf;
        keepFreedMemory(size);
        return try self.allocator.alloc(u8, size);
    }

    /// The size of the cached buffers that fit `len`; null if none do.
    fn largeSize(self: *RecvFreelist, len: usize) ?usize {
        return if (self.large != null) LargeCache.sizeFor(len) else null;
    }

    /// Grow `old` (full capacity slice) to at least `new_len`.  Preserves the
    /// first `filled` bytes.  May return `old` when it already fits.
    pub fn reallocBuf(self: *RecvFreelist, old: []u8, filled: usize, new_len: usize) ![]u8 {
        if (old.len >= new_len) return old;
        // Unpooled: the allocator may grow it in place (mremap) instead of copying.
        if (old.len > class_sizes[class_sizes.len - 1] and self.largeSize(new_len) == null)
            return try self.allocator.realloc(old, new_len);
        const fresh = try self.allocBuf(new_len);
        @memcpy(fresh[0..filled], old[0..filled]);
        self.freeBuf(old);
        return fresh;
    }

    /// Return a full-capacity buffer to the pool, or free it when the class is
    /// full / the size is not pooled.
    pub fn freeBuf(self: *RecvFreelist, buf: []u8) void {
        if (buf.len == 0) return;
        const ci = blk: {
            for (class_sizes, 0..) |sz, i| {
                if (buf.len == sz) break :blk i;
            }
            if (self.large) |large| if (large.put(buf)) return;
            self.allocator.free(buf);
            return;
        };
        self.mutex.lock();
        if (self.buf_len[ci] >= max_per_class) {
            self.mutex.unlock();
            self.allocator.free(buf);
            return;
        }
        self.buffers[ci][self.buf_len[ci]] = buf;
        self.buf_len[ci] += 1;
        self.mutex.unlock();
    }

    /// Allocate a `T` (typically `Message`) from the shell freelist or the heap.
    pub fn acquireMessage(self: *RecvFreelist, comptime T: type) !*T {
        self.mutex.lock();
        if (self.msg_len > 0) {
            self.msg_len -= 1;
            const ptr = self.messages[self.msg_len].?;
            self.messages[self.msg_len] = null;
            self.mutex.unlock();
            return @ptrCast(@alignCast(ptr));
        }
        self.mutex.unlock();
        return try self.allocator.create(T);
    }

    /// Recycle a message shell, or destroy it when the shell freelist is full.
    pub fn releaseMessage(self: *RecvFreelist, comptime T: type, msg: *T) void {
        self.mutex.lock();
        if (self.msg_len >= max_messages) {
            self.mutex.unlock();
            self.allocator.destroy(msg);
            return;
        }
        self.messages[self.msg_len] = msg;
        self.msg_len += 1;
        self.mutex.unlock();
    }
};

test "classFor picks the smallest fitting class" {
    try std.testing.expect(RecvFreelist.classFor(1).? == 0);
    try std.testing.expect(RecvFreelist.classFor(4 * 1024).? == 0);
    try std.testing.expect(RecvFreelist.classFor(4 * 1024 + 1).? == 1);
    try std.testing.expect(RecvFreelist.classFor(64 * 1024).? == 2);
    try std.testing.expect(RecvFreelist.classFor(64 * 1024 + 1) == null);
}

test "allocBuf recycles a class-sized buffer" {
    const allocator = std.testing.allocator;
    const pool = try RecvFreelist.create(allocator);
    defer pool.release(u8);

    const a = try pool.allocBuf(100);
    try std.testing.expectEqual(@as(usize, 4 * 1024), a.len);
    pool.freeBuf(a);
    const b = try pool.allocBuf(200);
    try std.testing.expect(a.ptr == b.ptr);
    pool.freeBuf(b);
}

test "allocBuf bypasses the pool for oversized buffers" {
    const allocator = std.testing.allocator;
    const pool = try RecvFreelist.create(allocator);
    defer pool.release(u8);

    const big = try pool.allocBuf(128 * 1024);
    try std.testing.expectEqual(@as(usize, 128 * 1024), big.len);
    pool.freeBuf(big);
    try std.testing.expectEqual(@as(usize, 0), pool.buf_len[0]);
    try std.testing.expectEqual(@as(usize, 0), pool.buf_len[1]);
    try std.testing.expectEqual(@as(usize, 0), pool.buf_len[2]);
}

test "large buffers are reused across freelists, up to a limit" {
    const allocator = std.testing.allocator;
    var cache: LargeCache = .{};
    const one = try RecvFreelist.create(allocator);
    defer one.release(u8);
    const two = try RecvFreelist.create(allocator);
    defer two.release(u8);
    one.large = &cache;
    two.large = &cache;

    const small = try one.allocBuf(100);
    @memcpy(small[0..5], "hello");
    const grown = try one.reallocBuf(small, 5, (1 << 20) + 50);
    try std.testing.expectEqual(@as(usize, 2 << 20), grown.len);
    try std.testing.expectEqualStrings("hello", grown[0..5]);
    one.freeBuf(grown);
    const again = try two.allocBuf((1 << 20) + 1);
    try std.testing.expect(again.ptr == grown.ptr);
    // Beyond every class: straight from the allocator.
    const huge = try two.reallocBuf(again, 5, (16 << 20) + 1);
    try std.testing.expectEqual(@as(usize, (16 << 20) + 1), huge.len);
    two.freeBuf(huge);

    var held: [6][]u8 = undefined;
    for (&held) |*buf| buf.* = try one.allocBuf(8 << 20);
    for (held) |buf| one.freeBuf(buf);
    try std.testing.expect(cache.held <= LargeCache.max_held);
    try std.testing.expectEqual(@as(usize, 4), cache.len[6]);
    while (cache.take(8 << 20)) |buf| allocator.free(buf);
}

test "release keeps the freelist alive until the last Message ref drops" {
    const allocator = std.testing.allocator;
    const pool = try RecvFreelist.create(allocator);
    pool.retain(); // simulate a live Message
    pool.release(u8); // MessagePool gone; freelist must linger
    try std.testing.expectEqual(@as(usize, 1), pool.refcount.load(.monotonic));
    const buf = try pool.allocBuf(32);
    pool.freeBuf(buf);
    pool.release(u8); // last ref
}
