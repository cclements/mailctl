import Darwin
import Foundation

final class HostServer: @unchecked Sendable {
    /// Answers one request. `hungUp` says whether the client has closed its
    /// end of the connection, so a long read can stop for a caller who is
    /// no longer there.
    typealias Handler = (_ request: [String: Any], _ hungUp: () -> Bool) throws -> [String: Any]
    /// Whether a request needs the single-flight slot. Asked of the decoded
    /// request, so the server does not have to know the operation vocabulary.
    typealias FlightPredicate = ([String: Any]) -> Bool

    private let socketPath: URL
    private let handler: Handler
    private let requiresFlight: FlightPredicate
    private var listenFD: Int32 = -1
    private let queue = DispatchQueue(label: "net.macstories.mailctl.host")
    // Each accepted connection is handled here so the accept loop stays free.
    // Without this the host never accepts a second caller while one is in
    // flight, the single-flight guard below is unreachable, and every queued
    // caller waits in silence until its own timeout instead of being told
    // the host is busy. Because that guard is now reachable, its scope is
    // load-bearing: see handle(_:) for what it does and does not cover.
    private let work = DispatchQueue(
        label: "net.macstories.mailctl.host.work",
        qos: .userInitiated,
        attributes: .concurrent
    )
    private let flight = NSLock()
    private let connections = DispatchSemaphore(value: 32)
    private var busy = false

    init(socketPath: URL, requiresFlight: @escaping FlightPredicate, handler: @escaping Handler) {
        self.socketPath = socketPath
        self.requiresFlight = requiresFlight
        self.handler = handler
    }

    func start() throws {
        guard socketPath.path.utf8.count < MemoryLayout.size(ofValue: sockaddr_un().sun_path) else {
            throw HostError.hostUnhealthy("host socket path is too long")
        }
        let directory = socketPath.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        var metadata = stat()
        guard canonicalPath(directory) == directory.path,
              lstat(directory.path, &metadata) == 0, metadata.st_uid == getuid(),
              metadata.st_mode & S_IFMT == S_IFDIR else {
            throw HostError.hostUnhealthy("host socket directory must belong to this account and contain no symlinks")
        }
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
        if lstat(socketPath.path, &metadata) == 0 {
            guard metadata.st_mode & S_IFMT == S_IFSOCK, metadata.st_uid == getuid() else {
                throw HostError.hostUnhealthy("refusing to replace a non-socket at the host socket path")
            }
            unlink(socketPath.path)
        }

        listenFD = socket(AF_UNIX, SOCK_STREAM, 0)
        guard listenFD >= 0 else { throw HostError.hostUnhealthy("could not create host socket") }
        HostIO.applyNoSIGPIPE(listenFD)

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        HostIO.fillUnixPath(&addr, socketPath.path)
        let bound = withUnsafePointer(to: &addr) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(listenFD, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bound == 0, listen(listenFD, HostIO.listenBacklog) == 0 else {
            close(listenFD)
            listenFD = -1
            throw HostError.hostUnhealthy("could not bind host socket")
        }
        chmod(socketPath.path, 0o600)
        queue.async { [weak self] in
            self?.acceptLoop()
        }
    }

    private func acceptLoop() {
        while true {
            let client = accept(listenFD, nil, nil)
            if client < 0 { continue }
            HostIO.applyNoSIGPIPE(client)
            guard connections.wait(timeout: .now()) == .success else {
                close(client)
                continue
            }
            var timeout = timeval(tv_sec: 10, tv_usec: 0)
            setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout.size(ofValue: timeout)))
            setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &timeout, socklen_t(MemoryLayout.size(ofValue: timeout)))
            work.async { [self] in
                defer { connections.signal() }
                handle(client)
            }
        }
    }

    private func handle(_ fd: Int32) {
        defer { close(fd) }
        do {
            try authenticate(fd)
            // Socket I/O has its own timeout and never holds the command slot.
            // Status checks remain available while an engine command runs.
            let object = try HostIO.readObject(fd)
            let response: [String: Any]
            if requiresFlight(object) {
                guard claimFlight() else {
                    try HostIO.writeAll(
                        fd,
                        try HostIO.encodeObject([
                            "status": "error",
                            "protocolVersion": MailCTLInfo.protocolVersion,
                            "code": "capability_host_busy",
                            "message": "MailCTL Capability Host is busy with another command. Retry shortly.",
                        ])
                    )
                    return
                }
                response = try runInFlight(object) { Self.hungUp(fd) }
            } else {
                response = try handler(object) { Self.hungUp(fd) }
            }
            try HostIO.writeAll(fd, try HostIO.encodeObject(response))
        } catch let error as HostError {
            try? HostIO.writeAll(fd, try HostIO.encodeObject(error.jsonObject()))
        } catch {
            try? HostIO.writeAll(
                fd,
                try HostIO.encodeObject(HostError.hostUnhealthy(error.localizedDescription).jsonObject())
            )
        }
    }

    /// Take the single-flight slot, or report that someone else holds it.
    private func claimFlight() -> Bool {
        flight.lock()
        defer { flight.unlock() }
        if busy { return false }
        busy = true
        return true
    }

    /// Run the handler and give the slot back, however it ends.
    private func runInFlight(_ object: [String: Any], hungUp: () -> Bool) throws -> [String: Any] {
        defer {
            flight.lock()
            busy = false
            flight.unlock()
        }
        return try handler(object, hungUp)
    }

    /// Whether the client has closed its end of the connection, without
    /// waiting. A client sends one request and then only reads, so a peek
    /// that finds the end of the stream means nobody is left to answer.
    private static func hungUp(_ fd: Int32) -> Bool {
        var byte: UInt8 = 0
        return recv(fd, &byte, 1, MSG_PEEK | MSG_DONTWAIT) == 0
    }

    private func authenticate(_ fd: Int32) throws {
        var buffer = [UInt8](repeating: 0, count: 128)
        var length = socklen_t(buffer.count)
        let result = getsockopt(fd, 0, 1, &buffer, &length) // SOL_LOCAL, LOCAL_PEERCRED
        guard result == 0, length >= 8 else {
            throw HostError.hostUnhealthy("could not authenticate client")
        }
        let uid = buffer.withUnsafeBytes { raw -> UInt32 in
            raw.load(fromByteOffset: 4, as: UInt32.self)
        }
        guard uid == getuid() else {
            throw HostError.hostUnhealthy("peer uid mismatch")
        }
    }
}
